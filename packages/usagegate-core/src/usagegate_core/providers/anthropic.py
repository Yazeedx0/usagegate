from collections.abc import Mapping
from typing import Final

from usagegate_core.providers.adapter import UsageAdapter
from usagegate_core.providers.payload import (
    Payload,
    child,
    count,
    items,
    read,
    read_text,
    required_count,
    text,
)
from usagegate_core.report import UnreadableUsageError, merge
from usagegate_core.usage import InconsistentUsageError, LeafBuilder

PROVIDER: Final = "anthropic"
API_MESSAGES: Final = "messages"

MESSAGES_DIMENSIONS: Final = (
    "input.text",
    "input.cache_read.text",
    "input.cache_write.text",
    "input.cache_write_5m.text",
    "input.cache_write_1h.text",
    "output.text",
    "output.reasoning",
    "tool.web_search.calls",
    "tool.web_fetch.calls",
)
_KNOWN_ITERATIONS: Final = frozenset({"message", "compaction"})
_CACHE_ABSENT: Final = "cache counters not reported: treated as no cache activity"


def _attributes(usage: Payload) -> dict[str, str]:
    """Executed attributes exactly as reported (pricing semantics live in the registry).

    Neutral values such as ``standard`` are kept: their absence would leave the executed tier
    unknown, and an ``auto`` request may have been served at priority.
    """
    attributes: dict[str, str] = {}
    tier = text(usage, "service_tier")
    if tier:
        attributes["service_tier"] = tier
        if tier == "batch":
            attributes["processing"] = "batch"
    for key in ("speed", "inference_geo"):
        value = text(usage, key)
        if value:
            attributes[key] = value
    return attributes


def _iterations(usage: Payload) -> dict[str, list[Payload]]:
    """Usage of the model calls behind one answer, by type. The counters of the answer are the sum
    of all of them but ``compaction``, which is billed as well and only reported here."""
    found: dict[str, list[Payload]] = {}
    for entry in items(usage, "iterations", "iterations"):
        found.setdefault(text(entry, "type") or "unrecognized", []).append(entry)
    return found


def _leaves(usage: Payload) -> LeafBuilder:
    leaves = LeafBuilder()
    for call in (usage, *_iterations(usage).get("compaction", ())):
        _add_tokens(leaves, call)
    tools = child(usage, "server_tool_use", "server_tool_use") or {}
    leaves.add(
        "tool.web_search.calls", count(tools, "web_search_requests", "web_search_requests") or 0
    )
    leaves.add(
        "tool.web_fetch.calls", count(tools, "web_fetch_requests", "web_fetch_requests") or 0
    )
    return leaves


def _add_tokens(leaves: LeafBuilder, usage: Payload) -> None:
    """Anthropic's three input counters are EXCLUSIVE (total input = their sum)."""
    leaves.add("input.text", required_count(usage, "input_tokens", "input_tokens"))
    cache_read = count(usage, "cache_read_input_tokens", "cache_read_input_tokens")
    creation = count(usage, "cache_creation_input_tokens", "cache_creation_input_tokens")
    if (cache_read is None or creation is None) and _CACHE_ABSENT not in leaves.notes:
        leaves.notes.append(_CACHE_ABSENT)
    leaves.add("input.cache_read.text", cache_read or 0)

    split = child(usage, "cache_creation", "cache_creation")
    if split is None:
        # Retention not reported: priced by the catalog's generic cache-write rule.
        leaves.add("input.cache_write.text", creation or 0)
    else:
        by_ttl = {
            "input.cache_write_5m.text": count(
                split, "ephemeral_5m_input_tokens", "ephemeral_5m_input_tokens"
            )
            or 0,
            "input.cache_write_1h.text": count(
                split, "ephemeral_1h_input_tokens", "ephemeral_1h_input_tokens"
            )
            or 0,
        }
        if leaves.remainder("cache_creation_input_tokens", creation or 0, by_ttl) != 0:
            raise InconsistentUsageError(
                "cache_creation TTL split does not sum to cache_creation_input_tokens"
            )
        for dimension, quantity in by_ttl.items():
            leaves.add(dimension, quantity)

    # output_tokens is the inclusive billing total; thinking tokens are a documented subset.
    output = required_count(usage, "output_tokens", "output_tokens")
    details = child(usage, "output_tokens_details", "output_tokens_details") or {}
    thinking = count(details, "thinking_tokens", "thinking_tokens") or 0
    leaves.add("output.text", leaves.remainder("output_tokens", output, {"thinking": thinking}))
    leaves.add("output.reasoning", thinking)


class Messages(UsageAdapter):
    """``message_start`` holds the input and cache counters and a first output count. Every
    ``message_delta`` holds **cumulative** counters, so a field replaces its earlier value and is
    never added. ``message_stop`` makes the merged usage final, if a ``message_delta`` reported
    totals: the output counter of ``message_start`` is only its state at the start."""

    PROTOCOL = PROVIDER
    API = API_MESSAGES
    DIMENSIONS = MESSAGES_DIMENSIONS

    def __init__(self, *, provider: str = "", ignored: frozenset[str] = frozenset()) -> None:
        super().__init__(provider=provider, ignored=ignored)
        self._started = False

    def _read(self, response: object) -> None:
        self._name_model(response, "model")
        self._snapshot(read(response, "usage"))

    def _consume(self, event: object) -> None:
        kind = read_text(event, "type")
        if kind == "message_start" and not self._started:
            self._started = True
            message = read(event, "message")
            self._name_model(message, "model")
            self._merge(read(message, "usage"))
        elif kind == "message_delta" and not self._ended:
            self._totals = self._merge(read(event, "usage")) or self._totals
        elif kind == "message_stop":
            self._ended = True
        elif kind == "error":
            self._errored = True

    def _merge(self, usage: object) -> bool:
        before = self._usage
        if not self._snapshot(usage):
            return False
        try:
            self._usage = merge(before or {}, self._usage or {})
        except UnreadableUsageError:
            self._usage = before
            self._unreadable += 1
            return False
        return True

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        del items
        return _leaves(usage)

    @classmethod
    def unrecognized(
        cls, usage: Payload, items: Mapping[str, int], ignored: frozenset[str]
    ) -> tuple[str, ...]:
        """Calls of other models (an advisor, a fallback) have prices of their own."""
        del items, ignored
        return tuple(f"iterations.{t}" for t in _iterations(usage) if t not in _KNOWN_ITERATIONS)

    @classmethod
    def attributes(cls, usage: Payload, service_tier: str | None) -> dict[str, str]:
        del service_tier
        return _attributes(usage)
