import dataclasses
import gzip
import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from builders import USD, admission
from conftest import Tenant, set_clock
from offline import AT, CALL_COST, Caller, lease_policy, principal, set_uncertain_policy
from pg_harness import Cluster, Database, create_database, install_test_clock
from psycopg.rows import dict_row

from usagegate_core.spool import Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.backend.models import Period
from usagegate_server.cli import main
from usagegate_server.db import customers, reconciliation, reports, retention
from usagegate_server.db.errors import (
    ContentionError,
    IdempotencyConflictError,
    ReservationNotFoundError,
)
from usagegate_server.db.management import ManagementError
from usagegate_server.db.migrate import downgrade, upgrade
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import audit
from usagegate_server.db.retention import RetentionPolicy
from usagegate_server.ingest import ingest

pytestmark = pytest.mark.anyio
ON = RetentionPolicy(enabled=True, inbox_days=90, request_days=400, archive_days=None)


@pytest.fixture(scope="module")
def database(cluster: Cluster) -> Database:
    created = create_database(cluster)
    install_test_clock(created)
    return created


@pytest.fixture(autouse=True)
def clock(database: Database) -> Iterator[None]:
    set_clock(database, AT)
    yield
    set_clock(database, None)


@pytest.fixture
def caller(tenant: Tenant, store: AdmissionStore, tmp_path: Path) -> Caller:
    return Caller(tenant, store, Spool.create(tmp_path))


def day(tenant: Tenant, days: int) -> None:
    set_clock(tenant.database, AT + timedelta(days=days))


def enable(tenant: Tenant, policy: RetentionPolicy = ON) -> None:
    retention.set_policy(
        tenant.database.owner_dsn, tenant.org_id, policy, actor="test", reason="test"
    )


def run(tenant: Tenant, batch: int = 500) -> dict[str, int]:
    result = retention.run(tenant.database.owner_dsn, tenant.org_id, batch=batch)
    return result.get(str(tenant.org_id), {})


def snapshot(tenant: Tenant) -> dict[str, list[dict[str, Any]]]:
    """Every row about requests, and every total that must not change with them."""
    tables = {
        "reservations": "reservation_id",
        "attempts": "reservation_id,attempt_no",
        "reservation_transitions": "reservation_id,seq",
        "reservation_topups": "topup_id",
        "client_leases": "lease_id",
        "event_inbox": "event_id",
        "budget_counters": "node_id,scope_key,window_id",
        "spend_hourly": "bucket,node_id,scope_key,provider,model",
        "postings": "journal_id,leg",
    }
    return {
        name: tenant.query(f"SELECT * FROM {name} ORDER BY {key}")  # noqa: S608 - fixed names
        for name, key in tables.items()
    }


def ids(tenant: Tenant, table: str = "reservations") -> set[uuid.UUID]:
    rows = tenant.query(f"SELECT reservation_id FROM {table}")  # noqa: S608 - fixed names
    return {row["reservation_id"] for row in rows}


def alerts(tenant: Tenant) -> set[str]:
    return {row["kind"] for row in tenant.query("SELECT kind FROM alert_outbox")}


