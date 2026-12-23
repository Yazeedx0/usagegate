from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from typing import Any

from usagegate_core.money import (
    INT64_MAX,
    ExactNano,
    NanoUSD,
    RoundedAmount,
    round_hold,
    round_settlement,
    sum_exact,
)
from usagegate_core.pricing.attributes import (
    BUILTIN_ATTRIBUTES,
    AttributeRegistry,
    AttributeSemantics,
    Unresolved,
    UnresolvedReason,
)
from usagegate_core.pricing.catalog import (
    MAX_MODEL_NAME_LENGTH,
    CatalogLayer,
    Conditions,
    Multiplier,
    PriceCatalog,
    PriceRule,
    VerificationStatus,
    conditions,
    dimension_in_scope,
    find_multiplier_conflicts,
    normalize_conditions,
    require_aware,
    validate_dimension,
)
from usagegate_core.pricing.errors import (
    AmbiguousModelError,
    AmbiguousPriceError,
    CatalogValidationError,
    InvalidCatalogEntryError,
    MissingPriceError,
    ReproducibilityError,
    UnknownModelError,
)
from usagegate_core.pricing.snapshot import catalog_fingerprint


@dataclass(frozen=True, slots=True)
class BillableUsage:
    """Known, non-negative quantities per billable dimension.

    Only *known* quantities belong here. Unknown usage is not representable, so it cannot be
    mistaken for zero. A dimension absent from the mapping is simply not billed.
    """

    quantities: tuple[tuple[str, int], ...]

    @classmethod
    def of(cls, quantities: Mapping[str, int]) -> "BillableUsage":
        return cls(tuple(sorted(quantities.items())))

    def __post_init__(self) -> None:
        dimensions = [dimension for dimension, _ in self.quantities]
        if dimensions != sorted(set(dimensions)):
            raise InvalidCatalogEntryError("usage dimensions must be unique and sorted")
        for dimension, quantity in self.quantities:
            validate_dimension(dimension)
            if type(quantity) is not int or not 0 <= quantity <= INT64_MAX:
                raise InvalidCatalogEntryError(
                    f"quantity for {dimension} must be an int in [0, 2^63-1], got {quantity!r}"
                )

    def basis(self, prefixes: Iterable[str]) -> int:
        scope = tuple(prefixes)
        return sum(q for dimension, q in self.quantities if dimension_in_scope(dimension, scope))


@dataclass(frozen=True, slots=True)
class PricingContext:
    """Who was called, when, and with which price-relevant attributes.

    ``attributes`` is executed evidence reported by the provider (e.g. the service tier that
    actually served the request); it always wins. ``requested`` holds the price-relevant request
    parameters as sent; it only fills gaps whose outcome it determines uniquely
    (``AttributeRegistry.resolve_executed``). Both empty means "nothing requested, nothing
    reported", which for most providers still has a documented, unique outcome.
    """

    provider: str
    model: str
    occurred_at: datetime
    attributes: Conditions = frozenset()
    requested: Conditions = frozenset()

    @classmethod
    def of(
        cls,
        provider: str,
        model: str,
        occurred_at: datetime,
        attributes: Mapping[str, str] | None = None,
        requested: Mapping[str, str] | None = None,
    ) -> "PricingContext":
        return cls(provider, model, occurred_at, conditions(attributes), conditions(requested))

    def __post_init__(self) -> None:
        object.__setattr__(self, "occurred_at", require_aware("occurred_at", self.occurred_at))
        object.__setattr__(
            self, "attributes", normalize_conditions("executed attributes", self.attributes)
        )
        object.__setattr__(
            self, "requested", normalize_conditions("requested attributes", self.requested)
        )


@dataclass(frozen=True, slots=True)
class CatalogRef:
    """Identity of an exact catalog snapshot; a pricing result is reproducible only against it."""

    catalog_id: str
    version: str
    fingerprint: str


@dataclass(frozen=True, slots=True)
class PricedLine:
    dimension: str
    quantity: int
    rule_id: str
    catalog_id: str
    unit_block: int
    nano_per_block: Fraction
    """Price per unit block after tier selection, before multipliers."""
    tier_above: int | None
    multiplier_ids: tuple[str, ...]
    factor: Fraction
    exact: ExactNano
    verifications: frozenset[VerificationStatus]
    """Verification status of the rule and of every applied multiplier."""


