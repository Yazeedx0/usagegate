import base64
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final, Protocol

from usagegate.errors import UsageError
from usagegate.integrations.base import Endpoint
from usagegate.retry import ANTHROPIC, NO_RETRY, OPENAI, GenaiTenacity, RetryProfile
from usagegate_core.providers import interpret
from usagegate_core.usage import UsageRecord

# How each native protocol is driven through its official SDK (SDK_DESIGN §2, §6):
#   * the SDK's own retries are disabled for the single request (``with_options(max_retries=0)``
#     for the Stainless SDKs; per-request ``HttpRetryOptions(attempts=1)`` for google-genai,
#     which also disables its implicit aiohttp connection retries);
#   * the retry profile and budget are read from the caller's client configuration;
# Provider SDK modules are imported lazily: they are optional extras.

RETRY_COUNT_HEADER: Final = "x-stainless-retry-count"
_log = logging.getLogger("usagegate")


class Prepare(Protocol):
    """Keyword arguments for one attempt of the SDK call (retry header, streaming flags)."""

    def __call__(
        self, kwargs: dict[str, Any], retries_taken: int, *, stream: bool
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class Binding:
    protocol: str
    api: str
    method: str
    """Attribute path of the SDK method, relative to the (retry-disabled) client."""
    profile: Callable[[object], tuple[RetryProfile, int]]
    prepare: "Prepare"
    """(kwargs, stream, retries_taken) -> kwargs sent to the SDK."""
    shape: Callable[[Mapping[str, Any]], Mapping[str, object]]
    """kwargs -> the request mapping that is measured."""
    streams: bool = True
    refuse: Callable[[Mapping[str, Any]], None] = lambda _kwargs: None
    """Raises for a request that the SDK would turn into several billed requests."""

    def usage(self, response: object, endpoint: Endpoint) -> UsageRecord:
        """What ``response`` says about usage, interpreted here. To record a call, give
        ``settle()`` the report itself: ``endpoint.adapter().respond(response)``."""
        return interpret(endpoint.adapter().respond(response))


def _stainless_profile(profile: RetryProfile) -> Callable[[object], tuple[RetryProfile, int]]:
    def read(client: object) -> tuple[RetryProfile, int]:
        retries = getattr(client, "max_retries", 2)
        return profile, retries if type(retries) is int and retries >= 0 else 2

    return read


def _stainless_prepare(
    kwargs: dict[str, Any], retries_taken: int, *, stream: bool, chat: bool = False
) -> dict[str, Any]:
    sent = dict(kwargs)
    headers = dict(sent.get("extra_headers") or {})
    if not any(k.lower() == RETRY_COUNT_HEADER for k in headers):
        headers[RETRY_COUNT_HEADER] = str(retries_taken)
    sent["extra_headers"] = headers
    if stream:
        sent["stream"] = True
        if chat:
            options = dict(sent.get("stream_options") or {})
            if options.get("include_usage") is False:
                _log.warning(
                    "stream_options.include_usage=False: the stream carries no usage and the "
                    "attempt will be recorded uncertain (its full hold stays reserved)"
                )
            else:
                options["include_usage"] = True  # documented: usage only arrives with it
            sent["stream_options"] = options
    return sent


def _stainless_chat_prepare(
    kwargs: dict[str, Any], retries_taken: int, *, stream: bool
) -> dict[str, Any]:
    return _stainless_prepare(kwargs, retries_taken, stream=stream, chat=True)


def _plain(value: object) -> object:
    """SDK model objects as plain JSON-like data (for shaping only, never sent or stored).
    What has no such form is returned as it is, and the bound then reports it as unmeasured."""
    schema = getattr(value, "model_json_schema", None)
    if isinstance(value, type):  # a Pydantic class given as an output schema
        return schema() if callable(schema) else value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return _plain(dump(exclude_none=True))
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return value.value if isinstance(value, Enum) else value


def _openai_shape(kwargs: Mapping[str, Any]) -> Mapping[str, object]:
    shaped = _plain(dict(kwargs))
    assert isinstance(shaped, dict)  # noqa: S101 - a mapping stays a mapping
    return shaped


OPENAI_CHAT: Final = Binding(
    protocol="openai",
    api="chat.completions",
    method="chat.completions.create",
    profile=_stainless_profile(OPENAI),
    prepare=_stainless_chat_prepare,
    shape=_openai_shape,
)
OPENAI_RESPONSES: Final = Binding(
    protocol="openai",
    api="responses",
    method="responses.create",
    profile=_stainless_profile(OPENAI),
    prepare=_stainless_prepare,
    shape=_openai_shape,
)
OPENAI_EMBEDDINGS: Final = Binding(
    protocol="openai",
    api="embeddings",
    method="embeddings.create",
    streams=False,
    profile=_stainless_profile(OPENAI),
    prepare=_stainless_prepare,
    shape=_openai_shape,
)
ANTHROPIC_MESSAGES: Final = Binding(
    protocol="anthropic",
    api="messages",
    method="messages.create",
    profile=_stainless_profile(ANTHROPIC),
    prepare=_stainless_prepare,
    shape=_openai_shape,
)


# ---------------------------------------------------------------------- google-genai
def _genai_options(value: object) -> dict[str, Any]:
    plain = _plain(value) if value is not None else {}
    return dict(plain) if isinstance(plain, Mapping) else {}


def genai_profile(client: object) -> tuple[RetryProfile, int]:
    """X7: google-genai retries only when ``HttpRetryOptions`` are configured on the client."""
    api_client = getattr(client, "_api_client", None)
    http_options = getattr(api_client, "_http_options", None)
    options = _genai_options(getattr(http_options, "retry_options", None))
    return _genai_retry(options)


def _genai_retry(options: Mapping[str, Any]) -> tuple[RetryProfile, int]:
    if not options:
        return NO_RETRY, 0
    attempts = options.get("attempts")
    attempts = 5 if attempts is None else max(int(attempts), 1)  # SDK default 5; 0 means 1
    defaults = GenaiTenacity()

    def number(key: str, default: float) -> float:
        # The SDK substitutes a default only when the field is unset, so 0.0 is honoured.
        found = options.get(key)
        return default if found is None else float(found)

    profile = GenaiTenacity(
        statuses=tuple(options.get("http_status_codes") or defaults.statuses),
        initial_delay=number("initial_delay", defaults.initial_delay),
        max_delay=number("max_delay", defaults.max_delay),
        exp_base=number("exp_base", defaults.exp_base),
        jitter=number("jitter", defaults.jitter),
    )
    return profile, attempts - 1


def genai_request_profile(
    config: object, client_profile: tuple[RetryProfile, int]
) -> tuple[RetryProfile, int]:
    """Per-request retry options take precedence over the client's, as in the SDK."""
    http = _genai_options(_genai_options(config).get("http_options"))
    request = http.get("retry_options")
    return _genai_retry(request) if request else client_profile


def genai_config(config: object) -> object:
    """``config`` for exactly one provider request: no SDK retries (attempts=1), and no further
    requests that resume an interrupted or unfinished generation."""
    from google.genai import types  # noqa: PLC0415 - optional dependency

    if config is None:
        return types.GenerateContentConfig(
            http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)),
            automatic_continuation=False,
        )
    if isinstance(config, Mapping):
        http = _genai_options(config.get("http_options"))
        http["retry_options"] = {"attempts": 1}
        return {**config, "http_options": http, "automatic_continuation": False}
    current = getattr(config, "http_options", None)
    http_dump = _genai_options(current)
    http_dump["retry_options"] = {"attempts": 1}
    copy: object = config.model_copy(  # type: ignore[attr-defined]
        update={"http_options": types.HttpOptions(**http_dump), "automatic_continuation": False}
    )
    return copy


