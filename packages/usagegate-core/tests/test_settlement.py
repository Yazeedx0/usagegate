from typing import Any

import pytest
from events_builders import AT, fact, finished, intent, settled, usage

from usagegate_core.admission import new_reservation_id
from usagegate_core.events import AttemptOutcome, FactKind
from usagegate_core.pricing import builtin_catalog
from usagegate_core.pricing.engine import (
    BillableUsage,
    CatalogStack,
    PricingContext,
    PricingRecord,
)
from usagegate_core.settlement import (
    PRICED,
    UNPRICED,
    PricedAttempt,
    UnpricedAttempt,
    price_fact,
)
from usagegate_core.usage import UsageStatus

STACK = CatalogStack(builtin_catalog())
RID = new_reservation_id()


def expected(model: str, quantities: dict[str, int]) -> int:
    context = PricingContext.of("google", model, AT)
    return STACK.price(BillableUsage.of(quantities), context).settlement().rounded.nanos


@pytest.mark.invariant("R8", "M8")
def test_exact_attempt_is_priced_from_provider_reported_usage() -> None:
    result = price_fact(STACK, finished(RID, AttemptOutcome.EXACT))
    assert isinstance(result, PricedAttempt)
    assert result.basis == "confirmed"
    assert result.settled_nano == expected(
        "gemini-2.5-flash", {"input.text": 1000, "output.text": 500}
    )
    body = result.to_json_dict()
    assert body["status"] == PRICED
    # The stored record reproduces the charge bit for bit against the same catalog (M8).
    record = PricingRecord.from_json_dict(body["record"])
    assert STACK.reproduce(record).record() == record


@pytest.mark.invariant("R8")
def test_lower_bound_prices_only_provider_reported_quantities() -> None:
    f = finished(
        RID,
        AttemptOutcome.LOWER_BOUND,
        usage=usage(
            status=UsageStatus.PARTIAL,
            confirmed={"input.text": 1000},
            lower_bounds={"output.text": 10},
            estimated={"output.text": 4000},
        ),
    )
    result = price_fact(STACK, f)
    assert isinstance(result, PricedAttempt)
    assert result.basis == "lower_bound"
    assert result.settled_nano == expected(
        "gemini-2.5-flash", {"input.text": 1000, "output.text": 10}
    )


@pytest.mark.invariant("R8")
@pytest.mark.parametrize(
    "outcome",
    [AttemptOutcome.UNCERTAIN, AttemptOutcome.NOT_DISPATCHED, AttemptOutcome.REJECTED_UNBILLED],
)
def test_attempts_without_provider_usage_are_never_charges(outcome: AttemptOutcome) -> None:
    estimate = (
        usage(status=UsageStatus.MISSING, confirmed={}, estimated={"input.text": 10**9})
        if outcome is AttemptOutcome.UNCERTAIN
        else None
    )
    kw: dict[str, Any] = {"usage": estimate} if estimate else {}
    assert price_fact(STACK, finished(RID, outcome, **kw)) is None


def test_other_kinds_carry_no_charge() -> None:
    assert price_fact(STACK, intent(RID)) is None
    assert price_fact(STACK, settled(RID, 1)) is None
    assert price_fact(STACK, fact(FactKind.RESERVATION_ABANDONED, RID)) is None


@pytest.mark.invariant("R8")
@pytest.mark.parametrize(
    ("model", "provider", "code"),
    [
        ("no-such-model-9000", "google", "unknown_model"),
        (
            "gpt-4o",
            "openai",
            "missing_price",
        ),  # tier semantics unresolved: never priced at standard
    ],
)
def test_usage_that_cannot_be_priced_is_unpriced_never_zero(
    model: str, provider: str, code: str
) -> None:
    u = usage(provider=provider, model=model, model_requested=model)
    result = price_fact(STACK, finished(RID, AttemptOutcome.EXACT, usage=u))
    assert isinstance(result, UnpricedAttempt)
    assert result.code == code
    assert result.to_json_dict()["status"] == UNPRICED
    assert "settled_nano" not in result.to_json_dict()


def test_pricing_falls_back_to_the_requested_model_name() -> None:
    u = usage(model="vendor-internal-build-7")
    result = price_fact(STACK, finished(RID, AttemptOutcome.EXACT, usage=u))
    assert isinstance(result, PricedAttempt)
    assert result.charge.context.model == "gemini-2.5-flash"


def test_pricing_is_deterministic() -> None:
    f = finished(RID, AttemptOutcome.EXACT)
    first, second = price_fact(STACK, f), price_fact(STACK, f)
    assert first is not None
    assert second is not None
    assert first.to_json_dict() == second.to_json_dict()
