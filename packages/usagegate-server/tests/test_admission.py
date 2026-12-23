import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from builders import USD, admission, topup
from conftest import Tenant, attested, set_clock
from pg_harness import Database

from usagegate_core.admission import MAX_BOUND_NANO, AdmissionError, Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.db.errors import (
    IdempotencyConflictError,
    NoBudgetNodeError,
    RequestRejectedError,
    ReservationNotFoundError,
    ReservationStateError,
    StrictBoundRequiredError,
    SubtreeViolationError,
)

pytestmark = pytest.mark.anyio


def reservation_rows(tenant: Tenant) -> list[dict[str, object]]:
    return tenant.query(
        "SELECT reservation_id, state, hold_nano, bound_nano FROM reservations "
        "ORDER BY created_at, reservation_id"
    )


def transitions(tenant: Tenant, reservation_id: uuid.UUID) -> list[tuple[object, ...]]:
    rows = tenant.query(
        "SELECT seq, from_state, to_state, cause_kind FROM reservation_transitions "
        "WHERE reservation_id = %s ORDER BY seq",
        reservation_id,
    )
    return [(r["seq"], r["from_state"], r["to_state"], r["cause_kind"]) for r in rows]


class TestDirectAdmission:
    async def test_admitted_then_denied_at_exact_capacity(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        results = [await store.admit(tenant.org_id, admission(USD)) for _ in range(11)]
        assert [r.decision for r in results] == [Decision.ADMITTED] * 10 + [Decision.DENIED]
        assert results[-1].denied_node == root
        assert results[-1].hold_nano == 0
        counter = tenant.counters()[root]
        assert (counter["held_nano"], counter["uncertain_nano"], counter["spent_nano"]) == (
            10 * USD,
            0,
            0,
        )
        states = [r["state"] for r in reservation_rows(tenant)]
        assert states == ["HELD"] * 10 + ["DENIED"]

    @pytest.mark.invariant("R1")
    async def test_every_decision_is_recorded_as_a_transition(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        ok = await store.admit(tenant.org_id, admission(USD))
        no = await store.admit(tenant.org_id, admission(USD))
        assert transitions(tenant, ok.reservation_id) == [(1, None, "HELD", "admit")]
        assert transitions(tenant, no.reservation_id) == [(1, None, "DENIED", "admit")]

    async def test_no_matching_node_fails_closed_and_persists_nothing(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD, selector={"project": "a"})
        with pytest.raises(NoBudgetNodeError):
            await store.admit(tenant.org_id, admission(1, tags={"project": "b"}))
        assert reservation_rows(tenant) == []


class TestHierarchy:
    async def test_parent_exhausted_while_child_has_capacity(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(3 * USD)
        child = tenant.node(100 * USD, parent=root, selector={"project": "a"})
        for _ in range(3):
            assert (
                await store.admit(tenant.org_id, admission(USD, tags={"project": "a"}))
            ).decision is Decision.ADMITTED
        denied = await store.admit(tenant.org_id, admission(USD, tags={"project": "a"}))
        assert denied.decision is Decision.DENIED
        assert denied.denied_node == root
        counters = tenant.counters()
        # No partial reservation: the child was not incremented by the denied request.
        assert counters[child]["held_nano"] == 3 * USD
        assert counters[root]["held_nano"] == 3 * USD

    async def test_child_limit_binds_before_parent(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(100 * USD)
        child = tenant.node(2 * USD, parent=root, selector={"project": "a"})
        decisions = [
            (await store.admit(tenant.org_id, admission(USD, tags={"project": "a"}))).denied_node
            for _ in range(3)
        ]
        assert decisions == [None, None, child]
        # Untagged traffic only meets the root.
        assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.ADMITTED
        assert tenant.counters()[root]["held_nano"] == 3 * USD

    async def test_independent_paths_are_all_enforced(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(100 * USD)
        customer = tenant.node(50 * USD, parent=root, selector={"customer": "acme"})
        model_cap = tenant.node(USD, parent=root, selector={"model": "big"})
        tags = {"customer": "acme", "model": "big"}
        first = await store.admit(tenant.org_id, admission(USD, tags=tags))
        second = await store.admit(tenant.org_id, admission(USD, tags=tags))
        assert first.decision is Decision.ADMITTED
        assert second.denied_node == model_cap
        counters = tenant.counters()
        assert counters[customer]["held_nano"] == counters[model_cap]["held_nano"] == USD

    async def test_template_nodes_hold_per_tag_value(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(100 * USD)
        tenant.node(USD, parent=root, selector={"user": "*"})
        assert (await store.admit(tenant.org_id, admission(USD, tags={"user": "u1"}))).decision is (
            Decision.ADMITTED
        )
        assert (await store.admit(tenant.org_id, admission(USD, tags={"user": "u2"}))).decision is (
            Decision.ADMITTED
        )
        third = await store.admit(tenant.org_id, admission(USD, tags={"user": "u1"}))
        assert third.decision is Decision.DENIED
        scopes = {
            r["scope_key"]: r["held_nano"]
            for r in tenant.query("SELECT scope_key, held_nano FROM budget_counters")
        }
        assert scopes == {"": 2 * USD, '{"user": "u1"}': USD, '{"user": "u2"}': USD}

    async def test_template_scope_keys_cannot_collide(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(10 * USD, selector={"a": "*", "b": "*"})
        await store.admit(tenant.org_id, admission(USD, tags={"a": "1&b=2", "b": "3"}))
        await store.admit(tenant.org_id, admission(USD, tags={"a": "1", "b": "2&b=3"}))
        scopes = tenant.query("SELECT scope_key FROM budget_counters")
        assert len({row["scope_key"] for row in scopes}) == 2

    async def test_credential_subtree_restricts_matched_nodes(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(100 * USD)
        team_a = tenant.node(10 * USD, parent=root, selector={"team": "a"})
        tenant.node(10 * USD, parent=root, selector={"team": "b"})
        allowed = await store.admit(
            tenant.org_id, admission(USD, tags={"team": "a"}), subtree=team_a
        )
        assert allowed.decision is Decision.ADMITTED
        with pytest.raises(SubtreeViolationError):
            await store.admit(tenant.org_id, admission(USD, tags={"team": "b"}), subtree=team_a)
        with pytest.raises(SubtreeViolationError):
            await store.admit(tenant.org_id, admission(USD), subtree=team_a)  # root only


@pytest.mark.invariant("I1", "I4")
class TestIdempotency:
    async def test_replay_returns_the_stored_decision_without_a_second_hold(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        request = admission(3 * USD)
        first = await store.admit(tenant.org_id, request)
        again = await store.admit(tenant.org_id, request)
        assert not first.replay
        assert again.replay
        assert dataclasses.replace(again, replay=False) == first
        assert tenant.counters()[root]["held_nano"] == 3 * USD
        assert len(transitions(tenant, request.reservation_id)) == 1

    async def test_denied_decision_is_replayed_as_denied(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        request = admission(2 * USD)
        assert (await store.admit(tenant.org_id, request)).decision is Decision.DENIED
        replay = await store.admit(tenant.org_id, request)
        assert (replay.decision, replay.replay) == (Decision.DENIED, True)

    async def test_conflicting_parameters_are_an_explicit_conflict(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        request = admission(USD)
        await store.admit(tenant.org_id, request)
        conflicting = admission(2 * USD, reservation_id=request.reservation_id)
        with pytest.raises(IdempotencyConflictError):
            await store.admit(tenant.org_id, conflicting)
        assert tenant.counters()[root]["held_nano"] == USD
        assert [r["bound_nano"] for r in reservation_rows(tenant)] == [USD]

    async def test_reservation_rows_cannot_be_deleted_by_the_application(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        await store.admit(tenant.org_id, admission(USD))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            tenant.query("DELETE FROM reservations")


class TestStrictBudgets:
    async def test_strict_node_requires_a_verified_bound(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        tenant.node(5 * USD, parent=root, selector={"project": "p"}, strict=True)
        with pytest.raises(StrictBoundRequiredError):
            await store.admit(tenant.org_id, admission(USD, tags={"project": "p"}))
        assert reservation_rows(tenant) == []
        verified = admission(USD, tags={"project": "p"}, bound_quality="verified")
        with attested(tenant.database, "single_node"):  # D5: strict needs D = 0 (M7)
            assert (await store.admit(tenant.org_id, verified)).decision is Decision.ADMITTED


class TestRangesAndOverflow:
    async def test_largest_amounts_are_exact(self, tenant: Tenant, store: AdmissionStore) -> None:
        root = tenant.node(MAX_BOUND_NANO)
        assert (
            await store.admit(tenant.org_id, admission(MAX_BOUND_NANO))
        ).decision is Decision.ADMITTED
        denied = await store.admit(tenant.org_id, admission(1))
        assert denied.decision is Decision.DENIED
        assert tenant.counters()[root]["held_nano"] == MAX_BOUND_NANO

    def test_out_of_range_requests_never_reach_the_database(self) -> None:
        with pytest.raises(AdmissionError):
            admission(MAX_BOUND_NANO + 1)
        with pytest.raises(AdmissionError):
            admission(0)
        with pytest.raises(AdmissionError):
            admission(1, reservation_id=uuid.uuid4())  # not a UUIDv7

    async def test_database_rejects_out_of_range_values_too(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        request = admission(1)
        object.__setattr__(request, "bound_nano", 2**63 - 1)
        with pytest.raises(RequestRejectedError):
            await store.admit(tenant.org_id, request)
        assert reservation_rows(tenant) == []


def window_id(kind: str, tz: str, at: datetime) -> str:
    """Independent oracle for ug_window (zoneinfo, not PostgreSQL)."""
    local = at.astimezone(ZoneInfo(tz))
    if kind == "day":
        return f"day:{local:%Y-%m-%d}"
    if kind == "week":
        iso = local.isocalendar()
        return f"week:{iso.year}-W{iso.week:02d}"
    return f"month:{local:%Y-%m}"


class TestWindows:
    @pytest.mark.parametrize(
        ("kind", "tz", "at"),
        [
            ("day", "UTC", datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)),
            ("day", "America/New_York", datetime(2027, 1, 1, 3, 0, tzinfo=UTC)),
            ("day", "Pacific/Kiritimati", datetime(2026, 12, 31, 10, 30, tzinfo=UTC)),
            ("day", "America/Sao_Paulo", datetime(2026, 11, 1, 3, 30, tzinfo=UTC)),
            ("week", "Europe/Berlin", datetime(2027, 1, 3, 23, 30, tzinfo=UTC)),
            ("week", "UTC", datetime(2026, 12, 28, 0, 0, tzinfo=UTC)),
            ("month", "Asia/Tokyo", datetime(2027, 1, 31, 15, 0, tzinfo=UTC)),
            ("month", "America/Los_Angeles", datetime(2027, 3, 14, 10, 0, tzinfo=UTC)),
        ],
    )
    def test_calendar_windows_match_an_independent_oracle(
        self, database: Database, kind: str, tz: str, at: datetime
    ) -> None:
        with psycopg.connect(database.app_dsn) as conn:
            row = conn.execute(
                "SELECT window_id, window_start, window_end FROM ug_window(%s, %s, NULL, NULL, %s)",
                (kind, tz, at),
            ).fetchone()
        assert row is not None
        assert row[0] == window_id(kind, tz, at)
        assert row[1] <= at < row[2]

    def test_fixed_windows_are_anchored(self, database: Database) -> None:
        anchor = datetime(2026, 1, 1, tzinfo=UTC)
        with psycopg.connect(database.app_dsn) as conn:
            rows = [
                conn.execute(
                    "SELECT window_id, window_start, window_end "
                    "FROM ug_window('fixed', 'UTC', 3600, %s, %s)",
                    (anchor, at),
                ).fetchone()
                for at in (anchor, anchor + timedelta(seconds=3599), anchor - timedelta(seconds=1))
            ]
        assert [r[0] for r in rows if r] == ["fixed:0", "fixed:0", "fixed:-1"]

    async def test_rollover_starts_a_new_counter_and_old_holds_stay(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(2 * USD, window="day", tz="Europe/Berlin")
        before = datetime(2027, 1, 1, 22, 59, tzinfo=UTC)  # 23:59 Berlin
        try:
            set_clock(tenant.database, before)
            await store.admit(tenant.org_id, admission(2 * USD, lease_seconds=3600))
            assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.DENIED
            set_clock(tenant.database, before + timedelta(minutes=2))  # 00:01 next day
            assert (await store.admit(tenant.org_id, admission(USD))).decision is (
                Decision.ADMITTED
            )
        finally:
            set_clock(tenant.database, None)
        rows = tenant.query(
            "SELECT window_id, held_nano FROM budget_counters WHERE node_id = %s ORDER BY 1", root
        )
        assert [(r["window_id"], r["held_nano"]) for r in rows] == [
            ("day:2027-01-01", 2 * USD),
            ("day:2027-01-02", USD),
        ]


class TestTopUpAndExtend:
    async def test_top_up_adds_to_the_hold_atomically(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(5 * USD)
        child = tenant.node(3 * USD, parent=root, selector={"p": "x"})
        base = await store.admit(tenant.org_id, admission(USD, tags={"p": "x"}))
        added = await store.top_up(tenant.org_id, topup(base.reservation_id, USD))
        assert (added.decision, added.hold_nano) == (Decision.ADMITTED, 2 * USD)
        denied = await store.top_up(tenant.org_id, topup(base.reservation_id, 2 * USD))
        assert (denied.decision, denied.denied_node, denied.hold_nano) == (
            Decision.DENIED,
            child,
            2 * USD,
        )
        counters = tenant.counters()
        assert counters[root]["held_nano"] == counters[child]["held_nano"] == 2 * USD
        assert [t[3] for t in transitions(tenant, base.reservation_id)] == ["admit", "topup"]

    @pytest.mark.invariant("I1")
    async def test_top_up_is_idempotent_and_conflicts_are_explicit(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(10 * USD)
        base = await store.admit(tenant.org_id, admission(USD))
        request = topup(base.reservation_id, USD)
        await store.top_up(tenant.org_id, request)
        replay = await store.top_up(tenant.org_id, request)
        assert replay.replay
        assert tenant.counters()[root]["held_nano"] == 2 * USD
        with pytest.raises(IdempotencyConflictError):
            await store.top_up(tenant.org_id, topup(base.reservation_id, 3 * USD, request.topup_id))
        with pytest.raises(ReservationNotFoundError):
            await store.top_up(tenant.org_id, topup(admission(1).reservation_id, USD))

    async def test_extend_is_monotone_and_rejected_after_the_deadline(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(10 * USD)
        start = datetime(2027, 2, 1, 12, tzinfo=UTC)
        try:
            set_clock(tenant.database, start)
            base = await store.admit(tenant.org_id, admission(USD, lease_seconds=60))
            longer = await store.extend(tenant.org_id, base.reservation_id, 600)
            assert longer.deadline == start + timedelta(seconds=600)
            shorter = await store.extend(tenant.org_id, base.reservation_id, 10)
            assert shorter.deadline == longer.deadline
            set_clock(tenant.database, start + timedelta(seconds=600))
            with pytest.raises(ReservationStateError):
                await store.extend(tenant.org_id, base.reservation_id, 600)
            with pytest.raises(ReservationStateError):
                await store.top_up(tenant.org_id, topup(base.reservation_id, 1))
        finally:
            set_clock(tenant.database, None)


@pytest.mark.invariant("R2", "R1")
class TestSweeper:
    async def test_expired_holds_become_uncertain_and_capacity_stays_used(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        root = tenant.node(3 * USD)
        start = datetime(2027, 3, 1, tzinfo=UTC)
        try:
            set_clock(tenant.database, start)
            short = await store.admit(tenant.org_id, admission(USD, lease_seconds=10))
            long = await store.admit(tenant.org_id, admission(USD, lease_seconds=3600))
            set_clock(tenant.database, start + timedelta(seconds=10))
            assert await store.sweep(tenant.org_id, 100) == 1
            assert await store.sweep(tenant.org_id, 100) == 0
            counter = tenant.counters()[root]
            assert (counter["held_nano"], counter["uncertain_nano"]) == (USD, USD)
            # Time never releases capacity: only one dollar of headroom remains.
            assert (await store.admit(tenant.org_id, admission(USD))).decision is (
                Decision.ADMITTED
            )
            assert (await store.admit(tenant.org_id, admission(USD))).decision is Decision.DENIED
        finally:
            set_clock(tenant.database, None)
        states = {r["reservation_id"]: r["state"] for r in reservation_rows(tenant)}
        assert states[short.reservation_id] == "UNCERTAIN"
        assert states[long.reservation_id] == "HELD"
        assert transitions(tenant, short.reservation_id) == [
            (1, None, "HELD", "admit"),
            (2, "HELD", "UNCERTAIN", "deadline"),
        ]

    async def test_sweeper_lists_only_orgs_with_due_holds(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        start = datetime(2027, 4, 1, tzinfo=UTC)
        try:
            set_clock(tenant.database, start)
            await store.admit(tenant.org_id, admission(USD, lease_seconds=5))
            assert tenant.org_id not in await store.orgs_with_expired_holds(1000)
            set_clock(tenant.database, start + timedelta(seconds=5))
            assert tenant.org_id in await store.orgs_with_expired_holds(1000)
        finally:
            set_clock(tenant.database, None)


@pytest.mark.invariant("R1")
class TestAppendOnlyTransitions:
    async def test_transitions_cannot_be_rewritten(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        await store.admit(tenant.org_id, admission(USD))
        for statement in (
            "UPDATE reservation_transitions SET to_state = 'RELEASED'",
            "DELETE FROM reservation_transitions",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                tenant.query(statement)
        # Even the owner (which has table privileges) is stopped by the trigger.
        with psycopg.connect(tenant.database.owner_dsn) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(tenant.org_id),))
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute("UPDATE reservation_transitions SET to_state = 'RELEASED'")

    async def test_reservation_state_cannot_be_rewritten_to_an_illegal_state(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        result = await store.admit(tenant.org_id, admission(USD))
        with pytest.raises(psycopg.DatabaseError, match="illegal reservation transition"):
            tenant.query(
                "UPDATE reservations SET state = 'RELEASED' WHERE reservation_id = %s",
                result.reservation_id,
            )
        assert (
            tenant.query(
                "SELECT state FROM reservations WHERE reservation_id = %s", result.reservation_id
            )[0]["state"]
            == "HELD"
        )


class TestAttempts:
    async def test_attempt_identity_is_scoped_and_idempotent_by_constraints(
        self, tenant: Tenant, store: AdmissionStore
    ) -> None:
        tenant.node(USD)
        result = await store.admit(tenant.org_id, admission(USD))
        intent = uuid.uuid4()
        tenant.execute(
            "INSERT INTO attempts (org_id, reservation_id, attempt_no, intent_id) "
            "VALUES (%s, %s, 1, %s)",
            tenant.org_id,
            result.reservation_id,
            intent,
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            tenant.query(
                "INSERT INTO attempts (org_id, reservation_id, attempt_no, intent_id) "
                "VALUES (%s, %s, 1, %s)",
                tenant.org_id,
                result.reservation_id,
                uuid.uuid4(),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            tenant.query(
                "INSERT INTO attempts (org_id, reservation_id, attempt_no, intent_id) "
                "VALUES (%s, %s, 2, %s)",
                tenant.org_id,
                result.reservation_id,
                intent,
            )
        assert tenant.query("SELECT count(*) AS n FROM attempts")[0]["n"] == 1

    async def test_attempt_requires_a_same_org_reservation(
        self, tenant: Tenant, database: Database, store: AdmissionStore
    ) -> None:
        other = Tenant(database)
        tenant.node(USD)
        other.node(USD)
        result = await store.admit(tenant.org_id, admission(USD))
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            other.query(
                "INSERT INTO attempts (org_id, reservation_id, attempt_no, intent_id) "
                "VALUES (%s, %s, 1, %s)",
                other.org_id,
                result.reservation_id,
                uuid.uuid4(),
            )
