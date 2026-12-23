import json
from collections.abc import Mapping
from dataclasses import replace
from numbers import Real
from typing import Final

from usagegate_core.measurement import (
    CACHE_RETENTIONS,
    Feature,
    MeasurementError,
    RequestMeasurement,
    is_token,
)
from usagegate_core.pricing.catalog import Conditions, conditions

# Measures a request where it is made. The content is read here and goes no further: only the
# sizes and price-relevant parameters of RequestMeasurement leave this module.


class RequestShapeError(ValueError):
    """The request parameters cannot be interpreted (wrong types)."""


_MAX_DEPTH: Final = 64


# Fields of a message that hold tool arguments or results as JSON of the caller's own shape:
# Anthropic ``tool_use.input``, Gemini ``function_call.args`` and ``function_response.response``,
# OpenAI-compatible ``arguments`` and ``output`` given as objects.
_JSON_FIELDS: Final = frozenset({"input", "args", "response", "arguments", "output"})


class _Text:
    """Measures what the model reads. No tokenizer yields more tokens than UTF-8 bytes, which
    is what makes the count a bound."""

    def __init__(self) -> None:
        self.bytes = 0
        self._opaque = False

    def text(self, *values: object) -> "_Text":
        """Messages: every string, number and boolean. Their own field names are framing."""
        for value in values:
            self._leaves(value, 0)
        return self

    def json(self, *values: object) -> "_Text":
        """Schemas and arguments: names and punctuation are part of what the model reads."""
        for value in values:
            if value is not None:
                _deepest(value)
                encoded = json.dumps(
                    value, ensure_ascii=False, separators=(",", ":"), default=self._unknown
                )
                self.bytes += len(encoded.encode("utf-8", "surrogatepass"))
        return self

    @property
    def unsupported(self) -> list[Feature]:
        return [Feature.OPAQUE_INPUT] if self._opaque else []

    def _unknown(self, _value: object) -> str:
        self._opaque = True
        return ""

    def _leaves(self, value: object, depth: int) -> None:
        if depth > _MAX_DEPTH:
            raise RequestShapeError("request nesting too deep")
        if isinstance(value, str):
            self.bytes += len(value.encode("utf-8", "surrogatepass"))
        elif isinstance(value, Mapping):
            for name, item in value.items():
                if name in _JSON_FIELDS and isinstance(item, Mapping | list | tuple):
                    self.json(item)
                else:
                    self._leaves(item, depth + 1)
        elif isinstance(value, list | tuple):
            for item in value:
                self._leaves(item, depth + 1)
        elif isinstance(value, Real):
            self.bytes += len(str(value))
        elif value is not None:
            self._unknown(value)


def _deepest(value: object, depth: int = 0) -> None:
    """Refuse nesting that no provider accepts (also a structure that contains itself)."""
    if depth > _MAX_DEPTH:
        raise RequestShapeError("request nesting too deep")
    if isinstance(value, Mapping):
        for item in value.values():
            _deepest(item, depth + 1)
    elif isinstance(value, list | tuple):
        for item in value:
            _deepest(item, depth + 1)


def _objects(value: object, *, depth: int = 0) -> list[Mapping[str, object]]:
    """Every object anywhere in the structure."""
    if depth > _MAX_DEPTH:
        raise RequestShapeError("request nesting too deep")
    found: list[Mapping[str, object]] = []
    if isinstance(value, Mapping):
        found.append(value)
        for item in value.values():
            found += _objects(item, depth=depth + 1)
    elif isinstance(value, list | tuple):
        for item in value:
            found += _objects(item, depth=depth + 1)
    return found


def _any_type(value: object, types: frozenset[str]) -> bool:
    return any(_is_kind(o, types) for o in _objects(value))


def _is_kind(value: object, types: frozenset[str]) -> bool:
    kind = value.get("type") if isinstance(value, Mapping) else None
    return isinstance(kind, str) and kind in types


def _first(source: Mapping[str, object], *names: str) -> object:
    return next((source[name] for name in names if source.get(name) is not None), None)


