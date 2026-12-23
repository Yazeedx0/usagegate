import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from numbers import Real
from typing import Any, Final

from usagegate_core.measurement import NAME_LIMIT, REQUESTED_ATTRIBUTES, is_token
from usagegate_core.money import INT64_MAX
from usagegate_core.pricing.catalog import Conditions, conditions
from usagegate_core.usage import UsageError

# What an SDK tells the server about a provider's answer: the provider's own usage counters,
# without content and without interpretation. What the counters mean, which of them overlap and
# whether they are final is decided by the server (providers/), so correcting it needs no new SDK,
# and a report that was stored can be interpreted again.
#
# `project` keeps the structure of the provider's usage object and drops everything that could be
# content: names must look like identifiers, and text survives only as a short identifier in the
# few fields that decide a price. Both sides apply it, the SDK to write a report and the server
# to check one.

REPORT_VERSION: Final = 1
LABELS: Final = frozenset(
    {
        "service_tier", "serviceTier", "traffic_type", "trafficType", "speed", "inference_geo",
        "modality", "type",
    }
)  # fmt: skip
"""Usage fields whose text decides a price, or which price a counter beside it has."""
UNRECOGNIZED: Final = "unrecognized"
"""Stands for text or a field name that is not an identifier. It matches no price."""
MAX_DEPTH: Final = 4
MAX_ENTRIES: Final = 128
MAX_ITEM_TYPES: Final = 32
MAX_ITEMS: Final = 10**6
_NAME: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_DECIMAL: Final = re.compile(r"-?[0-9]{1,64}(\.[0-9]{1,64})?([eE][+-]?[0-9]{1,3})?")


class ReportError(ValueError):
    """A usage report is malformed, or carries something the contract does not allow."""


class UnreadableUsageError(UsageError):
    """The provider's usage is not an object of a plausible size."""


def label(value: object) -> str | None:
    """Text of a price-relevant field: an identifier, or a marker that no price matches."""
    if not isinstance(value, str) or not value:
        return None
    text = str(getattr(value, "value", value))
    return text if is_token(text) else UNRECOGNIZED


def storable(text: str) -> str:
    """A provider's name for a model, as PostgreSQL can store it."""
    return text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")[:NAME_LIMIT]


def project(usage: object) -> dict[str, Any]:
    """The provider's usage object (JSON or an SDK model) without anything but its counters.

    Integers are kept. Other numbers become decimal strings, so that no language rounds them.
    """
    projected = _Projection(from_wire=False).of(usage, "", 0)
    if not isinstance(projected, dict):
        raise UnreadableUsageError("usage is not an object")
    return projected


def merge(earlier: Mapping[str, Any], later: Mapping[str, Any]) -> dict[str, Any]:
    """Two projected usage objects of one answer: counters of the later one replace earlier ones."""
    merged = {**earlier, **later}
    _Projection(from_wire=True).of(merged, "", 0)
    return merged


class _Projection:
    def __init__(self, *, from_wire: bool) -> None:
        self._from_wire = from_wire
        self._left = MAX_ENTRIES

    def of(self, value: object, name: str, depth: int) -> Any:
        self._left -= 1
        if self._left < 0 or depth > MAX_DEPTH:
            raise UnreadableUsageError("usage is too large")
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            value = dump(mode="json")
        if isinstance(value, Mapping):
            return self._object(value, depth)
        if isinstance(value, list | tuple):
            return [self.of(item, name, depth + 1) for item in value]
        return self._scalar(value, name)

    def _scalar(self, value: object, name: str) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int) and -INT64_MAX <= value <= INT64_MAX:
            return int(value)
        number = isinstance(value, Real | Decimal)
        text = self._decimal(value) if number else value
        if name in LABELS:
            return label(text) or ""
        if isinstance(text, str) and (number or (self._from_wire and _DECIMAL.fullmatch(text))):
            return text
        return ""

    def _object(self, value: Mapping[object, object], depth: int) -> dict[str, Any]:
        kept: dict[str, Any] = {}
        for key, item in value.items():
            projected = self.of(item, str(key), depth + 1)
            if projected is None:
                continue
            if isinstance(key, str) and _NAME.fullmatch(key):
                kept[key] = projected
            elif positive(projected):
                kept[UNRECOGNIZED] = 1
        return kept

    @staticmethod
    def _decimal(value: Any) -> str:
        if isinstance(value, int):
            return str(value) if abs(value) < 10**64 else ""
        text = str(value) if math.isfinite(value) else ""
        return text if _DECIMAL.fullmatch(text) else ""


