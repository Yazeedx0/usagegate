import asyncio
import contextlib
from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from builders import USD, admission
from conftest import Tenant
from pg_harness import Database

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.db.errors import (
    ContentionError,
    OutcomeUnknownError,
    StoreUnavailableError,
    classify,
)
from usagegate_server.db.pool import PoolSettings, create_pool

pytestmark = pytest.mark.anyio


def persisted(tenant: Tenant) -> tuple[int, int]:
    rows = tenant.query("SELECT count(*) AS n FROM reservations")
    held = tenant.query("SELECT coalesce(sum(held_nano), 0) AS h FROM budget_counters")
    return rows[0]["n"], held[0]["h"]


@contextlib.asynccontextmanager
async def store_for(dsn: str, **settings: object) -> AsyncIterator[AdmissionStore]:
    retries = int(settings.pop("outcome_retries", 2))  # type: ignore[call-overload]
    pool = create_pool(PoolSettings(conninfo=dsn, **settings))  # type: ignore[arg-type]
    await pool.open(wait=False)
    try:
        yield AdmissionStore(pool, outcome_retries=retries)
    finally:
        await pool.close()


@contextlib.asynccontextmanager
async def counter_lock(tenant: Tenant) -> AsyncIterator[None]:
    """Hold every counter row of the tenant locked from another session."""
    conn = await psycopg.AsyncConnection.connect(tenant.database.app_dsn)
    try:
        await conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(tenant.org_id),))
        await conn.execute("SELECT 1 FROM budget_counters FOR UPDATE")
        yield
    finally:
        await conn.rollback()
        await conn.close()


async def test_lock_timeout_is_contention_and_leaves_nothing(
    tenant: Tenant, store: AdmissionStore
) -> None:
    tenant.node(10 * USD)
    await store.admit(tenant.org_id, admission(USD))  # creates the counter row
    request = admission(USD)
    async with counter_lock(tenant):
        with pytest.raises(ContentionError, match="LockNotAvailable"):
            await store.admit(tenant.org_id, request)
    assert persisted(tenant) == (1, USD)
    retried = await store.admit(tenant.org_id, request)  # same id after the lock is gone
    assert (retried.decision, retried.replay) == (Decision.ADMITTED, False)
    assert persisted(tenant) == (2, 2 * USD)


async def test_pool_exhaustion_is_unavailable_before_any_work(
    tenant: Tenant, database: Database
) -> None:
    tenant.node(10 * USD)
    async with store_for(database.app_dsn, min_size=1, max_size=2, acquire_timeout_s=0.2) as store:
        pool = store._pool
        held = [await pool.getconn(), await pool.getconn()]
        try:
            with pytest.raises(StoreUnavailableError, match="pool exhausted"):
                await store.admit(tenant.org_id, admission(USD))
        finally:
            for conn in held:
                await pool.putconn(conn)
        assert persisted(tenant) == (0, 0)
        assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED


async def test_failure_after_partial_execution_rolls_everything_back(
    tenant: Tenant, store: AdmissionStore
) -> None:
    tenant.node(10 * USD)
    poison = 777
    # Fail the *last* statement of the admission (the transition insert), after the
    # reservation row, the counter row and the held increment have been written.
    with psycopg.connect(tenant.database.owner_dsn, autocommit=True) as conn:
        conn.execute(
            """
            CREATE OR REPLACE FUNCTION test_fail_transition() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF (NEW.detail ->> 'bound_nano')::bigint = 777 THEN
                    RAISE EXCEPTION 'injected failure';
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER test_fail_transition BEFORE INSERT ON reservation_transitions
                FOR EACH ROW EXECUTE FUNCTION test_fail_transition();
            """
        )
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="injected failure"):
            await store.admit(tenant.org_id, admission(poison))
        assert persisted(tenant) == (0, 0)
        assert tenant.query("SELECT count(*) AS n FROM budget_counters")[0]["n"] == 0
    finally:
        with psycopg.connect(tenant.database.owner_dsn, autocommit=True) as conn:
            conn.execute("DROP TRIGGER test_fail_transition ON reservation_transitions")


async def _admission_backend(database: Database) -> int:
    for _ in range(200):
        with psycopg.connect(database.admin_dsn) as conn:
            row = conn.execute(
                "SELECT pid FROM pg_stat_activity WHERE query LIKE '%%ug_admit%%' "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            ).fetchone()
        if row:
            return int(row[0])
        await asyncio.sleep(0.01)
    raise AssertionError("admission never blocked")