@dataclass(frozen=True, slots=True)
class PricedCharge:
    """The exact cost of one usage record, with every input needed to reproduce it."""

    context: PricingContext
    usage: BillableUsage
    model: str
    """Canonical catalog model the requested name resolved to."""
    lines: tuple[PricedLine, ...]
    catalogs: tuple[CatalogRef, ...]
    billing_attributes: Conditions = frozenset()
    """Attributes the charge was priced under: executed evidence plus uniquely implied values."""

    @property
    def exact_total(self) -> ExactNano:
        return sum_exact(line.exact for line in self.lines)

    def settlement(self) -> RoundedAmount:
        """R-b: the settled amount (half-even, once per settlement), with its exact residue."""
        return round_settlement(self.exact_total)

    def hold(self) -> NanoUSD:
        """R-a: the conservative integer hold for this (upper-bound) charge."""
        return round_hold(self.exact_total)

    def verification_statuses(self) -> frozenset[VerificationStatus]:
        return frozenset().union(*(line.verifications for line in self.lines))

    def record(self) -> "PricingRecord":
        settled = self.settlement()
        return PricingRecord(
            provider=self.context.provider,
            model_requested=self.context.model,
            model=self.model,
            occurred_at=self.context.occurred_at,
            attributes=tuple(sorted(self.context.attributes)),
            requested=tuple(sorted(self.context.requested)),
            billing_attributes=tuple(sorted(self.billing_attributes)),
            quantities=self.usage.quantities,
            catalogs=self.catalogs,
            lines=tuple(
                (line.dimension, line.rule_id, line.multiplier_ids, _ratio(line.exact.value))
                for line in self.lines
            ),
            exact_total=_ratio(settled.exact.value),
            settled_nanos=settled.rounded.nanos,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class PricingRecord:
    """What a ledger posting stores to make its amount reproducible (M8).

    Exact values are stored as ``"numerator/denominator"`` strings: lossless and float-free.
    """

    provider: str
    model_requested: str
    model: str
    occurred_at: datetime
    attributes: tuple[tuple[str, str], ...]
    requested: tuple[tuple[str, str], ...] = ()
    billing_attributes: tuple[tuple[str, str], ...] = ()
    quantities: tuple[tuple[str, int], ...]
    catalogs: tuple[CatalogRef, ...]
    lines: tuple[tuple[str, str, tuple[str, ...], str], ...]
    exact_total: str
    settled_nanos: int

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_requested": self.model_requested,
            "model": self.model,
            "occurred_at": self.occurred_at.isoformat(),
            "attributes": dict(self.attributes),
            "requested": dict(self.requested),
            "billing_attributes": dict(self.billing_attributes),
            "quantities": dict(self.quantities),
            "catalogs": [
                {"catalog_id": c.catalog_id, "version": c.version, "fingerprint": c.fingerprint}
                for c in self.catalogs
            ],
            "lines": [
                {"dimension": d, "rule_id": r, "multiplier_ids": list(m), "exact": e}
                for d, r, m, e in self.lines
            ],
            "exact_total": self.exact_total,
            "settled_nanos": self.settled_nanos,
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> "PricingRecord":
        return cls(
            provider=data["provider"],
            model_requested=data["model_requested"],
            model=data["model"],
            occurred_at=datetime.fromisoformat(data["occurred_at"]),
            attributes=tuple(sorted(data["attributes"].items())),
            requested=tuple(sorted(data["requested"].items())),
            billing_attributes=tuple(sorted(data["billing_attributes"].items())),
            quantities=tuple(sorted(data["quantities"].items())),
            catalogs=tuple(
                CatalogRef(c["catalog_id"], c["version"], c["fingerprint"])
                for c in data["catalogs"]
            ),
            lines=tuple(
                (ln["dimension"], ln["rule_id"], tuple(ln["multiplier_ids"]), ln["exact"])
                for ln in data["lines"]
            ),
            exact_total=data["exact_total"],
            settled_nanos=data["settled_nanos"],
        )


@dataclass(frozen=True, slots=True)
class CatalogStack:
    """The builtin catalog plus an optional organization override, validated together.

    ``attributes`` gives the pricing semantics of request/response attributes. An attribute the
    owning catalog layer does not price explicitly is accepted only if documented as neutral.
    """

    builtin: PriceCatalog
    organization: PriceCatalog | None = None
    attributes: AttributeRegistry = BUILTIN_ATTRIBUTES
    refs: tuple[CatalogRef, ...] = field(init=False)

    def __post_init__(self) -> None:
        if self.builtin.layer is not CatalogLayer.BUILTIN:
            raise CatalogValidationError(self.builtin.catalog_id, ["expected a builtin catalog"])
        if self.organization is not None:
            if self.organization.layer is not CatalogLayer.ORGANIZATION:
                raise CatalogValidationError(
                    self.organization.catalog_id, ["expected an organization catalog"]
                )
            # Cross-layer check: an override multiplier must not double-apply a builtin variant
            # (and vice versa). Conservative: checks the union, even where a rule is shadowed.
            problems = find_multiplier_conflicts(
                (*self.organization.rules, *self.builtin.rules),
                (*self.organization.multipliers, *self.builtin.multipliers),
            )
            if problems:
                raise CatalogValidationError(self.organization.catalog_id, problems)
        object.__setattr__(
            self,
            "refs",
            tuple(CatalogRef(c.catalog_id, c.version, catalog_fingerprint(c)) for c in self.layers),
        )

    @property
    def layers(self) -> tuple[PriceCatalog, ...]:
        """Catalogs in precedence order: organization override first."""
        if self.organization is None:
            return (self.builtin,)
        return (self.organization, self.builtin)

    def resolve_model(self, provider: str, model: str) -> str:
        """Resolve a requested model name: exact/alias, then longest prefix, then patterns."""
        if not 0 < len(model) <= MAX_MODEL_NAME_LENGTH:
            raise UnknownModelError(provider, model[:MAX_MODEL_NAME_LENGTH])
        entries = [e for c in self.layers for e in c.models if e.provider == provider]
        candidates = {e.model for e in entries if e.matches_exactly(model)}
        if not candidates:
            lengths = {e.model: e.longest_prefix(model) for e in entries}
            longest = max(lengths.values(), default=0)
            if longest:
                candidates = {name for name, length in lengths.items() if length == longest}
        if not candidates:
            candidates = {e.model for e in entries if e.matches_pattern(model)}
        if not candidates:
            raise UnknownModelError(provider, model)
        if len(candidates) > 1:
            raise AmbiguousModelError(provider, model, sorted(candidates))
        return next(iter(candidates))

    def price(self, usage: BillableUsage, context: PricingContext) -> PricedCharge:
        """Exact cost of known usage. Raises ``MissingPriceError`` with structured reasons
        whenever any positive dimension cannot be priced; nothing is ever priced by guess."""
        model = self.resolve_model(context.provider, context.model)
        billed = [dimension for dimension, quantity in usage.quantities if quantity > 0]
        billing, unknown_execution = self.attributes.resolve_executed(
            context.provider, model, requested=context.requested, executed=context.attributes
        )
        if unknown_execution and billed:
            raise MissingPriceError(context.provider, model, billed, unknown_execution)
        lines: list[PricedLine] = []
        unresolved: list[Unresolved] = []
        for dimension, quantity in usage.quantities:
            if quantity == 0:
                continue  # a known zero costs nothing, whether or not a price exists
            selected = self._select_rule(context, billing, model, dimension)
            if selected is None:
                unresolved.append(Unresolved(UnresolvedReason.NO_RULE, dimension))
                continue
            rule, catalog = selected
            multipliers = self._applicable_multipliers(context, billing, model, dimension)
            gaps = self._attribute_gaps(
                context=context,
                billing=billing,
                model=model,
                dimension=dimension,
                catalog=catalog,
                multipliers=multipliers,
            )
            if gaps:
                unresolved += gaps
                continue
            lines.append(
                self._price_line(
                    usage=usage,
                    rule=rule,
                    catalog=catalog,
                    multipliers=multipliers,
                    quantity=quantity,
                )
            )
        if unresolved:
            dimensions = sorted({u.dimension for u in unresolved if u.dimension is not None})
            raise MissingPriceError(context.provider, model, dimensions, unresolved)
        return PricedCharge(context, usage, model, tuple(lines), self.refs, billing)

    def _attribute_gaps(
        self,
        *,
        context: PricingContext,
        billing: Conditions,
        model: str,
        dimension: str,
        catalog: PriceCatalog,
        multipliers: list[Multiplier],
    ) -> list[Unresolved]:
        """Attributes the owning layer does not price for this dimension and that are not
        documented as price-neutral. These must never fall back to the unconditioned price."""
        priced = catalog.priced_attributes(context.provider, model, context.occurred_at)
        priced |= {pair for m in multipliers for pair in m.when}
        gaps: list[Unresolved] = []
        for pair in sorted(billing):
            semantics = self.attributes.semantics(context.provider, model, pair, dimension)
            if semantics is AttributeSemantics.UNSUPPORTED:
                reason = UnresolvedReason.UNSUPPORTED_ATTRIBUTE
            elif pair in priced or semantics is AttributeSemantics.NEUTRAL:
                continue
            elif semantics is AttributeSemantics.PRICED:
                reason = UnresolvedReason.UNPRICED_ATTRIBUTE
            else:
                reason = UnresolvedReason.UNKNOWN_ATTRIBUTE
            gaps.append(Unresolved(reason, dimension, pair, f"{catalog.catalog_id}"))
        return gaps

    def reproduce(self, record: PricingRecord) -> PricedCharge:
        """Re-price a stored record and prove the result is bit-for-bit identical (M8)."""
        if record.catalogs != self.refs:
            raise ReproducibilityError(
                f"record was priced with {record.catalogs}, but this stack is {self.refs}; "
                "load the exact historical snapshots"
            )
        context = PricingContext(
            record.provider,
            record.model_requested,
            record.occurred_at,
            frozenset(record.attributes),
            frozenset(record.requested),
        )
        charge = self.price(BillableUsage(record.quantities), context)
        if charge.record() != record:
            raise ReproducibilityError("re-pricing produced a different result than the record")
        return charge

    def _select_rule(
        self, context: PricingContext, attributes: Conditions, model: str, dimension: str
    ) -> tuple[PriceRule, PriceCatalog] | None:
        for catalog in self.layers:
            effective = [
                rule
                for rule in catalog.rules_for(context.provider, model, dimension)
                if rule.effective.contains(context.occurred_at)
            ]
            if not effective:
                continue  # this layer does not price the dimension now; fall through
            matching = [rule for rule in effective if rule.when <= attributes]
            most_specific = [
                rule for rule in matching if not any(rule.when < other.when for other in matching)
            ]
            if len(most_specific) > 1:
                raise AmbiguousPriceError(
                    f"{catalog.catalog_id}: rules {[r.rule_id for r in most_specific]} tie"
                )
            return (most_specific[0], catalog) if most_specific else None
        return None

    def _applicable_multipliers(
        self, context: PricingContext, attributes: Conditions, model: str, dimension: str
    ) -> list[Multiplier]:
        def active(multiplier: Multiplier) -> bool:
            return multiplier.in_scope(
                context.provider, model, dimension
            ) and multiplier.effective.contains(context.occurred_at)

        selected: list[Multiplier] = []
        replaced: set[str] = set()
        for catalog in self.layers:
            layer_active = [m for m in catalog.multipliers if active(m)]
            selected += [m for m in layer_active if m.name not in replaced and m.when <= attributes]
            replaced |= {m.name for m in layer_active}
        return sorted(selected, key=lambda m: m.multiplier_id)

    def _price_line(
        self,
        *,
        usage: BillableUsage,
        rule: PriceRule,
        catalog: PriceCatalog,
        multipliers: list[Multiplier],
        quantity: int,
    ) -> PricedLine:
        price, tier = rule.price_for_basis(usage.basis(rule.tier_basis))
        factor = Fraction(1)
        for multiplier in multipliers:
            factor *= multiplier.factor
        exact = Fraction(
            quantity * price.numerator * factor.numerator,
            price.denominator * rule.unit_block * factor.denominator,
        )
        return PricedLine(
            dimension=rule.dimension,
            quantity=quantity,
            rule_id=rule.rule_id,
            catalog_id=catalog.catalog_id,
            unit_block=rule.unit_block,
            nano_per_block=price,
            tier_above=tier.above if tier else None,
            multiplier_ids=tuple(m.multiplier_id for m in multipliers),
            factor=factor,
            exact=ExactNano(exact),
            verifications=frozenset(
                {rule.provenance.verification, *(m.provenance.verification for m in multipliers)}
            ),
        )


def _ratio(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"
