import asyncio
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from builders import AT, USD, admission, settlement_facts
from conftest import Tenant, attested
from pg_harness import Cluster, Database, create_database
from psycopg.conninfo import make_conninfo

from usagegate_core.admission import Decision, new_reservation_id
from usagegate_core.events import Fact
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.cli import main
from usagegate_server.db import durability as durability_sql
from usagegate_server.db import inbox
from usagegate_server.db.errors import (
    CommitUnconfirmedError,
    DurabilityRequiredError,
    FailoverPausedError,
)
from usagegate_server.db.pool import PoolSettings, create_pool, writable_conninfo
from usagegate_server.db.poster import audit
from usagegate_server.topology import Topology
from usagegate_server.worker import worker

# M7: durability modes and D5 (strict budgets need D = 0), S4 (a commit is successful only
# when it is confirmed by synchronous replication), S5 (writable primary only), topology
# records and failover_loss (FAILURE_SEMANTICS §4.6, §5; ADR-0020).
#
# Synchronous replication without a replica: ``synchronous_standby_names`` naming a standby
# that never connects makes every WAL-writing commit wait forever, exactly as on a primary
# whose synchronous standby is gone (or an isolated old primary after a failover). That is
# the state S4 must handle, reproduced deterministically.

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def database(cluster: Cluster) -> Database:
    # Attestations and topology events are deployment-wide and append-only: own database.
    return create_database(cluster)


def durability(database: Database) -> dict[str, Any]:
    with psycopg.connect(database.app_dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT mode, strict_ok, assumptions FROM usagegate.ug_durability()"
        ).fetchone()
    assert row is not None
    return {"mode": row[0], "strict_ok": row[1], "assumptions": row[2]}


def _superuser(database: Database) -> bool:
    with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
        row = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
    return bool(row and row[0])


def _set_standby_names(database: Database, value: str | None) -> None:
    with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
        if value is None:
            conn.execute("ALTER SYSTEM RESET synchronous_standby_names")
        else:
            # ALTER SYSTEM takes no bind parameters; the value is a fixed test identifier.
            conn.execute(f"ALTER SYSTEM SET synchronous_standby_names = '{value}'")
        conn.execute("SELECT pg_reload_conf()")
    deadline = time.monotonic() + 10
    expected = value or ""
    while True:  # wait for the reload to reach new backends (bounded condition wait)
        with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
            row = conn.execute("SHOW synchronous_standby_names").fetchone()
        if row is not None and row[0] == expected:
            return
        if time.monotonic() > deadline:
            raise AssertionError("configuration reload did not apply")
        time.sleep(0.05)


@contextmanager
def lost_synchronous_standby(database: Database) -> Iterator[None]:
    """Cluster-wide: every WAL-writing commit now waits for a standby that never answers."""
    if not _superuser(database):
        pytest.skip("needs a superuser admin DSN to change synchronous_standby_names")
    _set_standby_names(database, "usagegate_lost_standby")
    try:
        yield
    finally:
        _set_standby_names(database, None)


def sync_waiters(database: Database) -> list[int]:
    with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT pid FROM pg_stat_activity WHERE wait_event = 'SyncRep' AND datname = %s",
            (database.name,),
        ).fetchall()
    return [r[0] for r in rows]


def wait_for(predicate: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.02)


@pytest.fixture
async def short_store(pool: Pool) -> AdmissionStore:
    return AdmissionStore(pool, commit_timeout_s=0.5)


