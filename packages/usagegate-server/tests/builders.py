import asyncio
import random
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, TypeVar

from usagegate_core.admission import AdmissionRequest, TopUpRequest, new_reservation_id
from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact
from usagegate_core.usage import UsageStatus
from usagegate_server.db.errors import ContentionError

USD = 1_000_000_000  # nano-USD per dollar
AT = datetime(2026, 12, 20, tzinfo=UTC)


def admission(
    bound: int, *, reservation_id: uuid.UUID | None = None, **overrides: Any
) -> AdmissionRequest:
    tags = overrides.pop("tags", {})
    fields: dict[str, Any] = {
        "reservation_id": reservation_id or new_reservation_id(),
        "logical_call_id": uuid.uuid4(),
        "tags": tags,
        "bound_nano": bound,
        "bound_quality": "provisional",
        "provider": "openai",
        "api": "chat.completions",
        "model": "gpt-5",
        "lease_seconds": 60,
    }
    fields.update(overrides)
    return AdmissionRequest(**fields)


def topup(
    reservation_id: uuid.UUID, amount: int, topup_id: uuid.UUID | None = None
) -> TopUpRequest:
    return TopUpRequest(
        reservation_id=reservation_id, topup_id=topup_id or new_reservation_id(), amount_nano=amount
    )


def settlement_facts(
    rid: uuid.UUID, *, at: datetime = AT, instance: str = "test"
) -> tuple[Fact, ...]:
    """intent, exact finish (1000 Gemini input tokens) and close for one reservation."""
    intent = Fact(
        event_id=new_reservation_id(),
        instance_id=instance,
        local_seq=1,
        sequence=1,
        reservation_id=rid,
        occurred_at=at,
        kind=FactKind.ATTEMPT_INTENT,
        attempt_no=1,
        intent_id=new_reservation_id(),
    )
    usage = UsageFact(
        provider="google",
        api="generate_content",
        model_requested="gemini-2.5-flash",
        model="gemini-2.5-flash",
        status=UsageStatus.COMPLETE,
        confirmed=(("input.text", 1000),),
        lower_bounds=(),
        estimated=(),
        occurred_at=at,
        source="response",
    )
    finish = replace(
        intent,
        event_id=new_reservation_id(),
        sequence=2,
        local_seq=2,
        kind=FactKind.ATTEMPT_FINISHED,
        outcome=AttemptOutcome.EXACT,
        usage=usage,
    )
    close = replace(
        intent,
        event_id=new_reservation_id(),
        sequence=3,
        local_seq=3,
        kind=FactKind.RESERVATION_SETTLED,
        attempt_no=None,
        intent_id=None,
        attempts=1,
        tags=(),
    )
    return intent, finish, close


MAX_CONTENTION_RETRIES = 50
T = TypeVar("T")


async def with_retries(operation: Callable[[], Awaitable[T]], stats: Counter[str]) -> T:
    """Client behaviour on 503 contention: retry the same id (idempotent) with jitter."""
    for _ in range(MAX_CONTENTION_RETRIES):
        try:
            return await operation()
        except ContentionError:
            stats["contention_retries"] += 1
            await asyncio.sleep(random.uniform(0, 0.005))  # noqa: S311 - jitter, not security
    raise AssertionError("contention did not resolve")