def positive(value: object) -> bool:
    """Whether a projected value contains a number above zero."""
    if isinstance(value, Mapping):
        return any(positive(v) for v in value.values())
    if isinstance(value, str):
        return _DECIMAL.fullmatch(value) is not None and Decimal(value) > 0
    return type(value) is int and value > 0


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamEnd:
    """How a stream ended. These are observations; whether usage is final follows from them."""

    interrupted: bool
    """The caller stopped reading, or the connection broke."""
    errored: bool
    """The provider sent an error event."""
    ended: bool
    """The provider said that the generation is over."""
    totals: bool
    """The usage that arrived last covers the whole generation, not only a state on the way."""


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageReport:
    """The usage a provider reported for one attempt, not interpreted."""

    provider: str
    api: str
    protocol: str
    """Provider whose response schema the answer follows (differs for compatible APIs)."""
    model: str | None
    usage: Mapping[str, Any] | None
    """The projected usage object. None if there was none, or it could not be read."""
    service_tier: str | None = None
    """Executed tier, where it is reported beside the usage object."""
    status: str | None = None
    items: tuple[tuple[str, int], ...] = ()
    """Number of output items by type (OpenAI Responses): some are billed per call."""
    unreadable: int = 0
    """Events or usage objects that could not be read."""
    stream: StreamEnd | None = None
    """None if the answer was not streamed."""
    batch: bool = False
    """The provider ran the request in a batch."""
    ignored: tuple[str, ...] = ()
    """For providers the application registered: counters that repeat others."""

    def __post_init__(self) -> None:
        for name in ("provider", "api", "protocol"):
            _require_name(name, getattr(self, name))
        if self.model is not None:
            _require_name("model", self.model)
        for name in ("service_tier", "status"):
            if getattr(self, name) is not None and not is_token(getattr(self, name)):
                raise ReportError(f"{name} must be a short identifier")
        if self.usage is not None and _checked(self.usage) != self.usage:
            raise ReportError("usage must be projected")
        object.__setattr__(self, "items", tuple(sorted(self.items)))
        if len(self.items) > MAX_ITEM_TYPES or not all(is_token(k) for k, _ in self.items):
            raise ReportError(f"items must map at most {MAX_ITEM_TYPES} identifiers to counts")
        for count, low in ((self.unreadable, 0), *((n, 1) for _, n in self.items)):
            if type(count) is not int or not low <= count <= MAX_ITEMS:
                raise ReportError("items and unreadable must be small counts")
        object.__setattr__(self, "ignored", tuple(sorted(set(self.ignored))))
        if len(self.ignored) > MAX_ITEM_TYPES or not all(map(_NAME.fullmatch, self.ignored)):
            raise ReportError(f"ignored must name at most {MAX_ITEM_TYPES} counters")
        if type(self.batch) is not bool:
            raise ReportError("batch must be a boolean")


def _checked(usage: object) -> object:
    try:
        return _Projection(from_wire=True).of(usage, "", 0)
    except UnreadableUsageError as error:
        raise ReportError(str(error)) from error


