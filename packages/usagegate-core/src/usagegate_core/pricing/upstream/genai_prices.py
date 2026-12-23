import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from typing import Final

from usagegate_core.money import NANOS_PER_USD
from usagegate_core.pricing.catalog import (
    CatalogLayer,
    Conditions,
    EffectiveBasis,
    EffectivePeriod,
    ModelEntry,
    PriceCatalog,
    PriceRule,
    Provenance,
    SourceRef,
    Tier,
    VerificationStatus,
    require_safe_pattern,
)
from usagegate_core.pricing.errors import InvalidCatalogEntryError
from usagegate_core.pricing.upstream.report import (
    ImportFormatError,
    ImportIssue,
    ImportReport,
    ImportResult,
    IssueCode,
)
from usagegate_core.pricing.upstream.values import exact_number, reject_constant
from usagegate_core.providers import anthropic, gemini, openai
from usagegate_core.usage import DIMENSIONS, DimensionSpec

SUPPORTED_PROVIDERS: Final = {"openai": "openai", "anthropic": "anthropic", "google": "google"}
"""genai-prices provider id → UsageGate provider id."""

_PRICED_FAMILIES: Final = frozenset({"tokens", "tool_calls"})

PROVIDER_DIMENSIONS: Final[Mapping[str, frozenset[str]]] = {
    "openai": frozenset((*openai.CHAT_DIMENSIONS, *openai.RESPONSES_DIMENSIONS)),
    "anthropic": frozenset(anthropic.MESSAGES_DIMENSIONS),
    "google": frozenset(gemini.GENERATE_DIMENSIONS),
}
"""Leaves each provider's usage adapters can produce; only these are priced (smaller catalogs)."""
_DEFAULT_MODALITY: Final = ("modality", "text")
_ID_UNSAFE: Final = re.compile(r"[^A-Za-z0-9._:/@+-]")


@dataclass(frozen=True, slots=True)
class _Unit:
    price_key: str
    per: int
    facets: frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class _Price:
    """One upstream price value: flat or cliff-tiered (USD per ``per`` units)."""

    base: Fraction
    tiers: tuple[tuple[int, Fraction], ...]


@dataclass(frozen=True, slots=True)
class _Entry:
    """One dated (or undated) price block, in upstream list order."""

    order: int
    start: datetime | None
    prices: Mapping[str, _Price]
    when: Conditions = frozenset()


@dataclass(frozen=True, slots=True)
class _LeafPrice:
    price: _Price
    unit: _Unit
    dated: bool


def _price(value: object, where: str) -> _Price:
    if isinstance(value, Mapping):
        tiers = value.get("tiers")
        if not isinstance(tiers, list):
            raise ImportFormatError(f"{where}: tiered price needs a 'tiers' list")
        parsed: list[tuple[int, Fraction]] = []
        for i, tier in enumerate(tiers):
            if not isinstance(tier, Mapping) or type(tier.get("start")) is not int:
                raise ImportFormatError(f"{where}.tiers[{i}]: needs an integer 'start'")
            parsed.append(
                (tier["start"], exact_number(tier.get("price"), f"{where}.tiers[{i}].price"))
            )
        # Upstream sorts tiers ascending before use (TieredPrices.__post_init__).
        parsed.sort(key=lambda t: t[0])
        return _Price(exact_number(value.get("base"), f"{where}.base"), tuple(parsed))
    return _Price(exact_number(value, where), ())


def _units(raw: object) -> dict[str, _Unit]:
    if not isinstance(raw, Mapping):
        raise ImportFormatError("'units' must be an object")
    units: dict[str, _Unit] = {}
    for name, spec in raw.items():
        if not isinstance(spec, Mapping):
            raise ImportFormatError(f"units.{name} must be an object")
        per, key, dims = spec.get("per"), spec.get("price_key"), spec.get("dimensions")
        if (
            type(per) is not int
            or per <= 0
            or not isinstance(key, str)
            or not isinstance(dims, Mapping)
        ):
            raise ImportFormatError(f"units.{name}: needs integer per, price_key and dimensions")
        units[key] = _Unit(key, per, frozenset((str(k), str(v)) for k, v in dims.items()))
    return units


