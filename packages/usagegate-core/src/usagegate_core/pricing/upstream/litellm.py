import json
from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from typing import Final

from usagegate_core.pricing.catalog import Conditions, SourceRef, conditions
from usagegate_core.pricing.upstream.reference import ReferenceBuilder, RefPrice, Resolver
from usagegate_core.pricing.upstream.report import ImportFormatError, ImportResult, IssueCode
from usagegate_core.pricing.upstream.values import exact_number, reject_constant

PROVIDERS: Final = {"openai": "openai", "anthropic": "anthropic", "gemini": "google"}
"""LiteLLM ``litellm_provider`` → UsageGate provider (other routes such as bedrock are skipped)."""

PER_MTOK: Final = 1_000_000
"""LiteLLM prices are USD per single token; UsageGate blocks are per 10⁶ tokens (exact)."""

_FIELDS: Final = {
    "input_cost_per_token": ("input.text",),
    "output_cost_per_token": ("output.text", "output.reasoning"),
    "output_cost_per_reasoning_token": ("output.reasoning",),
    "cache_read_input_token_cost": ("input.cache_read.text",),
    "cache_creation_input_token_cost": (
        "input.cache_write.text",
        "input.cache_write_5m.text",
        "input.cache_write_30m.text",
    ),
    "cache_creation_input_token_cost_above_1hr": ("input.cache_write_1h.text",),
    "input_cost_per_audio_token": ("input.audio",),
    "output_cost_per_audio_token": ("output.audio",),
}
_VARIANTS: Final[Mapping[str, Conditions]] = {
    "": frozenset(),
    "_batches": conditions({"processing": "batch"}),
    "_flex": conditions({"service_tier": "flex"}),
    "_priority": conditions({"service_tier": "priority"}),
}
_TIER_SUFFIX: Final = "_above_200k_tokens"
_TIER_THRESHOLD: Final = 200_000


def _prices(entry: Mapping[str, object]) -> list[RefPrice]:
    prices: list[RefPrice] = []
    # A more specific field (e.g. a reasoning price) must win over the generic one.
    for field_name in sorted(_FIELDS, key=lambda f: f != "output_cost_per_reasoning_token"):
        dims = _FIELDS[field_name]
        for suffix, when in _VARIANTS.items():
            value = entry.get(field_name + suffix)
            if value is None:
                continue
            per_token = exact_number(value, field_name + suffix)
            tier_value = entry.get(field_name + _TIER_SUFFIX) if not suffix else None
            tiers: tuple[tuple[int, Fraction], ...] = ()
            if tier_value is not None:
                tiers = (
                    (
                        _TIER_THRESHOLD,
                        exact_number(tier_value, field_name + _TIER_SUFFIX) * PER_MTOK,
                    ),
                )
            prices += [RefPrice(d, per_token * PER_MTOK, PER_MTOK, when, tiers) for d in dims]
    return prices


def import_litellm(raw: bytes | str, *, source: SourceRef, resolve: Resolver) -> ImportResult:
    """Reference catalog from LiteLLM ``model_prices_and_context_window.json`` (comparison only)."""
    try:
        data = json.loads(raw, parse_float=Decimal, parse_constant=reject_constant)
    except json.JSONDecodeError as error:
        raise ImportFormatError(f"invalid JSON: {error}") from error
    if not isinstance(data, Mapping):
        raise ImportFormatError("expected an object of model entries")
    builder = ReferenceBuilder(source, resolve)
    for key in sorted(data):
        entry = data[key]
        if key == "sample_spec" or not isinstance(entry, Mapping):
            continue
        provider = PROVIDERS.get(str(entry.get("litellm_provider")))
        if provider is None:
            continue
        name = key.removeprefix("gemini/") if provider == "google" else key
        try:
            prices = _prices(entry)
        except ImportFormatError as error:
            builder.issue(IssueCode.INVALID_VALUE, provider, name, str(error))
            continue
        if prices:
            builder.add_model(provider, name, prices)
    return builder.build("litellm-reference", source.revision)
