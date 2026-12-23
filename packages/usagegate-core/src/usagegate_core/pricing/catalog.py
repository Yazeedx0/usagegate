import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from fractions import Fraction
from itertools import combinations
from typing import Final

from usagegate_core.money import INT64_MAX, NANOS_PER_USD, is_terminating_decimal
from usagegate_core.pricing.errors import CatalogValidationError, InvalidCatalogEntryError

_DIMENSION: Final = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*$")
_DIMENSION_PREFIX: Final = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*\.?$")
_ATTRIBUTE: Final = re.compile(r"^[a-z][a-z0-9_]*$")
_IDENTIFIER: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")
CURRENCY: Final = "USD"
MAX_MODEL_NAME_LENGTH: Final = 256
"""Model names longer than this are rejected before any matching (bounds regex work)."""
MAX_PATTERN_LENGTH: Final = 200
# A group that is itself repeated (*, +, {n,}) and contains a quantifier or an alternation, e.g.
# (a+)+ or (a|aa)*, is the classic catastrophic-backtracking shape. `(...)?` stays allowed.
_NESTED_QUANTIFIER: Final = re.compile(r"\([^()]*[|*+}][^()]*\)\s*[*+{]")
_BACKREFERENCE: Final = re.compile(r"\\[1-9]|\(\?P=")

Conditions = frozenset[tuple[str, str]]
"""Attribute equality requirements, e.g. ``{("service_tier", "flex")}``. Empty = unconditional."""


class VerificationStatus(StrEnum):
    """How far a price has been checked. Agreement between community sources is not verification."""

    UPSTREAM_UNVERIFIED = "upstream_unverified"
    """Imported from a community-maintained dataset; not checked against the provider."""

    PROVIDER_VERIFIED = "provider_verified"
    """Checked against official provider documentation (URL and date recorded)."""

    ORGANIZATION_OVERRIDE = "organization_override"
    """Supplied by the organization (negotiated or contractual price)."""


class EffectiveBasis(StrEnum):
    """What a rule's effective start date is based on."""

    PROVIDER_ANNOUNCED = "provider_announced"
    """The provider documented this effective date."""

    UPSTREAM_DECLARED = "upstream_declared"
    """The upstream dataset declares this start date (e.g. a dated price entry)."""

    FIRST_OBSERVED = "first_observed"
    """The date the price was first ingested; the true effective date is unknown (maybe earlier)."""

    CONTRACTUAL = "contractual"
    """The effective date of an organization's agreement."""


class CatalogLayer(StrEnum):
    BUILTIN = "builtin"
    ORGANIZATION = "organization"


def conditions(mapping: Mapping[str, str] | None = None) -> Conditions:
    """Build validated ``when`` conditions from a mapping."""
    items: list[tuple[object, object]] = list((mapping or {}).items())
    pairs: set[tuple[str, str]] = set()
    for key, value in items:
        if not isinstance(key, str) or not _ATTRIBUTE.match(key):
            raise InvalidCatalogEntryError(f"invalid attribute name {key!r}")
        if not isinstance(value, str) or not value:
            raise InvalidCatalogEntryError(f"attribute {key!r} needs a non-empty string value")
        pairs.add((key, value))
    return frozenset(pairs)


def _require_prefix(owner: str, prefix: object) -> None:
    if not isinstance(prefix, str) or not 0 < len(prefix) <= MAX_MODEL_NAME_LENGTH:
        raise InvalidCatalogEntryError(f"{owner}: bad prefix {prefix!r}")


def require_safe_pattern(owner: str, pattern: object) -> str:
    """Accept only short regexes without nested quantifiers or backreferences.

    Catalog patterns can come from upstream data. Python's ``re`` has no timeout, so the safety
    argument is structural: bounded pattern length, bounded subject length
    (:data:`MAX_MODEL_NAME_LENGTH`), and no constructs that cause exponential backtracking.
    """
    if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN_LENGTH:
        raise InvalidCatalogEntryError(f"{owner}: pattern must be 1-{MAX_PATTERN_LENGTH} chars")
    if _NESTED_QUANTIFIER.search(pattern) or _BACKREFERENCE.search(pattern):
        raise InvalidCatalogEntryError(f"{owner}: unsafe regex pattern {pattern!r}")
    try:
        re.compile(pattern)
    except re.error as error:
        raise InvalidCatalogEntryError(f"{owner}: bad pattern {pattern!r}") from error
    return pattern