@pytest.mark.parametrize("retries", [0, 2])
async def test_connection_killed_mid_admission(
    tenant: Tenant, database: Database, retries: int
) -> None:
    tenant.node(10 * USD)
    async with store_for(database.app_dsn, outcome_retries=retries) as store:
        await store.admit(tenant.org_id, admission(USD))
        request = admission(USD)
        async with counter_lock(tenant):
            # Long lock wait so the admission is reliably blocked when its backend is killed.
            with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
                conn.execute("ALTER FUNCTION usagegate.ug_admit SET lock_timeout = '5s'")
            try:
                task = asyncio.create_task(store.admit(tenant.org_id, request))
                pid = await _admission_backend(database)
                with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
                    conn.execute("SELECT pg_terminate_backend(%s)", (pid,))
                if retries == 0:
                    with pytest.raises(OutcomeUnknownError):
                        await task
                    assert persisted(tenant) == (1, USD)
            finally:
                with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
                    conn.execute("ALTER FUNCTION usagegate.ug_admit SET lock_timeout = '100ms'")
        # Lock released: resolution is to re-send the same id (the store did it with retries).
        result = await task if retries else await store.admit(tenant.org_id, request)
        assert result.decision is Decision.ADMITTED
        assert persisted(tenant) == (2, 2 * USD)


class ResponseDroppingProxy:
    """TCP proxy that forwards PostgreSQL traffic but can drop the server's reply to the next
    statement mentioning ``marker``: the server commits, the client never learns it."""

    def __init__(self, upstream_host: str, upstream_port: int, marker: bytes) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.marker = marker
        self.drop_next = False
        self.dropped = 0
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port: int = self.server.sockets[0].getsockname()[1]
        return port

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        server_r, server_w = await asyncio.open_connection(*self.upstream)
        armed = asyncio.Event()

        async def upstream() -> None:
            while data := await client_r.read(65536):
                if self.drop_next and self.marker in data:
                    self.drop_next = False
                    armed.set()
                server_w.write(data)
                await server_w.drain()

        async def downstream() -> None:
            while data := await server_r.read(65536):
                if armed.is_set():
                    self.dropped += 1
                    break  # reply swallowed: close both sides
                client_w.write(data)
                await client_w.drain()

        try:
            await asyncio.wait(
                [asyncio.create_task(upstream()), asyncio.create_task(downstream())],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for writer in (client_w, server_w):
                writer.close()


def via(dsn: str, port: int) -> str:
    parts = urlsplit(dsn)
    netloc = f"{parts.username}:{parts.password}@127.0.0.1:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "sslmode=disable", ""))


async def test_lost_commit_acknowledgement_is_resolved_by_replay(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(10 * USD)
    target = urlsplit(database.app_dsn)
    assert target.hostname is not None
    assert target.port is not None
    proxy = ResponseDroppingProxy(target.hostname, target.port, b"ug_admit")
    port = await proxy.start()
    try:
        async with store_for(via(database.app_dsn, port), min_size=1, max_size=4) as store:
            request = admission(3 * USD)
            proxy.drop_next = True
            result = await store.admit(tenant.org_id, request)
            assert proxy.dropped == 1
            # The first attempt committed; the store's re-send found and replayed it.
            assert (result.decision, result.replay) == (Decision.ADMITTED, True)
    finally:
        await proxy.stop()
    assert persisted(tenant) == (1, 3 * USD)
    assert tenant.counters()[root]["held_nano"] == 3 * USD


async def test_database_unreachable_is_unavailable_not_unknown(tenant: Tenant) -> None:
    tenant.node(USD)
    closed = ResponseDroppingProxy("127.0.0.1", 9, b"")
    port = await closed.start()
    await closed.stop()  # nothing listens on this port any more
    dsn = f"postgresql://u:p@127.0.0.1:{port}/db?sslmode=disable&connect_timeout=1"
    async with store_for(dsn, min_size=1, max_size=1, acquire_timeout_s=0.5) as store:
        with pytest.raises(StoreUnavailableError):
            await store.admit(tenant.org_id, admission(USD))
    assert persisted(tenant) == (0, 0)


@pytest.mark.parametrize("sent", [True, False])
async def test_connection_errors_do_not_name_the_database_to_clients(
    sent: bool, caplog: pytest.LogCaptureFixture
) -> None:
    driver = psycopg.OperationalError('connection to "db.internal" failed for user "usagegate_app"')
    with caplog.at_level("WARNING", logger="usagegate.store"):
        answer = str(classify(driver, sent=sent))
    assert "db.internal" not in answer
    assert "usagegate_app" not in answer
    assert "db.internal" in caplog.text  # the operator still sees the cause