class TestModes:
    @pytest.mark.invariant("S1")
    async def test_unattested_server_is_async_and_refuses_strict(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        state = durability(tenant.database)
        assert state == {"mode": "async", "strict_ok": False, "assumptions": ["S5:verified"]}
        root = tenant.node(10 * USD)
        tenant.node(5 * USD, parent=root, selector={"project": "s"}, strict=True)

        plain = await store.admit(tenant.org_id, admission(USD))
        assert plain.decision is Decision.ADMITTED
        strict = admission(USD, tags={"project": "s"}, bound_quality="verified")
        with pytest.raises(DurabilityRequiredError):
            await store.admit(tenant.org_id, strict)
        rows = tenant.query("SELECT reservation_id, durability_mode, durability_assumptions "
                            "FROM reservations")  # fmt: skip
        assert rows == [
            {
                "reservation_id": plain.reservation_id,
                "durability_mode": "async",
                "durability_assumptions": ["S5:verified"],
            }
        ]
        assert tenant.counter(root)["held_nano"] == USD  # nothing of the refused one

    @pytest.mark.invariant("S1", "S2", "S3")
    async def test_attestations_decide_single_node_and_latest_wins(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD, strict=True)
        request = admission(USD, bound_quality="verified")
        with attested(tenant.database, "single_node"):
            assert durability(tenant.database) == {
                "mode": "single_node",
                "strict_ok": True,
                "assumptions": ["S1:verified", "single_node:attested", "S5:verified"],
            }
            assert (await store.admit(tenant.org_id, request)).decision is Decision.ADMITTED
        # Revoked (a newer row): strict is refused again; the admitted hold stays.
        with pytest.raises(DurabilityRequiredError):
            await store.admit(tenant.org_id, admission(USD, bound_quality="verified"))
        assert tenant.counter(root)["held_nano"] == USD
        mode = tenant.query("SELECT durability_mode FROM reservations WHERE reservation_id = %s",
                            request.reservation_id)  # fmt: skip
        assert mode == [{"durability_mode": "single_node"}]

        with attested(tenant.database, "managed_zero_loss"):
            assert durability(tenant.database) == {
                "mode": "synchronous",
                "strict_ok": True,
                "assumptions": ["S1:attested", "S2:attested", "S3:attested", "S5:verified"],
            }

    def test_attestations_are_owner_only_and_append_only(self, database: Database) -> None:
        with psycopg.connect(database.app_dsn, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT usagegate.ug_attest('S2', true, 'x', 'app')")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "INSERT INTO usagegate.durability_attestations "
                    "(assumption, attested, evidence, actor, at) "
                    "VALUES ('S2', true, 'x', 'a', now())"
                )
        with attested(database, "S2"), psycopg.connect(database.owner_dsn, autocommit=True) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("UPDATE usagegate.durability_attestations SET attested = false")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("DELETE FROM usagegate.durability_attestations")


class TestSynchronousReplication:
    @pytest.mark.invariant("S1", "S4")
    async def test_commit_is_not_acknowledged_until_replicated(
        self, tenant: Tenant, short_store: AdmissionStore
    ) -> None:
        tenant.node(10 * USD)
        request = admission(USD)
        with lost_synchronous_standby(tenant.database):
            assert durability(tenant.database)["mode"] == "synchronous"
            with pytest.raises(CommitUnconfirmedError):
                await short_store.admit(tenant.org_id, request)
            # The timed-out statement was cancelled on the server: no backend is left
            # waiting for the standby while holding the counter row locks.
            wait_for(lambda: sync_waiters(tenant.database) == [])
            # Committed locally (S4's dangerous case): the row exists on this primary only.
            assert len(tenant.query("SELECT 1 FROM reservations")) == 1
            # The retry of the same id must not be acknowledged either: before M7 the replay
            # was a pure read and returned HELD at once (the stale-primary hazard).
            with pytest.raises(CommitUnconfirmedError):
                await short_store.admit(tenant.org_id, request)
        replay = await short_store.admit(tenant.org_id, request)
        assert (replay.decision, replay.replay) == (Decision.ADMITTED, True)

    @pytest.mark.invariant("S1", "S2", "S3")
    def test_synchronous_replication_alone_does_not_allow_strict(self, database: Database) -> None:
        with lost_synchronous_standby(database):
            state = durability(database)
            assert state == {
                "mode": "synchronous",
                "strict_ok": False,
                "assumptions": ["S1:verified", "S5:verified"],
            }
            with attested(database, "S2"):  # promotion policy without fencing: still refused
                assert durability(database)["strict_ok"] is False
                with attested(database, "S3"):
                    assert durability(database) == {
                        "mode": "synchronous",
                        "strict_ok": True,
                        "assumptions": ["S1:verified", "S2:attested", "S3:attested", "S5:verified"],
                    }
            # A session that opts out of waiting for the standby is async, whatever the server.
            with psycopg.connect(database.app_dsn, autocommit=True) as conn:
                conn.execute("SET synchronous_commit = local")
                row = conn.execute("SELECT mode FROM usagegate.ug_durability()").fetchone()
            assert row == ("async",)

    @pytest.mark.invariant("S4")
    async def test_cancelled_replication_wait_fails_the_admission(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        tenant.node(10 * USD)
        store = AdmissionStore(pool, commit_timeout_s=30)
        with lost_synchronous_standby(tenant.database):
            task = asyncio.create_task(store.admit(tenant.org_id, admission(USD)))
            await asyncio.to_thread(wait_for, lambda: len(sync_waiters(tenant.database)) == 1)
            with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
                conn.execute("SELECT pg_cancel_backend(%s)", (sync_waiters(tenant.database)[0],))
            # PostgreSQL answers with the row AND "canceling wait for synchronous replication
            # ... committed locally": the store must not report it as admitted.
            with pytest.raises(CommitUnconfirmedError, match="synchronous replication"):
                await task

    @pytest.mark.invariant("S4")
    async def test_ingest_is_acknowledged_only_once_replicated(
        self, tenant: Tenant, pool: Pool, store: AdmissionStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tenant.node(10 * USD)
        pepper = secrets.token_bytes(32)
        key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
        app = create_app(store, Authenticator(pool, pepper))
        batch = [f.to_json_dict() for f in settlement_facts(new_reservation_id())]
        monkeypatch.setattr(inbox, "INGEST_COMMIT_TIMEOUT_S", 0.5)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api",
            headers={"Authorization": f"Bearer {key.token}"},
        ) as http:
            await http.post("/v1/ingest", json=[])  # warm the credential cache
            with lost_synchronous_standby(tenant.database):
                response = await http.post("/v1/ingest", json=batch)
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "commit_unconfirmed"
                wait_for(lambda: sync_waiters(tenant.database) == [])
            # The SDK keeps the facts and re-sends them: acknowledged once durable.
            response = await http.post("/v1/ingest", json=batch)
            assert response.status_code == 200


class TestTopology:
    @pytest.mark.invariant("S5")
    async def test_view_is_verified_recorded_and_paused_when_stale(
        self, database: Database, pool: Pool
    ) -> None:
        topology = Topology()
        assert topology.current is None
        seen = await topology.ensure_verified(pool)
        assert seen.timeline_id == 1
        assert seen.durability_mode == "async"
        with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
            rows = conn.execute(
                "SELECT system_identifier, timeline_id FROM usagegate.db_topology_events"
            ).fetchall()
        assert (seen.system_identifier, 1) in rows

        # A new connection to a different cluster/timeline marks the view stale.
        object.__setattr__(seen, "timeline_id", 99)
        async with pool.connection() as conn:
            await topology.configure(conn)
        assert topology.current is None
        assert "timeline changed" in (topology.stale_reason or "")
        again = await topology.ensure_verified(pool)  # re-verified against the real primary
        assert again.timeline_id == 1

    async def test_older_timeline_of_a_seen_cluster_is_refused(self, pool: Pool) -> None:
        topology = Topology()
        seen = await topology.ensure_verified(pool)
        topology._newest[seen.system_identifier] = seen.timeline_id + 1  # a promotion seen
        async with pool.connection() as conn:
            with pytest.raises(durability_sql.StalePrimaryError, match="unfenced old primary"):
                await topology.configure(conn)

    async def test_primary_turning_read_only_pauses_and_drops_the_session(
        self, tenant: Tenant
    ) -> None:
        # Found by B4 (stale-fenced): a fence that sets default_transaction_read_only reaches
        # sessions already in the pool; the admission must pause (503), not crash, and the
        # session must not be reused.
        tenant.node(10 * USD)
        topology = Topology()
        single = create_pool(
            PoolSettings(conninfo=tenant.database.app_dsn, min_size=1, max_size=1),
            configure=topology.configure,
        )
        await single.open(wait=True)
        try:
            store = AdmissionStore(single, topology=topology)
            assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED
            async with single.connection() as conn:
                await conn.execute("SET default_transaction_read_only = on")
            request = admission(USD)
            with pytest.raises(FailoverPausedError, match="not a writable primary"):
                await store.admit(tenant.org_id, request)
            assert topology.current is None  # stale until re-verified
            retried = await store.admit(tenant.org_id, request)  # fresh, writable session
            assert (retried.decision, retried.replay) == (Decision.ADMITTED, False)
        finally:
            await single.close()

    async def test_unreachable_database_pauses_admissions(self, database: Database) -> None:
        unreachable = make_conninfo(database.app_dsn, host="127.0.0.1", port=1, connect_timeout=1)
        dead = create_pool(
            PoolSettings(conninfo=unreachable, min_size=1, max_size=1, acquire_timeout_s=0.5)
        )
        topology = Topology()
        store = AdmissionStore(dead, topology=topology)
        await dead.open(wait=False)
        try:
            with pytest.raises(FailoverPausedError):
                await store.admit(uuid.uuid4(), admission(USD))
        finally:
            await dead.close()

    @pytest.mark.invariant("S5")
    def test_pool_targets_a_writable_server_only(self) -> None:
        assert "target_session_attrs=read-write" in writable_conninfo("host=a,b dbname=x")
        assert writable_conninfo("host=a target_session_attrs=primary") == (
            "host=a target_session_attrs=primary"
        )
        for weaker in ("any", "read-only", "standby", "prefer-standby"):
            with pytest.raises(ValueError, match="S5"):
                writable_conninfo(f"host=a target_session_attrs={weaker}")

    @pytest.mark.invariant("S5")
    async def test_standby_connection_is_refused(self) -> None:
        # Unit level (a real standby is exercised by B4): a server in recovery never enters
        # the pool, whatever libpq's target_session_attrs decided.
        class Standby:
            async def execute(self, *_args: object) -> "Standby":
                return self

            async def fetchone(self) -> dict[str, object]:
                return {"in_recovery": True}

        with pytest.raises(durability_sql.StandbyConnectionError):
            await durability_sql.snapshot(Standby())  # type: ignore[arg-type]


@pytest.fixture
async def isolated(cluster: Cluster) -> AsyncIterator[tuple[Tenant, Pool]]:
    """A database of its own: failover_loss depends on the topology history."""
    database = create_database(cluster)
    pool = create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=4))
    await pool.open(wait=True)
    try:
        yield Tenant(database), pool
    finally:
        await pool.close()


