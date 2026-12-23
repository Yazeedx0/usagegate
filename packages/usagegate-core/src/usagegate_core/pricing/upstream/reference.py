from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction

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
)
from usagegate_core.pricing.upstream.report import (
    ImportIssue,
    ImportReport,
    ImportResult,
    IssueCode,
)

Resolver = Callable[[str, str], str | None]


def _only_family(family: str) -> Callable[[PriceRule], bool]:
    """Rules that are unconditional or conditioned only on attribute ``family``."""

    def keep(rule: PriceRule) -> bool:
        return all(key == family for key, _ in rule.when)

    return keep


"""(provider, upstream model name) → canonical primary-catalog model id, or None."""


@dataclass(frozen=True, slots=True)
class RefPrice:
    dimension: str
    usd_per_block: Fraction
    unit_block: int
    when: Conditions = frozenset()
    tiers: tuple[tuple[int, Fraction], ...] = ()


@dataclass
class ReferenceBuilder:
    """Assembles a cross-validation catalog keyed by the PRIMARY catalog's model ids.

    Reference sources have no price history: every price is effective from the upstream
    revision date (``first_observed``). Reference catalogs are only compared, never used
    to price charges.
    """

    source: SourceRef
    resolve: Resolver
    issues: list[ImportIssue] = field(default_factory=list)
    _prices: dict[tuple[str, str], tuple[str, list[RefPrice]]] = field(default_factory=dict)

    def issue(self, code: IssueCode, provider: str, model: str, detail: str) -> None:
        self.issues.append(ImportIssue(code, provider, model, detail))

    def add_model(self, provider: str, name: str, prices: list[RefPrice]) -> None:
        canonical = self.resolve(provider, name)
        if canonical is None:
            self.issue(
                IssueCode.UNMAPPED_MODEL,
                provider,
                name,
                "no primary-catalog model resolves this name",
            )
            return
        key = (provider, canonical)
        if key in self._prices:
            first_name, first_prices = self._prices[key]
            if sorted(first_prices, key=repr) != sorted(prices, key=repr):
                self.issue(
                    IssueCode.DUPLICATE_MODEL,
                    provider,
                    canonical,
                    f"{name!r} and {first_name!r} resolve here with different prices; "
                    f"kept {first_name!r}",
                )
            return
        self._prices[key] = (name, prices)

    def build(self, catalog_id: str, version: str) -> ImportResult:
        published = self.source.upstream_published_at or self.source.retrieved_at
        rules_by_model: dict[tuple[str, str], list[PriceRule]] = {}
        for (provider, model), (_name, prices) in sorted(self._prices.items()):
            seen: set[tuple[str, Conditions]] = set()
            for price in prices:
                if (price.dimension, price.when) in seen:
                    continue
                seen.add((price.dimension, price.when))
                when_key = "+".join(f"{k}.{v}" for k, v in sorted(price.when)) or "std"
                rules_by_model.setdefault((provider, model), []).append(
                    PriceRule(
                        rule_id=f"{self.source.source_id}:{provider}:{model}:{price.dimension}:{when_key}",
                        provider=provider,
                        model=model,
                        dimension=price.dimension,
                        when=price.when,
                        unit_block=price.unit_block,
                        nano_per_block=price.usd_per_block * NANOS_PER_USD,
                        tiers=tuple(Tier(a, p * NANOS_PER_USD) for a, p in price.tiers),
                        tier_basis=("input.",) if price.tiers else (),
                        effective=EffectivePeriod(published),
                        provenance=Provenance(
                            source_id=self.source.source_id,
                            verification=VerificationStatus.UPSTREAM_UNVERIFIED,
                            effective_basis=EffectiveBasis.FIRST_OBSERVED,
                        ),
                    )
                )
        all_rules = [r for rules in rules_by_model.values() for r in rules]
        families = sorted({key for r in all_rules for key, _ in r.when})

        def catalog(suffix: str, keep: Callable[[PriceRule], bool]) -> PriceCatalog:
            rules = tuple(r for r in all_rules if keep(r))
            models = sorted({(r.provider, r.model) for r in rules})
            return PriceCatalog(
                catalog_id=f"{catalog_id}{suffix}",
                version=version,
                layer=CatalogLayer.BUILTIN,
                published_at=published,
                sources=(self.source,),
                models=tuple(ModelEntry(provider=p, model=m) for p, m in models),
                rules=rules,
            )

        base = catalog("", lambda r: not r.when)
        partitions = tuple(catalog(f":{family}", _only_family(family)) for family in families)
        counts: dict[str, int] = {}
        for provider, _model in rules_by_model:
            counts[provider] = counts.get(provider, 0) + 1
        report = ImportReport(
            source_id=self.source.source_id,
            revision=self.source.revision,
            models_imported=tuple(sorted(counts.items())),
            rules=len(all_rules),
            issues=tuple(sorted(self.issues)),
        )
        return ImportResult(base, report, partitions)
