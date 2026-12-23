from collections.abc import Mapping
from typing import Final

from usagegate_core.providers.adapter import UsageAdapter
from usagegate_core.providers.payload import (
    Payload,
    count,
    items,
    read,
    read_list,
    read_text,
    text,
)
from usagegate_core.usage import InconsistentUsageError, InvalidUsageError, LeafBuilder

PROVIDER: Final = "google"
API_GENERATE: Final = "generate_content"

GENERATE_DIMENSIONS: Final = (
    "input.text",
    "input.audio",
    "input.image",
    "input.video",
    "input.cache_read.text",
    "input.cache_read.audio",
    "input.cache_read.image",
    "input.cache_read.video",
    "input.tool.text",
    "input.tool.audio",
    "input.tool.image",
    "input.tool.video",
    "output.text",
    "output.audio",
    "output.image",
    "output.video",
    "output.reasoning",
)
# DOCUMENT (e.g. PDF) tokens are billed like image tokens [A: mirrors genai-prices' extractor;
# verify against Gemini pricing documentation in the E4 experiments].
_MODALITY: Final = {
    "TEXT": "text",
    "AUDIO": "audio",
    "IMAGE": "image",
    "DOCUMENT": "image",
    "VIDEO": "video",
}
# Vertex traffic_type, mapped onto the service tier vocabulary. Unknown values are kept
# (lower-cased) so that the pricing registry refuses them instead of pricing them as standard.
_TRAFFIC_TIER: Final = {
    "ON_DEMAND": "standard",
    "ON_DEMAND_PRIORITY": "priority",
    "ON_DEMAND_FLEX": "flex",
    "ON_DEMAND_OFFPEAK": "offpeak",
    "PROVISIONED_THROUGHPUT": "provisioned",
}
_UNSPECIFIED: Final = frozenset({"TRAFFIC_TYPE_UNSPECIFIED", "unspecified", "UNSPECIFIED"})


def _by_modality(usage: Payload, label: str, *names: str) -> dict[str, int] | None:
    entries = items(usage, label, *names)
    if not entries:
        return None
    totals: dict[str, int] = {}
    for entry in entries:
        raw = text(entry, "modality") or "MODALITY_UNSPECIFIED"
        modality = _MODALITY.get(raw)
        if modality is None:
            raise InvalidUsageError(f"{label}: unsupported modality {raw!r}")
        totals[modality] = totals.get(modality, 0) + (
            count(entry, f"{label}.{raw}", "token_count", "tokenCount") or 0
        )
    return totals


def _split(
    leaves: LeafBuilder, label: str, total: int, by_modality: dict[str, int] | None, prefix: str
) -> None:
    """Allocate ``total`` across modalities; the unlabelled residual counts as text."""
    breakdown = by_modality or {}
    residual = leaves.remainder(label, total, breakdown)
    for modality, quantity in breakdown.items():
        leaves.add(f"{prefix}{modality}", quantity)
    if residual:
        leaves.add(f"{prefix}text", residual)


