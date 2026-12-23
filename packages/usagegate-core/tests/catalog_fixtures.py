from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from fractions import Fraction

from usagegate_core.money import NANOS_PER_USD, parse_decimal
from usagegate_core.pricing import (
    CatalogLayer,
    EffectiveBasis,
    EffectivePeriod,
    ModelEntry,
    Multiplier,
    PriceCatalog,
    PriceRule,
    Provenance,
    SourceRef,
    Tier,
    VerificationStatus,
    conditions,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
T1 = datetime(2026, 7, 1, tzinfo=UTC)
T2 = datetime(2027, 1, 1, tzinfo=UTC)

SYNTHETIC = SourceRef(
    source_id="synthetic",
    name="Synthetic test prices",
    uri="urn:usagegate:test-fixtures",
    revision="fixture-1",
    license="Apache-2.0",
    retrieved_at=T0,
)
CONTRACT = SourceRef(
    source_id="contract",
    name="Organization agreement",
    uri="urn:usagegate:org:acme:contract",
    revision="2026-01",
    license="proprietary",
    retrieved_at=T0,
)


def nano(usd_per_block: str) -> Fraction:
    return parse_decimal(usd_per_block) * NANOS_PER_USD


def provenance(*, organization: bool = False) -> Provenance:
    if organization:
        return Provenance(
            source_id="contract",
            verification=VerificationStatus.ORGANIZATION_OVERRIDE,
            effective_basis=EffectiveBasis.CONTRACTUAL,
        )
    return Provenance(
        source_id="synthetic",
        verification=VerificationStatus.UPSTREAM_UNVERIFIED,
        effective_basis=EffectiveBasis.UPSTREAM_DECLARED,
    )


def rule(
    rule_id: str,
    dimension: str,
    usd_per_block: str,
    *,
    provider: str = "acme-ai",
    model: str = "m1",
    unit_block: int = 1_000_000,
    start: datetime = T0,
    end: datetime | None = None,
    when: Mapping[str, str] | None = None,
    tiers: Iterable[tuple[int, str]] = (),
    tier_basis: tuple[str, ...] = (),
    organization: bool = False,
) -> PriceRule:
    return PriceRule(
        rule_id=rule_id,
        provider=provider,
        model=model,
        dimension=dimension,
        unit_block=unit_block,
        nano_per_block=nano(usd_per_block),
        effective=EffectivePeriod(start, end),
        provenance=provenance(organization=organization),
        when=conditions(when),
        tiers=tuple(Tier(above, nano(price)) for above, price in tiers),
        tier_basis=tier_basis,
    )


def multiplier(
    multiplier_id: str,
    name: str,
    factor: str,
    *,
    provider: str = "acme-ai",
    model: str | None = None,
    applies_to: tuple[str, ...] = ("input.", "output."),
    when: Mapping[str, str] | None = None,
    start: datetime = T0,
    end: datetime | None = None,
    organization: bool = False,
) -> Multiplier:
    return Multiplier(
        multiplier_id=multiplier_id,
        name=name,
        provider=provider,
        model=model,
        factor=parse_decimal(factor),
        applies_to=applies_to,
        effective=EffectivePeriod(start, end),
        provenance=provenance(organization=organization),
        when=conditions(when),
    )


def catalog(
    rules: Iterable[PriceRule],
    multipliers: Iterable[Multiplier] = (),
    *,
    models: Iterable[ModelEntry] | None = None,
    organization: str | None = None,
    catalog_id: str | None = None,
    version: str = "1",
) -> PriceCatalog:
    rules = tuple(rules)
    if models is None:
        models = [
            ModelEntry(provider=p, model=m)
            for p, m in sorted({(r.provider, r.model) for r in rules})
        ]
    return PriceCatalog(
        catalog_id=catalog_id or (f"org-{organization}" if organization else "builtin-test"),
        version=version,
        layer=CatalogLayer.ORGANIZATION if organization else CatalogLayer.BUILTIN,
        organization_id=organization,
        published_at=T0,
        sources=(CONTRACT,) if organization else (SYNTHETIC,),
        models=tuple(models),
        rules=rules,
        multipliers=tuple(multipliers),
    )
