import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from usagegate_core.pricing.catalog import Conditions, conditions

# What an SDK tells the server about a request before it is dispatched: sizes and price-relevant
# parameters, never content. The server turns it into a bound (bounds/envelope.py). Every field is
# required on the wire: something that was not measured must be named in `unsupported`, so that a
# missing number cannot be read as zero.

MEASUREMENT_VERSION: Final = 1
MAX_MEASURED: Final = 10**12
"""Largest size of any kind. Far above what a provider accepts, and safe to multiply."""
MAX_CHOICES: Final = 10**6
NAME_LIMIT: Final = 256
REQUESTED_ATTRIBUTES: Final = frozenset({"service_tier", "speed", "inference_geo"})
CACHE_RETENTIONS: Final = ("5m", "30m", "1h", "12h")
_TOKEN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class MeasurementError(ValueError):
    """A measurement is malformed, or carries something the contract does not allow."""


class MeasurementVersionError(MeasurementError):
    """The measurement was written by an SDK that this release does not understand."""


class Feature(StrEnum):
    """What a request can use that no bound covers. It makes every bound PARTIAL."""

    MULTIMODAL_INPUT = "multimodal_input"
    SERVER_TOOLS = "server_tools"
    SERVER_CONTEXT = "server_context"
    AUDIO_OUTPUT = "audio_output"
    PREDICTED_OUTPUT = "predicted_output"
    REASONING_REPLAY = "reasoning_replay"
    CACHE_PRICING = "cache_pricing"
    CACHE_STORAGE = "cache_storage"
    OPAQUE_INPUT = "opaque_input"


FEATURE_REASONS: Final[Mapping[Feature, str]] = {
    Feature.MULTIMODAL_INPUT: "images, audio, video and files have no verified token bound",
    Feature.SERVER_TOOLS: "tools run by the provider add unbounded calls and result tokens",
    Feature.SERVER_CONTEXT: "the provider adds context or model calls of its own",
    Feature.AUDIO_OUTPUT: "audio or image output has a price of its own",
    Feature.PREDICTED_OUTPUT: "rejected prediction tokens are billed as output",
    Feature.REASONING_REPLAY: "replayed reasoning items are billed as hidden input tokens",
    Feature.CACHE_PRICING: "the requested cache retention has no known price class",
    Feature.CACHE_STORAGE: "cached content is billed per token-hour outside the request",
    Feature.OPAQUE_INPUT: "the request contains values that cannot be measured",
}