def _list(request: Mapping[str, object], key: str) -> list[object]:
    value = request.get(key)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list | tuple):
        raise RequestShapeError(f"{key} must be a list")
    return list(value)


def _int(request: Mapping[str, object], *keys: str) -> int | None:
    for key in keys:
        value = request.get(key)
        if value is not None:
            if type(value) is not int or value < 0:
                raise RequestShapeError(f"{key} must be a non-negative integer")
            return value
    return None


def _model(request: Mapping[str, object]) -> str:
    model = request.get("model")
    if not isinstance(model, str) or not model:
        raise RequestShapeError("request has no model")
    return model


def _requested(request: Mapping[str, object], **fields: tuple[str, ...]) -> Conditions:
    """Price-relevant request parameters as sent (their outcomes come from the registry)."""
    values: dict[str, str] = {}
    for key, names in fields.items():
        present = [request[name] for name in names if request.get(name) is not None]
        if not present:
            continue
        value = present[0]
        if not isinstance(value, str):
            value = getattr(value, "value", value)  # SDK enums (google-genai ServiceTier)
        if not isinstance(value, str) or not is_token(value):
            raise RequestShapeError(f"{key} must be a short identifier")
        values[key] = value
    return conditions(values)


_OPENAI_MEDIA_PARTS: Final = frozenset(
    {"image_url", "input_audio", "file", "input_image", "input_file", "computer_screenshot"}
)


def _openai_cache(request: Mapping[str, object]) -> tuple[tuple[str, ...], list[Feature]]:
    options = request.get("prompt_cache_options")
    ttl = options.get("ttl") if isinstance(options, Mapping) else None
    if ttl is None:
        return (), []
    if isinstance(ttl, str) and ttl in CACHE_RETENTIONS:
        return (ttl,), []
    return (), [Feature.CACHE_PRICING]


def _openai_chat(request: Mapping[str, object]) -> RequestMeasurement:
    messages = _list(request, "messages")
    unsupported: list[Feature] = []
    if _any_type(messages, _OPENAI_MEDIA_PARTS):
        unsupported.append(Feature.MULTIMODAL_INPUT)
    if request.get("web_search_options") is not None:
        unsupported.append(Feature.SERVER_TOOLS)
    modalities = request.get("modalities")
    if isinstance(modalities, list) and "audio" in modalities:
        unsupported.append(Feature.AUDIO_OUTPUT)
    if request.get("prediction") is not None:
        unsupported.append(Feature.PREDICTED_OUTPUT)
    cache_writes, unknown_cache = _openai_cache(request)
    tools = _list(request, "tools") + _list(request, "functions")
    text = _Text().text(messages).json(tools or None, request.get("response_format"))
    return RequestMeasurement(
        provider="openai",
        protocol="openai",
        api="chat.completions",
        model=_model(request),
        text_bytes=text.bytes,
        messages=len(messages),
        tools=len(tools),
        output_cap=_int(request, "max_completion_tokens", "max_tokens"),
        choices=_int(request, "n") or 1,
        cache_writes=cache_writes,
        requested=_requested(request, service_tier=("service_tier",)),
        unsupported=tuple(unsupported + unknown_cache + text.unsupported),
    )


# Tools that the caller executes. Every other kind runs at the provider, which bills for calls
# and results of its own; a kind that is not known here must not pass as free.
_OPENAI_OWN_TOOLS: Final = frozenset({"function", "custom"})
_OPENAI_HIDDEN_ITEMS: Final = frozenset({"reasoning", "item_reference", "compaction"})


