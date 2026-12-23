import asyncio
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from builders import USD, admission, topup, with_retries
from conftest import Tenant, attested, set_clock
from offline import (
    AT,
    CALL_COST,
    Holder,
    later,
    lease_policy,
    set_policy,
    set_uncertain_policy,
)
from pg_harness import Cluster, Database, create_database, install_test_clock

from usagegate_core.admission import new_reservation_id
from usagegate_core.client_leases import LeaseRequest, LeaseSecret
from usagegate_core.spool import LeaseUnavailableError, Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.budgets import set_admission_paused
from usagegate_server.db.errors import (
    AdmissionPausedError,
    DurabilityRequiredError,
    IdempotencyConflictError,
    LeaseCapacityError,
    LeasePolicyError,
    NoBudgetNodeError,
    ReservationNotFoundError,
    ReservationStateError,
    SubtreeViolationError,
)
from usagegate_server.db.migrate import downgrade, upgrade
from usagegate_server.db.poster import audit, process

pytestmark = pytest.mark.anyio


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
def holder(tenant: Tenant, store: AdmissionStore, tmp_path: Path) -> Holder:
    return Holder.new(tenant, store, tmp_path)


def flags(tenant: Tenant, rid: uuid.UUID) -> list[str]:
    [row] = tenant.query("SELECT flags FROM reservations WHERE reservation_id=%s", rid)
    found: list[str] = row["flags"]
    return found


def alerts(tenant: Tenant) -> Counter[str]:
    return Counter(row["kind"] for row in tenant.query("SELECT kind FROM alert_outbox"))


def state(tenant: Tenant, rid: uuid.UUID) -> str:
    [row] = tenant.query("SELECT state FROM reservations WHERE reservation_id=%s", rid)
    found: str = row["state"]
    return found


async def settled(pool: Pool, tenant: Tenant) -> None:
    while await process(pool, tenant.org_id):
        pass
    assert await audit(pool, tenant.org_id) == []


