from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from fractions import Fraction
from typing import Any

# Independent port of genai-prices' own price calculation (test oracle for invariant P2).
#
# Ported from the pinned upstream source (packages/python/genai_prices/types.py:
# ``ModelPrice.calc_price``, ``calc_unit_price``; decompose.py: ``compute_leaf_values``) and the v3
# data semantics, NOT from UsageGate's importer:
#
# * usage counters are inclusive: a unit's count is the sum of every leaf it contains;
# * only priced units are decomposed: leaf(u) = count(u) − Σ leaf(priced strict descendants of u);
# * tiered prices pick the highest tier with total_input_tokens > start, for every tiered key;
# * standard prices: the LAST active entry; variants: per key, the FIRST active matching one;
# * an unpriced unit costs nothing upstream (UsageGate refuses instead; see the test).


Facets = frozenset[tuple[str, str]]


def _num(value: Any) -> Fraction:
    if isinstance(value, Decimal | int):
        return Fraction(value)
    return Fraction(str(value))


def _start(constraint: Mapping[str, Any] | None) -> datetime | None:
    if not constraint:
        return None
    return datetime.combine(date.fromisoformat(constraint["start_date"]), time(), UTC)


def merged_prices(
    model: Mapping[str, Any], at: datetime, attributes: Mapping[str, str]
) -> dict[str, Any]:
    prices = model["prices"]
    blocks = [{"prices": prices}] if isinstance(prices, Mapping) else prices
    active = [b for b in blocks if (s := _start(b.get("constraint"))) is None or s <= at]
    if not active:
        return {}
    merged = dict(active[-1]["prices"])
    supplied: set[str] = set()
    for variant in model.get("price_variants") or []:
        start = _start(variant.get("constraint"))
        matches = all(attributes.get(k) == v for k, v in variant["when"].items())
        if matches and (start is None or start <= at):
            for key, value in variant["prices"].items():
                if key not in supplied:
                    supplied.add(key)
                    merged[key] = value
    return merged


def active_variant_attributes(model: Mapping[str, Any], at: datetime) -> set[tuple[str, str]]:
    """Attribute values that upstream models with a variant active at ``at`` (matched or not)."""
    return {
        (k, v)
        for variant in model.get("price_variants") or []
        if (start := _start(variant.get("constraint"))) is None or start <= at
        for k, v in variant["when"].items()
    }


def cost_nano(
    units: Mapping[str, Mapping[str, Any]],
    model: Mapping[str, Any],
    at: datetime,
    attributes: Mapping[str, str],
    leaves: Mapping[Facets, int],
) -> Fraction:
    """Upstream cost (in nano-USD) of exclusive ``leaves`` keyed by their facet sets."""
    merged = merged_prices(model, at, attributes)
    by_key = {spec["price_key"]: (name, spec) for name, spec in units.items()}
    priced = []
    for key, value in merged.items():
        if key not in by_key:
            continue
        _, spec = by_key[key]
        facets = frozenset((str(k), str(v)) for k, v in spec["dimensions"].items())
        priced.append((facets, spec["per"], value))

    def inclusive(facets: Facets) -> int:
        return sum(q for leaf, q in leaves.items() if facets <= leaf)

    input_facets = frozenset({("family", "tokens"), ("direction", "input")})
    total_input = inclusive(input_facets)
    priced.sort(key=lambda p: -len(p[0]))
    leaf_values: dict[Facets, int] = {}
    for facets, _, _ in priced:
        descendants = sum(v for f, v in leaf_values.items() if facets < f)
        leaf_values[facets] = inclusive(facets) - descendants
    total = Fraction(0)
    for facets, per, value in priced:
        if isinstance(value, Mapping):
            price = _num(value["base"])
            for tier in sorted(value["tiers"], key=lambda t: t["start"]):
                if total_input > tier["start"]:
                    price = _num(tier["price"])
        else:
            price = _num(value)
        total += price * leaf_values[facets] / per
    return total * 1_000_000_000


def priced_ancestors(
    units: Mapping[str, Mapping[str, Any]], merged: Mapping[str, Any], leaf: Facets
) -> Sequence[str]:
    keys = {spec["price_key"]: spec for spec in units.values()}
    return [
        key
        for key in merged
        if key in keys
        and frozenset((str(k), str(v)) for k, v in keys[key]["dimensions"].items()) <= leaf
    ]
