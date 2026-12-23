import inspect
from collections.abc import Callable, Mapping
from functools import cached_property
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from usagegate.errors import UsageError

if TYPE_CHECKING:
    from usagegate.client import AsyncClient, Client

# Frameworks take a provider SDK client and call it themselves. guard() gives them a copy of the
# client that meters what the framework needs and refuses everything else, because a request that
# passed through unmetered would be a silent hole in the budget.
#
# The copy is a real SDK client, so type checks of a framework accept it. Only the copy is changed,
# never the SDK's classes or the client that was passed in.

C = TypeVar("C")
Method = tuple[str, str]
"""(attribute path of the SDK method, api that UsageGate meters it as)."""

_METERED: Final[Mapping[str, tuple[Method, ...]]] = {
    "openai": (
        ("chat.completions.create", "chat.completions"),
        ("chat.completions.parse", "chat.completions"),
        ("beta.chat.completions.create", "chat.completions"),
        ("beta.chat.completions.parse", "chat.completions"),
        ("responses.create", "responses"),
        ("responses.parse", "responses"),
        ("embeddings.create", "embeddings"),
    ),
    "anthropic": (
        ("messages.create", "messages"),
        ("messages.parse", "messages"),
        ("beta.messages.create", "messages"),
        ("beta.messages.parse", "messages"),
    ),
}
_FREE: Final = frozenset({"models", "files", "messages.count_tokens", "beta.messages.count_tokens"})
"""Requests without a charge that frameworks make next to their model calls."""
_UNSET: Final = frozenset({"NotGiven", "Omit"})
_RAW_HEADER: Final = "x-stainless-raw-response"


def _refusal(path: str) -> UsageError:
    return UsageError(
        f"{path} is not metered by this guarded client, so it is refused. Call it on the original "
        "client if it is free of charge or accounted for elsewhere"
    )


class _Refused:
    def __init__(self, path: str) -> None:
        self._path = path

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):  # introspection such as copy or repr
            raise AttributeError(name)
        raise _refusal(f"{self._path}.{name}")

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        raise _refusal(self._path)


class RawStream:
    """What ``with_raw_response`` and ``with_streaming_response`` give for a stream: the
    response's metadata, and ``parse()`` for the metered events. The body itself is not offered,
    because reading it would bypass the metering."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._raw = stream.opened

    @property
    def headers(self) -> Any:
        return self._raw.headers

    @property
    def status_code(self) -> int:
        return int(self._raw.http_response.status_code)

    @property
    def request_id(self) -> str | None:
        found: str | None = self._raw.request_id
        return found

    def parse(self) -> Any:
        """The metered stream; a coroutine where the SDK's own ``parse`` is one."""
        if not inspect.iscoroutinefunction(self._raw.parse):
            return self._stream

        async def ready() -> Any:
            return self._stream

        return ready()

    def close(self) -> Any:
        """Settle and close; a coroutine for an asynchronous client."""
        close = getattr(self._stream, "aclose", None) or self._stream.close
        return close()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        raise UsageError(f"a metered stream does not offer {name}; read the events of parse()")


def native_provider(client: object) -> str:
    """The SDK's own provider. Azure, Bedrock and Vertex clients have their own accounts."""
    names = [f"{c.__module__.split('.')[0]}.{c.__name__}" for c in type(client).__mro__]
    for suffix, provider in (
        ("anthropic.{}AnthropicBedrock", "amazon-bedrock"),
        ("anthropic.{}AnthropicVertex", "google-vertex-anthropic"),
        ("openai.{}AzureOpenAI", "azure"),
        ("openai.{}OpenAI", "openai"),
        ("anthropic.{}Anthropic", "anthropic"),
    ):
        if any(suffix.format(prefix) in names for prefix in ("", "Async")):
            if provider in ("openai", "anthropic") and not _own_endpoint(client, provider):
                raise UsageError(
                    f"this client talks to {getattr(client, 'base_url', None)}; name the provider, "
                    'e.g. provider="groq"'
                )
            return provider
    if "google.Client" in names:
        return "google-vertex" if getattr(client, "vertexai", False) else "google"
    raise UsageError(
        f"cannot guard a {type(client).__name__}; pass an openai, anthropic or google-genai client"
    )


def _own_endpoint(client: object, provider: str) -> bool:
    host = getattr(getattr(client, "base_url", None), "host", "")
    return host == f"api.{provider}.com" or host.endswith(f".{provider}.com")