class TestArchival:
    async def test_nothing_is_archived_unless_enabled(self, tenant: Tenant, caller: Caller) -> None:
        tenant.node(10 * USD)
        await caller.charged()
        day(tenant, 5000)
        before = snapshot(tenant)
        assert run(tenant) == {}
        plan = retention.status(tenant.database.owner_dsn, tenant.org_id)
        assert plan["policy"] == retention.DEFAULTS
        assert {row["item"]: row["count"] for row in plan["plan"]} == {
            "requests:archivable": 1,
            "facts:archivable": 3,
        }
        assert snapshot(tenant) == before
        with (
            psycopg.connect(tenant.database.owner_dsn) as conn,
            pytest.raises(psycopg.Error, match="not enabled"),
        ):
            conn.execute("SELECT ug_archive_requests(%s,10)", (tenant.org_id,))

    @pytest.mark.invariant("L5", "M5", "I4")
    async def test_totals_and_ledger_do_not_change(self, tenant: Tenant, caller: Caller) -> None:
        root = tenant.node(100 * USD)
        tenant.node(50 * USD, parent=root, selector={"team": "a"}, window="month")
        caller.tags = {"team": "a"}
        await caller.charged()
        denied = await caller.call(99 * USD)
        day(tenant, 40)  # another month, so another partition and another budget window
        caller.at = AT + timedelta(days=40)
        await caller.charged()
        day(tenant, 420)
        recent = await caller.charged()
        enable(tenant)
        before = snapshot(tenant)
        assert run(tenant, batch=1)["requests"] == 2
        day(tenant, 441)
        assert run(tenant)["requests"] == 1
        after = snapshot(tenant)
        for kept in ("budget_counters", "spend_hourly", "postings"):
            assert after[kept] == before[kept]
        assert ids(tenant) == {recent.reservation_id}
        assert denied.reservation_id in ids(tenant, "request_archive")
        assert len(tenant.query("SELECT DISTINCT tableoid::regclass FROM request_archive")) == 2
        assert await audit(caller.pool, tenant.org_id) == []
        # The repair rebuilds every total from the ledger and the archived shares.
        with psycopg.connect(tenant.database.owner_dsn, autocommit=True) as conn:
            conn.execute("SELECT ug_set_admission_paused(%s,true)", (tenant.org_id,))
            conn.execute("SELECT ug_repair(%s,'test')", (tenant.org_id,))
        repaired = snapshot(tenant)
        assert repaired["budget_counters"] == before["budget_counters"]
        assert repaired["spend_hourly"] == before["spend_hourly"]

    async def test_the_audit_covers_archived_requests(self, tenant: Tenant, caller: Caller) -> None:
        tenant.node(10 * USD)
        await caller.charged()
        day(tenant, 401)
        enable(tenant)
        run(tenant)
        with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE usagegate.request_tombstones SET charged_nano=charged_nano+1 "
                "WHERE org_id=%s",
                (tenant.org_id,),
            )
            conn.execute(
                "UPDATE usagegate.archived_spend SET certain_nano=certain_nano+1 WHERE org_id=%s",
                (tenant.org_id,),
            )
        checks = {row["check_name"] for row in await audit(caller.pool, tenant.org_id)}
        assert checks == {"archived_certain", "counter_spent", "hourly_certain"}

    @pytest.mark.invariant("R2", "R4")
    async def test_unresolved_money_is_never_archived(self, tenant: Tenant, caller: Caller) -> None:
        tenant.node(100 * USD)
        set_uncertain_policy(tenant, 100 * 86400)
        provisional = await caller.call()
        day(tenant, 1)
        await caller.posted()
        day(tenant, 101)
        await caller.posted()
        uncertain = await caller.call()
        day(tenant, 102)
        await caller.posted()
        pending = await caller.charged()
        with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
            conn.execute("SELECT set_config('usagegate.org_id',%s,false)", (str(tenant.org_id),))
            conn.execute(
                "UPDATE usagegate.event_inbox SET quarantined_reason='test' WHERE org_id=%s "
                "AND reservation_id=%s",
                (tenant.org_id, pending.reservation_id),
            )
        states = {row["state"] for row in tenant.query("SELECT state FROM reservations")}
        assert states == {"PROVISIONAL", "UNCERTAIN", "SETTLED_EXACT"}
        enable(tenant)
        day(tenant, 5000)
        assert run(tenant) == {"requests": 0, "facts": 0, "dropped": 0}
        assert ids(tenant) == {r.reservation_id for r in (provisional, uncertain, pending)}
        plan = retention.status(tenant.database.owner_dsn, tenant.org_id)["plan"]
        assert {row["item"]: row["count"] for row in plan} == {
            "requests:unresolved": 2,
            "requests:quarantined": 1,
        }