def _leaves(usage: Payload) -> LeafBuilder:
    leaves = LeafBuilder()
    prompt = count(usage, "prompt_token_count", "prompt_token_count", "promptTokenCount") or 0
    cached = (
        count(
            usage,
            "cached_content_token_count",
            "cached_content_token_count",
            "cachedContentTokenCount",
        )
        or 0
    )
    candidates = (
        count(usage, "candidates_token_count", "candidates_token_count", "candidatesTokenCount")
        or 0
    )
    thoughts = (
        count(usage, "thoughts_token_count", "thoughts_token_count", "thoughtsTokenCount") or 0
    )
    tool_use = (
        count(
            usage,
            "tool_use_prompt_token_count",
            "tool_use_prompt_token_count",
            "toolUsePromptTokenCount",
        )
        or 0
    )

    prompt_modalities = _by_modality(
        usage, "prompt_tokens_details", "prompt_tokens_details", "promptTokensDetails"
    )
    cache_modalities = _by_modality(
        usage, "cache_tokens_details", "cache_tokens_details", "cacheTokensDetails"
    )
    if prompt_modalities is None and prompt:
        leaves.notes.append("prompt modality breakdown absent: unlabelled tokens counted as text")

    # prompt_token_count INCLUDES cached content: cached tokens are a subset of the prompt.
    leaves.remainder("prompt_token_count", prompt, {"cached": cached})
    _split(leaves, "cached_content_token_count", cached, cache_modalities, "input.cache_read.")
    uncached_by_modality: dict[str, int] | None = None
    if prompt_modalities is not None:
        uncached_by_modality = {
            modality: leaves.remainder(
                f"prompt_tokens_details[{modality}]",
                quantity,
                {"cached": (cache_modalities or {}).get(modality, 0)},
            )
            for modality, quantity in prompt_modalities.items()
        }
        if cache_modalities is None and cached:
            # Cached modality unknown: take cached tokens out of the text share.
            text_share = uncached_by_modality.get("text", 0)
            uncached_by_modality["text"] = leaves.remainder(
                "prompt text tokens", text_share, {"cached": cached}
            )
    _split(leaves, "prompt_token_count - cached", prompt - cached, uncached_by_modality, "input.")

    # Tool-use prompt tokens, candidates and thoughts are SEPARATE from the prompt count.
    tool_modalities = _by_modality(
        usage,
        "tool_use_prompt_tokens_details",
        "tool_use_prompt_tokens_details",
        "toolUsePromptTokensDetails",
    )
    _split(leaves, "tool_use_prompt_token_count", tool_use, tool_modalities, "input.tool.")
    out_modalities = _by_modality(
        usage, "candidates_tokens_details", "candidates_tokens_details", "candidatesTokensDetails"
    )
    _split(leaves, "candidates_token_count", candidates, out_modalities, "output.")
    leaves.add("output.reasoning", thoughts)
    return leaves


def _attributes(usage: Payload) -> dict[str, str]:
    """Executed service tier: ``usage_metadata.service_tier`` (Gemini API and Vertex), else the
    Vertex ``traffic_type``. "unspecified" is documented as standard (SDK ServiceTier enum)."""
    tier = text(usage, "service_tier", "serviceTier")
    traffic = text(usage, "traffic_type", "trafficType")
    from_tier = None
    if tier:
        from_tier = "standard" if tier in _UNSPECIFIED else tier.lower()
    from_traffic = None
    if traffic and traffic not in _UNSPECIFIED:
        from_traffic = _TRAFFIC_TIER.get(traffic, traffic.lower())
    if from_tier and from_traffic and from_tier != from_traffic:
        raise InconsistentUsageError(f"service_tier {tier!r} contradicts traffic_type {traffic!r}")
    executed = from_tier or from_traffic
    return {"service_tier": executed} if executed else {}


class GenerateContent(UsageAdapter):
    """Both spellings are read: snake_case of the SDK and camelCase of the REST API. Any chunk of
    a stream may hold usage, as a **cumulative snapshot**: the latest replaces earlier ones and is
    never added. It is final if it came with a finish reason or after one."""

    PROTOCOL = PROVIDER
    API = API_GENERATE
    DIMENSIONS = GENERATE_DIMENSIONS

    def _read(self, response: object) -> None:
        self._name_model(response, "model_version", "modelVersion")
        self._snapshot(read(response, "usage_metadata", "usageMetadata"))

    def _consume(self, event: object) -> None:
        self._name_model(event, "model_version", "modelVersion")
        for candidate in read_list(event, "candidates"):
            if read_text(candidate, "finish_reason", "finishReason"):
                self._ended = True
        if self._snapshot(read(event, "usage_metadata", "usageMetadata")):
            self._totals = self._ended

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        del items
        return _leaves(usage)

    @classmethod
    def attributes(cls, usage: Payload, service_tier: str | None) -> dict[str, str]:
        del service_tier
        return _attributes(usage)
