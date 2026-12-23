import hashlib
import json
import secrets
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from usagegate_core.measurement import RequestMeasurement

if TYPE_CHECKING:
    from usagegate_core.bounds.envelope import CostEnvelope

# Admission contract shared by the SDK and the server (FINANCIAL_INVARIANTS I1, ARCHITECTURE §4.2).
# Pure: no I/O. The fingerprint is the idempotency check: a replay with the same reservation_id
# and fingerprint returns the stored decision; the same id with a different fingerprint is an
# explicit IDEMPOTENCY_CONFLICT, never a second admission.

MAX_BOUND_NANO: Final = 10**18
"""Largest admissible bound or limit ($1e9), keeping every counter sum far inside int64."""
MAX_TAGS: Final = 32
MAX_TAG_LENGTH: Final = 128
MAX_MEASUREMENTS: Final = 100
"""Requests of a provider batch that one reservation can cover."""
MAX_LEASE_SECONDS: Final = 3_600
MAX_NAME_LENGTH: Final = 256
FINGERPRINT_VERSION: Final = 1
_UUID_V7: Final = 7


class AdmissionError(ValueError):
    """An admission request is malformed (rejected before any database work)."""


class BoundQuality(StrEnum):
    """Quality of the bound being reserved (mirrors ``usagegate_core.bounds.BoundQuality``)."""

    VERIFIED = "verified"
    PROVISIONAL = "provisional"
    PARTIAL = "partial"


class Decision(StrEnum):
    ADMITTED = "admitted"
    DENIED = "denied"


def new_reservation_id() -> uuid.UUID:
    """A UUIDv7 (RFC 9562): 48-bit Unix milliseconds, version, variant, 74 random bits."""
    millis = time.time_ns() // 1_000_000
    value = (millis & ((1 << 48) - 1)) << 80
    value |= _UUID_V7 << 76
    value |= secrets.randbits(12) << 64
    value |= 0b10 << 62
    value |= secrets.randbits(62)
    return uuid.UUID(int=value)


def _require_v7(name: str, value: object) -> None:
    if not isinstance(value, uuid.UUID) or value.version != _UUID_V7:
        raise AdmissionError(f"{name} must be a UUIDv7, got {value!r}")