def normalize_conditions(owner: str, when: Iterable[tuple[str, str]]) -> Conditions:
    pairs = tuple(when)
    mapping = dict(pairs)
    if len(mapping) != len(set(pairs)):
        raise InvalidCatalogEntryError(f"{owner}: contradictory conditions {sorted(pairs)}")
    return conditions(mapping)


def conditions_satisfied(required: Conditions, attributes: Conditions) -> bool:
    return required <= attributes


def validate_dimension(dimension: object) -> str:
    """Return ``dimension`` if it is a well-formed billable dimension name (runtime-checked)."""
    if not isinstance(dimension, str) or not _DIMENSION.match(dimension):
        raise InvalidCatalogEntryError(f"invalid billable dimension {dimension!r}")
    return dimension


def dimension_in_scope(dimension: str, prefixes: Iterable[str]) -> bool:
    """A dimension is in scope of ``"input."`` if it starts with it; ``"input"`` matches exactly."""
    return any(
        dimension.startswith(prefix) if prefix.endswith(".") else dimension == prefix
        for prefix in prefixes
    )


def require_aware(name: str, moment: object) -> datetime:
    """Runtime check (inputs may come from untyped callers): aware datetime, normalized to UTC."""
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise InvalidCatalogEntryError(f"{name} must be a timezone-aware datetime")
    return moment.astimezone(UTC)


def _require_identifier(name: str, value: object) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.match(value):
        raise InvalidCatalogEntryError(f"{name} {value!r} is not a valid identifier")


def _require_price(name: str, nano_per_block: object) -> None:
    if type(nano_per_block) is not Fraction:
        raise InvalidCatalogEntryError(f"{name} must be an exact Fraction")
    if nano_per_block < 0:
        raise InvalidCatalogEntryError(f"{name} cannot be negative")
    if not is_terminating_decimal(nano_per_block):
        raise InvalidCatalogEntryError(f"{name} {nano_per_block} is not an exact decimal (M4)")


@dataclass(frozen=True, slots=True)
class EffectivePeriod:
    """Half-open interval ``[start, end)`` in UTC; ``end=None`` means open-ended."""

    start: datetime
    end: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", require_aware("effective start", self.start))
        if self.end is not None:
            end = require_aware("effective end", self.end)
            if end <= self.start:
                raise InvalidCatalogEntryError("effective end must be after effective start")
            object.__setattr__(self, "end", end)

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment and (self.end is None or moment < self.end)

    def overlaps(self, other: "EffectivePeriod") -> bool:
        starts_before_other_ends = other.end is None or self.start < other.end
        ends_after_other_starts = self.end is None or other.start < self.end
        return starts_before_other_ends and ends_after_other_starts


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceRef:
    """Where catalog data came from: an upstream dataset, a provider page, or an organization."""

    source_id: str
    name: str
    uri: str
    revision: str
    """Immutable upstream revision (commit SHA, release tag, or document version)."""
    license: str
    """SPDX identifier of the data's license, or ``"proprietary"`` for organization data."""
    retrieved_at: datetime
    """Ingestion date: when UsageGate obtained the data."""
    upstream_published_at: datetime | None = None
    """Publication date claimed by the upstream source, if any."""

    def __post_init__(self) -> None:
        _require_identifier("source_id", self.source_id)
        for name in ("name", "uri", "revision", "license"):
            if not getattr(self, name):
                raise InvalidCatalogEntryError(f"source {self.source_id}: {name} is required")
        object.__setattr__(self, "retrieved_at", require_aware("retrieved_at", self.retrieved_at))
        if self.upstream_published_at is not None:
            object.__setattr__(
                self,
                "upstream_published_at",
                require_aware("upstream_published_at", self.upstream_published_at),
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class Provenance:
    source_id: str
    verification: VerificationStatus
    effective_basis: EffectiveBasis
    verified_against: str | None = None
    """Official provider URL checked (required for PROVIDER_VERIFIED)."""
    verified_at: datetime | None = None
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "verification", VerificationStatus(self.verification))
        object.__setattr__(self, "effective_basis", EffectiveBasis(self.effective_basis))
        if self.verified_at is not None:
            object.__setattr__(self, "verified_at", require_aware("verified_at", self.verified_at))
        if self.verification is VerificationStatus.PROVIDER_VERIFIED and not (
            self.verified_against and self.verified_at
        ):
            raise InvalidCatalogEntryError(
                "provider-verified prices must record verified_against and verified_at"
            )


