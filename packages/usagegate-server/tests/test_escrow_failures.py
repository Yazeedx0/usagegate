import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import psycopg
import pytest
from builders import USD, admission
from conftest import Tenant, set_clock
from pg_harness import Database
from test_failures import ResponseDroppingProxy, _admission_backend, via

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.api import default_escrow_holder
from usagegate_server.db.errors import ContentionError, OutcomeUnknownError
from usagegate_server.db.pool import PoolSettings, create_pool

pytestmark = pytest.mark.anyio

START = datetime(2032, 1, 1, tzinfo=UTC)


@contextlib.asynccontextmanager
async def escrow_store(
    dsn: str, holder: str = "f1", retries: int = 2, **settings: object
) -> AsyncIterator[AdmissionStore]:
    pool = create_pool(PoolSettings(conninfo=dsn, **settings))  # type: ignore[arg-type]
    await pool.open(wait=False)
    try:
        yield AdmissionStore(pool, outcome_retries=retries, escrow_holder=holder)
    finally:
        await pool.close()


@contextlib.asynccontextmanager
async def lease_lock(tenant: Tenant) -> AsyncIterator[None]:
    """Hold every lease row of the tenant locked from another session."""
    conn = await psycopg.AsyncConnection.connect(tenant.database.app_dsn)
    try:
        await conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(tenant.org_id),))
        await conn.execute("SELECT 1 FROM escrow_leases FOR UPDATE")
        yield
    finally:
        await conn.rollback()
        await conn.close()


def snapshot(tenant: Tenant) -> tuple[object, ...]:
    leases = tuple(
        (lease["amount_nano"], lease["free_nano"], lease["reserved_nano"], lease["refills"])
        for lease in tenant.leases()
    )
    counters = tuple(
        (c["held_nano"], c["escrow_nano"]) for c in tenant.query("SELECT * FROM budget_counters")
    )
    reservations = tenant.query("SELECT count(*) AS n FROM reservations")[0]["n"]
    return leases, counters, reservations


