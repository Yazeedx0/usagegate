import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from functools import cache
from importlib import resources
from typing import Final

from usagegate_core.usage import DIMENSIONS


class CapabilityError(ValueError):
    """The capability registry is malformed."""


class Level(StrEnum):
    """Evidence level of a capability. Synthetic tests alone never exceed DOCUMENTED."""

    UNSUPPORTED = "unsupported"
    PROVISIONAL = "provisional"
    """Implemented on assumptions that official sources do not confirm."""
    DOCUMENTED = "documented"
    """Implemented against official documentation / SDK schemas; tested with fixtures only."""
    EXPERIMENTALLY_VERIFIED = "experimentally_verified"
    """Confirmed by a controlled E4 experiment against the live provider."""


class Kind(StrEnum):
    """How a provider is integrated (the compatibility matrix groups by kind)."""

    NATIVE = "native"
    """First-party API with its own usage adapter and request shaper."""
    CLOUD = "cloud"
    """A hyperscaler serving a native protocol (Bedrock, Vertex AI, Azure OpenAI)."""
    COMPATIBLE = "compatible"
    """A hosted endpoint reproducing a native protocol (usually OpenAI Chat Completions)."""
    SELF_HOSTED = "self_hosted"
    """An inference server you run (vLLM, Ollama, ...): no provider bill exists."""


PROTOCOLS: Final = frozenset(
    {
        ("openai", "chat.completions"),
        ("openai", "responses"),
        ("openai", "embeddings"),
        ("anthropic", "messages"),
        ("google", "generate_content"),
    }
)
"""(native provider, api) pairs whose adapters, shapers and profiles other providers reuse."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Capability:
    provider: str
    api: str
    usage: Level
    streaming: Level
    dimensions: tuple[str, ...]
    pricing: Level
    upper_bound: Level
    strict_eligible: bool
    evidence: tuple[str, ...]
    limitations: tuple[str, ...]
    verified_on: date
    name: str = ""
    kind: Kind = Kind.NATIVE
    protocol: str = ""
    """Native provider whose ``api`` this entry reproduces ("" = the entry is native)."""
    sdk: str | None = None
    """Python SDK distribution guarded calls drive (``openai``, ``anthropic``, ``google-genai``)."""
    sdk_integration: Level = Level.UNSUPPORTED
    """Guarded calls through that SDK, tested against the fake provider with the real SDK."""
    retry: Level = Level.UNSUPPORTED
    """Retry semantics: DOCUMENTED = derived from SDK source and differentially tested."""
    base_url: str | None = None
    doc: str | None = None
    ignored_usage_counters: tuple[str, ...] = ()
    """Extra integer usage counters documented as subsets of interpreted ones."""

    @property
    def protocol_provider(self) -> str:
        return self.protocol or self.provider


def _level(entry: Mapping[str, object], key: str) -> Level:
    value = entry.get(key)
    if not isinstance(value, str):
        raise CapabilityError(f"{key} must be a level string")
    return Level(value)


def _strings(entry: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = entry.get(key)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CapabilityError(f"{key} must be a list of strings")
    return tuple(value)


def _capability(entry: Mapping[str, object]) -> Capability:
    dims = _strings(entry, "dimensions")
    unknown = [d for d in dims if d not in DIMENSIONS]
    if unknown:
        raise CapabilityError(f"unknown dimensions {unknown}")
    strict = entry.get("strict_eligible")
    upper = _level(entry, "upper_bound")
    if not isinstance(strict, bool):
        raise CapabilityError("strict_eligible must be a boolean")
    if strict and upper is not Level.EXPERIMENTALLY_VERIFIED:
        raise CapabilityError("strict eligibility requires experimentally verified upper bounds")
    provider, api, verified = entry.get("provider"), entry.get("api"), entry.get("verified_on")
    if not isinstance(provider, str) or not isinstance(api, str) or not isinstance(verified, str):
        raise CapabilityError("provider, api and verified_on must be strings")
    protocol = entry.get("protocol", "")
    if not isinstance(protocol, str):
        raise CapabilityError("protocol must be a string")
    if (protocol or provider, api) not in PROTOCOLS:
        raise CapabilityError(f"{provider}/{api}: no adapter for protocol {protocol or provider}")
    optional: dict[str, str | None] = {}
    for key in ("sdk", "base_url", "doc"):
        found = entry.get(key)
        if found is not None and not isinstance(found, str):
            raise CapabilityError(f"{key} must be a string")
        optional[key] = found
    name = entry.get("name", provider)
    if not isinstance(name, str):
        raise CapabilityError("name must be a string")
    return Capability(
        name=name,
        kind=Kind(str(entry.get("kind", Kind.NATIVE.value))),
        protocol=protocol,
        sdk=optional["sdk"],
        sdk_integration=Level(str(entry.get("sdk_integration", Level.UNSUPPORTED.value))),
        retry=Level(str(entry.get("retry", Level.UNSUPPORTED.value))),
        base_url=optional["base_url"],
        doc=optional["doc"],
        ignored_usage_counters=_strings(entry, "ignored_usage_counters")
        if "ignored_usage_counters" in entry
        else (),
        provider=provider,
        api=api,
        usage=_level(entry, "usage"),
        streaming=_level(entry, "streaming"),
        dimensions=dims,
        pricing=_level(entry, "pricing"),
        upper_bound=upper,
        strict_eligible=strict,
        evidence=_strings(entry, "evidence"),
        limitations=_strings(entry, "limitations"),
        verified_on=date.fromisoformat(verified),
    )


def load_capabilities(text: str) -> tuple[Capability, ...]:
    raw = json.loads(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("capabilities"), list):
        raise CapabilityError('expected {"capabilities": [...]}')
    entries = raw["capabilities"]
    if not all(isinstance(e, dict) for e in entries):
        raise CapabilityError("every capability must be an object")
    capabilities = tuple(_capability(e) for e in entries)
    keys = [(c.provider, c.api) for c in capabilities]
    if len(keys) != len(set(keys)):
        raise CapabilityError("duplicate provider/api entries")
    return capabilities


@cache
def builtin_capabilities() -> tuple[Capability, ...]:
    """The shipped registry (usagegate_core/data/provider_capabilities.json)."""
    text = (
        resources.files("usagegate_core")
        .joinpath("data", "provider_capabilities.json")
        .read_text("utf-8")
    )
    return load_capabilities(text)


def find_capability(
    provider: str, api: str, capabilities: tuple[Capability, ...] | None = None
) -> Capability | None:
    """The registry entry for ``provider``/``api`` (``None`` if the pair is not registered)."""
    if capabilities is None:
        return _builtin_index().get((provider, api))
    return next((c for c in capabilities if (c.provider, c.api) == (provider, api)), None)


@cache
def _builtin_index() -> Mapping[tuple[str, str], Capability]:
    return {(c.provider, c.api): c for c in builtin_capabilities()}
