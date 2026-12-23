import uuid
from typing import Any

import pytest
from events_builders import AT, fact, finished, intent, released, settled, usage
from hypothesis import given
from hypothesis import strategies as st

from usagegate_core.admission import BoundQuality, new_reservation_id
from usagegate_core.bounds import measure_request
from usagegate_core.client_leases import OfflineCall
from usagegate_core.events import AttemptOutcome, Fact, FactError, FactKind, resolve
from usagegate_core.providers import adapter_for
from usagegate_core.report import ReportFact
from usagegate_core.usage import UsageStatus

RID = new_reservation_id()


def reported(rid: uuid.UUID, body: object, number: int = 1) -> Fact:
    report = ReportFact(
        report=adapter_for("openai", "chat.completions").respond(body),
        model_requested="gpt-4o-mini",
        occurred_at=AT,
        sdk="usagegate-python 1.0.0",
    )
    return finished(rid, AttemptOutcome.REPORTED, number, usage=None, report=report)


def measured_debit() -> Fact:
    request = {"model": "gpt-4o-mini", "messages": [], "max_tokens": 5}
    return fact(
        FactKind.LEASE_DEBIT,
        RID,
        lease_id=new_reservation_id(),
        lease_seq=1,
        tags=(("team", "a"),),
        call=OfflineCall(
            logical_call_id=new_reservation_id(),
            bound_nano=5,
            bound_quality=BoundQuality.PROVISIONAL,
            provider="openai",
            api="chat.completions",
            model="gpt-4o-mini",
            lease_seconds=60,
            measurement=measure_request("openai", "chat.completions", request),
            envelope_id="sha256:0",
        ),
    )


USAGE = {"prompt_tokens": 10, "completion_tokens": 5}


def every_kind() -> list[Fact]:
    return [
        reported(RID, {"model": "gpt-4o-mini", "usage": USAGE}),
        resolve(reported(RID, {"model": "gpt-4o-mini", "usage": USAGE})),
        measured_debit(),
        intent(RID),
        finished(RID, AttemptOutcome.EXACT),
        finished(RID, AttemptOutcome.LOWER_BOUND, 2),
        finished(RID, AttemptOutcome.UNCERTAIN, 3),
        finished(RID, AttemptOutcome.NOT_DISPATCHED, 4),
        finished(RID, AttemptOutcome.REJECTED_UNBILLED, 5),
        fact(FactKind.RESERVATION_ABANDONED, RID),
        settled(RID, 5),
        released(RID),
    ]


@pytest.mark.parametrize("original", every_kind(), ids=lambda f: f"{f.kind}-{f.outcome}")
def test_every_fact_round_trips_exactly(original: Fact) -> None:
    again = Fact.from_json_dict(original.to_json_dict())
    assert again == original
    assert again.payload_hash() == original.payload_hash()
    assert again.canonical_json() == original.canonical_json()


@pytest.mark.parametrize(
    ("body", "outcome", "status"),
    [
        ({"usage": USAGE}, AttemptOutcome.EXACT, UsageStatus.COMPLETE),
        ({"usage": {**USAGE, "searches": 2}}, AttemptOutcome.LOWER_BOUND, UsageStatus.PARTIAL),
        ({}, AttemptOutcome.UNCERTAIN, UsageStatus.MISSING),
        ({"usage": 7}, AttemptOutcome.UNCERTAIN, UsageStatus.MISSING),
        ({"usage": {"prompt_tokens": -1}}, AttemptOutcome.UNCERTAIN, UsageStatus.MISSING),
    ],
)
def test_a_report_proves_what_its_counters_prove(
    body: object, outcome: AttemptOutcome, status: UsageStatus
) -> None:
    fact = reported(RID, body)
    assert fact.to_json_dict()["v"] == 2
    stored = resolve(fact)
    assert stored.usage is not None
    assert (stored.outcome, stored.usage.status) == (outcome, status)
    assert stored.report == fact.report
    # Recovery reads a stored fact and interprets its report again.
    assert resolve(Fact.from_json_dict(stored.to_json_dict())) == stored


def test_facts_without_a_report_keep_their_version_and_identity() -> None:
    fact = finished(RID, AttemptOutcome.EXACT)
    assert fact.to_json_dict()["v"] == 1
    assert resolve(fact) is fact


@pytest.mark.parametrize(
    "change",
    [{"report": None}, {"usage": usage()}, {"outcome": AttemptOutcome.NOT_DISPATCHED}],
)
def test_a_reported_attempt_has_a_report_and_nothing_else(change: dict[str, Any]) -> None:
    fact = reported(RID, {"usage": USAGE})
    fields = {name: getattr(fact, name) for name in Fact.__dataclass_fields__}
    with pytest.raises(FactError):
        Fact(**{**fields, **change})