class TestPolicy:
    async def test_strictest_policy_on_the_chain_applies(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        team = tenant.node(5 * USD, parent=root, selector={"team": "a"})
        view = await store.failure_policy(tenant.org_id, {"team": "a"})
        assert (view.policy, view.lease_amount_nano) == ("fail_closed", None)  # D6 default

        lease_policy(tenant, team, USD, ttl=60)
        assert (await store.failure_policy(tenant.org_id, {"team": "a"})).policy == "fail_closed"
        lease_policy(tenant, root, 2 * USD, ttl=300)
        view = await store.failure_policy(tenant.org_id, {"team": "a"})
        assert (view.policy, view.lease_amount_nano, view.lease_ttl_seconds) == (
            "client_lease",
            USD,
            60,
        )
        assert view.selector_keys == ("team",)

        set_policy(tenant, root, "fail_open", acknowledged=True)
        assert (await store.failure_policy(tenant.org_id, {"team": "a"})).policy == "client_lease"
        assert (await store.failure_policy(tenant.org_id, {})).policy == "fail_open"
        set_policy(tenant, team, "fail_open", acknowledged=True)
        assert (await store.failure_policy(tenant.org_id, {"team": "a"})).policy == "fail_open"

    async def test_unmatched_tags_have_no_policy(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD, selector={"team": "a"})
        with pytest.raises(NoBudgetNodeError):
            await store.failure_policy(tenant.org_id, {"team": "b"})

    async def test_fail_open_needs_acknowledgment_and_permissive_ancestors(
        self, tenant: Tenant
    ) -> None:
        strict = tenant.node(USD, strict=True)
        root = tenant.node(USD)
        child = tenant.node(USD, parent=root, selector={"team": "a"})
        for node, acknowledged, message in (
            (root, False, "no finite exposure bound"),
            (strict, True, "strict budget cannot fail open"),
            (child, True, "below a strict or fail_closed"),
        ):
            with pytest.raises(psycopg.Error, match=message) as caught:
                set_policy(tenant, node, "fail_open", acknowledged=acknowledged)
            assert caught.value.sqlstate == "UGARG"

    async def test_policy_survives_every_other_configuration_change(self, tenant: Tenant) -> None:
        node = tenant.node(USD)
        lease_policy(tenant, node, 7, ttl=45, percent=30)
        tenant.configure(node, 2 * USD)
        [current] = tenant.query("SELECT * FROM budget_nodes WHERE valid_to IS NULL")
        assert current["version"] == 3
        assert (current["failure_policy"], current["client_lease_amount_nano"]) == (
            "client_lease",
            7,
        )
        assert (current["client_lease_ttl_seconds"], current["client_lease_max_percent"]) == (
            45,
            30,
        )

    async def test_the_database_refuses_an_unacknowledged_or_strict_fail_open(
        self, tenant: Tenant
    ) -> None:
        columns = (
            "INSERT INTO budget_nodes(org_id,node_id,version,name,limit_nano,window_kind,strict,"
            "failure_policy,fail_open_acknowledged) VALUES (%s,%s,1,'n',1,'lifetime',%s,"
            "'fail_open',%s)"
        )
        for strict, acknowledged in ((True, True), (False, False)):
            with pytest.raises(psycopg.errors.CheckViolation):
                tenant.execute(columns, tenant.org_id, uuid.uuid4(), strict, acknowledged)


class TestGrant:
    @pytest.mark.invariant("LS1", "B1")
    async def test_grant_holds_the_amount_on_every_ancestor(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        team = tenant.node(5 * USD, parent=root, selector={"team": "a"})
        lease_policy(tenant, root, 3 * USD)
        lease_policy(tenant, team, 2 * USD)
        holder.tags = {"team": "a", "request": "ignored"}
        lease = await holder.grant()
        assert (lease.amount_nano, lease.lifetime_ms) == (2 * USD, 600_000)
        assert lease.expires_at == later(600)
        for node in (root, team):
            assert tenant.counter(node)["held_nano"] == 2 * USD
        assert await audit(holder.pool, tenant.org_id) == []

    async def test_replay_returns_the_same_lease_and_conflicts_are_explicit(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        fields = {
            "lease_id": new_reservation_id(),
            "holder_instance_id": "i",
            "verifier": LeaseSecret.new().verifier,
        }
        request = LeaseRequest(tags={}, **fields)  # type: ignore[arg-type]
        results = await asyncio.gather(
            *(with_retries(lambda: store.grant_lease(tenant.org_id, request), Counter())
              for _ in range(5))
        )  # fmt: skip
        assert sorted(r.replay for r in results) == [False, True, True, True, True]
        assert {r.expires_at for r in results} == {later(600)}
        assert tenant.counter(node)["held_nano"] == USD
        with pytest.raises(IdempotencyConflictError):
            await store.grant_lease(
                tenant.org_id,
                LeaseRequest(tags={"team": "x"}, **fields),  # type: ignore[arg-type]
            )

    async def test_a_refused_grant_stores_nothing(self, tenant: Tenant, holder: Holder) -> None:
        node = tenant.node(USD)
        with pytest.raises(LeasePolicyError):
            await holder.grant()  # fail_closed
        lease_policy(tenant, node, 2 * USD)
        with pytest.raises(LeaseCapacityError):
            await holder.grant()  # larger than the limit
        lease_policy(tenant, node, USD // 2)
        tenant.configure(node, USD, suspended=True)
        with pytest.raises(LeaseCapacityError):
            await holder.grant()
        assert tenant.query("SELECT 1 FROM reservations") == []
        assert tenant.query("SELECT 1 FROM client_leases") == []

    @pytest.mark.invariant("LS2")
    async def test_leases_never_exceed_their_share_of_the_headroom(
        self, tenant: Tenant, store: AdmissionStore, tmp_path: Path
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD, percent=50)
        await store.admit(tenant.org_id, admission(4 * USD))  # headroom for leases: 3 USD
        stats: Counter[str] = Counter()

        async def attempt() -> int:
            holder = Holder.new(tenant, store, tmp_path)
            try:
                await with_retries(holder.grant, stats)
            except LeaseCapacityError:
                return 0
            return 1

        granted = await asyncio.gather(*(attempt() for _ in range(12)))
        assert sum(granted) == 3
        assert tenant.counter(node)["held_nano"] == 7 * USD
        # Direct admission is not limited by the share, only by the budget.
        assert (await store.admit(tenant.org_id, admission(3 * USD))).denied_node is None

    @pytest.mark.invariant("LS2")
    async def test_uncertain_exposure_lowers_the_share(
        self, tenant: Tenant, store: AdmissionStore, tmp_path: Path
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD, percent=50)
        await store.admit(tenant.org_id, admission(8 * USD))
        set_clock(tenant.database, later(7200))
        await settled(store.pool, tenant)
        assert tenant.counter(node)["uncertain_nano"] == 8 * USD
        await Holder.new(tenant, store, tmp_path).grant()  # half of the 2 USD left
        with pytest.raises(LeaseCapacityError):
            await Holder.new(tenant, store, tmp_path).grant()

    @pytest.mark.invariant("LS2")
    async def test_share_is_checked_on_every_ancestor(
        self, tenant: Tenant, store: AdmissionStore, tmp_path: Path
    ) -> None:
        root = tenant.node(4 * USD)
        lease_policy(tenant, root, USD, percent=50)
        for team in ("a", "b", "c"):
            node = tenant.node(100 * USD, parent=root, selector={"team": team})
            lease_policy(tenant, node, USD, percent=100)
        await Holder.new(tenant, store, tmp_path, tags={"team": "a"}).grant()
        await Holder.new(tenant, store, tmp_path, tags={"team": "b"}).grant()
        with pytest.raises(LeaseCapacityError, match="50 percent of the headroom"):
            await Holder.new(tenant, store, tmp_path, tags={"team": "c"}).grant()

    async def test_paused_strict_and_scoped_grants(self, tenant: Tenant, holder: Holder) -> None:
        node = tenant.node(10 * USD, strict=True)
        other = tenant.node(USD)
        outside = tenant.node(USD, selector={"team": "z"})
        lease_policy(tenant, node, USD)
        with pytest.raises(LeasePolicyError):
            await holder.grant()  # `other` is fail_closed and also matches
        lease_policy(tenant, other, USD)
        with pytest.raises(DurabilityRequiredError):
            await holder.grant()  # D5: a strict chain needs D = 0
        with attested(tenant.database, "single_node"):
            lease = await holder.grant()
            assert lease.strict
            with pytest.raises(SubtreeViolationError):
                await holder.grant(subtree=outside)
        with pytest.raises(DurabilityRequiredError):
            await holder.renew(lease.lease_id)
        await set_admission_paused(holder.pool, tenant.org_id, paused=True)
        with pytest.raises(AdmissionPausedError):
            await holder.grant()
        with pytest.raises(AdmissionPausedError):
            await holder.renew(lease.lease_id)

    async def test_a_lease_never_outlives_a_budget_window(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        node = tenant.node(10 * USD, window="day")
        lease_policy(tenant, node, USD)
        set_clock(tenant.database, datetime(2028, 1, 1, 23, 58, tzinfo=UTC))
        lease = await holder.grant()
        assert lease.expires_at == datetime(2028, 1, 2, tzinfo=UTC)
        assert (await holder.renew(lease.lease_id)).expires_at == lease.expires_at
        set_clock(tenant.database, datetime(2028, 1, 1, 23, 59, 57, tzinfo=UTC))
        with pytest.raises(LeaseCapacityError, match="window is ending"):
            await holder.grant()

    async def test_a_lease_is_not_a_call(
        self, tenant: Tenant, store: AdmissionStore, holder: Holder
    ) -> None:
        lease_policy(tenant, tenant.node(10 * USD), USD)
        lease = await holder.grant()
        with pytest.raises(ReservationNotFoundError):
            await store.extend(tenant.org_id, lease.lease_id, 60)
        with pytest.raises(ReservationNotFoundError):
            await store.top_up(tenant.org_id, topup(lease.lease_id, USD))


REVISE_WINDOW = """
WITH closed AS (UPDATE budget_nodes SET valid_to=ug_now()
    WHERE node_id=%s AND valid_to IS NULL RETURNING *)
INSERT INTO budget_nodes(org_id,node_id,version,parent_id,name,selector,limit_nano,window_kind,
    window_tz,strict,valid_from,escrow,suspended)
SELECT org_id,node_id,version+1,parent_id,name,selector,limit_nano,'month',window_tz,"strict",
    valid_to,escrow,suspended FROM closed WHERE node_id=%s"""


class TestRenew:
    async def test_renewal_extends_time_and_never_capacity(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        node = tenant.node(10 * USD)
        lease_policy(tenant, node, USD)
        lease = await holder.grant()
        set_clock(tenant.database, later(300))
        for _ in range(2):  # re-sending is harmless
            renewed = await holder.renew(lease.lease_id)
            assert (renewed.expires_at, renewed.amount_nano) == (later(900), USD)
        assert tenant.counter(node)["held_nano"] == USD
        set_clock(tenant.database, later(700))
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "HELD"

    async def test_only_the_holder_can_renew(
        self, tenant: Tenant, store: AdmissionStore, holder: Holder, tmp_path: Path
    ) -> None:
        lease_policy(tenant, tenant.node(10 * USD), USD)
        lease = await holder.grant()
        other = Holder.new(tenant, store, tmp_path)
        other.secrets[lease.lease_id] = holder.secrets[lease.lease_id]
        with pytest.raises(ReservationNotFoundError):
            await other.renew(lease.lease_id)  # right secret, wrong instance
        stranger = Holder.new(Tenant(tenant.database), store, tmp_path)
        stranger.secrets[lease.lease_id] = holder.secrets[lease.lease_id]
        with pytest.raises(ReservationNotFoundError):
            await stranger.renew(lease.lease_id)  # another organization

    async def test_configuration_changes_stop_renewal(
        self, tenant: Tenant, store: AdmissionStore, tmp_path: Path
    ) -> None:
        node = tenant.node(10 * USD)

        async def fresh() -> tuple[Holder, uuid.UUID]:
            tenant.configure(node, 10 * USD)
            lease_policy(tenant, node, USD, ttl=600)
            holder = Holder.new(tenant, store, tmp_path)
            return holder, (await holder.grant()).lease_id

        holder, lease = await fresh()
        tenant.configure(node, 10 * USD, suspended=True)
        with pytest.raises(LeasePolicyError):
            await holder.renew(lease)
        holder, lease = await fresh()
        set_policy(tenant, node, "fail_closed")
        with pytest.raises(LeasePolicyError):
            await holder.renew(lease)
        holder, lease = await fresh()
        lease_policy(tenant, tenant.node(USD), USD)  # one more budget now governs these tags
        with pytest.raises(LeasePolicyError):
            await holder.renew(lease)

    @pytest.mark.invariant("LS1", "LS3")
    @pytest.mark.parametrize(
        "change", ["suspend", "lower_limit", "fail_closed", "new_window", "smaller_lease"]
    )
    async def test_a_change_during_an_outage_reaches_the_holder_when_it_reconnects(
        self, tenant: Tenant, holder: Holder, change: str
    ) -> None:
        """Until then it can spend what was reserved for it before the change, and no more."""
        node = tenant.node(10 * USD, window="week")
        lease_policy(tenant, node, 4 * USD)
        lease = await holder.grant()
        calls = [holder.debit(lease, USD)]
        if change == "suspend":
            tenant.configure(node, 10 * USD, suspended=True)
        elif change == "lower_limit":
            tenant.configure(node, 2 * USD)
        elif change == "fail_closed":
            set_policy(tenant, node, "fail_closed")
        elif change == "smaller_lease":
            lease_policy(tenant, node, USD)
        else:
            with psycopg.connect(tenant.database.app_dsn, autocommit=True) as conn:
                conn.execute(
                    "SELECT set_config('usagegate.org_id',%s,false)", (str(tenant.org_id),)
                )
                conn.execute(REVISE_WINDOW, (node, node))
        calls.append(holder.debit(lease, USD))
        with pytest.raises(LeaseUnavailableError):
            holder.debit(lease, 3 * USD)
        if change == "smaller_lease":  # not a restriction: the next lease has the new size
            assert (await holder.renew(lease.lease_id)).amount_nano == 4 * USD
        else:
            with pytest.raises((LeasePolicyError, LeaseCapacityError)):
                await holder.renew(lease.lease_id)
        holder.spool.return_lease(lease.lease_id)
        for rid in calls:
            holder.settle(rid)
        await holder.ship()
        await settled(holder.pool, tenant)
        counters = tenant.query("SELECT held_nano,spent_nano,uncertain_nano FROM budget_counters")
        assert [c for c in counters if any(c.values())] == [
            {"held_nano": 0, "spent_nano": 2 * CALL_COST, "uncertain_nano": 0}
        ]

    @pytest.mark.invariant("LS1", "LS3")
    async def test_offline_calls_settle_in_the_window_that_admitted_them(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        node = tenant.node(10 * USD, window="day")
        lease_policy(tenant, node, USD, ttl=3600)
        set_clock(tenant.database, datetime(2028, 1, 1, 23, 30, tzinfo=UTC))
        lease = await holder.grant()
        rid = holder.debit(lease, USD // 2)
        set_clock(tenant.database, datetime(2028, 1, 2, 9, tzinfo=UTC))  # the outage ends
        next_day = await holder.grant()
        holder.settle(rid)
        holder.spool.return_lease(lease.lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        rows = tenant.query(
            "SELECT window_start::date::text AS day,held_nano,spent_nano FROM budget_counters "
            "ORDER BY 1"
        )
        assert rows == [
            {"day": "2028-01-01", "held_nano": 0, "spent_nano": CALL_COST},
            {"day": "2028-01-02", "held_nano": USD, "spent_nano": 0},
        ]
        assert next_day.expires_at.date().isoformat() == "2028-01-02"

    async def test_an_expired_lease_is_not_renewed(self, tenant: Tenant, holder: Holder) -> None:
        lease_policy(tenant, tenant.node(10 * USD), USD)
        lease = await holder.grant()
        set_clock(tenant.database, later(661))
        with pytest.raises(ReservationStateError):
            await holder.renew(lease.lease_id)


class TestDebits:
    @pytest.mark.invariant("LS1", "LS3", "L1", "M5")
    async def test_debit_settle_return(self, tenant: Tenant, holder: Holder) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        first = holder.debit(lease, USD // 4)
        await holder.ship()
        await settled(holder.pool, tenant)
        # The capacity moved from the lease to the call: nothing changed in total.
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["spent_nano"]) == (USD, 0)
        holder.settle(first)
        holder.settle(holder.debit(lease, USD // 4))  # debit, intent and close in one batch
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["spent_nano"]) == (USD // 2, 2 * CALL_COST)
        holder.spool.return_lease(lease.lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "RELEASED"
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["uncertain_nano"]) == (0, 0)
        assert counter["spent_nano"] == 2 * CALL_COST
        assert alerts(tenant) == Counter()

    @pytest.mark.invariant("LS1", "S6")
    async def test_a_repeated_debit_number_is_counted_in_addition(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        first = holder.debit(lease, USD // 4)
        holder.spool.db.execute("UPDATE leases SET seq=0, used=0")  # the counter was rolled back
        holder.spool.db.commit()
        second = holder.debit(lease, USD // 4)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, first) == []
        assert flags(tenant, second) == ["lease_duplicate_consumption"]
        assert alerts(tenant)["lease_duplicate_consumption"] == 1
        assert tenant.counter(root)["held_nano"] == USD + USD // 4

    @pytest.mark.invariant("LS1", "S6")
    async def test_another_holder_cannot_consume_a_lease(
        self, tenant: Tenant, store: AdmissionStore, holder: Holder, tmp_path: Path
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        other = Holder.new(tenant, store, tmp_path)
        other.spool.open_lease(lease.lease_id, LeaseSecret.new().return_key)
        other.spool.activate_lease(lease.lease_id, lease.amount_nano)
        rid = other.debit(lease, USD // 4)
        await other.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, rid) == ["lease_duplicate_consumption"]
        assert tenant.counter(root)["held_nano"] == USD + USD // 4
        # The holder still has all of it.
        holder.debit(lease, USD)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert tenant.counter(root)["held_nano"] == USD + USD // 4

    @pytest.mark.invariant("LS1")
    async def test_a_debit_beyond_the_lease_is_counted_in_full(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        holder.spool.activate_lease(lease.lease_id, 2 * USD)  # damaged local state
        holder.debit(lease, 3 * USD // 4)
        rid = holder.debit(lease, 3 * USD // 4)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, rid) == ["lease_duplicate_consumption"]
        assert tenant.counter(root)["held_nano"] == 3 * USD // 2

    async def test_an_exhausted_lease_closes_itself(self, tenant: Tenant, holder: Holder) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        rid = holder.debit(lease, USD)
        with pytest.raises(LeaseUnavailableError):
            holder.debit(lease, 1)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert (state(tenant, lease.lease_id), state(tenant, rid)) == ("RELEASED", "HELD")
        assert tenant.counter(root)["held_nano"] == USD
        holder.spool.return_lease(lease.lease_id)  # late return of a closed lease: no effect
        await holder.ship()
        await settled(holder.pool, tenant)
        assert tenant.counter(root)["held_nano"] == USD

    @pytest.mark.invariant("LS3", "R2")
    async def test_reclaim_strands_capacity_until_the_return(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        rid = holder.debit(lease, USD // 4)
        holder.settle(rid)
        set_clock(tenant.database, later(661))
        await settled(holder.pool, tenant)
        # Expiry proves nothing about calls made from the lease: all of it becomes uncertain.
        assert state(tenant, lease.lease_id) == "UNCERTAIN"
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["uncertain_nano"]) == (0, USD)
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(root)
        assert (counter["uncertain_nano"], counter["spent_nano"]) == (3 * USD // 4, CALL_COST)
        holder.spool.return_lease(lease.lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(root)
        assert (counter["uncertain_nano"], counter["spent_nano"]) == (0, CALL_COST)
        assert alerts(tenant)["lease_duplicate_consumption"] == 0

    @pytest.mark.invariant("LS3")
    async def test_a_return_needs_the_secret_of_the_lease(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease_id, secret = new_reservation_id(), LeaseSecret.new()
        holder.spool.open_lease(lease_id, LeaseSecret.new().return_key)  # not the granted one
        request = LeaseRequest(
            lease_id=lease_id,
            tags={},
            holder_instance_id=holder.spool.instance,
            verifier=secret.verifier,
        )
        await holder.store.grant_lease(tenant.org_id, request)
        holder.spool.return_lease(lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert state(tenant, lease_id) == "HELD"
        assert tenant.counter(root)["held_nano"] == USD
        assert alerts(tenant)["quarantine"] == 1

    @pytest.mark.invariant("LS3")
    @pytest.mark.parametrize("skew", [-86400, 86400])
    async def test_a_wrong_holder_clock_moves_no_charge(
        self, tenant: Tenant, holder: Holder, skew: int
    ) -> None:
        """Fact times are bounded by the grant and the server's clock, so a host whose clock is a
        day off neither leaves the lease's window nor frees or adds capacity."""
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        holder.at = later(skew)
        lease = await holder.grant()
        holder.settle(holder.debit(lease, USD // 4))
        set_clock(tenant.database, later(30))
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(root)
        assert (counter["held_nano"], counter["spent_nano"]) == (3 * USD // 4, CALL_COST)
        times = tenant.query(
            "SELECT created_at FROM reservations WHERE client_lease_id IS NOT NULL"
        )
        assert AT <= times[0]["created_at"] <= later(30)

    @pytest.mark.invariant("LS3")
    async def test_facts_after_the_policy_settlement_reverse_it(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        set_uncertain_policy(tenant, 100)
        lease = await holder.grant()
        rid = holder.debit(lease, USD // 4)
        holder.settle(rid)
        set_clock(tenant.database, later(661))
        await settled(holder.pool, tenant)
        set_clock(tenant.database, later(800))
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "PROVISIONAL"
        assert tenant.counter(root)["spent_nano"] == USD
        holder.spool.return_lease(lease.lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(root)
        assert (counter["spent_nano"], counter["uncertain_nano"], counter["held_nano"]) == (
            CALL_COST,
            0,
            0,
        )

    @pytest.mark.invariant("LS3")
    async def test_a_return_waits_for_every_debit_it_covers(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        holder.debit(lease, USD // 4)
        holder.spool.return_lease(lease.lease_id)
        await holder.ship()
        # Only the return is processed: the debit row is locked by another poster.
        with psycopg.connect(tenant.database.admin_dsn) as conn:
            conn.execute(
                "SELECT 1 FROM usagegate.event_inbox WHERE org_id=%s AND kind='lease_debit' "
                "FOR UPDATE",
                (tenant.org_id,),
            )
            await process(holder.pool, tenant.org_id)
        assert state(tenant, lease.lease_id) == "HELD"
        assert tenant.counter(root)["held_nano"] == USD
        set_clock(tenant.database, later(10))
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "RELEASED"
        assert tenant.counter(root)["held_nano"] == USD // 4

    @pytest.mark.invariant("LS3")
    async def test_a_forged_return_releases_nothing(
        self, tenant: Tenant, store: AdmissionStore, holder: Holder, tmp_path: Path
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        thief = Holder.new(tenant, store, tmp_path)
        thief.spool.open_lease(lease.lease_id, holder.secrets[lease.lease_id].return_key)
        thief.spool.return_lease(lease.lease_id)
        await thief.ship()
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "HELD"
        assert tenant.counter(root)["held_nano"] == USD
        assert alerts(tenant)["quarantine"] == 1

    @pytest.mark.invariant("LS3")
    async def test_double_use_is_counted_and_reported(
        self, tenant: Tenant, store: AdmissionStore, holder: Holder, tmp_path: Path
    ) -> None:
        """A restored disk image: another instance debits a lease it does not own."""
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        holder.debit(lease, USD)
        await holder.ship()
        clone = Holder.new(tenant, store, tmp_path)
        clone.spool.open_lease(lease.lease_id, b"\x00" * 32)
        clone.spool.activate_lease(lease.lease_id, USD)
        copied = clone.debit(lease, USD)
        await clone.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, copied) == ["lease_duplicate_consumption"]
        assert tenant.counter(root)["held_nano"] == 2 * USD
        assert alerts(tenant)["lease_duplicate_consumption"] == 1

    async def test_a_debit_whose_lease_was_lost_is_still_counted(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        """An asynchronous failover can lose the grant (D > 0) while the spool survives."""
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lost = replace(await holder.grant(), lease_id=new_reservation_id())
        holder.spool.open_lease(lost.lease_id, b"\x02" * 32)
        holder.spool.activate_lease(lost.lease_id, USD)
        rid = holder.debit(lost, USD // 2)
        holder.settle(rid)
        holder.spool.return_lease(lost.lease_id)
        await holder.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, rid) == ["lease_missing"]
        assert tenant.counter(root)["spent_nano"] == CALL_COST
        assert alerts(tenant)["lease_missing"] == 1

    async def test_a_strict_lease_reports_unverified_debits(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        with attested(tenant.database, "single_node"):
            lease_policy(tenant, tenant.node(10 * USD, strict=True), USD)
            lease = await holder.grant()
        rid = holder.debit(lease, 1, quality="partial")
        await holder.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, rid) == ["strict_unverified_bound"]
        assert alerts(tenant)["strict_unverified_bound"] == 1


class TestCrash:
    @pytest.mark.invariant("LS3", "S6")
    async def test_adoption_returns_what_the_dead_process_did_not_use(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        root = tenant.node(10 * USD)
        lease_policy(tenant, root, USD)
        lease = await holder.grant()
        rid = holder.debit(lease, USD // 4)
        path = holder.spool.path
        holder.spool.close()
        adopted = Spool(path, adopt=True)
        holder.spool = adopted
        await holder.ship()
        assert adopted.retire()
        await settled(holder.pool, tenant)
        assert state(tenant, lease.lease_id) == "RELEASED"
        assert tenant.counter(root)["held_nano"] == USD // 4  # the dispatched call stays held
        set_clock(tenant.database, later(61))
        await settled(holder.pool, tenant)
        assert state(tenant, rid) == "UNCERTAIN"

    async def test_a_lease_requested_but_never_granted_returns_nothing(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        tenant.node(USD)
        holder.spool.open_lease(new_reservation_id(), b"\x01" * 32)
        path = holder.spool.path
        holder.spool.close()
        holder.spool = Spool(path, adopt=True)
        subtree = tenant.node(USD, selector={"team": "a"})
        assert await holder.ship(subtree=subtree) == 1  # also with a restricted key
        await settled(holder.pool, tenant)
        assert tenant.query("SELECT 1 FROM reservations") == []


class TestScope:
    async def test_restricted_credentials_report_only_their_subtree(
        self, tenant: Tenant, store: AdmissionStore, tmp_path: Path
    ) -> None:
        root = tenant.node(10 * USD)
        teams = {t: tenant.node(5 * USD, parent=root, selector={"team": t}) for t in ("a", "b")}
        set_policy(tenant, root, "fail_open", acknowledged=True)
        for node in teams.values():
            lease_policy(tenant, node, USD)
        holder = Holder.new(tenant, store, tmp_path, tags={"team": "a"})
        lease = await holder.grant(subtree=teams["a"])
        rid = holder.debit(lease, USD // 2)
        with pytest.raises(PermissionError):
            await holder.ship(subtree=teams["b"])
        await holder.ship(subtree=teams["a"])
        holder.settle(rid)
        await holder.ship(subtree=teams["a"])  # before the poster created the reservation
        await settled(store.pool, tenant)
        assert tenant.counter(teams["a"])["spent_nano"] == CALL_COST
        call = Holder.new(tenant, store, tmp_path, tags={"team": "a"})
        call.unenforced(1, new_reservation_id())
        with pytest.raises(PermissionError):
            await call.ship(subtree=teams["b"])
        await call.ship(subtree=teams["a"])


class TestFailOpen:
    async def test_unenforced_calls_are_counted_beyond_the_limit_and_alerted_once(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        node = tenant.node(USD)
        set_policy(tenant, node, "fail_open", acknowledged=True)
        activation = new_reservation_id()
        calls = [holder.unenforced(USD, activation) for _ in range(3)]
        await holder.ship()
        await settled(holder.pool, tenant)
        assert tenant.counter(node)["held_nano"] == 3 * USD  # visible overshoot
        assert all(flags(tenant, rid) == ["unenforced"] for rid in calls)
        assert alerts(tenant) == Counter({"fail_open_activated": 1})
        holder.settle(calls[0])
        await holder.ship()
        await settled(holder.pool, tenant)
        counter = tenant.counter(node)
        assert (counter["held_nano"], counter["spent_nano"]) == (2 * USD, CALL_COST)
        # Admission sees the exposure: nothing more fits.
        result = await holder.store.admit(tenant.org_id, admission(1))
        assert result.denied_node == node

    async def test_a_call_without_fail_open_policy_is_recorded_as_a_conflict(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        node = tenant.node(USD)
        rid = holder.unenforced(10, new_reservation_id())
        await holder.ship()
        await settled(holder.pool, tenant)
        assert flags(tenant, rid) == ["unenforced", "unenforced_policy_conflict"]
        assert tenant.counter(node)["held_nano"] == 10
        assert alerts(tenant)["unenforced_policy_conflict"] == 1

    async def test_unattributable_calls_reach_the_ledger(
        self, tenant: Tenant, holder: Holder
    ) -> None:
        tenant.node(USD, selector={"team": "a"})
        rid = holder.unenforced(10, new_reservation_id())
        holder.settle(rid)
        await holder.ship()
        await settled(holder.pool, tenant)
        [row] = tenant.query("SELECT state,charged_nano,chain FROM reservations")
        assert row == {"state": "SETTLED_EXACT", "charged_nano": CALL_COST, "chain": []}


class TestMigration:
    async def test_downgrade_is_refused_while_policies_or_leases_exist(
        self, cluster: Cluster
    ) -> None:
        database = create_database(cluster)
        tenant = Tenant(database)
        node = tenant.node(USD)
        lease_policy(tenant, node, 1)
        with pytest.raises(Exception, match="failure policies are configured"):
            downgrade(database.owner_dsn, "0019")
        assert tenant.query("SELECT 1 FROM budget_nodes WHERE failure_policy='client_lease'")

    async def test_upgrade_keeps_existing_budgets_fail_closed(self, cluster: Cluster) -> None:
        database = create_database(cluster, migrate=False)
        upgrade(database.owner_dsn, "0019")
        tenant = Tenant(database)
        node = tenant.node(USD)
        tenant.configure(node, 2 * USD)
        upgrade(database.owner_dsn)
        rows = tenant.query("SELECT DISTINCT failure_policy FROM budget_nodes")
        assert rows == [{"failure_policy": "fail_closed"}]
        downgrade(database.owner_dsn, "0019")
        assert tenant.configure(node, USD) == 3
