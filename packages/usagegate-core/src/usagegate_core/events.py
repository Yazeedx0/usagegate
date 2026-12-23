import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from usagegate_core.admission import (
    MAX_BOUND_NANO,
    MAX_LEASE_SECONDS,
    MAX_TAG_LENGTH,
    MAX_TAGS,
    BoundQuality,
)
from usagegate_core.client_leases import OfflineCall
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.money import INT64_MAX
from usagegate_core.pricing.catalog import Conditions, conditions
from usagegate_core.providers import interpret
from usagegate_core.report import ReportFact
from usagegate_core.usage import (
    InvalidUsageError,
    Quantities,
    UsageRecord,
    UsageStatus,
    require_dimension,
)

SCHEMA_VERSION: Final = 2
"""Version 2 adds usage reports and the measurement of offline calls. A fact without them is
written as version 1, so it is the same fact for every server and in every spool."""
MAX_EVENTS_PER_BATCH: Final = 1_000
MAX_ATTEMPTS: Final = 1_000
_INSTANCE_ID = re.compile(r"[A-Za-z0-9._:-]{1,96}")
_RETURN_KEY = re.compile(r"[0-9a-f]{64}")
_UUID_V7: Final = 7
_NAME_LIMIT: Final = 256


class FactError(ValueError):
    """A fact is malformed. It is rejected at ingest and never reaches the ledger."""


class FactKind(StrEnum):
    ATTEMPT_INTENT = "attempt_intent"
    """P2: the dispatch intent of attempt k, fsync'd before the request is sent."""
    ATTEMPT_FINISHED = "attempt_finished"
    """O5: what is known about one attempt's billing (usage, outcome or proof)."""
    RESERVATION_ABANDONED = "reservation_abandoned"
    """The SDK gave up before dispatching anything (release proof ``abandoned_before_dispatch``)."""
    RESERVATION_SETTLED = "reservation_settled"
    """The call is over and made exactly ``attempts`` attempts."""
    RESERVATION_RELEASED = "reservation_released"
    """An adopting process proves non-dispatch from an intact spool (``no_dispatch_intent``)."""
    LEASE_DEBIT = "lease_debit"
    """A call admitted from a client lease; committed together with its first intent."""
    LEASE_RETURNED = "lease_returned"
    """The holder stopped using a client lease after debit number ``lease_seq``."""
    UNENFORCED_CALL = "unenforced_call"
    """A call dispatched without admission under an acknowledged ``fail_open`` policy."""


class AttemptOutcome(StrEnum):
    UNCERTAIN = "uncertain"
    NOT_DISPATCHED = "not_dispatched"
    REJECTED_UNBILLED = "rejected_unbilled"
    LOWER_BOUND = "lower_bound"
    EXACT = "exact"
    REPORTED = "reported"
    """The fact carries what the provider reported; the server decides what it proves. Stored
    facts have one of the outcomes above, see :func:`resolve`."""


def usage_outcome(record: UsageRecord) -> AttemptOutcome:
    """O5 outcome of a completed attempt from its provider-reported usage (R8)."""
    if record.status is UsageStatus.COMPLETE and record.confirmed:
        return AttemptOutcome.EXACT
    if record.status is UsageStatus.PARTIAL and (record.confirmed or record.lower_bounds):
        return AttemptOutcome.LOWER_BOUND
    return AttemptOutcome.UNCERTAIN


def _require_v7(name: str, value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID) or value.version != _UUID_V7:
        raise FactError(f"{name} must be a UUIDv7, got {value!r}")
    return value