def _start(constraint: object, where: str) -> tuple[datetime | None, str | None]:
    """(start, unsupported-reason) of a price constraint."""
    if constraint is None:
        return None, None
    if not isinstance(constraint, Mapping):
        raise ImportFormatError(f"{where}: constraint must be an object")
    if set(constraint) != {"start_date"}:
        return None, f"constraint keys {sorted(constraint)} (only start_date is representable)"
    value = constraint["start_date"]
    if not isinstance(value, str):
        raise ImportFormatError(f"{where}: start_date must be a string")
    return datetime.combine(date.fromisoformat(value), time(), UTC), None


def _safe_id(text: str) -> str:
    return _ID_UNSAFE.sub("_", text)


class _GenaiImporter:
    def __init__(
        self,
        units: Mapping[str, _Unit],
        published: datetime,
        source_id: str,
        dimensions: Mapping[str, frozenset[str]] = PROVIDER_DIMENSIONS,
    ) -> None:
        self.units = units
        self.dimensions = dimensions
        self.published = published
        self.source_id = source_id
        self.issues: list[ImportIssue] = []
        self.all_leaves: list[DimensionSpec] = [
            spec
            for spec in DIMENSIONS.values()
            if dict(spec.facets).get("family") in _PRICED_FAMILIES
        ]
        self.leaves = self.all_leaves

    def use_provider(self, provider: str) -> None:
        allowed = self.dimensions.get(provider)
        self.leaves = [s for s in self.all_leaves if allowed is None or s.name in allowed]

    def unmapped_keys(self, standard: Sequence[_Entry], variants: Sequence[_Entry]) -> list[str]:
        """Price keys that no leaf of this provider can ever use (e.g. audio_hours)."""
        keys = {k for e in (*standard, *variants) for k in e.prices}
        return sorted(
            k for k in keys if not any(self.units[k].facets <= leaf.facets for leaf in self.leaves)
        )

    def issue(self, code: IssueCode, provider: str, model: str, detail: str) -> None:
        self.issues.append(ImportIssue(code, provider, model, detail))

    # ------------------------------------------------------------------ model names

    def model_entry(self, provider: str, model: Mapping[str, object]) -> ModelEntry | None:
        model_id = model.get("id")
        if not isinstance(model_id, str):
            raise ImportFormatError(f"{provider}: model without id")
        aliases: set[str] = set()
        prefixes: list[str] = []
        patterns: list[str] = []
        self._match(
            provider=provider,
            model_id=model_id,
            clause=model.get("match"),
            aliases=aliases,
            prefixes=prefixes,
            patterns=patterns,
        )
        window = model.get("context_window")
        try:
            return ModelEntry(
                provider=provider,
                model=model_id,
                aliases=frozenset(a for a in aliases if a != model_id),
                prefixes=tuple(dict.fromkeys(prefixes)),
                patterns=tuple(dict.fromkeys(patterns)),
                context_window=window if type(window) is int and window > 0 else None,
            )
        except InvalidCatalogEntryError as error:
            self.issue(IssueCode.INVALID_IDENTIFIER, provider, model_id, str(error))
            return None

    def _match(
        self,
        *,
        provider: str,
        model_id: str,
        clause: object,
        aliases: set[str],
        prefixes: list[str],
        patterns: list[str],
    ) -> None:
        if not isinstance(clause, Mapping) or len(clause) != 1:
            self.issue(IssueCode.UNSUPPORTED_MATCH, provider, model_id, f"match clause {clause!r}")
            return
        ((kind, value),) = clause.items()
        if kind == "or" and isinstance(value, list):
            for sub in value:
                self._match(
                    provider=provider,
                    model_id=model_id,
                    clause=sub,
                    aliases=aliases,
                    prefixes=prefixes,
                    patterns=patterns,
                )
        elif kind == "equals" and isinstance(value, str):
            aliases.add(value)
        elif kind == "starts_with" and isinstance(value, str):
            prefixes.append(value)
        elif kind == "contains" and isinstance(value, str):
            patterns.append(f".*{re.escape(value)}.*")
        elif kind == "regex" and isinstance(value, str):
            # Upstream searches; a full match of `.*?(?:r).*` is the same language.
            candidate = f".*?(?:{value}).*"
            try:
                patterns.append(require_safe_pattern(model_id, candidate))
            except InvalidCatalogEntryError as error:
                self.issue(IssueCode.UNSUPPORTED_MATCH, provider, model_id, str(error))
        else:
            self.issue(
                IssueCode.UNSUPPORTED_MATCH,
                provider,
                model_id,
                f"'{kind}' clauses are not translated; the model resolves by exact id only",
            )

    # ------------------------------------------------------------------ price entries

    def _prices(self, provider: str, model_id: str, raw: object, where: str) -> dict[str, _Price]:
        if not isinstance(raw, Mapping):
            raise ImportFormatError(f"{where}: prices must be an object")
        prices: dict[str, _Price] = {}
        for key, value in raw.items():
            if key not in self.units:
                self.issue(
                    IssueCode.UNSUPPORTED_PRICE_KEY, provider, model_id, f"unknown price key {key}"
                )
                continue
            prices[key] = _price(value, f"{where}.{key}")
        return prices

    def entries(
        self, provider: str, model: Mapping[str, object]
    ) -> tuple[list[_Entry], list[_Entry]]:
        model_id = str(model["id"])
        standard: list[_Entry] = []
        raw_prices = model.get("prices")
        blocks = [{"prices": raw_prices}] if isinstance(raw_prices, Mapping) else raw_prices
        if not isinstance(blocks, list):
            raise ImportFormatError(f"{model_id}: prices must be an object or a list")
        for order, block in enumerate(blocks):
            if not isinstance(block, Mapping):
                raise ImportFormatError(f"{model_id}.prices[{order}] must be an object")
            start, unsupported = _start(block.get("constraint"), f"{model_id}.prices[{order}]")
            if unsupported:
                self.issue(IssueCode.UNSUPPORTED_CONSTRAINT, provider, model_id, unsupported)
                continue
            prices = self._prices(
                provider, model_id, block.get("prices"), f"{model_id}.prices[{order}]"
            )
            standard.append(_Entry(order, start, prices))

        variants: list[_Entry] = []
        raw_variants = model.get("price_variants") or []
        if not isinstance(raw_variants, list):
            raise ImportFormatError(f"{model_id}: price_variants must be a list")
        for order, raw in enumerate(raw_variants):
            if not isinstance(raw, Mapping) or not isinstance(raw.get("when"), Mapping):
                raise ImportFormatError(f"{model_id}.price_variants[{order}] needs 'when'")
            start, unsupported = _start(
                raw.get("constraint"), f"{model_id}.price_variants[{order}]"
            )
            if unsupported:
                self.issue(IssueCode.UNSUPPORTED_CONSTRAINT, provider, model_id, unsupported)
                continue
            when = frozenset((str(k), str(v)) for k, v in raw["when"].items())
            prices = self._prices(
                provider, model_id, raw.get("prices"), f"{model_id}.price_variants[{order}]"
            )
            variants.append(_Entry(order, start, prices, when))
        return standard, variants

    # ------------------------------------------------------------------ semantics

    @staticmethod
    def _active(entry: _Entry, moment: datetime) -> bool:
        return entry.start is None or entry.start <= moment

    def merged(
        self,
        standard: Sequence[_Entry],
        variants: Sequence[_Entry],
        condition: Conditions,
        moment: datetime,
    ) -> dict[str, tuple[_Price, bool]] | None:
        """Upstream semantics at ``moment`` for a request carrying ``condition`` attributes.

        Standard prices: the LAST active entry wins. Variants: for each price key, the FIRST
        active matching variant (in list order) that supplies it wins. Returns key →
        (price, dated?), or None when the standard price itself is undefined.
        """
        active = [e for e in standard if self._active(e, moment)]
        if not active:
            return None
        winner = active[-1]
        merged = {key: (price, winner.start is not None) for key, price in winner.prices.items()}
        supplied: set[str] = set()
        for variant in variants:
            if variant.when <= condition and self._active(variant, moment):
                for key, price in variant.prices.items():
                    if key not in supplied:
                        supplied.add(key)
                        merged[key] = (price, variant.start is not None)
        return merged

    def leaf_prices(
        self,
        provider: str,
        model_id: str,
        merged: Mapping[str, tuple[_Price, bool]],
        reported: set[str],
    ) -> dict[str, _LeafPrice]:
        """Each leaf priced by its unique most specific priced ancestor (upstream fallback)."""
        result: dict[str, _LeafPrice] = {}
        for leaf in self.leaves:
            candidates = [self.units[k] for k in merged if self.units[k].facets <= leaf.facets]
            maximal = [u for u in candidates if not any(u.facets < o.facets for o in candidates)]
            if not maximal:
                continue
            values = {(merged[u.price_key][0], u.per) for u in maximal}
            if len(values) > 1:
                key = f"{model_id}:{leaf.name}"
                if key not in reported:
                    reported.add(key)
                    keys = ", ".join(sorted(u.price_key for u in maximal))
                    self.issue(
                        IssueCode.AMBIGUOUS_LEAF_PRICE,
                        provider,
                        model_id,
                        f"{leaf.name}: incomparable ancestors {keys} disagree; left unpriced",
                    )
                continue
            unit = min(maximal, key=lambda u: u.price_key)
            result[leaf.name] = _LeafPrice(
                merged[unit.price_key][0], unit, merged[unit.price_key][1]
            )
        return result

    @staticmethod
    def _conditions(variants: Sequence[_Entry]) -> list[Conditions]:
        """Every variant condition plus every compatible union of them, smallest first."""
        seen = list(dict.fromkeys(v.when for v in variants))
        unions: set[Conditions] = {frozenset()}
        for size in range(1, len(seen) + 1):
            for combo in combinations(seen, size):
                union: Conditions = frozenset().union(*combo)
                if len(dict(union)) == len(union):  # compatible: no attribute with two values
                    unions.add(union)
        return sorted(unions, key=lambda c: (len(c), sorted(c)))

    def _emitted_at(
        self,
        *,
        key: tuple[str, str],
        moment: datetime,
        entries: tuple[list[_Entry], list[_Entry]],
        ordered: list[Conditions],
        reported: set[str],
    ) -> tuple[dict[Conditions, dict[str, _LeafPrice]], bool]:
        """Leaf prices that need an explicit rule at ``moment``, and whether any were omitted."""
        provider, model_id = key
        standard, variants = entries
        omitted = False
        emitted: dict[Conditions, dict[str, _LeafPrice]] = {}
        for condition in ordered:
            merged = self.merged(standard, variants, condition, moment)
            if merged is None:
                continue
            leaves = self.leaf_prices(provider, model_id, merged, reported)
            if moment < self.published:
                # Before publication only dated prices have a known start. Leaves are derived
                # from the full upstream semantics first, then undated results are omitted.
                undated_leaves = [leaf for leaf, price in leaves.items() if not price.dated]
                omitted = omitted or bool(undated_leaves)
                for leaf in undated_leaves:
                    del leaves[leaf]
            emitted[condition] = {
                leaf: price
                for leaf, price in leaves.items()
                if not condition or self._needs_rule(condition, leaf, price, emitted)
            }
        return emitted, omitted

    def rules(
        self, provider: str, model_id: str, standard: list[_Entry], variants: list[_Entry]
    ) -> list[PriceRule]:
        ordered = self._conditions(variants)
        starts = {e.start for e in (*standard, *variants) if e.start is not None}
        boundaries = sorted(starts | {self.published})
        reported: set[str] = set()
        # An undated entry applies from an unknown start until it is superseded. If the timeline
        # starts at a dated entry before publication, that undated stretch is not importable.
        omitted = (
            any(e.start is None for e in (*standard, *variants)) and boundaries[0] < self.published
        )
        # (condition, leaf) -> [(boundary, leaf price or None)], one point per boundary
        segments: dict[tuple[Conditions, str], list[tuple[datetime, _LeafPrice | None]]] = {}
        for moment in boundaries:
            emitted, omitted_now = self._emitted_at(
                key=(provider, model_id),
                moment=moment,
                entries=(standard, variants),
                ordered=ordered,
                reported=reported,
            )
            omitted = omitted or omitted_now
            for condition in ordered:
                for spec in self.leaves:
                    value = emitted.get(condition, {}).get(spec.name)
                    series = segments.setdefault((condition, spec.name), [])
                    if series or value is not None:
                        series.append((moment, value))
        if omitted:
            self.issue(
                IssueCode.OMITTED_UNKNOWN_START,
                provider,
                model_id,
                "undated prices that ended before upstream publication were not imported",
            )
        return self._emit(provider, model_id, segments)

    @staticmethod
    def _needs_rule(
        condition: Conditions,
        leaf: str,
        price: _LeafPrice,
        emitted: Mapping[Conditions, Mapping[str, _LeafPrice]],
    ) -> bool:
        """Emit a rule unless the engine would already pick an identical price from subsets."""
        subsets = [c for c, leaves in emitted.items() if c < condition and leaf in leaves]
        maximal = [c for c in subsets if not any(c < other for other in subsets)]
        if len(maximal) != 1:
            return True  # nothing to inherit, or several incomparable subsets: needs the union
        inherited = emitted[maximal[0]][leaf]
        return (inherited.price, inherited.unit.per) != (price.price, price.unit.per)

    def _emit(
        self,
        provider: str,
        model_id: str,
        segments: Mapping[tuple[Conditions, str], list[tuple[datetime, _LeafPrice | None]]],
    ) -> list[PriceRule]:
        rules: list[PriceRule] = []
        for (condition, leaf), series in sorted(
            segments.items(), key=lambda kv: (sorted(kv[0][0]), kv[0][1])
        ):
            index = 0
            while index < len(series):
                start, value = series[index]
                end_index = index + 1
                while end_index < len(series) and _same(series[end_index][1], value):
                    end_index += 1
                if value is not None:
                    end = series[end_index][0] if end_index < len(series) else None
                    rules.append(
                        self._rule(
                            provider=provider,
                            model_id=model_id,
                            condition=condition,
                            leaf=leaf,
                            value=value,
                            start=start,
                            end=end,
                        )
                    )
                index = end_index
        return rules

    def _rule(
        self,
        *,
        provider: str,
        model_id: str,
        condition: Conditions,
        leaf: str,
        value: _LeafPrice,
        start: datetime,
        end: datetime | None,
    ) -> PriceRule:
        when_key = "+".join(f"{k}.{v}" for k, v in sorted(condition)) or "std"
        stamp = start.strftime("%Y%m%d")
        return PriceRule(
            rule_id=_safe_id(f"gp:{provider}:{model_id}:{leaf}:{when_key}:{stamp}"),
            provider=provider,
            model=model_id,
            dimension=leaf,
            when=condition,
            unit_block=value.unit.per,
            nano_per_block=value.price.base * NANOS_PER_USD,
            tiers=tuple(Tier(start_, price * NANOS_PER_USD) for start_, price in value.price.tiers),
            tier_basis=("input.",) if value.price.tiers else (),
            effective=EffectivePeriod(start, end),
            provenance=Provenance(
                source_id=self.source_id,
                verification=VerificationStatus.UPSTREAM_UNVERIFIED,
                effective_basis=EffectiveBasis.UPSTREAM_DECLARED
                if value.dated
                else EffectiveBasis.FIRST_OBSERVED,
                note=self._note(leaf, value.unit),
            ),
        )

    def _note(self, leaf: str, unit: "_Unit") -> str:
        """Which upstream key priced the leaf, and whether that was an ancestor fallback.

        A fallback is recorded when upstream defines a more specific key for this leaf (e.g.
        ``input_audio_mtok`` for ``input.audio``) that the model does not list, so the generic
        price was used (upstream semantics, but a candidate under-pricing worth auditing).
        """
        facets = next(spec.facets for spec in self.leaves if spec.name == leaf)
        # Text is the default modality: "input_text_mtok" refines "input_mtok" without changing
        # the price class, so only refinements by another facet (audio, reasoning, cache TTL...)
        # count as a fallback.
        specific = sorted(
            u.price_key
            for u in self.units.values()
            if u.facets <= facets
            and unit.facets < u.facets
            and _DEFAULT_MODALITY not in u.facets - unit.facets
        )
        if not specific:
            return f"from {unit.price_key}"
        return f"from {unit.price_key} (inherited; model lists no {', '.join(specific)})"


