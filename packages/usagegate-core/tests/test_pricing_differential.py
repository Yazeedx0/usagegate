import itertools
import json
from datetime import UTC, datetime
from typing import Any

import pricing_oracle as oracle
import pytest
from hypothesis import event, given
from hypothesis import strategies as st

from usagegate_core.money import INT64_MAX, INT64_MIN, MoneyOverflowError
from usagegate_core.pricing import (
    BillableUsage,
    CatalogStack,
    MissingPriceError,
    PricingContext,
    UnknownModelError,
    loads_catalog,
)
from usagegate_core.pricing.attributes import (
    AttributeRegistry,
    AttributeSemantics,
    AttributeValueRule,
)

DIMENSIONS = ("input.uncached", "input.cache_read", "output.text", "tool.web_search.calls")
MODELS = ("m1", "m2")
CUTS = (
    *(datetime(2026, month, 1, tzinfo=UTC) for month in (1, 4, 7, 10)),
    datetime(2027, 1, 1, tzinfo=UTC),
)
VARIANTS: tuple[dict[str, str], ...] = (
    {},
    {"service_tier": "flex"},
    {"service_tier": "flex", "region": "eu"},
    {"service_tier": "priority"},
)
TIER_BASES = (["input."], ["input.", "output."], ["output.text"])


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


@st.composite
def decimal_text(draw: st.DrawFn, *, positive: bool = False) -> str:
    digits = draw(st.integers(min_value=1 if positive else 0, max_value=10**9))
    return f"{digits}e-{draw(st.integers(min_value=0, max_value=12))}"


@st.composite
def periods(draw: st.DrawFn) -> list[dict[str, str | None]]:
    cuts = sorted(draw(st.sets(st.sampled_from(CUTS), min_size=1, max_size=4)))
    open_ended = draw(st.booleans())
    bounds: list[datetime | None] = [*cuts, None] if open_ended else list(cuts)
    if len(bounds) < 2:
        bounds.append(None)
    return [
        {"start": iso(start), "end": iso(end) if end else None}
        for start, end in itertools.pairwise(bounds)
        if start is not None
    ]


def provenance(organization: bool) -> dict[str, Any]:
    return {
        "source_id": "contract" if organization else "synthetic",
        "verification": "organization_override" if organization else "upstream_unverified",
        "effective_basis": "contractual" if organization else "upstream_declared",
        "verified_against": None,
        "verified_at": None,
        "note": "",
    }


@st.composite
def layer(draw: st.DrawFn, *, organization: bool) -> dict[str, Any]:
    prefix = "org" if organization else "base"
    rules: list[dict[str, Any]] = []
    for model in MODELS:
        dimensions = draw(st.sets(st.sampled_from(DIMENSIONS), max_size=len(DIMENSIONS)))
        for dimension in sorted(dimensions):
            for p_index, period in enumerate(draw(periods())):
                variants = draw(st.sets(st.sampled_from(range(len(VARIANTS))), min_size=1))
                for v in sorted(variants):
                    tiered = draw(st.booleans())
                    thresholds = sorted(
                        draw(
                            st.sets(st.sampled_from([0, 10, 1_000, 10**6]), min_size=1, max_size=2)
                        )
                    )
                    rules.append(
                        {
                            "rule_id": f"{prefix}-{model}-{dimension}-{p_index}-{v}",
                            "provider": "acme-ai",
                            "model": model,
                            "dimension": dimension,
                            "when": VARIANTS[v],
                            "unit_block": draw(st.sampled_from([1, 1_000, 10**6, 3_600])),
                            "usd_per_block": draw(decimal_text()),
                            "tiers": (
                                [
                                    {"above": t, "usd_per_block": draw(decimal_text())}
                                    for t in thresholds
                                ]
                                if tiered
                                else []
                            ),
                            "tier_basis": draw(st.sampled_from(TIER_BASES)) if tiered else [],
                            "effective": period,
                            "provenance": provenance(organization),
                        }
                    )
    multipliers = []
    for name, when, applies in (
        ("batch", {"batch": "true"}, ["input.", "output."]),
        ("contract", {}, ["input."]),
    ):
        if draw(st.booleans()):
            multipliers.append(
                {
                    "multiplier_id": f"{prefix}-{name}",
                    "name": name,
                    "provider": "acme-ai",
                    "model": draw(st.sampled_from([None, *MODELS])),
                    "when": when,
                    "factor": draw(decimal_text(positive=True)),
                    "applies_to": applies,
                    "effective": draw(st.sampled_from(draw(periods()))),
                    "provenance": provenance(organization),
                }
            )
    return {
        "format": "usagegate.price-catalog/1",
        "catalog_id": f"{prefix}-catalog",
        "version": "1",
        "layer": "organization" if organization else "builtin",
        "organization_id": "acme" if organization else None,
        "currency": "USD",
        "published_at": "2026-01-01T00:00:00Z",
        "sources": [
            {
                "source_id": "contract" if organization else "synthetic",
                "name": "generated",
                "uri": "urn:test",
                "revision": "1",
                "license": "proprietary" if organization else "Apache-2.0",
                "retrieved_at": "2026-01-01T00:00:00Z",
                "upstream_published_at": None,
            }
        ],
        "models": [
            {
                "provider": "acme-ai",
                "model": m,
                "aliases": [f"{m}-latest"],
                "prefixes": [],
                "patterns": [],
                "context_window": None,
            }
            for m in MODELS
        ],
        "rules": rules,
        "multipliers": multipliers,
    }


