import asyncio
import tempfile
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import pytest
from builders import admission
from conftest import Tenant, set_clock
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from offline import AT, CALL_COST, Holder, later, lease_policy, set_uncertain_policy
from pg_harness import Cluster, Database, create_database, install_test_clock

from usagegate_core.spool import LeaseUnavailableError, Spool
from usagegate_server.admission import AdmissionStore, LeaseView
from usagegate_server.db.errors import LeaseCapacityError
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import audit, process

# LS1-LS3 under arbitrary interleavings of grants, local debits, delayed or partial shipping,
# crashes with adoption, lease expiry and the time-based policy settlement. The model knows what
# the server cannot: every call the SDKs really dispatched. Two properties must always hold:
#
#   coverage   counted exposure >= the true worst case of everything dispatched
#   bound      counted exposure <= the budget limit (no capacity is ever created)
#
# Holders are allowed to debit after expiry: LS3 does not rely on their clocks.

UNIT = 1_000_000
LIMIT = 12 * UNIT
LEASE = 3 * UNIT
T = TypeVar("T")


@dataclass
class ModelHolder:
    holder: Holder
    leases: dict[UUID, LeaseView] = field(default_factory=dict)
    open_calls: dict[UUID, int] = field(default_factory=dict)


class LeaseMachine(RuleBasedStateMachine):
    def __init__(self, database: Database) -> None:
        super().__init__()
        self.database = database
        self.loop = asyncio.new_event_loop()
        self.directory = tempfile.TemporaryDirectory()
        self.tenant = Tenant(database)
        self.root = self.tenant.node(LIMIT)
        self.team = self.tenant.node(LIMIT, parent=self.root, selector={"team": "a"})
        lease_policy(self.tenant, self.root, LEASE, ttl=60)
        lease_policy(self.tenant, self.team, LEASE, ttl=60)
        set_uncertain_policy(self.tenant, 120)
        self.now = 0
        set_clock(database, AT)
        self.pool = create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=2))
        self.run(self.pool.open(wait=True))
        self.store = AdmissionStore(self.pool)
        self.holders = [ModelHolder(self._holder()) for _ in range(2)]
        self.crashed: list[ModelHolder] = []
        self.direct = 0
        self.settled_calls = 0

    def run(self, work: Coroutine[Any, Any, T]) -> T:
        return self.loop.run_until_complete(work)

    def _holder(self) -> Holder:
        return Holder.new(self.tenant, self.store, Path(self.directory.name), tags={"team": "a"})

    @property
    def everyone(self) -> list[ModelHolder]:
        return self.holders + self.crashed

    @property
    def true_exposure(self) -> int:
        unsettled = sum(sum(h.open_calls.values()) for h in self.everyone)
        return self.direct + unsettled + self.settled_calls * CALL_COST

    @rule(who=st.integers(0, 1))
    def grant(self, who: int) -> None:
        model = self.holders[who]
        try:
            lease = self.run(model.holder.grant())
        except LeaseCapacityError:
            return
        model.leases[lease.lease_id] = lease

    @rule(units=st.integers(1, 4))
    def admit_directly(self, units: int) -> None:
        # Never settled, and re-admitted under a long hold: exposure the leases compete with.
        request = admission(units * UNIT, tags={"team": "a"}, lease_seconds=3600)
        if self.run(self.store.admit(self.tenant.org_id, request)).denied_node is None:
            self.direct += units * UNIT

    @precondition(lambda self: any(h.leases for h in self.holders))
    @rule(data=st.data(), units=st.integers(1, 3))
    def debit(self, data: st.DataObject, units: int) -> None:
        model = data.draw(st.sampled_from([h for h in self.holders if h.leases]))
        lease = data.draw(st.sampled_from(list(model.leases.values())))
        try:
            rid = model.holder.debit(lease, units * UNIT)
        except LeaseUnavailableError:
            return
        model.open_calls[rid] = units * UNIT

    @precondition(lambda self: any(h.open_calls for h in self.holders))
    @rule(data=st.data())
    def settle(self, data: st.DataObject) -> None:
        model = data.draw(st.sampled_from([h for h in self.holders if h.open_calls]))
        rid = data.draw(st.sampled_from(list(model.open_calls)))
        model.holder.settle(rid)
        del model.open_calls[rid]
        self.settled_calls += 1

    @precondition(lambda self: any(h.leases for h in self.holders))
    @rule(data=st.data())
    def return_lease(self, data: st.DataObject) -> None:
        model = data.draw(st.sampled_from([h for h in self.holders if h.leases]))
        lease_id = data.draw(st.sampled_from(list(model.leases)))
        model.holder.spool.return_lease(lease_id)
        del model.leases[lease_id]

    @rule(who=st.integers(0, 1))
    def ship(self, who: int) -> None:
        self.run(self.holders[who].holder.ship())

    @rule(limit=st.integers(1, 5))
    def post(self, limit: int) -> None:
        self.run(process(self.pool, self.tenant.org_id, limit))

    @rule(who=st.integers(0, 1))
    def crash_and_adopt(self, who: int) -> None:
        model = self.holders[who]
        path = model.holder.spool.path
        model.holder.spool.close()
        model.holder.spool = Spool(path, adopt=True)
        model.leases.clear()
        self.crashed.append(model)
        self.holders[who] = ModelHolder(self._holder())

    @rule(seconds=st.sampled_from([5, 61, 130]))
    def advance(self, seconds: int) -> None:
        self.now += seconds
        set_clock(self.database, later(self.now))

    @invariant()
    def exposure_is_covered_and_bounded(self) -> None:
        for node in (self.root, self.team):
            rows = self.tenant.query(
                "SELECT held_nano + uncertain_nano + spent_nano AS counted FROM budget_counters "
                "WHERE node_id=%s",
                node,
            )
            counted = rows[0]["counted"] if rows else 0
            assert self.true_exposure <= counted <= LIMIT
        assert self.run(audit(self.pool, self.tenant.org_id)) == []

    def teardown(self) -> None:
        """Once everything is reported, exactly the unsettled exposure and the real cost remain."""
        try:
            for model in self.everyone:
                for lease_id in list(model.leases):
                    model.holder.spool.return_lease(lease_id)
                while self.run(model.holder.ship()):
                    pass
            for _ in range(4):
                self.now += 6
                set_clock(self.database, later(self.now))
                while self.run(process(self.pool, self.tenant.org_id)):
                    pass
            counter = self.tenant.counter(self.root) if self._used() else None
            if counter is not None:
                counted = sum(counter[k] for k in ("held_nano", "uncertain_nano", "spent_nano"))
                assert counted == self.true_exposure
            assert self.run(audit(self.pool, self.tenant.org_id)) == []
            alerts = self.tenant.query("SELECT kind FROM alert_outbox")
            assert not {row["kind"] for row in alerts} & {
                "lease_duplicate_consumption", "lease_missing", "quarantine", "overdraft",
            }  # fmt: skip
        finally:
            for model in self.everyone:
                model.holder.spool.close()
            self.run(self.pool.close())
            self.loop.close()
            self.directory.cleanup()
            set_clock(self.database, None)

    def _used(self) -> bool:
        return bool(self.tenant.query("SELECT 1 FROM budget_counters LIMIT 1"))


@pytest.fixture(scope="module")
def lease_database(cluster: Cluster) -> Database:
    created = create_database(cluster)
    install_test_clock(created)
    return created


@pytest.mark.invariant("LS1", "LS2", "LS3")
def test_leases_cover_every_dispatched_call_and_create_no_capacity(
    lease_database: Database,
) -> None:
    run_state_machine_as_test(
        lambda: LeaseMachine(lease_database),  # type: ignore[arg-type]
        settings=settings(
            max_examples=40,
            stateful_step_count=30,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
        ),
    )