def _openai_responses(request: Mapping[str, object]) -> RequestMeasurement:
    items = _list(request, "input")
    unsupported: list[Feature] = []
    if _first(request, "previous_response_id", "conversation", "prompt") is not None:
        unsupported.append(Feature.SERVER_CONTEXT)
    if _any_type(items, _OPENAI_MEDIA_PARTS):
        unsupported.append(Feature.MULTIMODAL_INPUT)
    if any(_is_kind(i, _OPENAI_HIDDEN_ITEMS) for i in items):
        unsupported.append(Feature.REASONING_REPLAY)
    tools = _list(request, "tools")
    if any(isinstance(t, Mapping) and not _is_kind(t, _OPENAI_OWN_TOOLS) for t in tools):
        unsupported.append(Feature.SERVER_TOOLS)
    cache_writes, unknown_cache = _openai_cache(request)
    text = _Text().text(items, request.get("instructions"))
    text.json(tools or None, request.get("text"))
    return RequestMeasurement(
        provider="openai",
        protocol="openai",
        api="responses",
        model=_model(request),
        text_bytes=text.bytes,
        messages=len(items) + (1 if request.get("instructions") else 0),
        tools=len(tools),
        output_cap=_int(request, "max_output_tokens"),
        cache_writes=cache_writes,
        requested=_requested(request, service_tier=("service_tier",)),
        unsupported=tuple(unsupported + unknown_cache + text.unsupported),
    )


def _openai_embeddings(request: Mapping[str, object]) -> RequestMeasurement:
    raw = request.get("input")
    inputs = raw if isinstance(raw, list) else [raw]
    text_bytes = 0
    token_ids = 0
    for item in inputs:
        if isinstance(item, str):
            text_bytes += len(item.encode("utf-8"))
        elif isinstance(item, int):
            token_ids += 1
        elif isinstance(item, list) and all(type(t) is int for t in item):
            token_ids += len(item)
        else:
            raise RequestShapeError("embedding input must be strings or token-id arrays")
    return RequestMeasurement(
        provider="openai",
        protocol="openai",
        api="embeddings",
        model=_model(request),
        text_bytes=text_bytes,
        messages=sum(1 for i in inputs if isinstance(i, str)),
        tools=0,
        token_ids=token_ids,
        output_cap=0,
        reasoning_disabled=True,
    )


_ANTHROPIC_MEDIA: Final = frozenset({"image", "document", "redacted_thinking", "container_upload"})


def _anthropic_messages(request: Mapping[str, object]) -> RequestMeasurement:
    messages = _list(request, "messages")
    system = request.get("system")
    tools = _list(request, "tools")
    unsupported: list[Feature] = []
    if _any_type([messages, _list(request, "system")], _ANTHROPIC_MEDIA):
        unsupported.append(Feature.MULTIMODAL_INPUT)
    if any(isinstance(t, Mapping) and t.get("type") not in (None, "custom") for t in tools):
        unsupported.append(Feature.SERVER_TOOLS)
    if request.get("mcp_servers") or request.get("container") is not None:
        unsupported.append(Feature.SERVER_TOOLS)
    # A summary is written by a model call of its own, with a prompt that the API adds. A
    # fallback answers with another model, at its prices.
    summary = request.get("compaction")
    edits = _objects(request.get("context_management"))
    if (
        summary is not None
        or request.get("fallbacks")
        or any(str(e.get("type")).startswith("compact") for e in edits)
    ):
        unsupported.append(Feature.SERVER_CONTEXT)

    cache_writes: list[str] = []
    cache_controls = [o["cache_control"] for o in _objects(request) if "cache_control" in o]
    if cache_controls:
        cache_writes.append("5m")
        if any(isinstance(c, Mapping) and c.get("ttl") == "1h" for c in cache_controls):
            cache_writes.append("1h")
    text = _Text().text(messages, system)
    text.json(tools or None, request.get("output_config"), request.get("output_format"), summary)
    return RequestMeasurement(
        provider="anthropic",
        protocol="anthropic",
        api="messages",
        model=_model(request),
        text_bytes=text.bytes,
        messages=len(messages) + (1 if system else 0),
        tools=len(tools),
        output_cap=_int(request, "max_tokens"),
        cache_writes=tuple(cache_writes),
        requested=_requested(
            request,
            service_tier=("service_tier",),
            speed=("speed",),
            inference_geo=("inference_geo",),
        ),
        unsupported=tuple(unsupported + text.unsupported),
    )


_GEMINI_OWN_TOOLS: Final = frozenset({"function_declarations", "functionDeclarations"})
_GEMINI_MEDIA: Final = ("inline_data", "inlineData", "file_data", "fileData")