def _require_int(name: str, value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise FactError(f"{name} must be an int in [{low}, {high}], got {value!r}")
    return value


def _require_text(name: str, value: object, limit: int = _NAME_LIMIT) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise FactError(f"{name} must be a non-empty string of at most {limit} characters")
    return value


def _require_time(name: str, value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise FactError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _quantities(name: str, value: Mapping[str, int]) -> Quantities:
    try:
        pairs = sorted(value.items())
        for dimension, quantity in pairs:
            require_dimension(dimension)
            _require_int(f"{name}[{dimension}]", quantity, 0, INT64_MAX)
    except InvalidUsageError as error:
        raise FactError(f"{name}: {error}") from error
    return tuple(pairs)


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageFact:
    """Normalized provider usage of one attempt, as the SDK observed it.

    Only ``confirmed`` and ``lower_bounds`` (provider-reported) can ever be priced. ``estimated``
    is carried for diagnostics and is never a charge (R8).
    """

    provider: str
    api: str
    model_requested: str
    model: str | None
    status: UsageStatus
    confirmed: Quantities = ()
    lower_bounds: Quantities = ()
    estimated: Quantities = ()
    unknown: tuple[str, ...] = ()
    attributes: Conditions = frozenset()
    requested: Conditions = frozenset()
    occurred_at: datetime
    source: str

    def __post_init__(self) -> None:
        for name in ("provider", "api", "model_requested", "source"):
            _require_text(name, getattr(self, name))
        if self.model is not None:
            _require_text("model", self.model)
        object.__setattr__(self, "status", UsageStatus(self.status))
        object.__setattr__(self, "occurred_at", _require_time("occurred_at", self.occurred_at))
        object.__setattr__(self, "confirmed", _quantities("confirmed", dict(self.confirmed)))
        object.__setattr__(
            self, "lower_bounds", _quantities("lower_bounds", dict(self.lower_bounds))
        )
        object.__setattr__(self, "estimated", _quantities("estimated", dict(self.estimated)))
        object.__setattr__(self, "unknown", tuple(sorted(set(self.unknown))))
        try:
            for dimension in self.unknown:
                require_dimension(dimension)
            self.to_usage_record()  # reuses the M2 consistency rules (U1/U2)
        except InvalidUsageError as error:
            raise FactError(f"usage is inconsistent: {error}") from error

    @classmethod
    def from_record(
        cls,
        record: UsageRecord,
        *,
        model_requested: str,
        occurred_at: datetime,
        requested: Mapping[str, str] | None = None,
    ) -> "UsageFact":
        return cls(
            provider=record.provider,
            api=record.api,
            model_requested=model_requested,
            model=record.model,
            status=record.status,
            confirmed=record.confirmed,
            lower_bounds=record.lower_bounds,
            estimated=record.estimated,
            unknown=record.unknown,
            attributes=record.attributes,
            requested=conditions(dict(requested or {})),
            occurred_at=occurred_at,
            source=record.source,
        )

    def to_usage_record(self) -> UsageRecord:
        return UsageRecord(
            provider=self.provider,
            api=self.api,
            model=self.model,
            status=self.status,
            confirmed=self.confirmed,
            lower_bounds=self.lower_bounds,
            estimated=self.estimated,
            unknown=self.unknown,
            attributes=self.attributes,
            source=self.source,
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "api": self.api,
            "model_requested": self.model_requested,
            "model": self.model,
            "status": self.status.value,
            "confirmed": dict(self.confirmed),
            "lower_bounds": dict(self.lower_bounds),
            "estimated": dict(self.estimated),
            "unknown": list(self.unknown),
            "attributes": dict(self.attributes),
            "requested": dict(self.requested),
            "occurred_at": self.occurred_at.isoformat(),
            "source": self.source,
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> "UsageFact":
        _only_keys("usage", data, _USAGE_KEYS)
        try:
            return cls(
                provider=data["provider"],
                api=data["api"],
                model_requested=data["model_requested"],
                model=data["model"],
                status=UsageStatus(data["status"]),
                confirmed=tuple(data["confirmed"].items()),
                lower_bounds=tuple(data["lower_bounds"].items()),
                estimated=tuple(data["estimated"].items()),
                unknown=tuple(data["unknown"]),
                attributes=conditions(data["attributes"]),
                requested=conditions(data["requested"]),
                occurred_at=_parse_time(data["occurred_at"]),
                source=data["source"],
            )
        except (KeyError, AttributeError, TypeError, ValueError) as error:
            raise FactError(f"usage: {error}") from error


_USAGE_KEYS: Final = frozenset(
    {
        "provider", "api", "model_requested", "model", "status", "confirmed", "lower_bounds",
        "estimated", "unknown", "attributes", "requested", "occurred_at", "source",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True, kw_only=True)
class ReleaseEvidence:
    """What an adopting process asserts about the intact spool of a crashed instance (§2.3)."""

    spool_instance_id: str
    highest_local_seq: int
    integrity_ok: bool
    gap_free: bool

    def __post_init__(self) -> None:
        if not _INSTANCE_ID.fullmatch(self.spool_instance_id):
            raise FactError("spool_instance_id must be 1-96 characters of [A-Za-z0-9._:-]")
        _require_int("highest_local_seq", self.highest_local_seq, 0, INT64_MAX)
        for name in ("integrity_ok", "gap_free"):
            if not isinstance(getattr(self, name), bool):
                raise FactError(f"{name} must be a boolean")


@dataclass(frozen=True, slots=True, kw_only=True)
class Fact:
    """One immutable fact in the SDK's spool and the server's inbox (DATA_MODEL §4).

    ``local_seq`` is gap-free per ``instance_id`` and powers the intact-spool check;
    ``sequence`` is per reservation and only orders facts for display and tie-breaks. The
    server applies facts as a *set* (order and duplicates do not change the ledger).
    """

    event_id: uuid.UUID
    instance_id: str
    local_seq: int
    sequence: int
    reservation_id: uuid.UUID
    occurred_at: datetime
    kind: FactKind
    attempt_no: int | None = None
    intent_id: uuid.UUID | None = None
    outcome: AttemptOutcome | None = None
    http_status: int | None = None
    provider_request_id: str | None = None
    error_class: str | None = None
    usage: UsageFact | None = None
    report: ReportFact | None = None
    attempts: int | None = None
    tags: tuple[tuple[str, str], ...] | None = None
    evidence: ReleaseEvidence | None = None
    call: OfflineCall | None = None
    lease_id: uuid.UUID | None = None
    lease_seq: int | None = None
    return_key: str | None = None
    activation_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        _require_v7("event_id", self.event_id)
        _require_v7("reservation_id", self.reservation_id)
        if not _INSTANCE_ID.fullmatch(self.instance_id):
            raise FactError("instance_id must be 1-96 characters of [A-Za-z0-9._:-]")
        _require_int("local_seq", self.local_seq, 1, INT64_MAX)
        _require_int("sequence", self.sequence, 1, INT64_MAX)
        object.__setattr__(self, "occurred_at", _require_time("occurred_at", self.occurred_at))
        object.__setattr__(self, "kind", FactKind(self.kind))
        if self.outcome is not None:
            object.__setattr__(self, "outcome", AttemptOutcome(self.outcome))
        getattr(self, f"_check_{self.kind.value}")()

    # ---------------------------------------------------------------- per-kind rules
    def _only(self, *allowed: str) -> None:
        extra = [n for n in _OPTIONAL if n not in allowed and getattr(self, n) is not None]
        if extra:
            raise FactError(f"{self.kind.value} must not carry {', '.join(extra)}")

    def _check_attempt_intent(self) -> None:
        self._only("attempt_no", "intent_id")
        self._attempt_identity()

    def _attempt_identity(self) -> None:
        _require_int("attempt_no", self.attempt_no, 1, MAX_ATTEMPTS)
        _require_v7("intent_id", self.intent_id)

    def _check_attempt_finished(self) -> None:
        self._only(
            "attempt_no", "intent_id", "outcome", "http_status", "provider_request_id",
            "error_class", "usage", "report",
        )  # fmt: skip
        self._attempt_identity()
        if self.outcome is None:
            raise FactError("attempt_finished needs an outcome")
        if self.http_status is not None:
            _require_int("http_status", self.http_status, 100, 599)
        if self.provider_request_id is not None:
            _require_text("provider_request_id", self.provider_request_id)
        if self.error_class is not None:
            _require_text("error_class", self.error_class)
        self._check_outcome_usage(self.outcome, self.usage)

    def _check_outcome_usage(self, outcome: AttemptOutcome, usage: UsageFact | None) -> None:
        if outcome is AttemptOutcome.REPORTED:
            if self.report is None or usage is not None:
                raise FactError("a reported attempt needs a usage report and no usage")
        elif outcome is AttemptOutcome.EXACT:
            if usage is None or usage.status is not UsageStatus.COMPLETE or not usage.confirmed:
                raise FactError("an exact attempt needs COMPLETE usage with confirmed quantities")
        elif outcome is AttemptOutcome.LOWER_BOUND:
            if usage is None or not (usage.confirmed or usage.lower_bounds):
                raise FactError("a lower_bound attempt needs provider-reported quantities")
        elif outcome is AttemptOutcome.UNCERTAIN:
            if usage is not None and (usage.confirmed or usage.lower_bounds):
                raise FactError(
                    "an uncertain attempt cannot carry provider-reported quantities; "
                    "use lower_bound or exact"
                )
        elif usage is not None or self.report is not None:
            raise FactError(f"a {outcome.value} attempt carries no usage")
        elif outcome is AttemptOutcome.REJECTED_UNBILLED and (
            self.http_status is None or self.error_class is None
        ):
            raise FactError("rejected_unbilled needs http_status and error_class")

    def _check_reservation_abandoned(self) -> None:
        self._only()

    def _check_reservation_settled(self) -> None:
        self._only("attempts", "tags")
        _require_int("attempts", self.attempts, 0, MAX_ATTEMPTS)
        self._check_tags()

    def _check_tags(self) -> None:
        if self.tags is None or len(self.tags) > MAX_TAGS:
            raise FactError(f"tags must be a mapping of at most {MAX_TAGS} entries")
        for key, value in self.tags:
            _require_text("tag key", key, MAX_TAG_LENGTH)
            _require_text("tag value", value, MAX_TAG_LENGTH)

    def _check_reservation_released(self) -> None:
        self._only("evidence")
        if self.evidence is None:
            raise FactError("reservation_released needs spool evidence")

    def _check_lease_debit(self) -> None:
        self._only("call", "tags", "lease_id", "lease_seq")
        _require_v7("lease_id", self.lease_id)
        _require_int("lease_seq", self.lease_seq, 1, INT64_MAX)
        self._check_offline_call()

    def _check_unenforced_call(self) -> None:
        self._only("call", "tags", "activation_id")
        _require_v7("activation_id", self.activation_id)
        self._check_offline_call()

    def _check_offline_call(self) -> None:
        self._check_tags()
        call = self.call
        if call is None:
            raise FactError(f"{self.kind.value} needs the call it describes")
        if not isinstance(call.logical_call_id, uuid.UUID):
            raise FactError("logical_call_id must be a UUID")
        if not isinstance(call.bound_quality, BoundQuality):
            raise FactError("bound_quality must be a BoundQuality")
        _require_int("bound_nano", call.bound_nano, 1, MAX_BOUND_NANO)
        _require_int("lease_seconds", call.lease_seconds, 1, MAX_LEASE_SECONDS)
        for name in ("provider", "api", "model"):
            _require_text(name, getattr(call, name))
        if (call.measurement is None) is not (call.envelope_id is None):
            raise FactError("measurement and envelope_id belong together")
        if call.envelope_id is not None:
            _require_text("envelope_id", call.envelope_id)

    def _check_lease_returned(self) -> None:
        self._only("lease_seq", "return_key")
        _require_int("lease_seq", self.lease_seq, 0, INT64_MAX)
        if not isinstance(self.return_key, str) or not _RETURN_KEY.fullmatch(self.return_key):
            raise FactError("return_key must be 64 lowercase hexadecimal characters")

    # ---------------------------------------------------------------- serialization
    @property
    def version(self) -> int:
        measured = self.call is not None and self.call.measurement is not None
        return SCHEMA_VERSION if measured or self.report is not None else 1

    def to_json_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "v": self.version,
            "event_id": str(self.event_id),
            "instance_id": self.instance_id,
            "local_seq": self.local_seq,
            "sequence": self.sequence,
            "reservation_id": str(self.reservation_id),
            "occurred_at": self.occurred_at.isoformat(),
            "kind": self.kind.value,
        }
        if self.attempt_no is not None:
            body["attempt_no"] = self.attempt_no
        if self.intent_id is not None:
            body["intent_id"] = str(self.intent_id)
        if self.outcome is not None:
            body["outcome"] = self.outcome.value
        for name in ("http_status", "provider_request_id", "error_class", "attempts"):
            if getattr(self, name) is not None:
                body[name] = getattr(self, name)
        if self.usage is not None:
            body["usage"] = self.usage.to_json_dict()
        if self.report is not None:
            body["report"] = self.report.to_json_dict()
        if self.tags is not None:
            body["tags"] = dict(self.tags)
        if self.evidence is not None:
            body["evidence"] = {
                "spool_instance_id": self.evidence.spool_instance_id,
                "highest_local_seq": self.evidence.highest_local_seq,
                "integrity_ok": self.evidence.integrity_ok,
                "gap_free": self.evidence.gap_free,
            }
        if self.call is not None:
            body["call"] = self.call.to_json_dict()
        for name in ("lease_id", "activation_id", "lease_seq", "return_key"):
            if (value := getattr(self, name)) is not None:
                body[name] = str(value) if isinstance(value, uuid.UUID) else value
        return body

    def canonical_json(self) -> str:
        return json.dumps(
            self.to_json_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def payload_hash(self) -> bytes:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).digest()

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> "Fact":
        if not isinstance(data, Mapping):
            raise FactError("a fact must be a JSON object")
        if data.get("v") not in (1, SCHEMA_VERSION):
            raise FactError(f"unsupported fact schema version {data.get('v')!r}")
        _only_keys("fact", data, _FACT_KEYS)
        try:
            evidence = data.get("evidence")
            tags = data.get("tags")
            fact = cls(
                event_id=_parse_uuid(data["event_id"]),
                instance_id=data["instance_id"],
                local_seq=data["local_seq"],
                sequence=data["sequence"],
                reservation_id=_parse_uuid(data["reservation_id"]),
                occurred_at=_parse_time(data["occurred_at"]),
                kind=FactKind(data["kind"]),
                attempt_no=data.get("attempt_no"),
                intent_id=_parse_uuid(data["intent_id"]) if "intent_id" in data else None,
                outcome=AttemptOutcome(data["outcome"]) if "outcome" in data else None,
                http_status=data.get("http_status"),
                provider_request_id=data.get("provider_request_id"),
                error_class=data.get("error_class"),
                usage=UsageFact.from_json_dict(data["usage"]) if "usage" in data else None,
                report=ReportFact.from_json_dict(data["report"]) if "report" in data else None,
                attempts=data.get("attempts"),
                tags=tuple(sorted(tags.items())) if isinstance(tags, Mapping) else tags,
                evidence=_evidence(evidence) if evidence is not None else None,
                call=_offline_call(data["call"]) if "call" in data else None,
                lease_id=_parse_uuid(data["lease_id"]) if "lease_id" in data else None,
                lease_seq=data.get("lease_seq"),
                return_key=data.get("return_key"),
                activation_id=(
                    _parse_uuid(data["activation_id"]) if "activation_id" in data else None
                ),
            )
        except (KeyError, AttributeError, TypeError, ValueError) as error:
            if isinstance(error, FactError):
                raise
            raise FactError(f"malformed fact: {error}") from error
        if fact.version != data["v"]:
            raise FactError("the schema version does not match the fact's content")
        return fact


_OPTIONAL: Final = (
    "attempt_no", "intent_id", "outcome", "http_status", "provider_request_id", "error_class",
    "usage", "report", "attempts", "tags", "evidence", "call", "lease_id", "lease_seq",
    "return_key", "activation_id",
)  # fmt: skip
_FACT_KEYS: Final = frozenset(
    {
        "v",
        "event_id",
        "instance_id",
        "local_seq",
        "sequence",
        "reservation_id",
        "occurred_at",
        "kind",
        *_OPTIONAL,
    }
)


def resolve(fact: Fact) -> Fact:
    """The fact with the outcome and usage that its report proves (unchanged without a report).

    Interpreting is deterministic, and the report stays with the result: a stored fact can be
    resolved again, by a version that knows more about the provider's counters.
    """
    if fact.report is None:
        return fact
    record = interpret(fact.report.report)
    return replace(
        fact,
        outcome=usage_outcome(record),
        usage=UsageFact.from_record(
            record,
            model_requested=fact.report.model_requested,
            occurred_at=fact.report.occurred_at,
            requested=dict(fact.report.requested),
        ),
    )


def _only_keys(label: str, data: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise FactError(f"{label}: unknown fields {unknown}")


def _parse_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise FactError(f"expected a UUID string, got {value!r}")
    try:
        return uuid.UUID(value)
    except ValueError as error:
        raise FactError(f"invalid UUID {value!r}") from error


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise FactError(f"expected an ISO-8601 timestamp, got {value!r}")
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise FactError(f"invalid timestamp {value!r}") from error


def _evidence(data: object) -> ReleaseEvidence:
    if not isinstance(data, Mapping):
        raise FactError("evidence must be an object")
    _only_keys(
        "evidence",
        data,
        frozenset({"spool_instance_id", "highest_local_seq", "integrity_ok", "gap_free"}),
    )
    return ReleaseEvidence(
        spool_instance_id=data["spool_instance_id"],
        highest_local_seq=data["highest_local_seq"],
        integrity_ok=data["integrity_ok"],
        gap_free=data["gap_free"],
    )


def _offline_call(data: object) -> OfflineCall:
    if not isinstance(data, Mapping):
        raise FactError("call must be an object")
    _only_keys("call", data, frozenset(OfflineCall.__dataclass_fields__))
    names = {name: data[name] for name in ("provider", "api", "model")}
    measurement = data.get("measurement")
    return OfflineCall(
        logical_call_id=_parse_uuid(data["logical_call_id"]),
        bound_nano=data["bound_nano"],
        bound_quality=BoundQuality(data["bound_quality"]),
        lease_seconds=data["lease_seconds"],
        measurement=(
            None if measurement is None else RequestMeasurement.from_json_dict(measurement, **names)
        ),
        envelope_id=data.get("envelope_id"),
        **names,
    )