async def reported(tenant: Tenant, pool: Pool, rids: list[uuid.UUID]) -> dict[str, Any]:
    """What the reports, the reconciliation and the request view say about the first 60 days."""
    node = tenant.query("SELECT node_id FROM budget_nodes")[0]["node_id"]
    result: dict[str, Any] = {}
    async with pool.connection() as c, c.transaction():
        await c.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(tenant.org_id),))
        for group in ("customer", "project", "model", "retry", "dimension", "month"):
            period = Period(
                start=AT - timedelta(days=1),
                end=AT + timedelta(days=60),
                timezone="Asia/Amman",
                group=group,
                node=node,
            )
            report = await reports.grouped(c, period)
            result[group] = (report.points, report.coverage)
        result["totals"] = await reports.totals(c, period)
        result["costs"] = await reports.costs(c, period)
        result["priced"] = await reports.priced_attempts(c, period)
        result["customer usage"] = await customers.usage(c, "c1")
        result["invoice"] = await reconciliation.totals(c, "google", period.start, period.end)
        for rid in rids:
            detail = await reports.detail(c, rid, node)
            result[str(rid)] = {k: v for k, v in detail.items() if k != "archived_at"}
    return result


class TestReports:
    async def test_reports_do_not_lose_archived_requests(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        tenant.node(100 * USD)
        tenant.execute(
            "WITH p AS (INSERT INTO customer_plans"
            "(org_id,plan_id,version,name,day_limit_nano) "
            "VALUES (%s,gen_random_uuid(),1,'p',1) RETURNING org_id,plan_id) "
            "INSERT INTO customers(org_id,external_id,plan_id) SELECT org_id,'c1',plan_id FROM p",
            tenant.org_id,
        )
        caller.tags = {"customer": "c1", "project": "p"}
        rids = [(await caller.charged()).reservation_id]
        rids.append((await caller.call(200 * USD)).reservation_id)  # denied
        day(tenant, 40)
        caller.at = AT + timedelta(days=40)
        rids.append((await caller.charged()).reservation_id)
        before = await reported(tenant, caller.pool, rids)
        assert before["totals"]["confirmed_nano"] == str(2 * CALL_COST)
        enable(tenant)
        for days, archived in ((420, 2), (441, 1)):
            day(tenant, days)
            assert run(tenant)["requests"] == archived
            assert await reported(tenant, caller.pool, rids) == before

    async def test_dropped_detail_is_reported_as_missing(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        tenant.node(100 * USD)
        await caller.charged()
        enable(tenant, dataclasses.replace(ON, archive_days=401))
        day(tenant, 402)
        assert run(tenant) == {"requests": 1, "facts": 0, "dropped": 1}
        async with caller.pool.connection() as c, c.transaction():
            await c.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(tenant.org_id),))
            period = Period(start=AT, end=AT + timedelta(days=1), group="model")
            totals = await reports.totals(c, period)
            assert totals["confirmed_nano"] == "0"
            assert totals["requests_without_detail"] == 1
            assert totals["nano_without_detail"] == str(CALL_COST)
            assert (
                f"1 requests ({CALL_COST} nano-USD)" in (await reports.grouped(c, period)).coverage
            )
            with pytest.raises(ManagementError, match="dropped"):
                await reconciliation.totals(c, "google", period.start, period.end)


