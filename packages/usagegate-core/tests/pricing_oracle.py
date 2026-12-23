from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import gcd
from typing import Any

Ratio = tuple[int, int]
NANOS_PER_USD = 10**9


def ratio(numerator: int, denominator: int = 1) -> Ratio:
    if denominator == 0:
        raise ZeroDivisionError
    if denominator < 0:
        numerator, denominator = -numerator, -denominator
    common = gcd(numerator, denominator) or 1
    return numerator // common, denominator // common


def add(a: Ratio, b: Ratio) -> Ratio:
    return ratio(a[0] * b[1] + b[0] * a[1], a[1] * b[1])


def mul(a: Ratio, b: Ratio) -> Ratio:
    return ratio(a[0] * b[0], a[1] * b[1])


def less(a: Ratio, b: Ratio) -> bool:
    return a[0] * b[1] < b[0] * a[1]


def parse_decimal(text: str) -> Ratio:
    """Hand-rolled decimal literal parser: [sign] digits [. digits] [e [sign] digits]."""
    body = text.strip().lower()
    sign = -1 if body.startswith("-") else 1
    body = body.lstrip("+-")
    exponent = 0
    if "e" in body:
        body, exponent_text = body.split("e")
        exponent = int(exponent_text)
    whole, _, fraction = body.partition(".")
    digits = int((whole or "0") + (fraction or "0"))
    scale = len(fraction or "0") - exponent
    if scale >= 0:
        return ratio(sign * digits, 10**scale)
    return ratio(sign * digits * 10 ** (-scale))


def round_half_even(value: Ratio) -> int:
    numerator, denominator = value
    magnitude = abs(numerator)
    truncated = magnitude // denominator
    remainder = magnitude - truncated * denominator
    if remainder * 2 > denominator or (remainder * 2 == denominator and truncated % 2 == 1):
        truncated += 1
    return truncated if numerator >= 0 else -truncated


def round_up(value: Ratio) -> int:
    numerator, denominator = value
    truncated = abs(numerator) // denominator
    if numerator >= 0:
        return truncated + (1 if truncated * denominator != numerator else 0)
    return -truncated


# --------------------------------------------------------------------------- pricing


@dataclass(frozen=True)
class OracleResult:
    outcome: str
    """``"ok"``, ``"missing"``, or ``"unknown_model"``."""
    total: Ratio = (0, 1)
    lines: tuple[tuple[str, str, Ratio], ...] = ()
    missing: tuple[str, ...] = ()


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _effective(item: Mapping[str, Any], at: datetime) -> bool:
    start = _time(item["effective"]["start"])
    end = item["effective"]["end"]
    return start <= at and (end is None or at < _time(end))


def _in_scope(dimension: str, prefixes: Sequence[str]) -> bool:
    for prefix in prefixes:
        if prefix.endswith("."):
            if dimension.startswith(prefix):
                return True
        elif dimension == prefix:
            return True
    return False


def _subset(small: Mapping[str, str], big: Mapping[str, str]) -> bool:
    return all(key in big and big[key] == value for key, value in small.items())


def _resolve(layers: Sequence[Mapping[str, Any]], provider: str, model: str) -> str | None:
    resolved = None
    for layer in layers:
        for entry in layer["models"]:
            if entry["provider"] == provider and (
                entry["model"] == model or model in entry["aliases"]
            ):
                resolved = entry["model"]
    return resolved


def _choose(
    layers: Sequence[Mapping[str, Any]],
    key: tuple[str, str, str],
    at: datetime,
    attributes: Mapping[str, str],
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """First layer with any effective rule for the key owns it; most conditions wins.

    Returns (rule, owning layer)."""
    provider, model, dimension = key
    for layer in layers:
        effective = [
            r
            for r in layer["rules"]
            if (r["provider"], r["model"], r["dimension"]) == (provider, model, dimension)
            and _effective(r, at)
        ]
        if effective:
            matching = [r for r in effective if _subset(r["when"], attributes)]
            return max(matching, key=lambda r: len(r["when"]), default=None), layer
    return None, None


def _covered(
    layer: Mapping[str, Any], provider: str, model: str, at: datetime
) -> set[tuple[str, str]]:
    """Attribute values the owning layer prices for this model (any dimension)."""
    return {
        (k, v)
        for r in layer["rules"]
        if (r["provider"], r["model"]) == (provider, model) and _effective(r, at)
        for k, v in r["when"].items()
    }


def _unit_price(rule: Mapping[str, Any], quantities: Mapping[str, int]) -> Ratio:
    basis = sum(q for d, q in quantities.items() if _in_scope(d, rule["tier_basis"]))
    unit_price = parse_decimal(rule["usd_per_block"])
    for tier in rule["tiers"]:
        if basis > tier["above"]:
            unit_price = parse_decimal(tier["usd_per_block"])
    return unit_price


def _factor(
    layers: Sequence[Mapping[str, Any]],
    key: tuple[str, str, str],
    at: datetime,
    attributes: Mapping[str, str],
    applied: set[tuple[str, str]] | None = None,
) -> Ratio:
    provider, model, dimension = key
    factor: Ratio = (1, 1)
    replaced: set[str] = set()
    for layer in layers:
        active = [
            m
            for m in layer["multipliers"]
            if m["provider"] == provider
            and m["model"] in (None, model)
            and _in_scope(dimension, m["applies_to"])
            and _effective(m, at)
        ]
        for m in active:
            if m["name"] not in replaced and _subset(m["when"], attributes):
                factor = mul(factor, parse_decimal(m["factor"]))
                if applied is not None:
                    applied.update(m["when"].items())
        replaced |= {m["name"] for m in active}
    return factor


def price(
    layers: Sequence[Mapping[str, Any]],
    *,
    provider: str,
    model: str,
    at: datetime,
    attributes: Mapping[str, str],
    quantities: Mapping[str, int],
    neutral: Callable[[str, str, str], bool] = lambda _key, _value, _dimension: False,
) -> OracleResult:
    """``layers`` are raw snapshot dicts, highest precedence first.

    An attribute value must be priced by the owning layer (a rule for the model) or by an
    applied multiplier, unless ``neutral(key, value, dimension)`` documents it as price-neutral.
    """
    resolved = _resolve(layers, provider, model)
    if resolved is None:
        return OracleResult("unknown_model")
    total: Ratio = (0, 1)
    lines: list[tuple[str, str, Ratio]] = []
    missing: list[str] = []
    for dimension in sorted(quantities):
        quantity = quantities[dimension]
        if quantity == 0:
            continue
        key = (provider, resolved, dimension)
        chosen, owner = _choose(layers, key, at, attributes)
        if chosen is None or owner is None:
            missing.append(dimension)
            continue
        applied: set[tuple[str, str]] = set()
        factor = _factor(layers, key, at, attributes, applied)
        covered = _covered(owner, provider, resolved, at) | applied
        if any(
            (k, v) not in covered and not neutral(k, v, dimension) for k, v in attributes.items()
        ):
            missing.append(dimension)
            continue
        line = mul(
            mul(ratio(quantity), mul(_unit_price(chosen, quantities), ratio(NANOS_PER_USD))),
            mul(factor, ratio(1, chosen["unit_block"])),
        )
        lines.append((dimension, chosen["rule_id"], line))
        total = add(total, line)
    if missing:
        return OracleResult("missing", missing=tuple(missing))
    return OracleResult("ok", total, tuple(lines))
