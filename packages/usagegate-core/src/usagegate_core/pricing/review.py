from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from fractions import Fraction
from typing import Any

from usagegate_core.pricing.catalog import Conditions, Multiplier, PriceCatalog, PriceRule

RuleKey = tuple[str, str, str, Conditions, datetime]
"""(provider, model, dimension, when, effective start): the identity of one price period."""

MultiplierKey = tuple[str, str | None, str, Conditions, datetime]
"""(provider, model, name, when, effective start)."""


class ChangeKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogChange:
    kind: ChangeKind
    subject: str
    """Human-readable identity of the changed price or multiplier."""
    requires_approval: bool
    reason: str
    before: PriceRule | Multiplier | None
    after: PriceRule | Multiplier | None


def diff_catalogs(
    current: PriceCatalog, proposed: PriceCatalog, *, as_of: datetime
) -> tuple[CatalogChange, ...]:
    """Classify every rule and multiplier change between two catalogs."""
    moment = as_of.astimezone(UTC)
    changes = _diff(
        {_rule_key(r): r for r in current.rules},
        {_rule_key(r): r for r in proposed.rules},
        moment,
    )
    changes += _diff(
        {_multiplier_key(m): m for m in current.multipliers},
        {_multiplier_key(m): m for m in proposed.multipliers},
        moment,
    )
    return tuple(sorted(changes, key=lambda c: (c.subject, c.kind)))


@dataclass(frozen=True, slots=True)
class UnitSchedule:
    """A rule's prices normalized to nano-USD per *single* unit, comparable across unit blocks."""

    base: Fraction
    tiers: tuple[tuple[int, Fraction], ...]
    tier_basis: tuple[str, ...]

    @classmethod
    def of(cls, rule: PriceRule) -> "UnitSchedule":
        return cls(
            base=Fraction(
                rule.nano_per_block.numerator, rule.nano_per_block.denominator * rule.unit_block
            ),
            tiers=tuple(
                (
                    t.above,
                    Fraction(
                        t.nano_per_block.numerator, t.nano_per_block.denominator * rule.unit_block
                    ),
                )
                for t in rule.tiers
            ),
            tier_basis=rule.tier_basis,
        )


@dataclass(frozen=True, slots=True)
class Discrepancy:
    provider: str
    model: str
    dimension: str
    when: Conditions
    reference_catalog: str
    primary: UnitSchedule
    reference: UnitSchedule | None
    """``None`` when the reference has no effective price for the same key."""


def cross_check(
    primary: PriceCatalog, references: Sequence[PriceCatalog], *, at: datetime
) -> tuple[Discrepancy, ...]:
    """Report every effective primary price that a reference prices differently, or not at all."""
    moment = at.astimezone(UTC)
    found: list[Discrepancy] = []
    for rule in sorted(_effective(primary.rules, moment), key=lambda r: r.rule_id):
        schedule = UnitSchedule.of(rule)
        for reference in references:
            match = next(
                (
                    candidate
                    for candidate in _effective(
                        reference.rules_for(rule.provider, rule.model, rule.dimension), moment
                    )
                    if candidate.when == rule.when
                ),
                None,
            )
            other = UnitSchedule.of(match) if match else None
            if other != schedule:
                found.append(
                    Discrepancy(
                        rule.provider,
                        rule.model,
                        rule.dimension,
                        rule.when,
                        reference.catalog_id,
                        schedule,
                        other,
                    )
                )
    return tuple(found)


def _effective(rules: Iterable[PriceRule], moment: datetime) -> list[PriceRule]:
    return [rule for rule in rules if rule.effective.contains(moment)]


def _rule_key(rule: PriceRule) -> RuleKey:
    return (rule.provider, rule.model, rule.dimension, rule.when, rule.effective.start)


def _multiplier_key(multiplier: Multiplier) -> MultiplierKey:
    return (
        multiplier.provider,
        multiplier.model,
        multiplier.name,
        multiplier.when,
        multiplier.effective.start,
    )


def _price_content(item: PriceRule | Multiplier) -> tuple[object, ...]:
    if isinstance(item, PriceRule):
        return (item.unit_block, item.nano_per_block, item.tiers, item.tier_basis)
    return (item.factor, item.applies_to)


def _subject(item: PriceRule | Multiplier) -> str:
    when = ",".join(f"{k}={v}" for k, v in sorted(item.when))
    start = item.effective.start.isoformat()
    if isinstance(item, PriceRule):
        return f"{item.provider}/{item.model} {item.dimension} [{when}] from {start}"
    return f"{item.provider}/{item.model or '*'} multiplier {item.name} [{when}] from {start}"


def _diff(
    current: Mapping[Any, PriceRule | Multiplier],
    proposed: Mapping[Any, PriceRule | Multiplier],
    as_of: datetime,
) -> list[CatalogChange]:
    changes: list[CatalogChange] = []
    for key, before in current.items():
        after = proposed.get(key)
        if after is None:
            changes.append(
                CatalogChange(
                    kind=ChangeKind.REMOVED,
                    subject=_subject(before),
                    requires_approval=True,
                    reason="removes a price period",
                    before=before,
                    after=None,
                )
            )
        elif after != before:
            changes.append(_classify_change(before, after, as_of))
    for key, after in proposed.items():
        if key not in current:
            backdated = after.effective.start < as_of
            changes.append(
                CatalogChange(
                    kind=ChangeKind.ADDED,
                    subject=_subject(after),
                    requires_approval=backdated,
                    reason="backdated price period" if backdated else "new price period",
                    before=None,
                    after=after,
                )
            )
    return changes


def _classify_change(
    before: PriceRule | Multiplier, after: PriceRule | Multiplier, as_of: datetime
) -> CatalogChange:
    new_end = after.effective.end
    if _price_content(before) != _price_content(after):
        requires_approval, reason = True, "changes the price of an existing period"
    elif new_end != before.effective.end and new_end is not None and new_end < as_of:
        requires_approval, reason = True, "retroactively ends a price period"
    else:
        requires_approval, reason = False, "period end or provenance change only"
    return CatalogChange(
        kind=ChangeKind.CHANGED,
        subject=_subject(after),
        requires_approval=requires_approval,
        reason=reason,
        before=before,
        after=after,
    )
