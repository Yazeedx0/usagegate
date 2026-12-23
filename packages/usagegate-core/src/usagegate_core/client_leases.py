import hashlib
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from usagegate_core.admission import (
    AdmissionError,
    BoundQuality,
    _fingerprint,
    _require_int,
    _require_v7,
    normalize_tags,
)
from usagegate_core.measurement import RequestMeasurement

# Client leases and failure policies (ADR-0023; FAILURE_SEMANTICS §4). Pure: no I/O.

MIN_LEASE_TTL_S: Final = 30
MAX_LEASE_TTL_S: Final = 86_400
CLOCK_DRIFT_PERCENT: Final = 1
CLOCK_MARGIN_NS: Final = 2_000_000_000
_KEY_BYTES: Final = 32


class FailurePolicy(StrEnum):
    """What a call may do while admission is unavailable. The strictest on the chain applies."""

    FAIL_CLOSED = "fail_closed"
    CLIENT_LEASE = "client_lease"
    FAIL_OPEN = "fail_open"


@dataclass(frozen=True, slots=True)
class LeaseSecret:
    """Proof that a renewal or a return comes from the lease's holder.

    ``value`` renews and stays in memory. ``return_key`` = SHA-256(value) is kept in the spool so
    that an adopting process can return the lease; it cannot be turned back into ``value``. The
    server stores only ``verifier`` = SHA-256(return_key).
    """

    value: bytes = field(repr=False)

    @classmethod
    def new(cls) -> "LeaseSecret":
        return cls(secrets.token_bytes(_KEY_BYTES))

    @property
    def return_key(self) -> bytes:
        return hashlib.sha256(self.value).digest()

    @property
    def verifier(self) -> bytes:
        return hashlib.sha256(self.return_key).digest()


@dataclass(frozen=True, slots=True, kw_only=True)
class LeaseRequest:
    """A grant request. The server decides amount and lifetime from the budget's configuration."""

    lease_id: uuid.UUID
    tags: Mapping[str, str]
    holder_instance_id: str
    verifier: bytes = field(repr=False)
    customer: str | None = None
    fingerprint: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _require_v7("lease_id", self.lease_id)
        if len(self.verifier) != _KEY_BYTES:
            raise AdmissionError(f"verifier must be {_KEY_BYTES} bytes")
        object.__setattr__(self, "tags", normalize_tags(self.tags, self.customer))
        object.__setattr__(
            self,
            "fingerprint",
            _fingerprint(
                "client_lease",
                {
                    "lease_id": str(self.lease_id),
                    "tags": self.tags,
                    "holder_instance_id": self.holder_instance_id,
                    "verifier": self.verifier.hex(),
                },
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class OfflineCall:
    """What an admission request would have said about a call that was not admitted online."""

    logical_call_id: uuid.UUID
    bound_nano: int
    bound_quality: BoundQuality
    provider: str
    api: str
    model: str
    lease_seconds: int
    measurement: RequestMeasurement | None = None
    """What the bound was computed from, with ``envelope_id``. Absent for a caller's own bound."""
    envelope_id: str | None = None

    def to_json_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "logical_call_id": str(self.logical_call_id),
            "bound_nano": self.bound_nano,
            "bound_quality": self.bound_quality.value,
            "provider": self.provider,
            "api": self.api,
            "model": self.model,
            "lease_seconds": self.lease_seconds,
        }
        if self.measurement is not None:
            body |= {
                "measurement": self.measurement.to_json_dict(),
                "envelope_id": self.envelope_id,
            }
        return body


def local_lifetime_ns(lifetime_ms: int) -> int:
    """How long a holder may debit, counted on its monotonic clock from *before* it sent the
    request: the server's lifetime minus clock-rate drift and a fixed margin, never negative.

    Expiring early only costs a direct admission. Expiring late cannot create capacity either
    (a late debit consumes counted exposure, LS3); it would only be flagged.
    """
    _require_int("lifetime_ms", lifetime_ms, 0, MAX_LEASE_TTL_S * 1000)
    lifetime = lifetime_ms * 1_000_000
    return max(0, lifetime - lifetime * CLOCK_DRIFT_PERCENT // 100 - CLOCK_MARGIN_NS)
