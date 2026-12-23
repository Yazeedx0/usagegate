from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import product
from typing import Final, TypeVar

from usagegate_core.pricing.catalog import Conditions, dimension_in_scope


class AttributeSemantics(StrEnum):
    """What an attribute value means for the price of one billable dimension."""

    PRICED = "priced"
    """Changes the price: the catalog must price it explicitly (a rule or multiplier)."""
    NEUTRAL = "neutral"
    """Documented by the provider as standard pricing: may be priced by unconditioned rules."""
    UNSUPPORTED = "unsupported"
    """Billed outside per-request pricing (prepaid capacity); UsageGate never prices it."""
    UNKNOWN = "unknown"
    """No documented semantics. Treated like PRICED-and-missing: never priced at standard."""


class UnresolvedReason(StrEnum):
    """Why a dimension could not be priced. Carried by ``MissingPriceError`` for accounting."""

    NO_RULE = "no_rule"
    UNPRICED_ATTRIBUTE = "unpriced_attribute"
    UNSUPPORTED_ATTRIBUTE = "unsupported_attribute"
    UNKNOWN_ATTRIBUTE = "unknown_attribute"
    UNKNOWN_EXECUTION = "unknown_execution"
    """The executed value of a price-relevant attribute is neither reported nor implied."""


@dataclass(frozen=True, slots=True)
class Unresolved:
    reason: UnresolvedReason
    dimension: str | None = None
    """``None`` when the whole charge is affected (an unknown executed tier)."""
    attribute: tuple[str, str] | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class AttributeValueRule:
    """Documented pricing semantics of one attribute value for one provider."""

    provider: str
    key: str
    value: str
    semantics: AttributeSemantics
    models: tuple[str, ...] = ()
    """Canonical-model prefixes this rule is limited to; empty means every model."""
    dimensions: tuple[str, ...] = ()
    """Dimension scopes (``validate_dimension`` prefixes) where ``semantics`` holds; empty = all."""
    elsewhere: AttributeSemantics = AttributeSemantics.UNKNOWN
    """Semantics for dimensions outside ``dimensions``."""
    evidence: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionOutcomes:
    """Possible executed values of an attribute for one requested value.

    ``requested is None`` means the request did not set the parameter.
    """

    provider: str
    key: str
    requested: str | None
    outcomes: tuple[str, ...]
    models: tuple[str, ...] = ()
    evidence: str


def _model_match(prefixes: tuple[str, ...], model: str) -> int:
    """Specificity of a model-scoped entry: -1 no match, 0 unscoped, else prefix length."""
    if not prefixes:
        return 0
    return max((len(p) for p in prefixes if model.startswith(p)), default=-1)


_Entry = TypeVar("_Entry", AttributeValueRule, ExecutionOutcomes)


def _most_specific(entries: Iterable[_Entry], model: str) -> _Entry | None:
    ranked = [(score, e) for e in entries if (score := _model_match(e.models, model)) >= 0]
    if not ranked:
        return None
    best = max(score for score, _ in ranked)
    winners = [e for score, e in ranked if score == best]
    if len(winners) > 1:
        raise ValueError(f"ambiguous attribute registry entries: {winners}")
    return winners[0]