class TestReplay:
    @pytest.mark.invariant("I1", "I4")
    async def test_an_ancient_admission_returns_the_stored_decision(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        root = tenant.node(10 * USD)
        charged = await caller.charged()
        denied = await caller.call(99 * USD)
        day(tenant, 401)
        enable(tenant)
        run(tenant)
        counter = tenant.counter(root)
        for request, node in ((charged, None), (denied, root)):
            decision = await caller.store.admit(tenant.org_id, request)
            assert (decision.replay, decision.denied_node) == (True, node)
        changed = admission(2 * USD, reservation_id=charged.reservation_id)
        with pytest.raises(IdempotencyConflictError):
            await caller.store.admit(tenant.org_id, changed)
        assert tenant.counter(root) == counter
        assert ids(tenant) == set()
        view = await caller.store.get(tenant.org_id, charged.reservation_id)
        assert view is not None
        assert (view.state, view.bound_nano) == ("SETTLED_EXACT", USD)

    @pytest.mark.invariant("I4")
    async def test_an_archived_id_cannot_be_inserted_again(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        tenant.node(10 * USD)
        request = await caller.charged()
        rows = tenant.query("SELECT to_jsonb(r) AS r FROM reservations r")
        day(tenant, 401)
        enable(tenant)
        run(tenant)
        with pytest.raises(psycopg.Error, match="is archived"):
            tenant.execute(
                "INSERT INTO reservations SELECT * FROM "
                "jsonb_populate_record(NULL::reservations, %s::jsonb)",
                json.dumps(rows[0]["r"]),
            )
        assert request.reservation_id not in ids(tenant)

    @pytest.mark.invariant("I2", "I4")
    @pytest.mark.parametrize("days", [91, 401])
    async def test_archived_facts_are_acknowledged_once(
        self, tenant: Tenant, caller: Caller, days: int
    ) -> None:
        """Facts delivered again after the inbox (91 d) or the request (401 d) was archived."""
        tenant.node(10 * USD)
        request = await caller.call()
        caller.dispatched(request.reservation_id)
        caller.settle(request.reservation_id)
        end, body = caller.spool.batch()
        await caller.ship()
        await caller.posted()
        day(tenant, days)
        enable(tenant)
        assert run(tenant)["facts" if days == 91 else "requests"] > 0
        assert tenant.query("SELECT FROM event_inbox") == []
        before = snapshot(tenant)
        for subtree in (None, tenant.query("SELECT node_id FROM budget_nodes")[0]["node_id"]):
            ack = await ingest(caller.pool, principal(tenant, subtree), body)
            assert ack == {"instance_id": caller.spool.instance, "local_seq": end}
        await caller.posted()
        assert snapshot(tenant) == before


class TestLateEvidence:
    @pytest.mark.invariant("R6", "L1", "L5")
    async def test_new_evidence_restores_and_corrects_an_archived_request(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        root = tenant.node(10 * USD)
        request = await caller.call()
        caller.dispatched(request.reservation_id)  # this host then disappeared for 14 months
        day(tenant, 1)
        await caller.posted()
        with psycopg.connect(tenant.database.owner_dsn, autocommit=True) as conn:
            conn.execute(
                "SELECT ug_resolve_reservation(%s,%s,'operator_writeoff','case 42')",
                (tenant.org_id, request.reservation_id),
            )
        assert tenant.counter(root)["spent_nano"] == 0
        day(tenant, 420)
        enable(tenant)
        assert run(tenant)["requests"] == 1
        caller.settle(request.reservation_id)
        await caller.ship()
        assert ids(tenant) == {request.reservation_id}
        await caller.posted()
        assert tenant.counter(root)["spent_nano"] == CALL_COST
        assert await audit(caller.pool, tenant.org_id) == []
        # It charges the window and hour of the original admission.
        hours = tenant.query("SELECT bucket FROM spend_hourly WHERE certain_nano<>0")
        assert [row["bucket"] for row in hours] == [AT]

    async def test_a_restored_request_is_identical(self, tenant: Tenant, caller: Caller) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        await caller.charged()
        lease = await caller.grant()
        for _ in range(2):
            caller.settle(caller.debit(lease, USD // 4))
        caller.spool.return_lease(lease.lease_id)
        await caller.ship()
        await caller.posted()
        day(tenant, 401)
        enable(tenant)
        before = snapshot(tenant)
        assert run(tenant)["requests"] == 4
        assert await audit(caller.pool, tenant.org_id) == []
        archived = list(ids(tenant, "request_archive"))
        # A lease comes back with all of its calls: its balance is checked against them.
        assert (
            retention.restore(
                tenant.database.owner_dsn, tenant.org_id, [lease.lease_id], reason="test"
            )
            == 3
        )
        assert await audit(caller.pool, tenant.org_id) == []
        retention.restore(tenant.database.owner_dsn, tenant.org_id, archived, reason="test")
        assert snapshot(tenant) == before
        for table in ("request_tombstones", "inbox_tombstones", "archived_spend"):
            assert tenant.query(f"SELECT FROM {table}") == []
        assert run(tenant)["requests"] == 4  # and it can be archived again

    async def test_a_fact_about_dropped_detail_is_kept_and_alerted(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        root = tenant.node(10 * USD)
        request = await caller.call()
        caller.dispatched(request.reservation_id)
        await caller.ship()
        caller.settle(request.reservation_id)
        await caller.ship()
        await caller.posted()
        enable(
            tenant,
            RetentionPolicy(
                enabled=True,
                inbox_days=90,
                request_days=400,
                archive_days=800,
            ),
        )
        day(tenant, 401)
        assert run(tenant) == {"requests": 1, "facts": 0, "dropped": 0}
        day(tenant, 801)
        assert run(tenant) == {"requests": 0, "facts": 0, "dropped": 1}
        counter = tenant.counter(root)
        caller.settle(request.reservation_id)  # a second, different closing report
        await caller.ship()
        await caller.posted()
        assert tenant.counter(root) == counter
        facts = tenant.query("SELECT quarantined_reason AS r FROM event_inbox")
        assert {row["r"] for row in facts} == {"request_archived"}
        assert "quarantine" in alerts(tenant)
        assert (await caller.store.admit(tenant.org_id, request)).replay
        assert await audit(caller.pool, tenant.org_id) == []

    async def test_a_damaged_archive_is_not_restored(self, tenant: Tenant, caller: Caller) -> None:
        tenant.node(10 * USD)
        request = await caller.charged()
        day(tenant, 401)
        enable(tenant)
        run(tenant)
        with psycopg.connect(tenant.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "UPDATE usagegate.request_archive SET detail=jsonb_set(detail,"
                "'{reservation,charged_nano}','1') WHERE org_id=%s",
                (tenant.org_id,),
            )
        with pytest.raises(psycopg.errors.DataCorrupted):
            retention.restore(
                tenant.database.owner_dsn, tenant.org_id, [request.reservation_id], reason="test"
            )
        assert ids(tenant) == set()


class TestBoundaries:
    async def test_the_application_cannot_archive_or_delete(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        tenant.node(10 * USD)
        await caller.charged()
        enable(tenant)
        for statement in (
            "SELECT ug_archive_requests(%s,10)",
            "SELECT ug_archive_facts(%s,10)",
            "SELECT ug_drop_archive(%s,10)",
            "SELECT ug_set_retention(%s,true,90,400,NULL,'a','b')",
            "DELETE FROM reservations WHERE org_id=%s",
            "DELETE FROM request_tombstones WHERE org_id=%s",
            "UPDATE retention_policies SET enabled=true WHERE org_id=%s",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                tenant.execute(statement, tenant.org_id)

    @pytest.mark.invariant("R1")
    async def test_history_leaves_only_into_the_archive(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        tenant.node(10 * USD)
        await caller.charged()
        with psycopg.connect(tenant.database.owner_dsn) as conn:
            conn.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(tenant.org_id),))
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute("DELETE FROM reservation_transitions")

    async def test_organizations_are_independent(
        self, tenant: Tenant, caller: Caller, store: AdmissionStore, tmp_path: Path
    ) -> None:
        other = Tenant(tenant.database)
        neighbour = Caller(other, store, Spool.create(tmp_path / "other"))
        for owner, who in ((tenant, caller), (other, neighbour)):
            owner.node(10 * USD)
            await who.charged()
            enable(owner)
        day(tenant, 401)
        run(tenant)
        assert len(ids(other)) == 1
        run(other)
        assert len(tenant.query("SELECT FROM request_archive")) == 1
        [mine] = ids(tenant, "request_archive")
        assert await store.get(other.org_id, mine) is None
        assert (
            retention.restore(tenant.database.owner_dsn, other.org_id, [mine], reason="test") == 0
        )
        # The month stays while any organization has rows in it.
        enable(
            tenant,
            RetentionPolicy(
                enabled=True,
                inbox_days=90,
                request_days=400,
                archive_days=401,
            ),
        )
        day(tenant, 402)
        assert run(tenant)["dropped"] == 1
        assert len(ids(other, "request_archive")) == 1

    @pytest.mark.invariant("I4")
    async def test_a_replay_waits_for_a_running_archival(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        root = tenant.node(10 * USD)
        request = await caller.charged()
        day(tenant, 401)
        enable(tenant)
        counter = tenant.counter(root)
        with psycopg.connect(tenant.database.owner_dsn) as conn:
            conn.execute("SELECT ug_archive_requests(%s,10)", (tenant.org_id,))
            with pytest.raises(ContentionError):
                await caller.store.admit(tenant.org_id, request)
        assert (await caller.store.admit(tenant.org_id, request)).replay
        assert tenant.counter(root) == counter

    async def test_old_topups_and_leases_have_no_effect(
        self, tenant: Tenant, caller: Caller
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await caller.grant()
        caller.spool.return_lease(lease.lease_id)
        await caller.ship()
        await caller.posted()
        day(tenant, 401)
        enable(tenant)
        assert run(tenant)["requests"] == 1
        with pytest.raises(ReservationNotFoundError):
            await caller.renew(lease.lease_id)
        assert tenant.counter(root)["held_nano"] == 0


async def test_command_line(
    tenant: Tenant, caller: Caller, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant.node(10 * USD)
    request = await caller.charged()
    day(tenant, 401)
    owner = ["--owner-dsn", tenant.database.owner_dsn, "--org", str(tenant.org_id)]

    def command(*argv: str) -> Any:
        assert main(["retention", argv[0], *owner, *argv[1:]]) == 0
        return json.loads(capsys.readouterr().out)

    assert command("status")["policy"]["enabled"] is False
    changed = command("set", "--enabled", "yes", "--actor", "ops", "--reason", "policy 7")
    assert changed["policy"]["request_days"] == 400
    assert changed["log"][0]["detail"]["reason"] == "policy 7"
    assert command("run") == {str(tenant.org_id): {"requests": 1, "facts": 0, "dropped": 0}}
    target = tmp_path / "archive.jsonl.gz"
    assert command("export", "--output", str(target))["requests"] == 1
    [line] = gzip.decompress(target.read_bytes()).splitlines()
    assert json.loads(line)["reservation_id"] == str(request.reservation_id)
    rid = str(request.reservation_id)
    assert command("restore", "--reservation", rid, "--reason", "audit") == {"restored": 1}


async def test_downgrade_refuses_to_forget_identities(cluster: Cluster, tmp_path: Path) -> None:
    database = create_database(cluster)
    install_test_clock(database)
    set_clock(database, AT)
    tenant = Tenant(database)
    tenant.node(10 * USD)
    async with create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=2)) as pool:
        caller = Caller(tenant, AdmissionStore(pool), Spool.create(tmp_path))
        request = await caller.charged()
        day(tenant, 401)
        enable(tenant)
        run(tenant)
        with pytest.raises(Exception, match="cannot downgrade"):
            downgrade(database.owner_dsn, "0020")
        upgrade(database.owner_dsn)  # the later migrations were already undone
        retention.restore(
            database.owner_dsn, tenant.org_id, [request.reservation_id], reason="downgrade"
        )
        before = snapshot(tenant)
        partitions = "SELECT relname FROM pg_class WHERE relname ~ '^request_archive_[0-9]+$'"
        assert len(tenant.query(partitions)) == 1
        with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
            conn.execute("SELECT ug_drop_empty_archive_partitions()")
        assert tenant.query(partitions) == []
    downgrade(database.owner_dsn, "0020")
    with psycopg.connect(database.admin_dsn, row_factory=dict_row) as conn:
        assert conn.execute("SELECT to_regclass('usagegate.request_archive') AS t").fetchone() == {
            "t": None
        }
    upgrade(database.owner_dsn)
    assert snapshot(tenant) == before
