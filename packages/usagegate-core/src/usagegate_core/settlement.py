from dataclasses import dataclass
from typing import Any, Final

from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact
from usagegate_core.money import MoneyError
from usagegate_core.pricing.engine import (
    BillableUsage,
    CatalogStack,
    PricedCharge,
    PricingContext,
)
from usagegate_core.pricing.errors import (
    AmbiguousModelError,
    AmbiguousPriceError,
    MissingPriceError,
    PricingError,
    UnknownModelError,
)
from usagegate_core.usage import UsageNotFinalError

PRICED: Final = "priced"
UNPRICED: Final = "unpriced"


@dataclass(frozen=True, slots=True)
class PricedAttempt:
    """A certain charge (R8): provider-reported usage priced by the server's catalog (R-b)."""

    provider: str
    basis: str
    """``confirmed`` (exact outcome) or ``lower_bound`` (provider-reported partial usage)."""
    charge: PricedCharge

    @property
    def settled_nano(self) -> int:
        return self.charge.settlement().rounded.nanos

    def to_json_dict(self) -> dict[str, Any]:
        record = self.charge.record()
        return {
            "status": PRICED,
            "provider": self.provider,
            "basis": self.basis,
            "settled_nano": record.settled_nanos,
            "exact_total": record.exact_total,
            "record": record.to_json_dict(),
        }


@dataclass(frozen=True, slots=True)
class UnpricedAttempt:
    """Provider-reported usage the catalog cannot price: the exposure stays uncertain, not zero."""

    code: str
    reason: str

    def to_json_dict(self) -> dict[str, Any]:
        return {"status": UNPRICED, "code": self.code, "reason": self.reason}


def price_fact(stack: CatalogStack, fact: Fact) -> PricedAttempt | UnpricedAttempt | None:
    """Price the charge an ``attempt_finished`` fact carries; ``None`` if it carries none.

    Pure and deterministic given ``stack``: no I/O, no clock, no network.
    Client estimates are never priced.
    """
    if fact.kind is not FactKind.ATTEMPT_FINISHED or fact.usage is None:
        return None
    if fact.outcome is AttemptOutcome.EXACT:
        return _price(stack, fact.usage, exact=True)
    if fact.outcome is AttemptOutcome.LOWER_BOUND:
        return _price(stack, fact.usage, exact=False)
    return None


def _price(
    stack: CatalogStack, usage: UsageFact, *, exact: bool
) -> PricedAttempt | UnpricedAttempt:
    record = usage.to_usage_record()
    if not usage.confirmed and not usage.lower_bounds and usage.estimated:
        return UnpricedAttempt(
            "client_estimate_only",
            "client estimates are E2 evidence and never become confirmed provider charges",
        )
    try:
        billable = record.billable() if exact else record.lower_bound_billable()
    except UsageNotFinalError as error:
        return UnpricedAttempt("usage_not_final", str(error))
    unknown: UnknownModelError | None = None
    for model in dict.fromkeys(m for m in (usage.model, usage.model_requested) if m is not None):
        try:
            charge = _charge(stack, usage, model, billable)
            charge.settlement()  # raises MoneyError if the amount leaves the integer range
        except UnknownModelError as error:
            unknown = error
            continue
        except (PricingError, MoneyError) as error:
            return UnpricedAttempt(_code(error), str(error))
        return PricedAttempt(usage.provider, "confirmed" if exact else "lower_bound", charge)
    return UnpricedAttempt("unknown_model", str(unknown))


def _code(error: Exception) -> str:
    if isinstance(error, MissingPriceError):
        return "missing_price"
    if isinstance(error, AmbiguousModelError | AmbiguousPriceError):
        return "ambiguous_price"
    return "pricing_error"


def _charge(
    stack: CatalogStack, usage: UsageFact, model: str, billable: BillableUsage
) -> PricedCharge:
    context = PricingContext.of(
        usage.provider,
        model,
        usage.occurred_at,
        attributes=dict(usage.attributes),
        requested=dict(usage.requested),
    )
    return stack.price(billable, context)