@dataclass(frozen=True, slots=True)
class AttributeRegistry:
    """Provider-aware semantics of price-relevant attributes (requested and executed).

    Absence of an entry means UNKNOWN: an unmatched attribute is never priced at standard.
    """

    values: tuple[AttributeValueRule, ...] = ()
    outcomes: tuple[ExecutionOutcomes, ...] = ()
    _values: Mapping[tuple[str, str, str], tuple[AttributeValueRule, ...]] = field(
        init=False, repr=False, compare=False
    )
    _outcomes: Mapping[tuple[str, str, str | None], tuple[ExecutionOutcomes, ...]] = field(
        init=False, repr=False, compare=False
    )
    _keys: Mapping[str, frozenset[str]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        values: dict[tuple[str, str, str], list[AttributeValueRule]] = {}
        for rule in self.values:
            values.setdefault((rule.provider, rule.key, rule.value), []).append(rule)
        outcomes: dict[tuple[str, str, str | None], list[ExecutionOutcomes]] = {}
        keys: dict[str, set[str]] = {}
        for entry in self.outcomes:
            if not entry.outcomes or len(set(entry.outcomes)) != len(entry.outcomes):
                raise ValueError(f"outcomes must be non-empty and unique: {entry}")
            outcomes.setdefault((entry.provider, entry.key, entry.requested), []).append(entry)
            keys.setdefault(entry.provider, set()).add(entry.key)
        scope_groups: list[list[tuple[str, ...]]] = [
            *([tuple(sorted(e.models)) for e in group] for group in values.values()),
            *([tuple(sorted(e.models)) for e in group] for group in outcomes.values()),
        ]
        for scopes in scope_groups:
            if len(scopes) != len(set(scopes)):
                raise ValueError(f"duplicate attribute registry entries for scopes {scopes}")
        object.__setattr__(self, "_values", {k: tuple(v) for k, v in values.items()})
        object.__setattr__(self, "_outcomes", {k: tuple(v) for k, v in outcomes.items()})
        object.__setattr__(self, "_keys", {k: frozenset(v) for k, v in keys.items()})

    def semantics(
        self, provider: str, model: str, attribute: tuple[str, str], dimension: str
    ) -> AttributeSemantics:
        key, value = attribute
        rule = _most_specific(self._values.get((provider, key, value), ()), model)
        if rule is None:
            return AttributeSemantics.UNKNOWN
        if not rule.dimensions or dimension_in_scope(dimension, rule.dimensions):
            return rule.semantics
        return rule.elsewhere

    def execution_keys(self, provider: str) -> frozenset[str]:
        """Attributes whose executed value must be known (reported or implied) to price."""
        return self._keys.get(provider, frozenset())

    def possible_outcomes(
        self, provider: str, model: str, key: str, requested: str | None
    ) -> tuple[str, ...] | None:
        """Executed values a request can lead to, or ``None`` if that is undocumented."""
        entry = _most_specific(self._outcomes.get((provider, key, requested), ()), model)
        return None if entry is None else entry.outcomes

    def resolve_executed(
        self, provider: str, model: str, *, requested: Conditions, executed: Conditions
    ) -> tuple[Conditions, tuple[Unresolved, ...]]:
        """Billing attributes for actual usage: executed evidence wins over the request.

        A price-relevant attribute without executed evidence is implied only when the request
        allows exactly one outcome; otherwise it is reported as unresolved.
        """
        reported = dict(executed)
        asked = dict(requested)
        effective = dict(executed)
        unresolved: list[Unresolved] = []
        for key in sorted(self.execution_keys(provider) | asked.keys()):
            if key in reported:
                continue
            options = self.possible_outcomes(provider, model, key, asked.get(key))
            if options is not None and len(options) == 1:
                effective[key] = options[0]
                continue
            detail = f"requested {key}={asked.get(key)!r}; executed value not reported, " + (
                "undocumented outcomes" if options is None else f"could be any of {options}"
            )
            unresolved.append(Unresolved(UnresolvedReason.UNKNOWN_EXECUTION, None, None, detail))
        return frozenset(effective.items()), tuple(unresolved)

    def outcome_options(
        self, provider: str, model: str, requested: Conditions
    ) -> tuple[tuple[Conditions, ...], tuple[str, ...]]:
        """Every combination of executed values a request can lead to (for upper bounds).

        Returns the options and the attributes whose outcomes are undocumented (coverage gaps).
        """
        asked = dict(requested)
        per_key: list[list[tuple[str, str]]] = []
        gaps: list[str] = []
        for key in sorted(self.execution_keys(provider) | asked.keys()):
            options = self.possible_outcomes(provider, model, key, asked.get(key))
            if options is None:
                gaps.append(f"{key}={asked.get(key)!r}")
                continue
            per_key.append([(key, value) for value in options])
        return tuple(frozenset(combo) for combo in product(*per_key)), tuple(gaps)


_P = AttributeSemantics.PRICED
_N = AttributeSemantics.NEUTRAL
_U = AttributeSemantics.UNSUPPORTED
_TOKENS: Final = ("input.", "output.")

_OPENAI_SDK: Final = "openai SDK 3.74.1 ChatCompletion.service_tier docstring"
_OPENAI_SCALE: Final = "OpenAI Scale Tier: prepaid capacity units, not per-request token prices"
_ANTHROPIC_TIERS: Final = "platform.claude.com/docs/en/api/service-tiers (2026-12-20)"
_ANTHROPIC_GEO: Final = "platform.claude.com/docs/en/manage-claude/data-residency (2026-12-20)"
_ANTHROPIC_FAST: Final = "platform.claude.com/docs/en/build-with-claude/fast-mode (2026-12-20)"
_GEMINI_SDK: Final = "google-genai 3.12.0 ServiceTier / TrafficType enums"
# Claude 4.6 and later accept inference_geo="us" (priced 1.1x on token dimensions).
_GEO_MODELS: Final = (
    "claude-opus-4-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-sonnet-4-6",
    "claude-sonnet-5",
    "claude-haiku-5-5",
    "claude-fable-5",
    "claude-mythos",
)


def _value(
    provider: str,
    key: str,
    value: str,
    semantics: AttributeSemantics,
    evidence: str,
    *,
    models: tuple[str, ...] = (),
    dimensions: tuple[str, ...] = (),
) -> AttributeValueRule:
    return AttributeValueRule(
        provider=provider,
        key=key,
        value=value,
        semantics=semantics,
        evidence=evidence,
        models=models,
        dimensions=dimensions,
    )


def _outcome(
    provider: str,
    key: str,
    requested: str | None,
    outcomes: tuple[str, ...],
    evidence: str,
    *,
    models: tuple[str, ...] = (),
) -> ExecutionOutcomes:
    return ExecutionOutcomes(
        provider=provider,
        key=key,
        requested=requested,
        outcomes=outcomes,
        models=models,
        evidence=evidence,
    )


BUILTIN_ATTRIBUTES: Final = AttributeRegistry(
    values=(
        # OpenAI: the response service_tier is the tier actually used (SDK docstring).
        _value("openai", "service_tier", "default", _N, _OPENAI_SDK),
        _value("openai", "service_tier", "priority", _P, _OPENAI_SDK),
        _value("openai", "service_tier", "flex", _P, _OPENAI_SDK),
        _value("openai", "service_tier", "fast", _P, _OPENAI_SDK),
        _value("openai", "service_tier", "ultrafast", _P, "genai-prices variant [A]"),
        _value("openai", "service_tier", "scale", _U, _OPENAI_SCALE),
        _value("openai", "processing", "batch", _P, "OpenAI Batch API pricing"),
        # Anthropic
        _value("anthropic", "service_tier", "standard", _N, _ANTHROPIC_TIERS),
        _value(
            "anthropic",
            "service_tier",
            "priority",
            _P,
            _ANTHROPIC_TIERS + ": commitment-based, no per-token price; needs an override",
        ),
        _value("anthropic", "processing", "batch", _P, "Anthropic Message Batches pricing"),
        # usage.service_tier="batch" is reported for batch requests; the batch price itself is
        # carried by processing=batch, so the tier value adds nothing on top.
        _value("anthropic", "service_tier", "batch", _N, _ANTHROPIC_TIERS),
        _value("anthropic", "speed", "standard", _N, _ANTHROPIC_FAST),
        _value("anthropic", "speed", "fast", _P, _ANTHROPIC_FAST),
        _value("anthropic", "inference_geo", "global", _N, _ANTHROPIC_GEO),
        # "us": 1.1x on input, output, cache writes and reads; server-tool fees undocumented.
        _value(
            "anthropic",
            "inference_geo",
            "us",
            _P,
            _ANTHROPIC_GEO,
            models=_GEO_MODELS,
            dimensions=_TOKENS,
        ),
        # Google Gemini (usage_metadata.service_tier; Vertex traffic_type maps onto it)
        _value("google", "service_tier", "standard", _N, _GEMINI_SDK),
        _value("google", "service_tier", "priority", _P, _GEMINI_SDK),
        _value("google", "service_tier", "flex", _P, _GEMINI_SDK),
        _value(
            "google", "service_tier", "provisioned", _U, _GEMINI_SDK + ": provisioned throughput"
        ),
        _value("google", "processing", "batch", _P, "Gemini Batch API pricing"),
    ),
    outcomes=(
        # OpenAI "auto"/unset: the project's configured tier, which may be any executable tier.
        _outcome(
            "openai", "service_tier", None, ("default", "flex", "priority", "scale"), _OPENAI_SDK
        ),
        _outcome(
            "openai", "service_tier", "auto", ("default", "flex", "priority", "scale"), _OPENAI_SDK
        ),
        _outcome("openai", "service_tier", "default", ("default",), _OPENAI_SDK),
        _outcome("openai", "service_tier", "flex", ("flex",), _OPENAI_SDK),
        # priority/fast may be served at default when priority capacity is exceeded.
        _outcome("openai", "service_tier", "priority", ("priority", "default"), _OPENAI_SDK),
        _outcome("openai", "service_tier", "fast", ("priority", "default"), _OPENAI_SDK),
        _outcome("openai", "service_tier", "scale", ("scale", "default"), _OPENAI_SDK),
        # Embeddings take no service_tier and are billed at standard prices.
        _outcome(
            "openai",
            "service_tier",
            None,
            ("default",),
            "OpenAI embeddings API reference",
            models=("text-embedding-",),
        ),
        # Anthropic
        _outcome("anthropic", "service_tier", None, ("standard", "priority"), _ANTHROPIC_TIERS),
        _outcome("anthropic", "service_tier", "auto", ("standard", "priority"), _ANTHROPIC_TIERS),
        _outcome("anthropic", "service_tier", "standard_only", ("standard",), _ANTHROPIC_TIERS),
        _outcome("anthropic", "speed", None, ("standard",), _ANTHROPIC_FAST),
        _outcome("anthropic", "speed", "standard", ("standard",), _ANTHROPIC_FAST),
        _outcome("anthropic", "speed", "fast", ("fast", "standard"), _ANTHROPIC_FAST + " [A]"),
        # The workspace default_inference_geo may be "us" on models that support it.
        _outcome("anthropic", "inference_geo", None, ("global",), _ANTHROPIC_GEO),
        _outcome(
            "anthropic", "inference_geo", None, ("global", "us"), _ANTHROPIC_GEO, models=_GEO_MODELS
        ),
        _outcome("anthropic", "inference_geo", "global", ("global",), _ANTHROPIC_GEO),
        _outcome("anthropic", "inference_geo", "us", ("us",), _ANTHROPIC_GEO, models=_GEO_MODELS),
        # Gemini: unset/"unspecified" is standard (SDK enum docstring).
        _outcome("google", "service_tier", None, ("standard",), _GEMINI_SDK),
        _outcome("google", "service_tier", "unspecified", ("standard",), _GEMINI_SDK),
        _outcome("google", "service_tier", "standard", ("standard",), _GEMINI_SDK),
        _outcome("google", "service_tier", "flex", ("flex", "standard"), _GEMINI_SDK + " [A]"),
        _outcome(
            "google", "service_tier", "priority", ("priority", "standard"), _GEMINI_SDK + " [A]"
        ),
    ),
)
"""UsageGate's documented attribute semantics. Entries marked [A] are conservative assumptions."""
