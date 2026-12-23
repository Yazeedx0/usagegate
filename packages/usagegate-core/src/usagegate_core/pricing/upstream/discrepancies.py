from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from usagegate_core.pricing.catalog import PriceCatalog
from usagegate_core.pricing.review import Discrepancy, UnitSchedule

# Probable causes of a primary/reference price disagreement, from evidence in the catalogs alone.
# A classification never changes a price or its verification status: every discrepancy stays
# unresolved until a provider-verified price or an organization override settles it (ADR-0016).

_MAX_SCALE_EXPONENT = 9


class ProbableCause(StrEnum):
    REFERENCE_LACKS_TIER = "reference_lacks_tier"
    """Same base price; the primary has a (long-context) tier the reference does not model."""
    PRIMARY_LACKS_TIER = "primary_lacks_tier"
    TIER_SCHEDULE_DIFFERS = "tier_schedule_differs"
    """Same base price; both are tiered, with different thresholds or tier prices."""
    REFERENCE_MATCHES_SCHEDULED_PRIMARY = "reference_matches_scheduled_primary"
    """The reference already shows a price the primary schedules for a later date."""
    REFERENCE_MATCHES_SUPERSEDED_PRIMARY = "reference_matches_superseded_primary"
    """The reference still shows a price the primary has superseded (reference is stale)."""
    PRIMARY_INHERITED_PRICE = "primary_inherited_price"
    """The primary leaf uses a generic ancestor price; the reference publishes a specific one."""
    POWER_OF_TEN = "power_of_ten_ratio"
    """Prices differ by an exact power of ten: a unit-conversion error on one side."""
    MODEL_WIDE_RATIO = "model_wide_ratio"
    """Every disagreeing base price of the model differs by the same factor."""
    UNEXPLAINED = "unexplained"


@dataclass(frozen=True, slots=True)
class ClassifiedDiscrepancy:
    discrepancy: Discrepancy
    cause: ProbableCause
    evidence: str


def _same_schedule(rule_schedule: UnitSchedule, reference: UnitSchedule) -> bool:
    return (rule_schedule.base, rule_schedule.tiers) == (reference.base, reference.tiers)


def _tier_cause(primary: UnitSchedule, reference: UnitSchedule) -> ProbableCause | None:
    if primary.base != reference.base or primary.tiers == reference.tiers:
        return None
    if not reference.tiers:
        return ProbableCause.REFERENCE_LACKS_TIER
    if not primary.tiers:
        return ProbableCause.PRIMARY_LACKS_TIER
    return ProbableCause.TIER_SCHEDULE_DIFFERS


def _ratio(numerator: Fraction, denominator: Fraction) -> Fraction:
    """Exact ``numerator / denominator`` for non-zero Fractions, without the ``/`` operator."""
    return numerator * Fraction(denominator.denominator, denominator.numerator)


def _power_of_ten(ratio: Fraction) -> int | None:
    for exponent in range(1, _MAX_SCALE_EXPONENT + 1):
        if ratio in (Fraction(10**exponent), Fraction(1, 10**exponent)):
            return exponent
    return None


def classify_discrepancies(
    discrepancies: Sequence[Discrepancy], primary: PriceCatalog, *, at: datetime
) -> tuple[ClassifiedDiscrepancy, ...]:
    """Attach the most specific evidence-backed cause to each price disagreement.

    Causes are checked from strongest to weakest evidence; anything else is ``UNEXPLAINED``.
    Discrepancies without a reference price (missing in the reference) are not classified.
    """
    priced = [(d, d.reference) for d in discrepancies if d.reference is not None]
    ratios: dict[tuple[str, str], Counter[Fraction]] = {}
    for d, reference in priced:
        if d.primary.base and reference.base and d.primary.base != reference.base:
            ratios.setdefault((d.provider, d.model), Counter())[
                _ratio(reference.base, d.primary.base)
            ] += 1
    result = [
        _classify(d, reference, primary, at, ratios.get((d.provider, d.model)))
        for d, reference in priced
    ]
    return tuple(result)


def _classify(
    d: Discrepancy,
    reference: UnitSchedule,
    primary: PriceCatalog,
    at: datetime,
    model_ratios: Counter[Fraction] | None,
) -> ClassifiedDiscrepancy:
    found = (
        _by_tiers(d, reference)
        or _by_history(d, reference, primary, at)
        or _by_ratio(d, reference, model_ratios)
    )
    if found is None:
        return ClassifiedDiscrepancy(d, ProbableCause.UNEXPLAINED, "no supporting evidence found")
    cause, evidence = found
    return ClassifiedDiscrepancy(d, cause, evidence)


_Finding = tuple[ProbableCause, str] | None


def _by_tiers(d: Discrepancy, reference: UnitSchedule) -> _Finding:
    cause = _tier_cause(d.primary, reference)
    if cause is None:
        return None
    return cause, (
        f"base {d.primary.base} agrees; tiers {list(d.primary.tiers)} vs {list(reference.tiers)}"
    )


def _by_history(
    d: Discrepancy, reference: UnitSchedule, primary: PriceCatalog, at: datetime
) -> _Finding:
    """The reference price is another period of the primary, or the primary price is inherited."""
    siblings = sorted(
        (r for r in primary.rules_for(d.provider, d.model, d.dimension) if r.when == d.when),
        key=lambda r: r.effective.start,
    )
    for rule in siblings:
        if rule.effective.contains(at) or not _same_schedule(UnitSchedule.of(rule), reference):
            continue
        if rule.effective.start > at:
            return ProbableCause.REFERENCE_MATCHES_SCHEDULED_PRIMARY, (
                f"primary rule {rule.rule_id} applies this price from "
                f"{rule.effective.start.isoformat()}"
            )
        end = rule.effective.end.isoformat() if rule.effective.end else "?"
        return ProbableCause.REFERENCE_MATCHES_SUPERSEDED_PRIMARY, (
            f"primary rule {rule.rule_id} had this price until {end}"
        )
    current = next((r for r in siblings if r.effective.contains(at)), None)
    if current is not None and "inherited" in current.provenance.note:
        return ProbableCause.PRIMARY_INHERITED_PRICE, f"primary {current.provenance.note}"
    return None


def _by_ratio(
    d: Discrepancy, reference: UnitSchedule, model_ratios: Counter[Fraction] | None
) -> _Finding:
    if not d.primary.base or not reference.base:
        return None
    ratio = _ratio(reference.base, d.primary.base)
    exponent = _power_of_ten(ratio)
    if exponent is not None:
        return ProbableCause.POWER_OF_TEN, f"reference/primary = {ratio} (10^±{exponent})"
    if model_ratios is not None and len(model_ratios) == 1 and model_ratios[ratio] > 1:
        return ProbableCause.MODEL_WIDE_RATIO, (
            f"all {model_ratios[ratio]} disagreeing prices of {d.model} differ by {ratio}"
        )
    return None
