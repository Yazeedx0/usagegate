from collections import Counter
from collections.abc import Mapping
from typing import Final

from usagegate_core.providers.adapter import UsageAdapter
from usagegate_core.providers.payload import (
    Payload,
    child,
    count,
    is_object,
    read,
    read_list,
    read_text,
    required_count,
)
from usagegate_core.report import MAX_ITEM_TYPES, label, positive
from usagegate_core.usage import InconsistentUsageError, LeafBuilder

PROVIDER: Final = "openai"
API_CHAT: Final = "chat.completions"
API_RESPONSES: Final = "responses"
API_EMBEDDINGS: Final = "embeddings"

CHAT_DIMENSIONS: Final = (
    "input.text",
    "input.audio",
    "input.image",
    "input.cache_read.text",
    "input.cache_write.text",
    "output.text",
    "output.reasoning",
    "output.audio",
)
RESPONSES_DIMENSIONS: Final = (
    "input.text",
    "input.cache_read.text",
    "input.cache_write.text",
    "input.cache_write_30m.text",
    "input.cache_write_12h.text",
    "output.text",
    "output.reasoning",
    "tool.web_search.calls",
    "tool.file_search.calls",
    "tool.code_interpreter.sessions",
    "tool.image_generation.calls",
)

# Output items of the Responses API that bill per call.
_TOOL_ITEMS: Final = {
    "web_search_call": "tool.web_search.calls",
    "file_search_call": "tool.file_search.calls",
    "code_interpreter_call": "tool.code_interpreter.sessions",
    "image_generation_call": "tool.image_generation.calls",
}
# Calls that the application runs, or that cost nothing but their tokens. Any other kind of call
# may have a price of its own (hosted shells, tools that are newer than this list).
_TOKEN_ONLY_CALLS: Final = frozenset(
    {
        "function_call", "custom_tool_call", "computer_call", "local_shell_call",
        "apply_patch_call", "mcp_call", "tool_search_call",
    }
)  # fmt: skip
_DETAILS_ABSENT: Final = (
    "token detail breakdown absent: all tokens attributed to the parent counter"
)


def _with_reasoning(usage: Payload, total_in: int, total_out: int, reasoning: int) -> int:
    """Output tokens including reasoning. OpenAI counts reasoning inside the output counter, xAI
    beside it; only ``total_tokens`` tells the two apart."""
    outside = (count(usage, "total_tokens", "total_tokens") or 0) - total_in - total_out
    return total_out + reasoning if reasoning and outside == reasoning else total_out


def _chat_leaves(usage: Payload) -> LeafBuilder:
    leaves = LeafBuilder()
    prompt = required_count(usage, "prompt_tokens", "prompt_tokens")
    completion = required_count(usage, "completion_tokens", "completion_tokens")
    prompt_details = child(usage, "prompt_tokens_details", "prompt_tokens_details")
    completion_details = child(usage, "completion_tokens_details", "completion_tokens_details")
    if prompt_details is None or completion_details is None:
        leaves.notes.append(_DETAILS_ABSENT)

    # Cached reads, cache writes, audio and image tokens are subsets of prompt_tokens.
    nested_in = {
        "input.cache_read.text": count(prompt_details or {}, "cached_tokens", "cached_tokens") or 0,
        "input.cache_write.text": count(
            prompt_details or {}, "cache_write_tokens", "cache_write_tokens"
        )
        or 0,
        "input.audio": count(prompt_details or {}, "audio_tokens", "audio_tokens") or 0,
        "input.image": count(prompt_details or {}, "image_tokens", "image_tokens") or 0,
    }
    leaves.add("input.text", leaves.remainder("prompt_tokens", prompt, nested_in))
    for dimension, quantity in nested_in.items():
        leaves.add(dimension, quantity)

    # Reasoning and audio tokens are subsets of completion_tokens (billed as output).
    nested_out = {
        "output.reasoning": count(completion_details or {}, "reasoning_tokens", "reasoning_tokens")
        or 0,
        "output.audio": count(completion_details or {}, "audio_tokens", "audio_tokens") or 0,
    }
    completion = _with_reasoning(usage, prompt, completion, nested_out["output.reasoning"])
    leaves.add("output.text", leaves.remainder("completion_tokens", completion, nested_out))
    for dimension, quantity in nested_out.items():
        leaves.add(dimension, quantity)
    return leaves