@asynccontextmanager
async def _ingest(tenant: Tenant, pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
    app = create_app(AdmissionStore(pool), Authenticator(pool, pepper))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as http:
        yield http


def _numbered(rid: uuid.UUID, first: int) -> list[Fact]:
    """The three facts of one finished call, at this position of the spool."""
    return [replace(f, local_seq=first + n) for n, f in enumerate(settlement_facts(rid))]


def _lose_history(tenant: Tenant, cause: str) -> None:
    with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
        if cause == "restore":
            conn.execute("INSERT INTO usagegate.restore_events(restore_id,backup_id) "
                         "VALUES (gen_random_uuid(),'b')")  # fmt: skip
            return
        conn.execute(
            "INSERT INTO usagegate.db_topology_events "
            "(at,system_identifier,timeline_id,durability_mode) "
            "SELECT usagegate.ug_now(),1,t,'async' FROM generate_series(1,2) t"
        )


@pytest.mark.invariant("S1", "S3")
@pytest.mark.parametrize("cause", ["failover", "restore"])
async def test_a_spool_continues_after_the_database_lost_acknowledged_facts(
    isolated: tuple[Tenant, Pool], cause: str
) -> None:
    """The process that dispatched the calls is alive and its later spend must still be recorded."""
    tenant, pool = isolated
    node = tenant.node(10 * USD)
    store = AdmissionStore(pool)
    before, inside, across, after = [
        (await store.admit(tenant.org_id, admission(USD))).reservation_id for _ in range(4)
    ]
    async with _ingest(tenant, pool) as http:

        async def send(facts: list[Fact]) -> int:
            body = [f.to_json_dict() for f in facts]
            return (await http.post("/v1/ingest", json=body)).status_code

        assert await send(_numbered(before, 1)) == 200
        # Facts 4 to 8 were acknowledged and lost: all of `inside`, and the dispatch intent and
        # outcome of `across`, whose settlement is the first fact that is still in the spool.
        assert inside != across
        rest = [_numbered(across, 7)[2], *_numbered(after, 10)]
        assert await send(rest) == 409, "nothing explains the gap yet"
        assert tenant.query("SELECT * FROM spool_gaps") == []

        _lose_history(tenant, cause)
        assert await send(rest) == 200
        assert await send(rest) == 200, "the acknowledgement may be lost as well"
        (gap,) = tenant.query("SELECT after_seq,before_seq,cause FROM spool_gaps")
        assert gap == {"after_seq": 3, "before_seq": 9, "cause": cause}

        # An event explains only what was lost before the server heard from the spool again.
        with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE usagegate.spool_instances SET last_seen=last_seen+interval '1 hour'"
            )
        assert await send(_numbered(after, 20)) == 409

    await worker(pool, 10, once=True)
    states = {r["reservation_id"]: r for r in tenant.query("SELECT * FROM reservations")}
    for rid in (before, after):
        assert states[rid]["charged_nano"] > 0
    assert tenant.counter(node)["held_nano"] >= 2 * USD, "lost facts release nothing"
    tenant.execute("UPDATE reservations SET deadline=ug_now()-interval '1 minute' "
                   "WHERE deadline IS NOT NULL")  # fmt: skip
    await worker(pool, 10, once=True)
    counter = tenant.counter(node)
    assert counter["held_nano"] == 0
    assert counter["uncertain_nano"] == 2 * USD
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.invariant("S1")
async def test_orphans_before_a_failover_are_reported_as_failover_loss(
    isolated: tuple[Tenant, Pool],
) -> None:
    tenant, pool = isolated
    node = tenant.node(10 * USD)
    with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO usagegate.db_topology_events "
            "(at, system_identifier, timeline_id, durability_mode) "
            "VALUES (%s, 1, 1, 'async'), (%s, 1, 2, 'async')",
            (AT - timedelta(days=1), AT + timedelta(minutes=1)),
        )
    lost, later = new_reservation_id(), new_reservation_id()
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
    app = create_app(AdmissionStore(pool), Authenticator(pool, pepper))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as http:
        # Settlements whose admissions the server does not know: one admitted before the
        # timeline change (lost with the async WAL suffix), one long after it.
        for rid, at, instance in ((lost, AT, "a"), (later, AT + timedelta(hours=2), "b")):
            facts = [f.to_json_dict() for f in settlement_facts(rid, at=at, instance=instance)]
            assert (await http.post("/v1/ingest", json=facts)).status_code == 200
    await worker(pool, 10, once=True)
    flags = {
        r["reservation_id"]: r["flags"]
        for r in tenant.query("SELECT reservation_id, flags FROM reservations")
    }
    assert "failover_loss" in flags[lost]
    assert "orphan" in flags[lost]
    assert "orphan" in flags[later]
    assert "failover_loss" not in flags[later]
    report = tenant.query("SELECT * FROM ug_failover_loss(%s)", tenant.org_id)
    assert [r["reservation_id"] for r in report] == [lost]
    assert report[0]["charged_nano"] > 0  # the measured D, charged like any orphan
    assert tenant.counter(node)["spent_nano"] >= report[0]["charged_nano"]