def _require_int(name: str, value: int, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise AdmissionError(f"{name} must be an int in [{low}, {high}], got {value!r}")


def _require_name(name: str, value: object) -> None:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME_LENGTH:
        raise AdmissionError(f"{name} must be a non-empty string of at most {MAX_NAME_LENGTH}")


def _fingerprint(kind: str, payload: Mapping[str, object]) -> bytes:
    canonical = json.dumps(
        {"kind": kind, "v": FINGERPRINT_VERSION, **payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def _merge_customer(tags: dict[str, str], customer: str | None) -> dict[str, str]:
    if customer is not None:
        if not 0 < len(customer) <= MAX_TAG_LENGTH:
            raise AdmissionError("customer must be a non-empty identifier")
        if "customer" in tags and tags["customer"] != customer:
            raise AdmissionError("customer identity conflicts with the customer tag")
        tags["customer"] = customer
    return tags


def normalize_tags(raw: Mapping[str, str], customer: str | None) -> dict[str, str]:
    """Validated tags in canonical order, with the trusted customer identity merged in."""
    if not isinstance(raw, Mapping):
        raise AdmissionError("tags must be a mapping")
    if len(raw) > MAX_TAGS:
        raise AdmissionError(f"tags must be a mapping of at most {MAX_TAGS} entries")
    tags: dict[str, str] = {}
    for key, value in raw.items():
        for item in (key, value):
            if not isinstance(item, str):
                raise AdmissionError("tag keys and values must be strings")
            if not 0 < len(item) <= MAX_TAG_LENGTH:
                raise AdmissionError(
                    f"tag keys and values must be non-empty strings of at most "
                    f"{MAX_TAG_LENGTH} characters, got {item!r}"
                )
        if value == "*":
            raise AdmissionError("'*' is reserved for template selectors")
        tags[key] = value
    return dict(sorted(_merge_customer(tags, customer).items()))


@dataclass(frozen=True, slots=True, kw_only=True)
class AdmissionRequest:
    """One reservation of ``bound_nano`` against every budget node the tags select.

    ``tags`` select the chain server-side (ARCHITECTURE §4.1); they are trusted application
    input, not a security boundary. Every field is immutable for a given ``reservation_id``.
    """

    reservation_id: uuid.UUID
    logical_call_id: uuid.UUID
    tags: Mapping[str, str]
    bound_nano: int
    bound_quality: BoundQuality
    provider: str
    api: str
    model: str
    lease_seconds: int
    customer: str | None = None
    """Trusted application customer identity; merged into tags and validated by the server."""
    fingerprint: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _require_v7("reservation_id", self.reservation_id)
        if not isinstance(self.logical_call_id, uuid.UUID):
            raise AdmissionError("logical_call_id must be a UUID")
        _require_int("bound_nano", self.bound_nano, 1, MAX_BOUND_NANO)
        _require_int("lease_seconds", self.lease_seconds, 1, MAX_LEASE_SECONDS)
        object.__setattr__(self, "bound_quality", BoundQuality(self.bound_quality))
        for name in ("provider", "api", "model"):
            _require_name(name, getattr(self, name))
        object.__setattr__(self, "tags", normalize_tags(self.tags, self.customer))
        object.__setattr__(
            self,
            "fingerprint",
            _fingerprint(
                "admission",
                {
                    "reservation_id": str(self.reservation_id),
                    "logical_call_id": str(self.logical_call_id),
                    "tags": self.tags,
                    "bound_nano": self.bound_nano,
                    "bound_quality": self.bound_quality.value,
                    "provider": self.provider,
                    "api": self.api,
                    "model": self.model,
                    "lease_seconds": self.lease_seconds,
                    "customer": self.customer,
                },
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class MeasuredRequest:
    """As :class:`AdmissionRequest`, but the server computes the bound from ``measurements``.

    There is one measurement per provider request: several only for a provider batch, whose
    requests use one model and share a reservation. The bound is not part of the identity of the
    request: a retry after a price change is still the same admission, and is answered with the
    bound that was reserved.
    """

    reservation_id: uuid.UUID
    logical_call_id: uuid.UUID
    tags: Mapping[str, str]
    measurements: tuple[RequestMeasurement, ...]
    require_verified: bool
    """Refuse the call unless every billable dimension has a VERIFIED bound."""
    lease_seconds: int
    customer: str | None = None
    fingerprint: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _require_v7("reservation_id", self.reservation_id)
        if not isinstance(self.logical_call_id, uuid.UUID):
            raise AdmissionError("logical_call_id must be a UUID")
        if not 1 <= len(self.measurements) <= MAX_MEASUREMENTS:
            raise AdmissionError(f"send between 1 and {MAX_MEASUREMENTS} measurements")
        first = self.measurements[0]
        if any(
            (m.provider, m.api, m.model) != (first.provider, first.api, first.model)
            for m in self.measurements
        ):
            raise AdmissionError("the requests of one reservation use one model of one API")
        _require_int("lease_seconds", self.lease_seconds, 1, MAX_LEASE_SECONDS)
        object.__setattr__(self, "tags", normalize_tags(self.tags, self.customer))
        object.__setattr__(
            self,
            "fingerprint",
            _fingerprint(
                "measured_admission",
                {
                    "reservation_id": str(self.reservation_id),
                    "logical_call_id": str(self.logical_call_id),
                    "tags": self.tags,
                    "provider": first.provider,
                    "api": first.api,
                    "model": first.model,
                    "measurements": [m.to_json_dict() for m in self.measurements],
                    "require_verified": self.require_verified,
                    "lease_seconds": self.lease_seconds,
                    "customer": self.customer,
                },
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TopUpRequest:
    """An additional hold on an admitted reservation (same logical call, e.g. a retry)."""

    reservation_id: uuid.UUID
    topup_id: uuid.UUID
    amount_nano: int
    fingerprint: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _require_v7("reservation_id", self.reservation_id)
        _require_v7("topup_id", self.topup_id)
        _require_int("amount_nano", self.amount_nano, 1, MAX_BOUND_NANO)
        object.__setattr__(
            self,
            "fingerprint",
            _fingerprint(
                "topup",
                {
                    "reservation_id": str(self.reservation_id),
                    "topup_id": str(self.topup_id),
                    "amount_nano": self.amount_nano,
                },
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class AdmissionResult:
    """The durable decision for one admission or top-up (replayed verbatim on retries)."""

    reservation_id: uuid.UUID
    decision: Decision
    state: str
    hold_nano: int
    deadline: datetime | None
    denied_node: uuid.UUID | None = None
    denied_reason: str | None = None
    replay: bool = False
    """True when this call returned a decision committed by an earlier identical request."""
    bound_nano: int | None = None
    """For a measured request: the server's bound for one attempt."""
    bound_quality: BoundQuality | None = None
    reasons: tuple[str, ...] = ()
    """Why the bound is not VERIFIED."""
    envelope: "CostEnvelope | None" = None
    """The rates behind the bound."""
    prices: str | None = None
    """The revision of the prices they come from."""
    envelope_lifetime_ms: int = 0
    """How long the rates may be used without asking again, from before the request was sent."""
