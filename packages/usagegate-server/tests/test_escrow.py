import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from builders import USD, admission, topup
from conftest import Tenant, set_clock
from pg_harness import Database

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.budgets import (
    EscrowSettings,
    NodeConfiguration,
    configure_node,
    set_admission_paused,
)
from usagegate_server.db.errors import (
    AdmissionPausedError,
    ContentionError,
    RequestRejectedError,
)

pytestmark = pytest.mark.anyio

BASE = datetime(2030, 1, 1, tzinfo=UTC)


def worker(pool: Pool, name: str = "w1", slots: int = 1) -> AdmissionStore:
    return AdmissionStore(pool, escrow_holder=name, escrow_slots=slots)


@pytest.fixture
def clock(database: Database) -> Iterator[None]:
    set_clock(database, BASE)
    yield
    set_clock(database, None)


def row_version(tenant: Tenant, node: uuid.UUID) -> tuple[str, str]:
    """(xmin, xmax) of the counter row: xmin changes on UPDATE, xmax on a row lock."""
    rows = tenant.query(
        "SELECT xmin::text AS xmin, xmax::text AS xmax FROM budget_counters "
        "WHERE node_id = %s AND scope_key = ''",
        node,
    )
    return rows[0]["xmin"], rows[0]["xmax"]