@pytest.mark.invariant("S1")
async def test_a_fast_application_clock_does_not_hide_a_failover_loss(
    isolated: tuple[Tenant, Pool],
) -> None:
    tenant, pool = isolated
    tenant.node(10 * USD)
    now = datetime.now(UTC)
    with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO usagegate.db_topology_events "
            "(at, system_identifier, timeline_id, durability_mode) "
            "VALUES (%s, 1, 1, 'async'), (%s, 1, 2, 'async')",
            (now - timedelta(days=1), now),
        )
    lost = new_reservation_id()
    async with _ingest(tenant, pool) as http:
        facts = settlement_facts(lost, at=now + timedelta(hours=1))
        response = await http.post("/v1/ingest", json=[f.to_json_dict() for f in facts])
        assert response.status_code == 200
    await worker(pool, 10, once=True)
    report = tenant.query("SELECT * FROM ug_failover_loss(%s)", tenant.org_id)
    assert [r["reservation_id"] for r in report] == [lost]


async def test_durability_report_and_subtree_scoping(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    root = tenant.node(10 * USD)
    a = tenant.node(5 * USD, parent=root, selector={"team": "a"})
    tenant.node(5 * USD, parent=root, selector={"team": "b"})
    pepper = secrets.token_bytes(32)
    full = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIT, Scope.READ}))
    scoped = await issue_key(
        pool, pepper, tenant.org_id, frozenset({Scope.ADMIT, Scope.READ}), subtree=a
    )
    app = create_app(store, Authenticator(pool, pepper))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as http:
        report = (
            await http.get("/v1/durability", headers={"Authorization": f"Bearer {full.token}"})
        ).json()
        assert report["mode"] == "async"
        assert report["strict_allowed"] is False
        assert report["assumptions"] == {
            "S1": "not_established",
            "S2": "not_established",
            "S3": "not_established",
            "S4": "enforced",
            "S5": "verified",
            "S6": "client_responsibility",
            "S7": "checked_per_admission",
        }

        # Regression (found in M7): top-up, extend and read ignored the key's subtree.
        outside = await store.admit(tenant.org_id, admission(USD, tags={"team": "b"}))
        headers = {"Authorization": f"Bearer {scoped.token}"}
        rid = outside.reservation_id
        top = {"topup_id": str(new_reservation_id()), "amount_nano": USD}
        assert (await http.post(f"/v1/admissions/{rid}/topups", json=top, headers=headers)
                ).status_code == 404  # fmt: skip
        assert (await http.post(f"/v1/admissions/{rid}/extend", json={"seconds": 60},
                                headers=headers)).status_code == 404  # fmt: skip
        assert (await http.get(f"/v1/admissions/{rid}", headers=headers)).status_code == 404
        assert tenant.counter(root)["held_nano"] == USD  # the top-up did not happen


def test_operator_cli_attests_reports_and_lists_failover_loss(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    common = ["--evidence", "test cluster has no replicas", "--actor", "pytest"]
    try:
        assert main(["attest", "--owner-dsn", database.owner_dsn, "--assumption",
                     "single_node", *common]) == 0  # fmt: skip
        assert "mode now single_node, strict allowed: True" in capsys.readouterr().out
        assert main(["durability", "--dsn", database.app_dsn]) == 0
        assert '"single_node": "attested"' in capsys.readouterr().out
    finally:
        main(["attest", "--owner-dsn", database.owner_dsn, "--assumption", "single_node",
              "--revoke", *common])  # fmt: skip
    assert "mode now async, strict allowed: False" in capsys.readouterr().out
    assert main(["failover-report", "--dsn", database.app_dsn, "--org", str(uuid.uuid4())]) == 0
    assert "0 reservations lost in failover, 0 nano-USD (D)" in capsys.readouterr().out