def _gemini_shape(kwargs: Mapping[str, Any]) -> Mapping[str, object]:
    contents = kwargs.get("contents")
    if isinstance(contents, str):
        contents = [{"role": "user", "parts": [{"text": contents}]}]
    elif not isinstance(contents, list | tuple):
        contents = [contents]
    normalized = []
    for item in contents:
        plain = _plain(item)
        if isinstance(plain, str):
            plain = {"role": "user", "parts": [{"text": plain}]}
        normalized.append(plain)
    config = _genai_options(kwargs.get("config"))
    config.pop("http_options", None)
    return {"model": kwargs.get("model"), "contents": normalized, "config": config}


def _gemini_refuse(kwargs: Mapping[str, Any]) -> None:
    """google-genai can make several billed requests inside one ``generate_content``, of which
    only the first would have been admitted. Given Python functions or MCP sessions as tools, it
    calls them and asks the model again, up to ten times. With ``automatic_continuation`` it
    resumes a generation that is not finished."""

    def read(source: object, name: str) -> Any:
        if not isinstance(source, Mapping):
            return getattr(source, name, None)
        first, *rest = name.split("_")
        return source.get(name, source.get(first + "".join(part.title() for part in rest)))

    config = kwargs.get("config")
    if read(config, "automatic_continuation"):
        raise UsageError(
            "automatic_continuation makes several billed requests in one call, and each needs its "
            "own admission. Leave it out, and when a response ends with CONTINUATION pass its "
            "continuation_token in the config of another call"
        )
    if not any(callable(t) or hasattr(t, "call_tool") for t in read(config, "tools") or ()):
        return
    automatic = read(config, "automatic_function_calling")
    limit = read(automatic, "maximum_remote_calls")
    if not read(automatic, "disable") and (limit is None or limit > 1):
        raise UsageError(
            "automatic function calling makes several billed requests in one call, and each needs "
            "its own admission. Set automatic_function_calling={'disable': True} in the config, "
            "run the returned function calls yourself and send the results in another call"
        )


def _gemini_prepare(kwargs: dict[str, Any], retries_taken: int, *, stream: bool) -> dict[str, Any]:
    del stream, retries_taken
    return {**kwargs, "config": genai_config(kwargs.get("config"))}


GEMINI_GENERATE: Final = Binding(
    protocol="google",
    api="generate_content",
    method="models.generate_content",
    profile=genai_profile,
    prepare=_gemini_prepare,
    shape=_gemini_shape,
    refuse=_gemini_refuse,
)

BINDINGS: Final = {
    (b.protocol, b.api): b
    for b in (OPENAI_CHAT, OPENAI_RESPONSES, OPENAI_EMBEDDINGS, ANTHROPIC_MESSAGES, GEMINI_GENERATE)
}


def resolve(target: object, path: str) -> Any:
    for name in path.split("."):
        target = getattr(target, name)
    return target