class TestConfiguration:
    @pytest.mark.invariant("EL8")
    async def test_escrow_is_off_by_default_and_admission_holds_directly(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(10 * USD)
        result = await worker(pool).admit(tenant.org_id, admission(USD))
        assert result.decision is Decision.ADMITTED
        counter = tenant.counter(root)
        assert (counter["escrow_on"], counter["held_nano"], counter["escrow_nano"]) == (
            False,
            USD,
            0,
        )
        assert tenant.leases() == []
        assert tenant.audit() == []

    @pytest.mark.invariant("EL8")
    def test_auto_mode_and_missing_parameters_are_refused(self, tenant: Tenant) -> None:
        root = tenant.node(10 * USD)
        template = tenant.node(USD, parent=root, selector={"customer": "*"})
        with psycopg.connect(tenant.database.app_dsn, autocommit=True) as conn:
            for escrow, grant in (("auto", USD), ("on", None)):
                with pytest.raises(psycopg.Error, match=r"auto|invalid node configuration"):
                    conn.execute(
                        "SELECT ug_configure_node(%s, %s, %s, %s, %s, 0, 60, false)",
                        (tenant.org_id, root, 10 * USD, escrow, grant),
                    )
        with pytest.raises(psycopg.Error, match="template nodes hold directly"):
            tenant.configure(template, USD, escrow=(USD, 0, 60))
        # The application cannot write configuration columns directly, and the column itself
        # cannot hold 'auto' even for a superuser (D4).
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            tenant.execute("UPDATE budget_nodes SET escrow = 'on' WHERE node_id = %s", root)
        with (
            psycopg.connect(tenant.database.admin_dsn) as admin,
            pytest.raises(psycopg.errors.CheckViolation),
        ):
            admin.execute(
                "UPDATE usagegate.budget_nodes SET escrow = 'auto' WHERE node_id = %s", (root,)
            )

    def test_settings_validate_before_reaching_the_database(self) -> None:
        with pytest.raises(ValueError, match="grant_nano"):
            EscrowSettings(grant_nano=0, exact_threshold_nano=0, idle_seconds=60)
        with pytest.raises(ValueError, match="idle_seconds"):
            EscrowSettings(grant_nano=1, exact_threshold_nano=0, idle_seconds=0)
        with pytest.raises(ValueError, match="limit_nano"):
            NodeConfiguration(limit_nano=-1)
        with pytest.raises(ValueError, match="escrow_holder"):
            AdmissionStore(None, escrow_holder="has/slash")  # type: ignore[arg-type]

    async def test_configuration_versions_are_kept(self, tenant: Tenant, pool: Pool) -> None:
        root = tenant.node(10 * USD)
        settings = EscrowSettings(grant_nano=USD, exact_threshold_nano=0, idle_seconds=60)
        version = await configure_node(
            pool, tenant.org_id, root, NodeConfiguration(limit_nano=10 * USD, escrow=settings)
        )
        assert version == 2
        rows = tenant.query(
            "SELECT version, escrow, valid_to IS NULL AS current FROM budget_nodes "
            "WHERE node_id = %s ORDER BY version",
            root,
        )
        assert [(r["version"], r["escrow"], r["current"]) for r in rows] == [
            (1, "off", False),
            (2, "on", True),
        ]


class TestLeaseAccounting:
    @pytest.mark.invariant("LS1", "EL1", "EL2")
    async def test_first_admission_grants_a_lease_and_consumes_from_it(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        request = admission(USD)
        result = await worker(pool).admit(tenant.org_id, request)
        assert result.decision is Decision.ADMITTED
        [lease] = tenant.leases()
        assert (lease["holder"], lease["state"]) == ("w1/0", "ACTIVE")
        assert (lease["amount_nano"], lease["free_nano"], lease["reserved_nano"]) == (
            10 * USD,
            9 * USD,
            USD,
        )
        counter = tenant.counter(root)
        # held = D + escrow: the whole lease is counted, the reservation is inside it.
        assert (counter["held_nano"], counter["escrow_nano"], counter["unallocated"]) == (
            10 * USD,
            10 * USD,
            90 * USD,
        )
        [stored] = tenant.query("SELECT chain FROM reservations")
        assert stored["chain"][0]["lease_id"] == str(lease["lease_id"])
        assert stored["chain"][0]["lease_nano"] == USD
        events = tenant.query("SELECT kind, amount_nano FROM escrow_lease_events")
        assert [(e["kind"], e["amount_nano"]) for e in events] == [("grant", 10 * USD)]
        assert tenant.audit() == []

    @pytest.mark.invariant("EL6")
    async def test_lease_backed_admissions_never_touch_the_counter_row(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD))
        before = row_version(tenant, root)
        for _ in range(9):
            assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED
        # Neither updated (xmin) nor even row-locked (xmax) by the nine escrow admissions.
        assert row_version(tenant, root) == before
        [lease] = tenant.leases()
        assert (lease["free_nano"], lease["reserved_nano"], lease["admissions"]) == (
            0,
            10 * USD,
            10,
        )

    @pytest.mark.invariant("EL1", "EL2")
    async def test_exhausted_lease_is_refilled_by_at_least_the_bound(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(2 * USD, 0, 60))
        store = worker(pool)
        for _ in range(2):
            await store.admit(tenant.org_id, admission(USD))
        await store.admit(tenant.org_id, admission(5 * USD))  # needs max(grant, 5 - 0)
        [lease] = tenant.leases()
        assert (lease["granted_nano"], lease["refills"], lease["free_nano"]) == (7 * USD, 1, 0)
        assert tenant.counter(root)["unallocated"] == 93 * USD
        assert tenant.audit() == []

    async def test_each_worker_and_slot_has_its_own_lease(self, tenant: Tenant, pool: Pool) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(5 * USD, 0, 60))
        for name in ("w1", "w2"):
            store = worker(pool, name, slots=4)
            for _ in range(8):
                await store.admit(tenant.org_id, admission(USD))
        holders = {lease["holder"] for lease in tenant.leases()}
        assert all(h.split("/")[0] in {"w1", "w2"} for h in holders)
        assert len(holders) > 2
        reserved = sum(lease["reserved_nano"] for lease in tenant.leases())
        assert reserved == 16 * USD
        assert tenant.audit() == []

    @pytest.mark.invariant("EL1")
    async def test_mixed_chain_holds_escrow_and_direct_parts(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        project = tenant.node(50 * USD, parent=root, selector={"project": "p"})
        customer = tenant.node(3 * USD, parent=project, selector={"customer": "*"})
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        tags = {"project": "p", "customer": "c1"}
        for _ in range(3):
            result = await store.admit(tenant.org_id, admission(USD, tags=tags))
            assert result.decision is Decision.ADMITTED
        # Insufficient child: denied at the template customer; the lease keeps its free capacity.
        denied = await store.admit(tenant.org_id, admission(USD, tags=tags))
        assert (denied.decision, denied.denied_node) == (Decision.DENIED, customer)
        [lease] = tenant.leases()
        assert (lease["reserved_nano"], lease["free_nano"]) == (3 * USD, 7 * USD)
        assert tenant.counter(project)["held_nano"] == 3 * USD
        assert tenant.counter(root)["held_nano"] == 10 * USD  # the lease, nothing direct
        assert tenant.audit() == []

    async def test_insufficient_parent_with_escrowed_child(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(2 * USD)
        project = tenant.node(50 * USD, parent=root, selector={"project": "p"})
        tenant.configure(project, 50 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        tags = {"project": "p"}
        assert (await store.admit(tenant.org_id, admission(USD, tags=tags))).decision.value == (
            "admitted"
        )
        assert (await store.admit(tenant.org_id, admission(USD, tags=tags))).decision.value == (
            "admitted"
        )
        denied = await store.admit(tenant.org_id, admission(USD, tags=tags))
        assert (denied.decision, denied.denied_node) == (Decision.DENIED, root)
        # The project lease was not consumed by the denied call (all-or-nothing).
        [lease] = tenant.leases()
        assert lease["reserved_nano"] == 2 * USD
        assert tenant.audit() == []


class TestNearLimit:
    @pytest.mark.invariant("EL3", "EL7")
    async def test_near_limit_mode_admits_exactly_up_to_the_limit(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(4 * USD, 0, 60))
        w1, w2 = worker(pool, "w1"), worker(pool, "w2")
        decisions = []
        for i in range(14):
            store = w1 if i % 3 else w2
            decisions.append((await store.admit(tenant.org_id, admission(USD))).decision)
        assert decisions.count(Decision.ADMITTED) == 10  # no capacity stranded in leases
        assert all(d is Decision.DENIED for d in decisions[decisions.index(Decision.DENIED) :])
        counter = tenant.counter(root)
        assert (counter["escrow_exact"], counter["held_nano"], counter["unallocated"]) == (
            True,
            10 * USD,
            0,
        )
        denials = tenant.query(
            "SELECT detail FROM reservation_transitions WHERE to_state = 'DENIED'"
        )
        assert {d["detail"]["stranded_free_nano"] for d in denials} == {0}
        assert all(lease["free_nano"] == 0 for lease in tenant.leases())
        assert tenant.audit() == []

    @pytest.mark.invariant("EL7")
    async def test_free_capacity_of_an_idle_lease_is_recalled_instead_of_denying(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(5 * USD, 0, 60))
        w1, w2 = worker(pool, "w1"), worker(pool, "w2")
        await w1.admit(tenant.org_id, admission(USD))
        await w2.admit(tenant.org_id, admission(USD))  # central capacity now fully leased
        for _ in range(4):
            await w1.admit(tenant.org_id, admission(USD))
        # w1 is empty; w2 holds $4 free. The refill fails, and the direct decision recalls it.
        result = await w1.admit(tenant.org_id, admission(USD))
        assert result.decision is Decision.ADMITTED
        by_holder = {lease["holder"]: lease for lease in tenant.leases()}
        assert by_holder["w2/0"]["state"] == "DRAINING"
        assert by_holder["w2/0"]["free_nano"] == 0
        assert tenant.audit() == []

    @pytest.mark.invariant("EL7")
    async def test_free_capacity_in_a_lease_in_use_is_a_retry_not_a_denial(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(5 * USD, 0, 60))
        w1, w2 = worker(pool, "w1"), worker(pool, "w2")
        await w1.admit(tenant.org_id, admission(USD))
        await w2.admit(tenant.org_id, admission(USD))
        for _ in range(4):
            await w1.admit(tenant.org_id, admission(USD))
        [w2_lease] = [lease for lease in tenant.leases() if lease["holder"] == "w2/0"]
        with psycopg.connect(database.app_dsn) as busy:  # an in-flight w2 admission
            busy.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(tenant.org_id),))
            busy.execute(
                "SELECT 1 FROM escrow_leases WHERE lease_id = %s FOR UPDATE",
                (w2_lease["lease_id"],),
            )
            request = admission(USD)
            with pytest.raises(ContentionError):
                await w1.admit(tenant.org_id, request)
            busy.rollback()
        # Nothing of the contended attempt persisted; the retry with the same id succeeds.
        assert (
            tenant.query(
                "SELECT 1 FROM reservations WHERE reservation_id = %s", request.reservation_id
            )
            == []
        )
        assert (await w1.admit(tenant.org_id, request)).decision is Decision.ADMITTED
        assert tenant.audit() == []

    @pytest.mark.invariant("EL3")
    async def test_near_limit_mode_is_sticky_until_reconfigured(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(20 * USD)
        tenant.configure(root, 20 * USD, escrow=(8 * USD, 0, 60))
        w1, w2 = worker(pool, "w1"), worker(pool, "w2")
        await w1.admit(tenant.org_id, admission(USD))  # w1: $8
        await w2.admit(tenant.org_id, admission(USD))  # w2: $8, central $4 left
        for _ in range(7):
            await w1.admit(tenant.org_id, admission(USD))
        await w1.admit(tenant.org_id, admission(USD))  # refill of $8 > $4: near-limit mode
        assert tenant.counter(root)["escrow_exact"] is True
        # The next decisions recall w2's free $7 into central capacity. Mode stays exact (no
        # re-grant, no oscillation) and every admission now locks the counter directly.
        for store in (w2, w1, w2):
            before = row_version(tenant, root)
            await store.admit(tenant.org_id, admission(USD))
            assert row_version(tenant, root) != before
        counter = tenant.counter(root)
        # $20 limit, $13 admitted, nothing parked free in leases: K is the true headroom.
        assert (counter["escrow_exact"], counter["unallocated"]) == (True, 7 * USD)
        grants = len(tenant.query("SELECT 1 FROM escrow_lease_events WHERE kind = 'grant'"))
        # Reconfiguring (here a higher limit) ends near-limit mode; escrow grants resume.
        tenant.configure(root, 100 * USD, escrow=(8 * USD, 0, 60))
        assert tenant.counter(root)["escrow_exact"] is False
        await w1.admit(tenant.org_id, admission(USD))
        assert len(tenant.query("SELECT 1 FROM escrow_lease_events WHERE kind = 'grant'")) == (
            grants + 1
        )
        assert tenant.audit() == []

    async def test_threshold_keeps_reserve_for_exact_decisions(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(3 * USD, 4 * USD, 60))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD))  # 10 - 3 >= 4: granted
        await store.admit(tenant.org_id, admission(USD))
        await store.admit(tenant.org_id, admission(USD))
        await store.admit(tenant.org_id, admission(USD))  # 7 - 3 >= 4: refilled
        await store.admit(tenant.org_id, admission(USD))
        await store.admit(tenant.org_id, admission(USD))
        assert tenant.counter(root)["unallocated"] == 4 * USD
        await store.admit(tenant.org_id, admission(USD))  # 4 - 3 < 4: exact mode, direct
        counter = tenant.counter(root)
        assert counter["escrow_exact"] is True
        assert counter["unallocated"] == 3 * USD
        assert tenant.audit() == []


