from collections.abc import Mapping
from typing import ClassVar, Final

from usagegate_core.providers.adapter import UsageAdapter
from usagegate_core.providers.anthropic import Messages
from usagegate_core.providers.gemini import GenerateContent
from usagegate_core.providers.openai import ChatCompletions, Responses
from usagegate_core.providers.payload import Payload, child, count, text
from usagegate_core.usage import InconsistentUsageError, InvalidUsageError, LeafBuilder

PROTOCOL: Final = "ai-sdk"
COUNTERS: Final = "aiSdk"

# The Vercel AI SDK stands between the provider and the application. Its middleware reports the
# provider's usage object, which the AI SDK passes on, with the counters of the AI SDK itself under
# `aiSdk`. The provider's object tells more (retention of cache writes, tool calls, media), so it is
# preferred. Providers that pass on nothing, or an object of another API, are read from `aiSdk`.
# Only the middleware collects these reports; there is no Python side of it.


class _AiSdkAdapter(UsageAdapter):
    PROTOCOL = PROTOCOL
    BASE: ClassVar[type[UsageAdapter]]

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        return cls._provider_leaves(usage, items) or _counted(_counters(usage))

    @classmethod
    def attributes(cls, usage: Payload, service_tier: str | None) -> dict[str, str]:
        tier = text(usage, "service_tier", "serviceTier") or service_tier
        if tier:
            usage = {**usage, "service_tier": tier}
        return cls.BASE.attributes(usage, tier)

    @classmethod
    def unrecognized(
        cls, usage: Payload, items: Mapping[str, int], ignored: frozenset[str]
    ) -> tuple[str, ...]:
        counters = _counters(usage)
        totals = {side: _total(counters, side) for side in _SIDES}
        found = {side for side, total in totals.items() if total is None}
        own = cls._provider_leaves(usage, items)
        if own is None:
            # Only these two APIs report calls of provider tools in their usage or output.
            found |= set(items)
            if count(counters, "cachedInputTokens", "cachedInputTokens"):
                found.add("cachedInputTokens")  # inside or beside inputTokens, by provider
        else:
            found = {side for side in _SIDES if (totals[side] or 0) > _sum(own, side)}
            provider_usage = {k: v for k, v in usage.items() if k != COUNTERS}
            found |= set(cls.BASE.unrecognized(provider_usage, items, ignored))
            if cls.BASE not in (Responses, Messages):
                found |= set(items)
        return tuple(sorted(found))

    @classmethod
    def _provider_leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder | None:
        """From the provider's own usage object, if there is one that the API can have sent."""
        try:
            own = cls.BASE.leaves(usage, items)
        except InvalidUsageError:
            return None
        return own if any(_sum(own, side) for side in _SIDES) else None


_SIDES: Final = {"inputTokens": "input.", "outputTokens": "output."}


def _counters(usage: Payload) -> Payload:
    return child(usage, COUNTERS, COUNTERS) or {}


def _sum(leaves: LeafBuilder, side: str) -> int:
    return sum(q for d, q in leaves.quantities() if d.startswith(_SIDES[side]))


def _parts(counters: Payload, side: str) -> tuple[int | None, int | None, dict[str, int]]:
    """Total, plain part and special parts. AI SDK 6 and later nest them, before it was flat."""
    nested, details = counters.get(side), child(counters, side, f"{side[:-1]}Details") or {}
    own: Payload = nested if isinstance(nested, Mapping) else {}
    total = count(own, side, "total") if own is nested else count(counters, side, side)

    def part(name: str) -> int | None:
        return count({**details, **own}, f"{side}.{name}", name, f"{name}Tokens")

    if side == "inputTokens":
        special = {
            "input.cache_read.text": part("cacheRead") or 0,
            "input.cache_write.text": part("cacheWrite") or 0,
        }
        return total, part("noCache"), special
    reasoning = part("reasoning") or count(counters, "reasoningTokens", "reasoningTokens")
    return total, part("text"), {"output.reasoning": reasoning or 0}


def _total(counters: Payload, side: str) -> int | None:
    total, plain, special = _parts(counters, side)
    return total if total is not None or plain is None else plain + sum(special.values())


def _counted(counters: Payload) -> LeafBuilder:
    leaves = LeafBuilder()
    seen = False
    for side, prefix in _SIDES.items():
        total, plain, special = _parts(counters, side)
        if total is None:
            total = _total(counters, side)
        elif plain is not None and plain + sum(special.values()) != total:
            raise InconsistentUsageError(f"the parts of {side} do not sum to its total")
        seen = seen or total is not None or any(special.values())
        if total is not None:
            leaves.add(f"{prefix}text", leaves.remainder(side, total, special))
        for dimension, quantity in special.items():
            leaves.add(dimension, quantity)
    if not seen:
        raise InvalidUsageError("the AI SDK reported no counters")
    return leaves


class AiSdkChatCompletions(_AiSdkAdapter):
    BASE = ChatCompletions
    API = BASE.API
    DIMENSIONS = BASE.DIMENSIONS


class AiSdkResponses(_AiSdkAdapter):
    BASE = Responses
    API = BASE.API
    DIMENSIONS = BASE.DIMENSIONS


class AiSdkMessages(_AiSdkAdapter):
    BASE = Messages
    API = BASE.API
    DIMENSIONS = BASE.DIMENSIONS


class AiSdkGenerateContent(_AiSdkAdapter):
    BASE = GenerateContent
    API = BASE.API
    DIMENSIONS = BASE.DIMENSIONS