async def test_lease_lock_timeout_is_contention_and_leaves_nothing(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(100 * USD)
    tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
    async with escrow_store(database.app_dsn) as store:
        await store.admit(tenant.org_id, admission(USD))
        before = snapshot(tenant)
        request = admission(USD)
        async with lease_lock(tenant):
            with pytest.raises(ContentionError):
                await store.admit(tenant.org_id, request)
        assert snapshot(tenant) == before
        assert (await store.admit(tenant.org_id, request)).decision is Decision.ADMITTED
    assert tenant.audit() == []


@pytest.mark.parametrize("retries", [0, 2])
async def test_backend_killed_while_waiting_for_its_lease(
    tenant: Tenant, database: Database, retries: int
) -> None:
    root = tenant.node(100 * USD)
    tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
    async with escrow_store(database.app_dsn, retries=retries) as store:
        await store.admit(tenant.org_id, admission(USD))
        before = snapshot(tenant)
        request = admission(USD)
        async with lease_lock(tenant):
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
                    # The crashed attempt left no partial consumption or refill.
                    assert snapshot(tenant) == before
            finally:
                with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
                    conn.execute("ALTER FUNCTION usagegate.ug_admit SET lock_timeout = '100ms'")
        result = await task if retries else await store.admit(tenant.org_id, request)
        assert result.decision is Decision.ADMITTED
    [lease] = tenant.leases()
    assert lease["reserved_nano"] == 2 * USD
    assert tenant.audit() == []


async def test_failure_after_lease_consumption_and_refill_rolls_everything_back(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(100 * USD)
    tenant.configure(root, 100 * USD, escrow=(2 * USD, 0, 60))
    with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
        conn.execute(
            """
            CREATE OR REPLACE FUNCTION test_fail_escrow() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF (NEW.detail ->> 'bound_nano')::bigint = 1777 THEN
                    RAISE EXCEPTION 'injected failure';
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER test_fail_escrow BEFORE INSERT ON reservation_transitions
                FOR EACH ROW EXECUTE FUNCTION test_fail_escrow();
            """
        )
    try:
        async with escrow_store(database.app_dsn) as store:
            await store.admit(tenant.org_id, admission(2 * USD))  # lease now empty
            before = snapshot(tenant)
            # This admission refills the lease, consumes it, writes the reservation chain and
            # fails on its last statement: every one of those effects must roll back.
            with pytest.raises(psycopg.errors.RaiseException, match="injected failure"):
                await store.admit(tenant.org_id, admission(1777))
            assert snapshot(tenant) == before
            assert len(tenant.query("SELECT 1 FROM escrow_lease_events")) == 1
    finally:
        with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
            conn.execute("DROP TRIGGER test_fail_escrow ON reservation_transitions")
    assert tenant.audit() == []


async def test_lost_commit_acknowledgement_consumes_the_lease_once(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(100 * USD)
    tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
    target = urlsplit(database.app_dsn)
    assert target.hostname is not None
    assert target.port is not None
    proxy = ResponseDroppingProxy(target.hostname, target.port, b"ug_admit")
    port = await proxy.start()
    try:
        async with escrow_store(via(database.app_dsn, port), min_size=1, max_size=4) as store:
            request = admission(3 * USD)
            proxy.drop_next = True
            result = await store.admit(tenant.org_id, request)
            assert proxy.dropped == 1
            assert (result.decision, result.replay) == (Decision.ADMITTED, True)
    finally:
        await proxy.stop()
    [lease] = tenant.leases()
    assert (lease["reserved_nano"], lease["admissions"]) == (3 * USD, 1)
    assert tenant.audit() == []


async def test_crashed_worker_leases_are_recovered_and_a_restart_gets_new_ones(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(20 * USD)
    tenant.configure(root, 20 * USD, escrow=(8 * USD, 0, 1))
    first_holder, second_holder = default_escrow_holder(), default_escrow_holder()
    assert first_holder != second_holder  # a restart never inherits a dead worker's leases
    set_clock(database, START)
    try:
        await _crash_and_restart(tenant, database, first_holder, second_holder)
    finally:
        set_clock(database, None)
    counter = tenant.counter(root)
    # Only free capacity came back; the two admitted dollars stay held (R2/EL4).
    assert (counter["held_nano"], counter["unallocated"]) == (2 * USD, 18 * USD)
    assert all(lease["state"] == "DRAINING" for lease in tenant.leases())
    assert tenant.audit() == []


async def _crash_and_restart(
    tenant: Tenant, database: Database, first_holder: str, second_holder: str
) -> None:
    async with escrow_store(database.app_dsn, holder=first_holder) as crashed:
        await crashed.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        # The process dies here: no release_escrow() call.
    async with escrow_store(database.app_dsn, holder=second_holder) as restarted:
        await restarted.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        assert {lease["holder"] for lease in tenant.leases()} == {
            f"{first_holder}/0",
            f"{second_holder}/0",
        }
        set_clock(database, START + timedelta(seconds=2))  # past the 1 s idle expiry
        assert await restarted.reclaim_idle_leases(tenant.org_id, 100) == 2


async def test_reservation_identities_are_never_reused_across_leases(
    tenant: Tenant, database: Database
) -> None:
    root = tenant.node(20 * USD)
    tenant.configure(root, 20 * USD, escrow=(8 * USD, 0, 60))
    request = admission(USD)
    async with (
        escrow_store(database.app_dsn, holder="fa") as a,
        escrow_store(database.app_dsn, holder="fb") as b,
    ):
        first = await a.admit(tenant.org_id, request)
        second = await b.admit(tenant.org_id, request)  # retried via another worker
    assert (first.replay, second.replay) == (False, True)
    assert [lease["holder"] for lease in tenant.leases()] == ["fa/0"]
    assert tenant.query("SELECT count(*) AS n FROM reservations")[0]["n"] == 1
    assert tenant.audit() == []