@dataclass(frozen=True, slots=True)
class Tier:
    """Price that replaces the base price for all units once the tier basis exceeds ``above``.

    This is the cliff model used by providers' long-context pricing: crossing the threshold
    reprices *every* unit of the dimension, not only the units beyond it.
    """

    above: int
    nano_per_block: Fraction

    def __post_init__(self) -> None:
        if type(self.above) is not int or not 0 <= self.above <= INT64_MAX:
            raise InvalidCatalogEntryError("tier threshold must be a non-negative int64")
        _require_price("tier price", self.nano_per_block)


@dataclass(frozen=True, slots=True, kw_only=True)
class PriceRule:
    """Price of one billable dimension of one model during one period.

    Cost of ``q`` units = ``q × nano_per_block / unit_block`` (exact), before multipliers.
    """

    rule_id: str
    provider: str
    model: str
    dimension: str
    unit_block: int
    """Number of units the price refers to, e.g. 1_000_000 tokens or 1_000 searches."""
    nano_per_block: Fraction
    effective: EffectivePeriod
    provenance: Provenance
    when: Conditions = frozenset()
    tiers: tuple[Tier, ...] = ()
    tier_basis: tuple[str, ...] = ()
    """Dimension prefixes whose quantities are summed to select a tier (e.g. ``("input.",)``)."""

    def __post_init__(self) -> None:
        _require_identifier("rule_id", self.rule_id)
        _require_identifier("provider", self.provider)
        _require_identifier("model", self.model)
        validate_dimension(self.dimension)
        if type(self.unit_block) is not int or not 0 < self.unit_block <= INT64_MAX:
            raise InvalidCatalogEntryError(
                f"rule {self.rule_id}: unit_block must be a positive int"
            )
        _require_price(f"rule {self.rule_id} price", self.nano_per_block)
        object.__setattr__(self, "when", normalize_conditions(f"rule {self.rule_id}", self.when))
        thresholds = [tier.above for tier in self.tiers]
        if thresholds != sorted(set(thresholds)):
            raise InvalidCatalogEntryError(
                f"rule {self.rule_id}: tier thresholds must be strictly increasing"
            )
        if bool(self.tiers) != bool(self.tier_basis):
            raise InvalidCatalogEntryError(
                f"rule {self.rule_id}: tiers and tier_basis must be given together"
            )
        for prefix in self.tier_basis:
            if not _DIMENSION_PREFIX.match(prefix):
                raise InvalidCatalogEntryError(f"rule {self.rule_id}: bad tier basis {prefix!r}")

    def price_for_basis(self, basis: int) -> tuple[Fraction, Tier | None]:
        """Unit-block price at tier basis ``basis``: the highest tier with ``basis > above``."""
        selected: Tier | None = None
        for tier in self.tiers:
            if basis > tier.above:
                selected = tier
            else:
                break
        return (selected.nano_per_block if selected else self.nano_per_block), selected


