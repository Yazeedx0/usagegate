import uuid
from datetime import UTC, datetime
from typing import Any

from usagegate_core.admission import new_reservation_id
from usagegate_core.events import (
    AttemptOutcome,
    Fact,
    FactKind,
    ReleaseEvidence,
    UsageFact,
)
from usagegate_core.usage import UsageStatus

AT = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


def usage(
    *,
    status: UsageStatus = UsageStatus.COMPLETE,
    confirmed: dict[str, int] | None = None,
    lower_bounds: dict[str, int] | None = None,
    estimated: dict[str, int] | None = None,
    model: str | None = "gemini-2.5-flash",
    provider: str = "google",
    **overrides: Any,
) -> UsageFact:
    fields: dict[str, Any] = {
        "provider": provider,
        "api": "generate_content",
        "model_requested": "gemini-2.5-flash",
        "model": model,
        "status": status,
        "confirmed": tuple(
            (
                confirmed if confirmed is not None else {"input.text": 1000, "output.text": 500}
            ).items()
        ),
        "lower_bounds": tuple((lower_bounds or {}).items()),
        "estimated": tuple((estimated or {}).items()),
        "occurred_at": AT,
        "source": "response",
    }
    fields.update(overrides)
    return UsageFact(**fields)


def fact(kind: FactKind, reservation_id: uuid.UUID, local_seq: int = 1, **fields: Any) -> Fact:
    base: dict[str, Any] = {
        "event_id": new_reservation_id(),
        "instance_id": "inst-1",
        "local_seq": local_seq,
        "sequence": fields.pop("sequence", local_seq),
        "reservation_id": reservation_id,
        "occurred_at": AT,
        "kind": kind,
    }
    base.update(fields)
    return Fact(**base)


def intent(rid: uuid.UUID, attempt_no: int = 1, **kw: Any) -> Fact:
    return fact(
        FactKind.ATTEMPT_INTENT, rid, attempt_no=attempt_no, intent_id=new_reservation_id(), **kw
    )


def finished(
    rid: uuid.UUID,
    outcome: AttemptOutcome,
    attempt_no: int = 1,
    *,
    intent_id: uuid.UUID | None = None,
    **kw: Any,
) -> Fact:
    fields: dict[str, Any] = {
        "attempt_no": attempt_no,
        "intent_id": intent_id or new_reservation_id(),
        "outcome": outcome,
    }
    if outcome is AttemptOutcome.EXACT and "usage" not in kw:
        fields["usage"] = usage()
    if outcome is AttemptOutcome.LOWER_BOUND and "usage" not in kw:
        fields["usage"] = usage(
            status=UsageStatus.PARTIAL,
            confirmed={"input.text": 1000},
            lower_bounds={"output.text": 10},
        )
    if outcome is AttemptOutcome.REJECTED_UNBILLED:
        fields.update(http_status=429, error_class="rate_limit")
    fields.update(kw)
    return fact(FactKind.ATTEMPT_FINISHED, rid, **fields)


def settled(rid: uuid.UUID, attempts: int, **kw: Any) -> Fact:
    return fact(
        FactKind.RESERVATION_SETTLED,
        rid,
        attempts=attempts,
        tags=kw.pop("tags", (("team", "a"),)),
        **kw,
    )


def released(rid: uuid.UUID, instance: str = "inst-1", highest: int = 10, **kw: Any) -> Fact:
    evidence = ReleaseEvidence(
        spool_instance_id=instance, highest_local_seq=highest, integrity_ok=True, gap_free=True
    )
    return fact(FactKind.RESERVATION_RELEASED, rid, evidence=evidence, **kw)