def _responses_leaves(usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
    leaves = LeafBuilder()
    total_in = required_count(usage, "input_tokens", "input_tokens")
    total_out = required_count(usage, "output_tokens", "output_tokens")
    in_details = child(usage, "input_tokens_details", "input_tokens_details") or {}
    out_details = child(usage, "output_tokens_details", "output_tokens_details") or {}
    if not in_details or not out_details:
        leaves.notes.append(_DETAILS_ABSENT)

    cached = count(in_details, "cached_tokens", "cached_tokens") or 0
    written = count(in_details, "cache_write_tokens", "cache_write_tokens") or 0
    leaves.add(
        "input.text",
        leaves.remainder("input_tokens", total_in, {"cached": cached, "written": written}),
    )
    leaves.add("input.cache_read.text", cached)
    ttl = child(in_details, "cache_write_tokens_details", "cache_write_tokens_details")
    if ttl is None:
        leaves.add("input.cache_write.text", written)
    else:
        by_ttl = {
            "input.cache_write_30m.text": count(ttl, "ttl_30m_tokens", "ttl_30m_tokens") or 0,
            "input.cache_write_12h.text": count(ttl, "ttl_12h_tokens", "ttl_12h_tokens") or 0,
        }
        # Documented: the TTL split does not overlap and sums to cache_write_tokens.
        if leaves.remainder("cache_write_tokens", written, by_ttl) != 0:
            raise InconsistentUsageError("cache_write TTL split does not sum to cache_write_tokens")
        for dimension, quantity in by_ttl.items():
            leaves.add(dimension, quantity)

    reasoning = count(out_details, "reasoning_tokens", "reasoning_tokens") or 0
    total_out = _with_reasoning(usage, total_in, total_out, reasoning)
    leaves.add(
        "output.text", leaves.remainder("output_tokens", total_out, {"reasoning": reasoning})
    )
    leaves.add("output.reasoning", reasoning)

    # Built-in tool calls are billed per call and are not part of the token usage object.
    for kind, calls in items.items():
        if kind in _TOOL_ITEMS:
            leaves.add(_TOOL_ITEMS[kind], calls)
    return leaves


_KNOWN_USAGE_KEYS: Final[dict[str, frozenset[str]]] = {
    API_CHAT: frozenset(
        {"prompt_tokens", "completion_tokens", "total_tokens"}
        | {"prompt_tokens_details", "completion_tokens_details"}
    ),
    API_RESPONSES: frozenset(
        {"input_tokens", "output_tokens", "total_tokens"}
        | {"input_tokens_details", "output_tokens_details"}
    ),
    API_EMBEDDINGS: frozenset({"prompt_tokens", "total_tokens"}),
}
# Counters inside the detail objects that are interpreted, or that repeat tokens of their parent.
_KNOWN_DETAIL_KEYS: Final[dict[str, frozenset[str]]] = {
    "prompt_tokens_details": frozenset(
        {"cached_tokens", "cache_write_tokens", "audio_tokens", "image_tokens", "text_tokens"}
    ),
    "completion_tokens_details": frozenset(
        {"reasoning_tokens", "audio_tokens", "text_tokens"}
        | {"accepted_prediction_tokens", "rejected_prediction_tokens"}
    ),
    "input_tokens_details": frozenset(
        {"cached_tokens", "cache_write_tokens", "cache_write_tokens_details", "text_tokens"}
    ),
    "output_tokens_details": frozenset({"reasoning_tokens", "text_tokens"}),
}


def _unrecognized(api: str, usage: Payload, ignored: frozenset[str]) -> tuple[str, ...]:
    """Reported quantities this adapter does not interpret.

    OpenAI-compatible providers add their own counters (e.g. top-level ``reasoning_tokens`` or
    ``num_search_queries``), objects (Perplexity's ``cost`` with a fee per request) and detail
    counters (generated images). They may be billed on top of the interpreted ones, so a record
    that carries any of them cannot be COMPLETE. The same holds for tokens that are only in
    ``total_tokens``. Top-level floats (timings, cost estimates) and ``ignored`` keys, documented
    as repeating interpreted counters, are not counters here.
    """
    known = _KNOWN_USAGE_KEYS[api] | ignored
    found = [
        key
        for key, value in usage.items()
        if key not in known
        and (positive(value) if isinstance(value, Mapping) else type(value) is int and value > 0)
    ]
    for name, expected in _KNOWN_DETAIL_KEYS.items():
        details = usage.get(name)
        if name in _KNOWN_USAGE_KEYS[api] and isinstance(details, Mapping):
            unknown = {k: v for k, v in details.items() if k not in expected | ignored}
            found += [f"{name}.{key}" for key, value in unknown.items() if positive(value)]
    if _unexplained_total(api, usage):
        found.append("total_tokens")
    return tuple(sorted(found))


def _unexplained_total(api: str, usage: Payload) -> bool:
    if api == API_EMBEDDINGS:
        return False
    names = ("input", "output") if api == API_RESPONSES else ("prompt", "completion")
    total_in, total_out = (count(usage, f"{n}_tokens", f"{n}_tokens") or 0 for n in names)
    details = child(usage, "details", f"{names[1]}_tokens_details") or {}
    reasoning = count(details, "reasoning_tokens", "reasoning_tokens") or 0
    total = count(usage, "total_tokens", "total_tokens") or 0
    return total > _with_reasoning(usage, total_in, total_out, reasoning) + total_in


class _OpenAIAdapter(UsageAdapter):
    PROTOCOL = PROVIDER

    def _read(self, response: object) -> None:
        self._name_model(response, "model")
        self._service_tier = label(read(response, "service_tier"))
        self._snapshot(read(response, "usage"))

    @classmethod
    def attributes(cls, usage: Payload, service_tier: str | None) -> dict[str, str]:
        del usage
        return {"service_tier": service_tier} if service_tier else {}

    @classmethod
    def unrecognized(
        cls, usage: Payload, items: Mapping[str, int], ignored: frozenset[str]
    ) -> tuple[str, ...]:
        del items
        return _unrecognized(cls.API, usage, ignored)


class ChatCompletions(_OpenAIAdapter):
    """OpenAI sends usage only in one last chunk (without choices), and only when the request set
    ``stream_options={"include_usage": true}``. Some compatible providers repeat it in every
    chunk, as a running total. So usage is final only if it came with or after a finish reason,
    or in a chunk without choices."""

    API = API_CHAT
    DIMENSIONS = CHAT_DIMENSIONS

    def _consume(self, event: object) -> None:
        self._name_model(event, "model")
        self._service_tier = self._service_tier or label(read(event, "service_tier"))
        self._errored = self._errored or read(event, "error") is not None
        usage, choices = read(event, "usage"), read_list(event, "choices")
        if any(read_text(choice, "finish_reason") for choice in choices) or (
            usage is not None and not choices
        ):
            self._ended = True
        if self._snapshot(usage):
            self._totals = self._ended

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        del items
        return _chat_leaves(usage)


class Responses(_OpenAIAdapter):
    """Only the terminal event of a stream holds a response object with usage, also if the
    response failed or is incomplete. Events are numbered; repeated numbers are duplicates.
    A background response that is still running has no usage yet."""

    API = API_RESPONSES
    DIMENSIONS = RESPONSES_DIMENSIONS
    SELF_CONTAINED = True

    def __init__(self, *, provider: str = "", ignored: frozenset[str] = frozenset()) -> None:
        super().__init__(provider=provider, ignored=ignored)
        self._last_sequence = -1

    def _read(self, response: object) -> None:
        super()._read(response)
        self._status = label(read(response, "status"))
        kinds = Counter(
            label(read(item, "type")) or "unrecognized" for item in read_list(response, "output")
        )
        self._items = dict(kinds.most_common(MAX_ITEM_TYPES))

    def _consume(self, event: object) -> None:
        sequence = read(event, "sequence_number")
        if sequence is not None:
            if type(sequence) is not int:
                self._unreadable += 1
                return
            if sequence <= self._last_sequence:
                return
            self._last_sequence = sequence
        kind, response = read_text(event, "type"), read(event, "response")
        self._name_model(response, "model")
        if kind == "error":
            self._errored = True
        elif kind in _TERMINAL_EVENTS:
            if is_object(response):
                self._read(response)
                self._ended, self._totals = True, self._usage is not None
            else:
                self._unreadable += 1

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        return _responses_leaves(usage, items)

    @classmethod
    def unrecognized(
        cls, usage: Payload, items: Mapping[str, int], ignored: frozenset[str]
    ) -> tuple[str, ...]:
        calls = {kind for kind in items if kind.endswith("_call")}
        unknown = calls - _TOOL_ITEMS.keys() - _TOKEN_ONLY_CALLS
        return (*_unrecognized(cls.API, usage, ignored), *sorted(unknown))


_TERMINAL_EVENTS: Final = frozenset(
    {"response.completed", "response.incomplete", "response.failed"}
)


class Embeddings(_OpenAIAdapter):
    """``prompt_tokens`` are the billed input tokens. There is no stream."""

    API = API_EMBEDDINGS
    DIMENSIONS = ("input.text",)

    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        del items
        leaves = LeafBuilder()
        leaves.add("input.text", required_count(usage, "prompt_tokens", "prompt_tokens"))
        return leaves