def _gemini_functions(tool: object) -> int:
    """One entry of ``tools`` can define many functions, and each needs its own framing."""
    if not isinstance(tool, Mapping):
        return 1
    return max(1, sum(len(_list(tool, name)) for name in _GEMINI_OWN_TOOLS))


def _gemini_generate(request: Mapping[str, object]) -> RequestMeasurement:
    contents = _list(request, "contents")
    config_value = (
        request.get("config")
        or request.get("generation_config")
        or request.get("generationConfig")
        or {}
    )
    if not isinstance(config_value, Mapping):
        raise RequestShapeError("config must be an object")
    config: Mapping[str, object] = config_value
    # The SDK has these inside config, the REST API beside generationConfig.
    settings = (config, request)
    unsupported: list[Feature] = []
    if any(o.get(name) is not None for o in _objects(contents) for name in _GEMINI_MEDIA):
        unsupported.append(Feature.MULTIMODAL_INPUT)
    tools = _list(config, "tools") or _list(request, "tools")
    if any(isinstance(t, Mapping) and set(t) - _GEMINI_OWN_TOOLS for t in tools):
        unsupported.append(Feature.SERVER_TOOLS)
    if any(s.get("cached_content") or s.get("cachedContent") for s in settings):
        unsupported.append(Feature.CACHE_STORAGE)
    if any(_first(s, "continuation_token", "continuationToken") is not None for s in settings):
        unsupported.append(Feature.SERVER_CONTEXT)
    modalities = _first(config, "response_modalities", "responseModalities")
    if any(str(getattr(m, "value", m)).upper() != "TEXT" for m in _list({"m": modalities}, "m")):
        unsupported.append(Feature.AUDIO_OUTPUT)
    thinking = config.get("thinking_config") or config.get("thinkingConfig")
    budget = None
    if isinstance(thinking, Mapping):
        budget = thinking.get("thinking_budget", thinking.get("thinkingBudget"))
    system = next(
        (s[n] for s in settings for n in ("system_instruction", "systemInstruction") if s.get(n)),
        None,
    )
    text = _Text().text(contents, system)
    text.json(
        tools or None,
        _first(config, "response_schema", "responseSchema"),
        _first(config, "response_json_schema", "responseJsonSchema"),
    )
    return RequestMeasurement(
        provider="google",
        protocol="google",
        api="generate_content",
        model=_model(request),
        text_bytes=text.bytes,
        messages=len(contents) + (1 if system else 0),
        tools=sum(_gemini_functions(t) for t in tools),
        output_cap=_int(config, "max_output_tokens", "maxOutputTokens"),
        choices=_int(config, "candidate_count", "candidateCount") or 1,
        reasoning_disabled=budget == 0,
        requested=_requested({**request, **config}, service_tier=("service_tier", "serviceTier")),
        unsupported=tuple(unsupported + text.unsupported),
    )


_MEASURERS: Final = {
    ("openai", "chat.completions"): _openai_chat,
    ("openai", "responses"): _openai_responses,
    ("openai", "embeddings"): _openai_embeddings,
    ("anthropic", "messages"): _anthropic_messages,
    ("google", "generate_content"): _gemini_generate,
}

SUPPORTED_APIS: Final = tuple(sorted(_MEASURERS))


def measure_request(
    provider: str, api: str, request: Mapping[str, object], *, protocol: str | None = None
) -> RequestMeasurement:
    """Measure provider request parameters (the kwargs passed to the SDK).

    ``protocol`` names the provider whose API ``provider`` reproduces (e.g. ``openai`` for an
    OpenAI-compatible endpoint); its rules are used when ``provider`` has none of its own.
    """
    measurer = _MEASURERS.get((provider, api))
    if measurer is None and protocol is not None:
        measurer = _MEASURERS.get((protocol, api))
    if measurer is None:
        raise RequestShapeError(f"no way to measure a request to {provider}/{api}")
    try:
        return replace(measurer(request), provider=provider)
    except MeasurementError as error:
        raise RequestShapeError(str(error)) from error