requests = st.fixed_dictionaries(
    {
        "model": st.sampled_from(["m1", "m2", "m1-latest", "m9"]),
        # Exact period boundaries are sampled explicitly to exercise the half-open intervals.
        "at": st.sampled_from(CUTS)
        | st.datetimes(
            min_value=datetime(2025, 12, 1),  # noqa: DTZ001 - made aware via timezones=
            max_value=datetime(2027, 2, 1),  # noqa: DTZ001
            timezones=st.just(UTC),
        ),
        "attributes": st.fixed_dictionaries(
            {},
            optional={
                "service_tier": st.sampled_from(["flex", "priority", "standard"]),
                "region": st.sampled_from(["eu", "us"]),
                "batch": st.just("true"),
            },
        ),
        "quantities": st.dictionaries(
            st.sampled_from(DIMENSIONS), st.integers(min_value=0, max_value=10**13), max_size=4
        ),
    }
)


# Synthetic provider semantics (independent plain table for the oracle, and the same facts as an
# AttributeRegistry for production). "standard" is documented neutral; region=us only affects
# input prices; everything else must be priced explicitly.
_NEUTRAL: dict[tuple[str, str], tuple[str, ...] | None] = {
    ("service_tier", "standard"): None,  # neutral everywhere
    ("region", "us"): ("output.",),  # neutral on output dimensions only
}


def _oracle_neutral(key: str, value: str, dimension: str) -> bool:
    if (key, value) not in _NEUTRAL:
        return False
    scope = _NEUTRAL[(key, value)]
    return scope is None or any(dimension.startswith(p) for p in scope)


_P, _N = AttributeSemantics.PRICED, AttributeSemantics.NEUTRAL
REGISTRY = AttributeRegistry(
    values=(
        AttributeValueRule(
            provider="acme-ai", key="service_tier", value="standard", semantics=_N, evidence="t"
        ),
        *(
            AttributeValueRule(
                provider="acme-ai", key="service_tier", value=v, semantics=_P, evidence="t"
            )
            for v in ("flex", "priority")
        ),
        AttributeValueRule(
            provider="acme-ai", key="region", value="eu", semantics=_P, evidence="t"
        ),
        AttributeValueRule(
            provider="acme-ai",
            key="region",
            value="us",
            semantics=_N,
            dimensions=("output.",),
            elsewhere=_P,
            evidence="t",
        ),
        AttributeValueRule(
            provider="acme-ai", key="batch", value="true", semantics=_P, evidence="t"
        ),
    )
)


@given(
    builtin=layer(organization=False),
    organization=st.none() | layer(organization=True),
    request=requests,
)
@pytest.mark.invariant("M8")
@pytest.mark.invariant("U4")
def test_production_matches_independent_oracle(
    builtin: dict[str, Any], organization: dict[str, Any] | None, request: dict[str, Any]
) -> None:
    stack = CatalogStack(
        loads_catalog(json.dumps(builtin)),
        loads_catalog(json.dumps(organization)) if organization else None,
        REGISTRY,
    )
    layers = [organization, builtin] if organization else [builtin]
    expected = oracle.price(
        layers,
        provider="acme-ai",
        model=request["model"],
        at=request["at"],
        attributes=request["attributes"],
        quantities=request["quantities"],
        neutral=_oracle_neutral,
    )
    event(f"outcome: {expected.outcome}")
    event(f"organization layer: {organization is not None}")
    context = PricingContext.of("acme-ai", request["model"], request["at"], request["attributes"])
    usage = BillableUsage.of(request["quantities"])
    if expected.outcome == "unknown_model":
        with pytest.raises(UnknownModelError):
            stack.price(usage, context)
        return
    if expected.outcome == "missing":
        with pytest.raises(MissingPriceError) as raised:
            stack.price(usage, context)
        assert raised.value.dimensions == expected.missing
        return
    charge = stack.price(usage, context)
    total = charge.exact_total.value
    assert (total.numerator, total.denominator) == expected.total
    assert [
        (line.dimension, line.rule_id, (line.exact.value.numerator, line.exact.value.denominator))
        for line in charge.lines
    ] == list(expected.lines)
    settled = oracle.round_half_even(expected.total)
    held = oracle.round_up(expected.total)
    if INT64_MIN <= settled <= INT64_MAX:
        event("rounding: within int64")
        assert charge.settlement().rounded.nanos == settled
        assert charge.hold().nanos == held
        assert stack.reproduce(charge.record()).record() == charge.record()
    else:
        # The exact total is still exact; only the int64 rounding boundary must refuse it.
        event("rounding: int64 overflow")
        with pytest.raises(MoneyOverflowError):
            charge.settlement()
        with pytest.raises(MoneyOverflowError):
            charge.hold()