def is_token(value: object) -> bool:
    """A short identifier. Everything else could be content and never leaves the process."""
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestMeasurement:
    """Everything the bound engine needs from a request, and nothing else (no content kept)."""

    provider: str
    api: str
    model: str
    protocol: str
    """Provider whose request schema the request follows (differs for compatible APIs)."""
    text_bytes: int
    """UTF-8 bytes of the text the model reads. Tool definitions, output schemas and tool
    arguments are read as JSON, so they count with their keys and punctuation."""
    messages: int
    tools: int
    token_ids: int = 0
    """Input supplied directly as token IDs (embeddings), counted exactly."""
    output_cap: int | None
    choices: int = 1
    reasoning_disabled: bool = False
    cache_writes: tuple[str, ...] = ()
    """Prompt-cache retentions that the request asks for."""
    requested: Conditions = frozenset()
    """Price-relevant parameters as sent; executed outcomes come from ``AttributeRegistry``."""
    unsupported: tuple[Feature, ...] = ()

    def __post_init__(self) -> None:
        for name in ("provider", "api", "model", "protocol"):
            value = getattr(self, name)
            if not isinstance(value, str) or not 0 < len(value) <= NAME_LIMIT:
                raise MeasurementError(f"{name} must have 1 to {NAME_LIMIT} characters")
        for name in ("text_bytes", "messages", "tools", "token_ids"):
            _count(name, getattr(self, name), 0, MAX_MEASURED)
        _count("choices", self.choices, 1, MAX_CHOICES)
        if self.output_cap is not None:
            _count("output_cap", self.output_cap, 0, MAX_MEASURED)
        if type(self.reasoning_disabled) is not bool:
            raise MeasurementError("reasoning_disabled must be a boolean")
        unknown = set(self.cache_writes) - set(CACHE_RETENTIONS)
        if unknown:
            raise MeasurementError("cache_writes contains an unknown retention")
        object.__setattr__(
            self, "cache_writes", tuple(r for r in CACHE_RETENTIONS if r in self.cache_writes)
        )
        for key, value in self.requested:
            if key not in REQUESTED_ATTRIBUTES or not is_token(value):
                raise MeasurementError(
                    f"requested accepts {', '.join(sorted(REQUESTED_ATTRIBUTES))} with short "
                    "identifiers as values"
                )
        object.__setattr__(
            self, "unsupported", tuple(sorted({Feature(f) for f in self.unsupported}))
        )

    @property
    def input_dimensions(self) -> tuple[str, ...]:
        """Price classes that an input token of this request can fall into."""
        if self.api == "embeddings":
            return ("input.text",)
        dimensions = ["input.text", "input.cache_read.text"]
        written = set(self.cache_writes)
        if self.protocol == "openai":
            written.add("30m")  # an implicit cache breakpoint is written by default
        if written:
            dimensions.append("input.cache_write.text")
        dimensions += [f"input.cache_write_{r}.text" for r in CACHE_RETENTIONS if r in written]
        return tuple(dimensions)

    @property
    def output_dimensions(self) -> tuple[str, ...]:
        if self.api == "embeddings":
            return ()
        if self.protocol == "google" and self.reasoning_disabled:
            return ("output.text",)
        return ("output.text", "output.reasoning")

    def to_json_dict(self) -> dict[str, Any]:
        """The wire form. Provider, API and model travel beside it, as in every request."""
        return {
            "v": MEASUREMENT_VERSION,
            "protocol": self.protocol,
            "text_bytes": self.text_bytes,
            "messages": self.messages,
            "tools": self.tools,
            "token_ids": self.token_ids,
            "output_cap": self.output_cap,
            "choices": self.choices,
            "reasoning_disabled": self.reasoning_disabled,
            "cache_writes": list(self.cache_writes),
            "requested": dict(sorted(self.requested)),
            "unsupported": [f.value for f in self.unsupported],
        }

    @classmethod
    def from_json_dict(
        cls, data: object, *, provider: str, api: str, model: str
    ) -> "RequestMeasurement":
        if not isinstance(data, Mapping):
            raise MeasurementError("a measurement must be an object")
        if data.get("v") != MEASUREMENT_VERSION:
            raise MeasurementVersionError(
                f"unsupported measurement version (this server reads {MEASUREMENT_VERSION})"
            )
        # Names of unknown fields are not repeated: they could be content sent by mistake.
        if set(data) != _FIELDS:
            raise MeasurementError(f"a measurement has exactly the fields {sorted(_FIELDS)}")
        for name in ("cache_writes", "unsupported"):
            values = data[name]
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise MeasurementError(f"{name} must be a list of strings")
        if set(data["unsupported"]) - set(Feature):
            raise MeasurementError("unsupported contains an unknown feature")
        requested = data["requested"]
        if not isinstance(requested, Mapping) or not all(is_token(v) for v in requested.values()):
            raise MeasurementError("requested must map attributes to short identifiers")
        return cls(
            provider=provider,
            api=api,
            model=model,
            protocol=data["protocol"],
            text_bytes=data["text_bytes"],
            messages=data["messages"],
            tools=data["tools"],
            token_ids=data["token_ids"],
            output_cap=data["output_cap"],
            choices=data["choices"],
            reasoning_disabled=data["reasoning_disabled"],
            cache_writes=tuple(data["cache_writes"]),
            requested=conditions(requested),
            unsupported=tuple(Feature(f) for f in data["unsupported"]),
        )


_FIELDS: Final = frozenset(
    {
        "v", "protocol", "text_bytes", "messages", "tools", "token_ids", "output_cap", "choices",
        "reasoning_disabled", "cache_writes", "requested", "unsupported",
    }
)  # fmt: skip


def _count(name: str, value: object, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise MeasurementError(f"{name} must be an integer in [{low}, {high}]")