def guard(
    ug: "Client | AsyncClient", client: C, *, provider: str, tags: Mapping[str, str] | None = None
) -> C:
    """``client`` with every supported model call admitted and accounted for by ``ug``."""
    from usagegate.client import AsyncClient  # noqa: PLC0415 - circular

    protocol = ug.capability_protocol(provider)
    if protocol == "google":
        return cast(C, _guard_genai(ug, client, provider, tags))
    aio = any(base.__name__ == "AsyncAPIClient" for base in type(client).__mro__)
    if aio is not isinstance(ug, AsyncClient):
        raise UsageError(
            "use usagegate.AsyncClient for an asynchronous SDK client and usagegate.Client for a "
            "synchronous one"
        )
    copy: Any = client.copy()  # type: ignore[attr-defined]
    calls = ug.provider(provider)
    metered = {path: api for path, api in _METERED[protocol] if ug.supports(provider, api)}
    _close(copy, "", metered, lambda path, api: _caller(calls, client, api, path, tags, aio=aio))

    def again(**options: Any) -> Any:
        return guard(ug, client.copy(**options), provider=provider, tags=tags)  # type: ignore[attr-defined]

    copy.copy = copy.with_options = again
    for name in ("post", "put", "patch", "delete", "request"):
        setattr(copy, name, _Refused(name))
    return cast(C, copy)


def _close(
    target: Any, prefix: str, metered: Mapping[str, str], caller: Callable[[str, str], Any]
) -> None:
    """Replace the metered methods below ``target`` and refuse its other methods and resources."""
    for name in dir(type(target)):
        path = prefix + name
        found = inspect.getattr_static(type(target), name)
        if name.startswith("_") or path in _FREE:
            continue
        if path in metered:
            setattr(target, name, caller(path, metered[path]))
        elif any(m.startswith(path + ".") for m in metered):
            child = getattr(target, name)
            _close(child, path + ".", metered, caller)
            target.__dict__[name] = child
        elif prefix and name in ("with_raw_response", "with_streaming_response"):
            continue  # wraps the methods set above when it is first read
        elif isinstance(found, cached_property) or (prefix and callable(found)):
            target.__dict__[name] = _Refused(path)


def _caller(
    calls: Any, client: Any, api: str, path: str, tags: Mapping[str, str] | None, *, aio: bool
) -> Callable[..., Any]:
    def arguments(kwargs: dict[str, Any]) -> tuple[bool, bool, dict[str, Any]]:
        # Frameworks pass the SDK's "not given" marker, which means the same as no argument.
        given = {k: v for k, v in kwargs.items() if type(v).__name__ not in _UNSET}
        stream = bool(given.pop("stream", False))
        headers = given.get("extra_headers") or {}
        return stream, any(name.lower() == _RAW_HEADER for name in headers), given

    async def call_async(**kwargs: Any) -> Any:
        stream, raw, given = arguments(kwargs)
        result = await calls.call(api, client, given, method=path, stream=stream, tags=tags)
        return RawStream(result) if stream and raw else result

    def call(**kwargs: Any) -> Any:
        stream, raw, given = arguments(kwargs)
        result = calls.call(api, client, given, method=path, stream=stream, tags=tags)
        return RawStream(result) if stream and raw else result

    return call_async if aio else call


# ---------------------------------------------------------------------- google-genai
class _GuardedModels:
    def __init__(self, calls: Any, client: Any, tags: Mapping[str, str] | None) -> None:
        self._calls = calls
        self._client = client
        self._tags = tags

    def generate_content(self, **kwargs: Any) -> Any:
        return self._calls.generate_content(self._client, tags=self._tags, **kwargs)

    def generate_content_stream(self, **kwargs: Any) -> Any:
        return self._calls.generate_content_stream(self._client, tags=self._tags, **kwargs)

    def count_tokens(self, **kwargs: Any) -> Any:
        return self._client.models.count_tokens(**kwargs)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return _Refused(f"models.{name}")


class _GuardedAsyncModels(_GuardedModels):
    def count_tokens(self, **kwargs: Any) -> Any:
        return self._client.aio.models.count_tokens(**kwargs)


class _GuardedAio:
    def __init__(self, models: _GuardedModels, aio: Any) -> None:
        self.models = models
        self._aio = aio

    async def aclose(self) -> None:
        await self._aio.aclose()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return _Refused(f"aio.{name}")


def _guard_genai(
    ug: "Client | AsyncClient", client: Any, provider: str, tags: Mapping[str, str] | None
) -> Any:
    """google-genai has no way to copy a client, so this one is a subclass that shares its
    connections and settings."""
    from usagegate.client import AsyncClient  # noqa: PLC0415 - circular

    calls = ug.provider(provider)
    aio = isinstance(ug, AsyncClient)
    refused = UsageError(
        f"this guarded client is only {'asynchronous' if aio else 'synchronous'}; use "
        f"usagegate.{'Client' if aio else 'AsyncClient'} for the other calls"
    )

    class GuardedGenai(type(client)):  # type: ignore[misc]
        def __init__(self) -> None:
            self.__dict__.update(client.__dict__)

        def __del__(self) -> None:
            """The connections belong to the original client."""

        @property
        def models(self) -> Any:
            if aio:
                raise refused
            return _GuardedModels(calls, client, tags)

        @property
        def aio(self) -> Any:
            if not aio:
                raise refused
            return _GuardedAio(_GuardedAsyncModels(calls, client, tags), client.aio)

    for name in dir(type(client)):
        found = inspect.getattr_static(type(client), name)
        if isinstance(found, property) and name not in ("models", "aio", "vertexai"):
            setattr(GuardedGenai, name, _Refused(name))
    return GuardedGenai()