def test_hash_changes_with_any_content() -> None:
    a = finished(RID, AttemptOutcome.EXACT)
    fields = {name: getattr(a, name) for name in Fact.__dataclass_fields__}
    changed = Fact(**{**fields, "usage": usage(confirmed={"input.text": 1001, "output.text": 500})})
    assert a.payload_hash() != changed.payload_hash()
    assert a.payload_hash() == Fact(**fields).payload_hash()


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: finished(RID, AttemptOutcome.EXACT, usage=None), "exact attempt needs"),
        (
            lambda: finished(
                RID,
                AttemptOutcome.EXACT,
                usage=usage(
                    status=UsageStatus.PARTIAL, confirmed={}, lower_bounds={"output.text": 1}
                ),
            ),
            "exact attempt needs|inconsistent",
        ),
        (
            lambda: finished(RID, AttemptOutcome.LOWER_BOUND, usage=None),
            "lower_bound attempt needs",
        ),
        (
            lambda: finished(RID, AttemptOutcome.UNCERTAIN, usage=usage()),
            "cannot carry provider-reported",
        ),
        (lambda: finished(RID, AttemptOutcome.NOT_DISPATCHED, usage=usage()), "carries no usage"),
        (
            lambda: finished(RID, AttemptOutcome.REJECTED_UNBILLED, http_status=None),
            "http_status and error_class",
        ),
        (lambda: settled(RID, -1), "attempts must be an int"),
        (lambda: settled(RID, 1, tags=None), "tags must be"),
        (lambda: intent(RID, 0), "attempt_no"),
        (lambda: fact(FactKind.RESERVATION_ABANDONED, RID, attempts=1), "must not carry"),
        (lambda: fact(FactKind.RESERVATION_RELEASED, RID), "needs spool evidence"),
        (
            lambda: fact(
                FactKind.ATTEMPT_INTENT, uuid.uuid4(), attempt_no=1, intent_id=new_reservation_id()
            ),
            "UUIDv7",
        ),
        (
            lambda: fact(
                FactKind.ATTEMPT_INTENT,
                RID,
                instance_id="bad id!",
                attempt_no=1,
                intent_id=new_reservation_id(),
            ),
            "instance_id",
        ),
        (lambda: usage(confirmed={"not a dimension": 1}), "dimension"),
        (lambda: usage(confirmed={"input.text": -1}), "must be an int"),
    ],
)
def test_malformed_facts_are_refused(build: Any, message: str) -> None:
    with pytest.raises(FactError, match=message):
        build()


def test_estimates_are_carried_but_are_not_a_charge_basis() -> None:
    f = finished(
        RID,
        AttemptOutcome.UNCERTAIN,
        usage=usage(status=UsageStatus.MISSING, confirmed={}, estimated={"input.text": 999}),
    )
    assert Fact.from_json_dict(f.to_json_dict()).usage.estimated == (("input.text", 999),)  # type: ignore[union-attr]


def test_unknown_fields_and_versions_are_rejected() -> None:
    body = intent(RID).to_json_dict()
    with pytest.raises(FactError, match="unknown fields"):
        Fact.from_json_dict({**body, "surprise": 1})
    with pytest.raises(FactError, match="schema version"):
        Fact.from_json_dict({**body, "v": 2})
    with pytest.raises(FactError, match="JSON object"):
        Fact.from_json_dict([])  # type: ignore[arg-type]
    broken = {k: v for k, v in body.items() if k != "event_id"}
    with pytest.raises(FactError, match="malformed"):
        Fact.from_json_dict(broken)
    with pytest.raises(FactError, match="timezone"):
        Fact.from_json_dict({**body, "occurred_at": "2026-12-20T12:00:00"})


@given(
    exact=st.dictionaries(
        st.sampled_from(["input.text", "output.text", "input.cache_read.text"]),
        st.integers(0, 2**62),
        min_size=1,
    ),
    seq=st.integers(1, 2**40),
    attempt=st.integers(1, 1000),
)
def test_round_trip_property(exact: dict[str, int], seq: int, attempt: int) -> None:
    original = finished(
        RID, AttemptOutcome.EXACT, attempt, usage=usage(confirmed=exact), local_seq=seq
    )
    again = Fact.from_json_dict(original.to_json_dict())
    assert again == original
    assert again.occurred_at == AT