@dataclass(frozen=True, slots=True, kw_only=True)
class Multiplier:
    """Exact factor applied to the prices of matching dimensions (e.g. batch ×0.5, region ×1.1)."""

    multiplier_id: str
    name: str
    provider: str
    model: str | None
    """``None`` applies to every model of the provider."""
    factor: Fraction
    applies_to: tuple[str, ...]
    """Dimension prefixes in scope (``"input."``, ``"output."``, or exact dimensions)."""
    effective: EffectivePeriod
    provenance: Provenance
    when: Conditions = frozenset()

    def __post_init__(self) -> None:
        _require_identifier("multiplier_id", self.multiplier_id)
        _require_identifier("multiplier name", self.name)
        _require_identifier("provider", self.provider)
        if self.model is not None:
            _require_identifier("model", self.model)
        _require_price(f"multiplier {self.multiplier_id} factor", self.factor)
        if self.factor == 0:
            raise InvalidCatalogEntryError(
                f"multiplier {self.multiplier_id}: a zero factor would silently zero prices"
            )
        if not self.applies_to or not all(_DIMENSION_PREFIX.match(p) for p in self.applies_to):
            raise InvalidCatalogEntryError(
                f"multiplier {self.multiplier_id}: applies_to needs valid dimension prefixes"
            )
        object.__setattr__(
            self, "when", normalize_conditions(f"multiplier {self.multiplier_id}", self.when)
        )

    def in_scope(self, provider: str, model: str, dimension: str) -> bool:
        return (
            self.provider == provider
            and self.model in (None, model)
            and dimension_in_scope(dimension, self.applies_to)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelEntry:
    """A priced model and how request model names resolve to it.

    Resolution precedence (see ``CatalogStack.resolve_model``): exact name or alias, then the
    longest matching literal prefix, then full-match regex patterns. Regex patterns are data
    (possibly from upstream datasets), so they are restricted to a safe subset
    (:func:`require_safe_pattern`).
    """

    provider: str
    model: str
    aliases: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    """Literal prefixes; a name starting with one matches (longest prefix wins)."""
    patterns: tuple[str, ...] = ()
    context_window: int | None = None
    """Maximum context length in tokens, when the source declares it (used by bounds)."""

    def __post_init__(self) -> None:
        _require_identifier("provider", self.provider)
        _require_identifier("model", self.model)
        for alias in self.aliases:
            _require_identifier("alias", alias)
        for prefix in self.prefixes:
            _require_prefix(f"model {self.model}", prefix)
        for pattern in self.patterns:
            require_safe_pattern(f"model {self.model}", pattern)
        if self.context_window is not None and (
            type(self.context_window) is not int or self.context_window <= 0
        ):
            raise InvalidCatalogEntryError(f"model {self.model}: bad context_window")

    def matches_exactly(self, name: str) -> bool:
        return name == self.model or name in self.aliases

    def longest_prefix(self, name: str) -> int:
        """Length of the longest declared prefix of ``name`` (0 if none)."""
        return max((len(p) for p in self.prefixes if name.startswith(p)), default=0)

    def matches_pattern(self, name: str) -> bool:
        return any(re.fullmatch(pattern, name) for pattern in self.patterns)


@dataclass(frozen=True, slots=True, kw_only=True)
class PriceCatalog:
    """An immutable, validated pricing snapshot. Construction fails on any ambiguity."""

    catalog_id: str
    version: str
    layer: CatalogLayer
    published_at: datetime
    sources: tuple[SourceRef, ...]
    models: tuple[ModelEntry, ...]
    rules: tuple[PriceRule, ...]
    multipliers: tuple[Multiplier, ...] = ()
    organization_id: str | None = None
    currency: str = CURRENCY
    _rules_by_key: Mapping[tuple[str, str, str], tuple[PriceRule, ...]] = field(
        init=False, repr=False, compare=False
    )
    _rules_by_model: Mapping[tuple[str, str], tuple[PriceRule, ...]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        _require_identifier("catalog_id", self.catalog_id)
        if not self.version:
            raise InvalidCatalogEntryError("catalog version is required")
        object.__setattr__(self, "layer", CatalogLayer(self.layer))
        object.__setattr__(self, "published_at", require_aware("published_at", self.published_at))
        for name in ("sources", "models", "rules", "multipliers"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        problems = _validate_catalog(self)
        if problems:
            raise CatalogValidationError(self.catalog_id, problems)
        index: defaultdict[tuple[str, str, str], list[PriceRule]] = defaultdict(list)
        for rule in self.rules:
            index[(rule.provider, rule.model, rule.dimension)].append(rule)
        object.__setattr__(
            self, "_rules_by_key", {key: tuple(rules) for key, rules in index.items()}
        )
        by_model: defaultdict[tuple[str, str], list[PriceRule]] = defaultdict(list)
        for rule in self.rules:
            by_model[(rule.provider, rule.model)].append(rule)
        object.__setattr__(
            self, "_rules_by_model", {key: tuple(rules) for key, rules in by_model.items()}
        )

    def rules_for(self, provider: str, model: str, dimension: str) -> tuple[PriceRule, ...]:
        return self._rules_by_key.get((provider, model, dimension), ())

    def priced_attributes(self, provider: str, model: str, moment: datetime) -> Conditions:
        """Attribute values this catalog explicitly prices for a model at ``moment``.

        A value priced for some dimension of a model makes the catalog's other rules for that
        model apply to it as well (the less specific rule is the stated price, as in
        genai-prices variants, which inherit unlisted prices from the standard entry).
        """
        return frozenset(
            pair
            for rule in self._rules_by_model.get((provider, model), ())
            if rule.effective.contains(moment)
            for pair in rule.when
        )

    def owns_dimension(self, provider: str, model: str, dimension: str, moment: datetime) -> bool:
        """True if this catalog prices the dimension at ``moment`` (for some attribute set)."""
        return any(r.effective.contains(moment) for r in self.rules_for(provider, model, dimension))


def nano_per_block_from_usd(usd_per_block: Fraction) -> Fraction:
    """Convert a USD price per unit block (as published upstream) into nano-USD per block."""
    return usd_per_block * NANOS_PER_USD


def _validate_catalog(catalog: PriceCatalog) -> list[str]:
    problems: list[str] = []
    if catalog.currency != CURRENCY:
        problems.append(f"currency must be {CURRENCY}, got {catalog.currency!r}")
    problems += _validate_layer(catalog)
    problems += _validate_identities(catalog)
    problems += find_rule_ambiguities(catalog.rules)
    problems += find_multiplier_conflicts(catalog.rules, catalog.multipliers)
    problems += find_duplicate_multiplier_names(catalog.multipliers)
    return problems


def _validate_layer(catalog: PriceCatalog) -> list[str]:
    problems: list[str] = []
    is_org = catalog.layer is CatalogLayer.ORGANIZATION
    if is_org != (catalog.organization_id is not None):
        problems.append("organization_id is required for, and only for, organization catalogs")
    statuses = {r.provenance.verification for r in catalog.rules} | {
        m.provenance.verification for m in catalog.multipliers
    }
    if is_org and statuses - {VerificationStatus.ORGANIZATION_OVERRIDE}:
        problems.append("organization catalogs may only contain organization_override prices")
    if not is_org and VerificationStatus.ORGANIZATION_OVERRIDE in statuses:
        problems.append("builtin catalogs may not contain organization_override prices")
    return problems


def _validate_identities(catalog: PriceCatalog) -> list[str]:
    problems: list[str] = []
    for kind, identifiers in (
        ("source", [s.source_id for s in catalog.sources]),
        ("rule", [r.rule_id for r in catalog.rules]),
        ("multiplier", [m.multiplier_id for m in catalog.multipliers]),
        ("model", [f"{m.provider}/{m.model}" for m in catalog.models]),
    ):
        duplicates = sorted({i for i in identifiers if identifiers.count(i) > 1})
        problems += [f"duplicate {kind} id {d!r}" for d in duplicates]
    source_ids = {s.source_id for s in catalog.sources}
    priced: tuple[PriceRule | Multiplier, ...] = (*catalog.rules, *catalog.multipliers)
    for item in priced:
        if item.provenance.source_id not in source_ids:
            label = item.rule_id if isinstance(item, PriceRule) else item.multiplier_id
            problems.append(f"{label} cites undeclared source {item.provenance.source_id!r}")
    known_models = {(m.provider, m.model) for m in catalog.models}
    problems += [
        f"rule {r.rule_id} prices undeclared model {r.provider}/{r.model}"
        for r in catalog.rules
        if (r.provider, r.model) not in known_models
    ]
    problems += [
        f"multiplier {m.multiplier_id} targets undeclared model {m.provider}/{m.model}"
        for m in catalog.multipliers
        if m.model is not None and (m.provider, m.model) not in known_models
    ]
    return problems


def find_rule_ambiguities(rules: Iterable[PriceRule]) -> list[str]:
    """Pairs of rules that could both be the most specific match for one request.

    Two rules with compatible but incomparable conditions (e.g. ``{batch}`` and ``{tier=flex}``)
    both match a request carrying both attributes. That is acceptable only if rules with the
    *union* condition cover the whole overlap of their periods: the union is then strictly
    more specific than both and decides deterministically.
    """
    problems: list[str] = []
    groups: defaultdict[tuple[str, str, str], list[PriceRule]] = defaultdict(list)
    for rule in rules:
        groups[(rule.provider, rule.model, rule.dimension)].append(rule)
    for (provider, model, dimension), group in sorted(groups.items()):
        by_condition: defaultdict[Conditions, list[EffectivePeriod]] = defaultdict(list)
        for rule in group:
            by_condition[rule.when].append(rule.effective)
        for first, second in combinations(group, 2):
            if not first.effective.overlaps(second.effective):
                continue
            label = f"{provider}/{model} {dimension}: rules {first.rule_id} and {second.rule_id}"
            if first.when == second.when:
                problems.append(f"{label} have overlapping effective periods")
            elif (
                _compatible(first.when, second.when)
                and not (first.when < second.when or second.when < first.when)
                and not _covers(
                    by_condition.get(first.when | second.when, []),
                    _intersection(first.effective, second.effective),
                )
            ):
                problems.append(
                    f"{label} have compatible but incomparable conditions "
                    f"{_render(first.when)} vs {_render(second.when)} "
                    "and no union rule covers their overlap"
                )
    return problems


def _intersection(
    first: EffectivePeriod, second: EffectivePeriod
) -> tuple[datetime, datetime | None]:
    start = max(first.start, second.start)
    ends = [end for end in (first.end, second.end) if end is not None]
    return start, (min(ends) if ends else None)


def _covers(periods: list[EffectivePeriod], window: tuple[datetime, datetime | None]) -> bool:
    """True if the union of ``periods`` contains the half-open ``window``."""
    cursor, end = window
    for period in sorted(periods, key=lambda p: p.start):
        if period.start > cursor:
            return False
        if period.end is None:
            return True
        cursor = max(cursor, period.end)
        if end is not None and cursor >= end:
            return True
    return end is not None and cursor >= end


def find_multiplier_conflicts(
    rules: Iterable[PriceRule], multipliers: Iterable[Multiplier]
) -> list[str]:
    """Multipliers that would double-apply a condition already priced by a rule variant.

    Also valid across layers: an organization multiplier must not double-discount a builtin
    variant, and vice versa.
    """
    problems: list[str] = []
    rule_list = list(rules)
    for multiplier in multipliers:
        keys = {key for key, _ in multiplier.when}
        for rule in rule_list:
            conflicting = keys & {key for key, _ in rule.when}
            if (
                conflicting
                and multiplier.in_scope(rule.provider, rule.model, rule.dimension)
                and multiplier.effective.overlaps(rule.effective)
            ):
                problems.append(
                    f"multiplier {multiplier.multiplier_id} and rule {rule.rule_id} both condition "
                    f"on {sorted(conflicting)}; the discount would apply twice"
                )
    return problems


def find_duplicate_multiplier_names(multipliers: Iterable[Multiplier]) -> list[str]:
    """Same-named multipliers with overlapping scope and period inside ONE catalog.

    Across layers, a same-named organization multiplier deliberately *replaces* the builtin one,
    so this check applies within a catalog only.
    """
    problems: list[str] = []
    for first, second in combinations(list(multipliers), 2):
        if (
            first.name == second.name
            and first.provider == second.provider
            and first.model == second.model
            and first.effective.overlaps(second.effective)
        ):
            problems.append(
                f"multipliers {first.multiplier_id} and {second.multiplier_id} share name "
                f"{first.name!r} with overlapping periods"
            )
    return problems


def _compatible(first: Conditions, second: Conditions) -> bool:
    required = dict(first)
    return all(required.get(key, value) == value for key, value in second)


def _render(when: Conditions) -> str:
    return "{" + ", ".join(f"{k}={v}" for k, v in sorted(when)) + "}"