def _same(first: _LeafPrice | None, second: _LeafPrice | None) -> bool:
    if first is None or second is None:
        return False
    return (first.price, first.unit.per) == (second.price, second.unit.per)


def _ambiguous_names(importer: _GenaiImporter, models: Iterable[ModelEntry]) -> None:
    owners: dict[tuple[str, str, str], set[str]] = {}
    for entry in models:
        for alias in entry.aliases | {entry.model}:
            owners.setdefault((entry.provider, "name", alias), set()).add(entry.model)
        for prefix in entry.prefixes:
            owners.setdefault((entry.provider, "prefix", prefix), set()).add(entry.model)
    for (provider, kind, name), models_ in sorted(owners.items()):
        if len(models_) > 1:
            importer.issue(
                IssueCode.AMBIGUOUS_MODEL_NAME,
                provider,
                ",".join(sorted(models_)),
                f"{kind} {name!r} is claimed by several models; resolution refuses it",
            )


def import_genai_prices(
    raw: bytes | str,
    *,
    source: SourceRef,
    catalog_id: str,
    version: str,
    providers: Mapping[str, str] = SUPPORTED_PROVIDERS,
    dimensions: Mapping[str, frozenset[str]] = PROVIDER_DIMENSIONS,
) -> ImportResult:
    """Translate genai-prices v3 ``data.json`` into a UsageGate builtin catalog.

    ``providers`` maps upstream ids to UsageGate ids; ``dimensions`` lists, per UsageGate
    provider, the leaves its usage adapter can produce (only those are priced).

    Numbers are decoded as Decimal (never binary floats). Every translation that is not exact
    is reported in the returned :class:`ImportReport`; nothing is silently approximated.
    """
    if source.upstream_published_at is None:
        raise ImportFormatError("source.upstream_published_at (pinned commit date) is required")
    try:
        data = json.loads(raw, parse_float=Decimal, parse_constant=reject_constant)
    except json.JSONDecodeError as error:
        raise ImportFormatError(f"invalid JSON: {error}") from error
    if not isinstance(data, Mapping) or set(data) != {"units", "providers"}:
        raise ImportFormatError("expected the v3 shape {units, providers}")
    importer = _GenaiImporter(
        _units(data["units"]), source.upstream_published_at, source.source_id, dimensions
    )
    if not isinstance(data["providers"], list):
        raise ImportFormatError("'providers' must be a list")

    models: list[ModelEntry] = []
    rules: list[PriceRule] = []
    counts: dict[str, int] = {}
    for upstream in data["providers"]:
        if not isinstance(upstream, Mapping) or upstream.get("id") not in providers:
            continue
        provider = providers[str(upstream["id"])]
        importer.use_provider(provider)
        raw_models = upstream.get("models")
        if not isinstance(raw_models, list):
            raise ImportFormatError(f"{provider}: models must be a list")
        for raw_model in raw_models:
            if not isinstance(raw_model, Mapping):
                raise ImportFormatError(f"{provider}: model must be an object")
            entry = importer.model_entry(provider, raw_model)
            if entry is None:
                continue
            standard, variants = importer.entries(provider, raw_model)
            unmapped = importer.unmapped_keys(standard, variants)
            if unmapped:
                importer.issue(
                    IssueCode.UNSUPPORTED_PRICE_KEY,
                    provider,
                    entry.model,
                    f"no UsageGate dimension for {', '.join(unmapped)}",
                )
            model_rules = importer.rules(provider, entry.model, standard, variants)
            if not model_rules:
                importer.issue(
                    IssueCode.INVALID_VALUE, provider, entry.model, "no importable prices"
                )
                continue
            models.append(entry)
            rules += model_rules
            counts[provider] = counts.get(provider, 0) + 1
    _ambiguous_names(importer, models)
    catalog = PriceCatalog(
        catalog_id=catalog_id,
        version=version,
        layer=CatalogLayer.BUILTIN,
        published_at=source.upstream_published_at,
        sources=(source,),
        models=tuple(models),
        rules=tuple(rules),
    )
    report = ImportReport(
        source_id=source.source_id,
        revision=source.revision,
        models_imported=tuple(sorted(counts.items())),
        rules=len(rules),
        issues=tuple(sorted(importer.issues)),
    )
    return ImportResult(catalog, report)
