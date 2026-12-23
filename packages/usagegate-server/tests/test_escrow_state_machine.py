import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from builders import admission
from conftest import Tenant, set_clock
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from pg_harness import Database
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

# Model-based test for escrow. The reference model knows nothing about
# leases: it is a plain per-node exposure counter. Run sequentially, escrow admission must make
# exactly the decisions direct admission makes (EL7: no fragmentation denials), and the
# database's lease-level accounting must agree with the model's exposure after every step.

BASE = datetime(2033, 1, 1, tzinfo=UTC)
CHAINS = {"": ("root",), "a": ("root", "a"), "b": ("root", "b")}
HOLDERS = (None, "h0/0", "h1/0", "h1/1")
Escrow = tuple[int, int, int] | None


@dataclass
class Node:
    limit: int
    escrow: Escrow = None
    suspended: bool = False


@dataclass
class Reservation:
    nodes: tuple[str, ...]
    state: str
    hold: int
    deadline: int | None


class EscrowMachine(RuleBasedStateMachine):
    reservations = Bundle("reservations")

    def __init__(self, database: Database) -> None:
        super().__init__()
        self.database = database
        self.tenant = Tenant(database)
        self.config = {"root": Node(16, (3, 0, 10)), "a": Node(9), "b": Node(7, (2, 0, 5))}
        self.ids = {"root": self.tenant.node(16)}
        for team in ("a", "b"):
            self.ids[team] = self.tenant.node(
                self.config[team].limit, parent=self.ids["root"], selector={"team": team}
            )
        self.by_id = {v: k for k, v in self.ids.items()}
        for name in ("root", "b"):
            node = self.config[name]
            self.tenant.configure(self.ids[name], node.limit, escrow=node.escrow)
        self.conn = psycopg.connect(database.app_dsn, autocommit=True, row_factory=dict_row)
        self.now = 0
        self.since_change = 0
        self.model: dict[uuid.UUID, Reservation] = {}
        set_clock(database, BASE)

    def teardown(self) -> None:
        self.conn.close()
        set_clock(self.database, None)

    # ------------------------------------------------------------------ reference model
    def exposure(self, name: str) -> int:
        return sum(
            r.hold
            for r in self.model.values()
            if name in r.nodes and r.state in ("HELD", "UNCERTAIN")
        )

    def blocked(self, nodes: tuple[str, ...], amount: int) -> tuple[str, str] | None:
        for name in sorted(nodes, key=lambda n: str(self.ids[n])):  # canonical lock order
            node = self.config[name]
            if node.suspended:
                return name, "suspended"
            if self.exposure(name) + amount > node.limit:
                return name, "insufficient_capacity"
        return None

    def call(self, sql: str, *params: Any) -> dict[str, Any]:
        # Each ug_* function sets the transaction-local org context itself.
        row = self.conn.execute(sql, params).fetchone()
        assert row is not None
        return row

    def top_up_call(self, rid: uuid.UUID, amount: int) -> dict[str, Any]:
        return self.call(
            "SELECT * FROM ug_top_up(%s, %s, %s, %s, %s, NULL)",
            self.tenant.org_id,
            rid,
            uuid.uuid4(),
            b"\x01" * 32,
            amount,
        )

    # ------------------------------------------------------------------ rules
    @initialize()
    def start(self) -> None:
        pass

    # Three admission rules (one per chain) so that admissions dominate the generated
    # sequences: lease fragmentation needs several holders to take grants between changes.
    @rule(
        target=reservations,
        holder=st.sampled_from(HOLDERS),
        bound=st.integers(1, 4),
        lease=st.integers(1, 20),
    )
    def admit_root(self, holder: str | None, bound: int, lease: int) -> uuid.UUID:
        return self.admit(holder, "", bound, lease)

    @rule(
        target=reservations,
        holder=st.sampled_from(HOLDERS),
        bound=st.integers(1, 4),
        lease=st.integers(1, 20),
    )
    def admit_a(self, holder: str | None, bound: int, lease: int) -> uuid.UUID:
        return self.admit(holder, "a", bound, lease)

    @rule(
        target=reservations,
        holder=st.sampled_from(HOLDERS),
        bound=st.integers(1, 4),
        lease=st.integers(1, 20),
    )
    def admit_b(self, holder: str | None, bound: int, lease: int) -> uuid.UUID:
        return self.admit(holder, "b", bound, lease)

    def admit(self, holder: str | None, team: str, bound: int, lease: int) -> uuid.UUID:
        request = admission(bound, tags={"team": team} if team else {}, lease_seconds=lease)
        nodes = CHAINS[team]
        blocked = self.blocked(nodes, bound)
        row = self.call(
            "SELECT * FROM ug_admit(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s)",
            self.tenant.org_id,
            request.reservation_id,
            request.logical_call_id,
            request.fingerprint,
            Jsonb(dict(request.tags)),
            bound,
            request.bound_quality.value,
            request.provider,
            request.api,
            request.model,
            lease,
            holder,
        )
        if blocked:
            assert (row["decision"], self.by_id[row["denied_node"]], row["denied_reason"]) == (
                "denied",
                *blocked,
            )
        else:
            assert row["decision"] == "admitted"
        self.model[request.reservation_id] = Reservation(
            nodes,
            "DENIED" if blocked else "HELD",
            0 if blocked else bound,
            None if blocked else self.now + lease,
        )
        self.since_change += 1
        return request.reservation_id

    @rule(rid=reservations, amount=st.integers(1, 3))
    def top_up(self, rid: uuid.UUID, amount: int) -> None:
        reservation = self.model[rid]
        active = (
            reservation.state == "HELD"
            and reservation.deadline is not None
            and reservation.deadline > self.now
        )
        if not active:
            with pytest.raises(psycopg.Error) as rejected:
                self.top_up_call(rid, amount)
            assert rejected.value.sqlstate == "UGSTA"
            return
        row = self.top_up_call(rid, amount)
        blocked = self.blocked(reservation.nodes, amount)
        assert row["decision"] == ("denied" if blocked else "admitted")
        if not blocked:
            reservation.hold += amount

    @precondition(lambda self: self.since_change >= 6)
    @rule(
        name=st.sampled_from(["root", "a", "b"]),
        limit=st.integers(0, 20),
        escrow=st.one_of(
            st.none(), st.tuples(st.integers(1, 5), st.integers(0, 3), st.integers(1, 30))
        ),
        suspended=st.sampled_from([False, False, False, True]),
    )
    def configure(self, name: str, limit: int, escrow: Escrow, suspended: bool) -> None:
        self.tenant.configure(self.ids[name], limit, escrow=escrow, suspended=suspended)
        self.config[name] = Node(limit, escrow, suspended)
        self.since_change = 0

    @rule(seconds=st.integers(1, 15))
    def tick(self, seconds: int) -> None:
        self.now += seconds
        set_clock(self.database, BASE + timedelta(seconds=self.now))

    @rule()
    def sweep(self) -> None:
        swept = self.call("SELECT ug_sweep(%s, 1000) AS n", self.tenant.org_id)["n"]
        due = [
            r
            for r in self.model.values()
            if r.state == "HELD" and r.deadline is not None and r.deadline <= self.now
        ]
        assert swept == len(due)
        for r in due:
            r.state, r.deadline = "UNCERTAIN", None

    @rule()
    def reclaim(self) -> None:
        self.call("SELECT ug_escrow_reclaim(%s, 1000) AS n", self.tenant.org_id)

    @rule(holder=st.sampled_from(["h0/", "h1/"]))
    def release(self, holder: str) -> None:
        self.call("SELECT ug_escrow_release(%s, %s) AS n", self.tenant.org_id, holder)

    # ------------------------------------------------------------------ invariants
    @invariant()
    def accounting_matches_the_model(self) -> None:
        assert self.tenant.audit() == []
        rows = self.tenant.query(
            "SELECT bc.node_id, bc.held_nano, bc.uncertain_nano, bc.spent_nano, bc.limit_nano, "
            "coalesce((SELECT sum(el.free_nano) FROM escrow_leases el WHERE el.node_id = "
            "bc.node_id AND el.state = 'ACTIVE'), 0) AS free FROM budget_counters bc"
        )
        for row in rows:
            name = self.by_id[row["node_id"]]
            # Committed exposure = held minus capacity parked free in leases, plus uncertain.
            exposure = row["held_nano"] - row["free"] + row["uncertain_nano"]
            assert exposure == self.exposure(name)
            assert row["spent_nano"] == 0
            # Leases never allocate beyond the limit: K >= 0 unless a reduction lowered it.
            if row["held_nano"] + row["uncertain_nano"] > row["limit_nano"]:
                assert row["free"] == 0
        stored = self.tenant.query("SELECT reservation_id, state, hold_nano FROM reservations")
        assert {r["reservation_id"]: (r["state"], r["hold_nano"]) for r in stored} == {
            rid: (m.state, m.hold) for rid, m in self.model.items()
        }


@pytest.mark.invariant("EL1", "EL3", "EL4", "EL7", "EL9", "LS1", "R2")
def test_escrow_accounting_matches_a_lease_free_reference_model(database: Database) -> None:
    class BoundMachine(EscrowMachine):
        def __init__(self) -> None:
            super().__init__(database)

    run_state_machine_as_test(
        BoundMachine,
        settings=settings(
            max_examples=60,
            stateful_step_count=50,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        ),
    )