def _require_name(name: str, value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= NAME_LIMIT:
        raise ReportError(f"{name} must have 1 to {NAME_LIMIT} characters")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class ReportFact:
    """A usage report with what is needed to price it: the wire form inside a fact."""

    report: UsageReport
    model_requested: str
    requested: Conditions = frozenset()
    occurred_at: datetime
    sdk: str
    """Name and version of the SDK that wrote it."""

    def __post_init__(self) -> None:
        _require_name("model_requested", self.model_requested)
        if self.occurred_at.utcoffset() is None:
            raise ReportError("occurred_at must be a timezone-aware datetime")
        if not _SDK.fullmatch(self.sdk):
            raise ReportError("sdk must be a name and a version")
        for key, value in self.requested:
            if key not in REQUESTED_ATTRIBUTES or not is_token(value):
                raise ReportError("requested accepts price-relevant parameters only")

    def to_json_dict(self) -> dict[str, Any]:
        report, stream = self.report, self.report.stream
        return {
            "v": REPORT_VERSION,
            "provider": report.provider,
            "api": report.api,
            "protocol": report.protocol,
            "model_requested": self.model_requested,
            "model": report.model,
            "requested": dict(sorted(self.requested)),
            "occurred_at": self.occurred_at.isoformat(),
            "usage": report.usage,
            "service_tier": report.service_tier,
            "status": report.status,
            "items": dict(report.items),
            "unreadable": report.unreadable,
            "stream": None
            if stream is None
            else {name: getattr(stream, name) for name in _STREAM_FIELDS},
            "batch": report.batch,
            "ignored": list(report.ignored),
            "sdk": self.sdk,
        }

    @classmethod
    def from_json_dict(cls, data: object) -> "ReportFact":
        if not isinstance(data, Mapping):
            raise ReportError("a usage report must be an object")
        if data.get("v") != REPORT_VERSION:
            raise ReportError(
                f"unsupported usage report version (this server reads {REPORT_VERSION})"
            )
        # Names of unknown fields are not repeated: they could be content sent by mistake.
        if set(data) != _FIELDS:
            raise ReportError(f"a usage report has exactly the fields {sorted(_FIELDS)}")
        stream = data["stream"]
        if stream is not None and (
            not isinstance(stream, Mapping)
            or set(stream) != set(_STREAM_FIELDS)
            or not all(type(v) is bool for v in stream.values())
        ):
            raise ReportError(f"stream must have the boolean fields {list(_STREAM_FIELDS)}")
        requested, items, ignored = data["requested"], data["items"], data["ignored"]
        if not isinstance(requested, Mapping) or not all(is_token(v) for v in requested.values()):
            raise ReportError("requested must map attributes to short identifiers")
        if not isinstance(items, Mapping):
            raise ReportError("items must be an object")
        if not isinstance(ignored, list) or not all(isinstance(v, str) for v in ignored):
            raise ReportError("ignored must be a list of strings")
        if not isinstance(data["sdk"], str):
            raise ReportError("sdk must be a string")
        usage = data["usage"]
        if usage is not None and not isinstance(usage, Mapping):
            raise ReportError("usage must be an object")
        try:
            occurred_at = datetime.fromisoformat(data["occurred_at"])
        except (TypeError, ValueError):
            raise ReportError("occurred_at must be an ISO-8601 timestamp") from None
        return cls(
            report=UsageReport(
                provider=data["provider"],
                api=data["api"],
                protocol=data["protocol"],
                model=data["model"],
                usage=usage,
                service_tier=data["service_tier"],
                status=data["status"],
                items=tuple(items.items()),
                unreadable=data["unreadable"],
                stream=None if stream is None else StreamEnd(**stream),
                batch=data["batch"],
                ignored=tuple(ignored),
            ),
            model_requested=data["model_requested"],
            requested=conditions(requested),
            occurred_at=occurred_at,
            sdk=data["sdk"],
        )


_SDK: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+/-]{0,95}")
_STREAM_FIELDS: Final = ("interrupted", "errored", "ended", "totals")
_FIELDS: Final = frozenset(
    {
        "v", "provider", "api", "protocol", "model_requested", "model", "requested", "occurred_at",
        "usage", "service_tier", "status", "items", "unreadable", "stream", "batch", "ignored",
        "sdk",
    }
)  # fmt: skip