class TestLifecycle:
    @pytest.mark.invariant("R2", "EL4")
    @pytest.mark.usefixtures("clock")
    async def test_expiry_moves_lease_backed_holds_to_uncertain_never_back(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(5 * USD, 0, 600))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD, lease_seconds=60))
        set_clock(database, BASE + timedelta(seconds=61))
        assert await store.sweep(tenant.org_id, 100) == 1
        [lease] = tenant.leases()
        assert (lease["state"], lease["reserved_nano"], lease["free_nano"]) == (
            "ACTIVE",
            0,
            4 * USD,
        )
        assert (lease["amount_nano"], lease["expired_nano"]) == (4 * USD, USD)
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["uncertain_nano"]) == (4 * USD, USD)
        assert counter["unallocated"] == 5 * USD  # not released by time (R2)
        # Idle reclaim returns only the free part; the uncertain dollar stays counted.
        set_clock(database, BASE + timedelta(seconds=700))
        assert await store.reclaim_idle_leases(tenant.org_id, 100) == 1
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["uncertain_nano"], counter["unallocated"]) == (
            0,
            USD,
            9 * USD,
        )
        assert tenant.leases()[0]["state"] == "CLOSED"
        assert tenant.audit() == []

    @pytest.mark.invariant("EL4", "LS1")
    @pytest.mark.usefixtures("clock")
    async def test_reclaim_returns_free_capacity_and_keeps_reserved_holds(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(5 * USD, 0, 30))
        store = worker(pool)
        for _ in range(2):
            await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        set_clock(database, BASE + timedelta(seconds=31))
        assert tenant.org_id in await store.orgs_with_idle_leases(1000)
        assert await store.reclaim_idle_leases(tenant.org_id, 100) == 1
        [lease] = tenant.leases()
        assert (lease["state"], lease["close_reason"]) == ("DRAINING", "idle")
        assert (lease["amount_nano"], lease["free_nano"], lease["reserved_nano"]) == (
            2 * USD,
            0,
            2 * USD,
        )
        assert tenant.counter(root)["held_nano"] == 2 * USD
        # The reservations stay HELD; when they expire the drained lease closes.
        set_clock(database, BASE + timedelta(seconds=3700))
        assert await store.sweep(tenant.org_id, 100) == 2
        assert tenant.leases()[0]["state"] == "CLOSED"
        assert tenant.counter(root)["uncertain_nano"] == 2 * USD
        assert tenant.audit() == []

    @pytest.mark.invariant("EL5")
    @pytest.mark.usefixtures("clock")
    async def test_stale_holder_cannot_consume_a_reclaimed_lease(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.configure(root, 10 * USD, escrow=(5 * USD, 0, 30))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        [old] = tenant.leases()
        set_clock(database, BASE + timedelta(seconds=31))
        await store.reclaim_idle_leases(tenant.org_id, 100)
        # The worker comes back (e.g. after a pause) with the same holder id: it cannot use the
        # reclaimed row; it gets a fresh grant from central capacity.
        await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        leases = {lease["lease_id"]: lease for lease in tenant.leases()}
        assert leases[old["lease_id"]]["free_nano"] == 0
        assert leases[old["lease_id"]]["reserved_nano"] == USD
        assert len(leases) == 2
        # The database itself refuses to reopen, refill or re-own a reclaimed lease.
        for statement in (
            "UPDATE escrow_leases SET state = 'ACTIVE' WHERE lease_id = %s",
            (
                "UPDATE escrow_leases SET free_nano = 1, amount_nano = amount_nano + 1, "
                "granted_nano = granted_nano + 1 WHERE lease_id = %s"
            ),
            "UPDATE escrow_leases SET holder = 'thief' WHERE lease_id = %s",
            "DELETE FROM escrow_leases WHERE lease_id = %s",
        ):
            with pytest.raises(psycopg.Error):
                tenant.execute(statement, old["lease_id"])
        assert tenant.counter(root)["held_nano"] == 2 * USD + 4 * USD
        assert tenant.audit() == []

    async def test_graceful_shutdown_releases_only_this_workers_leases(
        self, database: Database, pool: Pool
    ) -> None:
        tenants = [Tenant(database), Tenant(database)]
        roots = []
        for tenant in tenants:
            root = tenant.node(10 * USD)
            tenant.configure(root, 10 * USD, escrow=(4 * USD, 0, 60))
            roots.append(root)
        # Unique per run (the test database is shared); "<x>1/" must not match "<x>10/".
        prefix = f"sd{uuid.uuid4().hex[:8]}"
        w1, w10 = worker(pool, f"{prefix}1"), worker(pool, f"{prefix}10")
        for tenant in tenants:
            await w1.admit(tenant.org_id, admission(USD))
            await w10.admit(tenant.org_id, admission(USD))
        assert await w1.release_escrow() == 2
        for tenant, root in zip(tenants, roots, strict=True):
            states = {lease["holder"]: lease["state"] for lease in tenant.leases()}
            assert states == {f"{prefix}1/0": "DRAINING", f"{prefix}10/0": "ACTIVE"}
            assert tenant.counter(root)["held_nano"] == USD + 4 * USD
            assert tenant.audit() == []
        assert await w1.release_escrow() == 0  # idempotent

    @pytest.mark.invariant("EL1")
    @pytest.mark.usefixtures("clock")
    async def test_window_rollover_uses_a_new_counter_and_lease(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD, window="day")
        tenant.configure(root, 10 * USD, escrow=(4 * USD, 0, 60))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        set_clock(database, BASE + timedelta(days=1))
        await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
        leases = tenant.leases()
        assert [lease["window_id"] for lease in leases] == ["day:2030-01-01", "day:2030-01-02"]
        assert tenant.counter(root, "day:2030-01-02")["held_nano"] == 4 * USD
        # Yesterday's lease is idle: the reclaimer returns its free part to yesterday's counter.
        set_clock(database, BASE + timedelta(days=1, minutes=5))
        assert await store.reclaim_idle_leases(tenant.org_id, 100) == 2
        assert tenant.counter(root, "day:2030-01-01")["held_nano"] == USD
        assert tenant.audit() == []


class TestConfigurationChanges:
    @pytest.mark.invariant("EL9")
    async def test_limit_reduction_takes_back_free_lease_capacity(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD))
        tenant.configure(root, 3 * USD, escrow=(10 * USD, 0, 60))
        [lease] = tenant.leases()
        assert (lease["state"], lease["free_nano"], lease["close_reason"]) == (
            "DRAINING",
            0,
            "reconfigured",
        )
        counter = tenant.counter(root)
        assert (counter["limit_nano"], counter["held_nano"]) == (3 * USD, USD)
        decisions = [(await store.admit(tenant.org_id, admission(USD))).decision for _ in range(4)]
        assert decisions == [Decision.ADMITTED] * 2 + [Decision.DENIED] * 2
        assert tenant.counter(root)["held_nano"] == 3 * USD
        assert tenant.audit() == []

    @pytest.mark.invariant("EL9")
    async def test_disabling_escrow_drains_and_reenabling_grants_again(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        await store.admit(tenant.org_id, admission(USD))
        tenant.configure(root, 100 * USD)
        before = row_version(tenant, root)
        await store.admit(tenant.org_id, admission(USD))
        assert row_version(tenant, root) != before  # direct again
        assert tenant.leases()[0]["close_reason"] == "disabled"
        assert tenant.counter(root)["held_nano"] == 2 * USD
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        await store.admit(tenant.org_id, admission(USD))
        assert [lease["state"] for lease in tenant.leases()] == ["DRAINING", "ACTIVE"]
        assert tenant.audit() == []

    @pytest.mark.invariant("EL9")
    async def test_suspension_drains_and_denies_new_admissions_and_top_ups(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        store = worker(pool)
        held = await store.admit(tenant.org_id, admission(USD))
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60), suspended=True)
        assert tenant.leases()[0]["free_nano"] == 0
        denied = await store.admit(tenant.org_id, admission(USD))
        assert (denied.decision, denied.denied_reason) == (Decision.DENIED, "suspended")
        request = topup(held.reservation_id, USD)
        first = await store.top_up(tenant.org_id, request)
        replay = await store.top_up(tenant.org_id, request)
        assert (first.denied_reason, replay.denied_reason, replay.replay) == (
            "suspended",
            "suspended",
            True,
        )
        assert tenant.counter(root)["held_nano"] == USD  # the existing hold is unaffected
        tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 60))
        assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED
        assert tenant.audit() == []

    async def test_paused_organization_refuses_new_admissions_but_replays(
        self, tenant: Tenant, pool: Pool
    ) -> None:
        tenant.node(10 * USD)
        store = worker(pool)
        request = admission(USD)
        await store.admit(tenant.org_id, request)
        await set_admission_paused(pool, tenant.org_id, paused=True)
        with pytest.raises(AdmissionPausedError):
            await store.admit(tenant.org_id, admission(USD))
        assert (await store.admit(tenant.org_id, request)).replay is True
        await set_admission_paused(pool, tenant.org_id, paused=False)
        assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED

    @pytest.mark.invariant("EL10")
    @pytest.mark.usefixtures("clock")
    async def test_counter_created_during_a_configuration_change_copies_the_new_version(
        self, tenant: Tenant, pool: Pool, database: Database
    ) -> None:
        root = tenant.node(10 * USD, window="day")
        store = worker(pool)
        with psycopg.connect(database.app_dsn) as change:
            change.execute(
                "SELECT ug_configure_node(%s, %s, %s, 'off', NULL, NULL, NULL, false)",
                (tenant.org_id, root, 2 * USD),
            )
            # The change holds the node row and has not committed. A first admission of the day
            # creates the counter, then waits on the node row before it may use the copy.
            admit = store.admit(tenant.org_id, admission(3 * USD))
            task = asyncio.ensure_future(admit)
            await wait_for_lock_wait(database)
            change.commit()
            result = await task
        assert (result.decision, result.denied_node) == (Decision.DENIED, root)
        counter = tenant.counter(root, "day:2030-01-01")
        assert (counter["limit_nano"], counter["config_version"]) == (2 * USD, 2)

    @pytest.mark.invariant("EL10")
    @pytest.mark.usefixtures("clock")
    async def test_configuration_change_after_a_counter_creation_updates_it(
        self, tenant: Tenant, database: Database
    ) -> None:
        root = tenant.node(10 * USD, window="day")
        with psycopg.connect(database.app_dsn) as first:
            first.execute(
                "SELECT ug_admit(%s, %s, %s, %s, '{}', %s, 'provisional', 'p', 'a', 'm', 60, "
                "NULL, NULL)",
                (tenant.org_id, uuid.uuid4(), uuid.uuid4(), b"\x00" * 32, USD),
            )
            # Uncommitted admission created today's counter and shares the node row; the
            # configuration change waits for it, then updates the committed counter.
            change = asyncio.ensure_future(asyncio.to_thread(tenant.configure, root, 2 * USD))
            await wait_for_lock_wait(database)
            first.commit()
            assert await change == 2
        counter = tenant.counter(root, "day:2030-01-01")
        assert (counter["limit_nano"], counter["config_version"], counter["held_nano"]) == (
            2 * USD,
            2,
            USD,
        )


async def wait_for_lock_wait(database: Database) -> None:
    for _ in range(500):
        with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()
        if row and row[0] > 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no transaction ever waited for a lock")


class TestIsolation:
    async def test_leases_are_tenant_scoped(self, database: Database, pool: Pool) -> None:
        a, b = Tenant(database), Tenant(database)
        for tenant in (a, b):
            root = tenant.node(10 * USD)
            tenant.configure(root, 10 * USD, escrow=(4 * USD, 0, 60))
        store = worker(pool)
        await store.admit(a.org_id, admission(USD))
        assert len(a.leases()) == 1
        assert b.leases() == []
        assert b.query("SELECT * FROM escrow_lease_events") == []
        # A different org's context cannot change another org's lease (RLS).
        with psycopg.connect(database.app_dsn) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(b.org_id),))
            updated = conn.execute(
                "UPDATE escrow_leases SET last_used_at = now() RETURNING 1"
            ).fetchall()
        assert updated == []
        assert await store.reclaim_idle_leases(b.org_id, 100) == 0
        assert a.audit() == b.audit() == []

    async def test_admission_paused_maps_to_a_rejection(self) -> None:
        assert issubclass(AdmissionPausedError, RequestRejectedError)
