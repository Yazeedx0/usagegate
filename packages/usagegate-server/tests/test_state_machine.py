import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from builders import admission, topup
from conftest import Tenant, set_clock
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)
from pg_harness import Database
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from usagegate_core.admission import AdmissionRequest, TopUpRequest

# Model-based test: the real admission functions in PostgreSQL and a pure
# reference model run in lockstep; every step compares decisions, errors and full state.

BASE = datetime(2028, 1, 1, tzinfo=UTC)
LIMITS = {"root": 12, "a": 7, "b": 5}
CHAINS = {"": ("root",), "a": ("root", "a"), "b": ("root", "b")}


@dataclass
class ModelReservation:
    request: AdmissionRequest
    nodes: tuple[str, ...]
    state: str
    hold: int
    deadline: float | None
    topups: dict[uuid.UUID, tuple[TopUpRequest, str]] = field(default_factory=dict)
    transitions: int = 1


class AdmissionMachine(RuleBasedStateMachine):
    reservations = Bundle("reservations")

    def __init__(self, database: Database) -> None:
        super().__init__()
        self.database = database
        self.tenant = Tenant(database)
        self.ids = {"root": self.tenant.node(LIMITS["root"])}
        for team in ("a", "b"):
            self.ids[team] = self.tenant.node(
                LIMITS[team], parent=self.ids["root"], selector={"team": team}
            )
        self.by_id = {v: k for k, v in self.ids.items()}
        self.conn = psycopg.connect(database.app_dsn, autocommit=True, row_factory=dict_row)
        self.now = 0.0
        self.model: dict[uuid.UUID, ModelReservation] = {}
        set_clock(database, BASE)

    def teardown(self) -> None:
        self.conn.close()
        set_clock(self.database, None)

    # ------------------------------------------------------------------ helpers
    def headroom_ok(self, nodes: tuple[str, ...], amount: int) -> str | None:
        for name in sorted(nodes, key=lambda n: str(self.ids[n])):  # DB reports in lock order
            used = sum(
                r.hold
                for r in self.model.values()
                if name in r.nodes and r.state in ("HELD", "UNCERTAIN")
            )
            if used + amount > LIMITS[name]:
                return name
        return None

    def call(self, sql: str, *params: Any) -> tuple[dict[str, Any] | None, str | None]:
        try:
            return self.conn.execute(sql, params).fetchone(), None
        except psycopg.Error as error:
            return None, error.sqlstate

    def db_admit(self, request: AdmissionRequest) -> tuple[dict[str, Any] | None, str | None]:
        return self.call(
            "SELECT * FROM ug_admit(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)",
            self.tenant.org_id,
            request.reservation_id,
            request.logical_call_id,
            request.fingerprint,
            Jsonb(dict(request.tags)),
            request.bound_nano,
            request.bound_quality.value,
            request.provider,
            request.api,
            request.model,
            request.lease_seconds,
        )

    # ------------------------------------------------------------------ rules
    @initialize()
    def start(self) -> None:
        pass

    @rule(
        target=reservations,
        team=st.sampled_from(["", "a", "b"]),
        bound=st.integers(1, 6),
        lease=st.integers(1, 20),
    )
    def admit(self, team: str, bound: int, lease: int) -> uuid.UUID:
        request = admission(bound, tags={"team": team} if team else {}, lease_seconds=lease)
        nodes = CHAINS[team]
        blocked = self.headroom_ok(nodes, bound)
        row, error = self.db_admit(request)
        assert error is None
        assert row is not None
        expected = "denied" if blocked else "admitted"
        assert row["decision"] == expected
        assert row["replay"] is False
        if blocked:
            assert self.by_id[row["denied_node"]] == blocked
        self.model[request.reservation_id] = ModelReservation(
            request,
            nodes,
            "DENIED" if blocked else "HELD",
            0 if blocked else bound,
            None if blocked else self.now + lease,
        )
        return request.reservation_id

    @rule(rid=reservations)
    def replay(self, rid: uuid.UUID) -> None:
        reservation = self.model[rid]
        row, error = self.db_admit(reservation.request)
        assert error is None
        assert row is not None
        assert row["replay"] is True
        assert row["state"] == reservation.state
        assert row["hold_nano"] == reservation.hold

    @rule(rid=reservations, delta=st.integers(1, 3))
    def conflict(self, rid: uuid.UUID, delta: int) -> None:
        original = self.model[rid].request
        changed = admission(original.bound_nano + delta, reservation_id=rid, tags=original.tags)
        _, error = self.db_admit(changed)
        assert error == "UGIDC"

    @rule(rid=reservations, amount=st.integers(1, 4), repeat=st.booleans())
    def top_up(self, rid: uuid.UUID, amount: int, repeat: bool) -> None:
        reservation = self.model[rid]
        if repeat and reservation.topups:
            request, decision = next(iter(reservation.topups.values()))
        else:
            request, decision = topup(rid, amount), ""
        row, error = self.call(
            "SELECT * FROM ug_top_up(%s, %s, %s, %s, %s)",
            self.tenant.org_id,
            rid,
            request.topup_id,
            request.fingerprint,
            request.amount_nano,
        )
        if decision:  # idempotent replay of a recorded top-up, whatever the state is now
            assert error is None
            assert row is not None
            assert (row["decision"], row["replay"]) == (decision, True)
            return
        active = (
            reservation.state == "HELD"
            and reservation.deadline is not None
            and (reservation.deadline > self.now)
        )
        if not active:
            assert error == "UGSTA"
            return
        blocked = self.headroom_ok(reservation.nodes, request.amount_nano)
        assert error is None
        assert row is not None
        assert row["decision"] == ("denied" if blocked else "admitted")
        reservation.topups[request.topup_id] = (request, row["decision"])
        if not blocked:
            reservation.hold += request.amount_nano
            reservation.transitions += 1

    @rule(rid=reservations, seconds=st.integers(1, 30))
    def extend(self, rid: uuid.UUID, seconds: int) -> None:
        reservation = self.model[rid]
        row, error = self.call(
            "SELECT * FROM ug_extend(%s, %s, %s)", self.tenant.org_id, rid, seconds
        )
        if (
            reservation.state != "HELD"
            or reservation.deadline is None
            or (reservation.deadline <= self.now)
        ):
            assert error == "UGSTA"
            return
        assert error is None
        assert row is not None
        new_deadline = max(reservation.deadline, self.now + seconds)
        if new_deadline > reservation.deadline:
            reservation.transitions += 1
        reservation.deadline = new_deadline
        assert row["deadline"] == BASE + timedelta(seconds=new_deadline)

    @rule(seconds=st.integers(0, 15))
    def advance(self, seconds: int) -> None:
        self.now += seconds
        set_clock(self.database, BASE + timedelta(seconds=self.now))

    @rule()
    def sweep(self) -> None:
        row, error = self.call("SELECT ug_sweep(%s, 1000) AS n", self.tenant.org_id)
        assert error is None
        assert row is not None
        due = [
            r
            for r in self.model.values()
            if r.state == "HELD" and r.deadline is not None and r.deadline <= self.now
        ]
        assert row["n"] == len(due)
        for r in due:
            r.state, r.deadline, r.transitions = "UNCERTAIN", None, r.transitions + 1

    # ------------------------------------------------------------------ invariants
    @invariant()
    def database_matches_model(self) -> None:
        if not hasattr(self, "conn"):
            return
        with self.conn.transaction():
            self.conn.execute(
                "SELECT set_config('usagegate.org_id', %s, true)", (str(self.tenant.org_id),)
            )
            rows = self.conn.execute(
                "SELECT reservation_id, state, hold_nano FROM reservations"
            ).fetchall()
            counters = self.conn.execute(
                "SELECT node_id, held_nano, uncertain_nano, limit_nano FROM budget_counters"
            ).fetchall()
            transitions = self.conn.execute(
                "SELECT reservation_id, count(*) AS n FROM reservation_transitions "
                "GROUP BY reservation_id"
            ).fetchall()
        assert {r["reservation_id"]: (r["state"], r["hold_nano"]) for r in rows} == {
            rid: (m.state, m.hold) for rid, m in self.model.items()
        }
        for c in counters:
            name = self.by_id[c["node_id"]]
            held = sum(m.hold for m in self.model.values() if name in m.nodes and m.state == "HELD")
            unc = sum(
                m.hold for m in self.model.values() if name in m.nodes and m.state == "UNCERTAIN"
            )
            assert (c["held_nano"], c["uncertain_nano"]) == (held, unc)
            # Safety: holds and uncertain exposure never exceed the limit (no overspend).
            assert c["held_nano"] + c["uncertain_nano"] <= c["limit_nano"]
        assert {t["reservation_id"]: t["n"] for t in transitions} == {
            rid: m.transitions for rid, m in self.model.items()
        }


@pytest.mark.invariant("R1", "R2", "I1")
def test_admission_functions_match_the_reference_model(database: Database) -> None:
    class BoundMachine(AdmissionMachine):
        def __init__(self) -> None:
            super().__init__(database)

    run_state_machine_as_test(
        BoundMachine,
        settings=settings(
            max_examples=40,
            stateful_step_count=40,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
        ),
    )
