import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from importlib import resources
from typing import Final

from usagegate_core.pricing.catalog import require_aware


class BoundProfileError(ValueError):
    """A bound profile is malformed or claims verification without evidence."""


class ProfileStatus(StrEnum):
    VERIFIED = "verified"
    """Backed by official documentation AND a controlled experiment, and not expired."""

    PROVISIONAL = "provisional"
    """Documented or estimated, not experimentally verified. Never eligible for strict budgets."""


class Aspect(StrEnum):
    """The billable aspects a pre-dispatch bound must cover (ADR-0014 dimensions table)."""

    TEXT_INPUT = "text_input"
    """Input tokens ≤ UTF-8 bytes of text + framing overhead (per request/message/tool)."""

    OUTPUT_CAP = "output_cap"
    """The request's output-token cap bounds all billed output, reasoning included."""

    CACHE_PRICING = "cache_pricing"
    """Cache read/write classes that can occur for this request shape are known."""


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundProfile:
    profile_id: str
    provider: str
    api: str
    model_prefix: str
    """Applies to resolved models starting with this prefix ("" = every model of the API)."""
    aspect: Aspect
    status: ProfileStatus
    method: str
    doc_refs: tuple[str, ...] = ()
    experiment_ids: tuple[str, ...] = ()
    verified_at: datetime | None = None
    expires_at: datetime | None = None
    model_versions: tuple[str, ...] = ()
    """Model versions the evidence was gathered on (informational)."""
    per_request_tokens: int = 0
    per_message_tokens: int = 0
    per_tool_tokens: int = 0
    cap_includes_reasoning: bool | None = None
    """For OUTPUT_CAP: True if the cap bounds reasoning tokens, None if unknown."""
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "aspect", Aspect(self.aspect))
        object.__setattr__(self, "status", ProfileStatus(self.status))
        for name in ("verified_at", "expires_at"):
            moment = getattr(self, name)
            if moment is not None:
                object.__setattr__(self, name, require_aware(name, moment))
        for name in ("per_request_tokens", "per_message_tokens", "per_tool_tokens"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise BoundProfileError(f"{self.profile_id}: {name} must be a non-negative int")
        if self.status is ProfileStatus.VERIFIED:
            missing = [
                label
                for label, present in (
                    ("doc_refs", self.doc_refs),
                    ("experiment_ids", self.experiment_ids),
                    ("verified_at", self.verified_at),
                    ("expires_at", self.expires_at),
                )
                if not present
            ]
            if missing:
                raise BoundProfileError(
                    f"{self.profile_id}: VERIFIED requires {', '.join(missing)} "
                    "(documentation AND controlled-experiment evidence)"
                )

    def effective_status(self, at: datetime) -> ProfileStatus:
        """VERIFIED only until ``expires_at``; afterwards it must be re-verified."""
        if (
            self.status is ProfileStatus.VERIFIED
            and self.expires_at is not None
            and at < self.expires_at
        ):
            return ProfileStatus.VERIFIED
        return ProfileStatus.PROVISIONAL


@dataclass(frozen=True, slots=True)
class ProfileRegistry:
    profiles: tuple[BoundProfile, ...]

    def __post_init__(self) -> None:
        ids = [p.profile_id for p in self.profiles]
        if len(ids) != len(set(ids)):
            raise BoundProfileError("duplicate profile ids")

    def lookup(
        self, provider: str, api: str, model: str, aspect: Aspect, *, protocol: str | None = None
    ) -> BoundProfile | None:
        """The applicable profile with the longest matching model prefix.

        A provider without profiles of its own that serves ``protocol``'s API gets that
        protocol's generic profile (empty model prefix), **always downgraded to PROVISIONAL**:
        evidence about one provider never verifies another provider's behaviour.
        """
        own = self._lookup(provider, api, model, aspect)
        if own is not None or protocol is None or protocol == provider:
            return own
        base = self._lookup(protocol, api, "", aspect)
        if base is None:
            return None
        return replace(
            base,
            profile_id=f"{provider}~{base.profile_id}",
            provider=provider,
            status=ProfileStatus.PROVISIONAL,
            doc_refs=(),
            experiment_ids=(),
            verified_at=None,
            expires_at=None,
            notes=f"derived from {base.profile_id}; unverified for {provider}",
        )

    def _lookup(self, provider: str, api: str, model: str, aspect: Aspect) -> BoundProfile | None:
        candidates = [
            p
            for p in self.profiles
            if p.provider == provider
            and p.api == api
            and p.aspect is aspect
            and model.startswith(p.model_prefix)
        ]
        if not candidates:
            return None
        longest = max(len(p.model_prefix) for p in candidates)
        best = [p for p in candidates if len(p.model_prefix) == longest]
        if len(best) > 1:
            raise BoundProfileError(f"ambiguous profiles for {provider}/{api}/{model}/{aspect}")
        return best[0]


_FIELDS: Final = frozenset(BoundProfile.__dataclass_fields__)


def _text(data: Mapping[str, object], key: str, default: str | None = None) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise BoundProfileError(f"profile field {key!r} must be a string")
    return value


def _int(data: Mapping[str, object], key: str) -> int:
    value = data.get(key, 0)
    if type(value) is not int:
        raise BoundProfileError(f"profile field {key!r} must be an integer")
    return value


def _texts(data: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise BoundProfileError(f"profile field {key!r} must be a list of strings")
    return tuple(value)


def _time(data: Mapping[str, object], key: str) -> datetime | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise BoundProfileError(f"profile field {key!r} must be an ISO 8601 string")
    return datetime.fromisoformat(value)


def _profile(data: Mapping[str, object]) -> BoundProfile:
    unknown = set(data) - _FIELDS
    if unknown:
        raise BoundProfileError(f"unknown profile fields {sorted(unknown)}")
    reasoning = data.get("cap_includes_reasoning")
    if reasoning is not None and not isinstance(reasoning, bool):
        raise BoundProfileError("cap_includes_reasoning must be true, false or null")
    return BoundProfile(
        profile_id=_text(data, "profile_id"),
        provider=_text(data, "provider"),
        api=_text(data, "api"),
        model_prefix=_text(data, "model_prefix", ""),
        aspect=Aspect(_text(data, "aspect")),
        status=ProfileStatus(_text(data, "status")),
        method=_text(data, "method"),
        doc_refs=_texts(data, "doc_refs"),
        experiment_ids=_texts(data, "experiment_ids"),
        verified_at=_time(data, "verified_at"),
        expires_at=_time(data, "expires_at"),
        model_versions=_texts(data, "model_versions"),
        per_request_tokens=_int(data, "per_request_tokens"),
        per_message_tokens=_int(data, "per_message_tokens"),
        per_tool_tokens=_int(data, "per_tool_tokens"),
        cap_includes_reasoning=reasoning,
        notes=_text(data, "notes", ""),
    )


def load_profiles(text: str) -> ProfileRegistry:
    raw = json.loads(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), list):
        raise BoundProfileError('expected {"profiles": [...]}')
    entries = raw["profiles"]
    if not all(isinstance(item, dict) for item in entries):
        raise BoundProfileError("every profile must be a JSON object")
    return ProfileRegistry(tuple(_profile(item) for item in entries))


def builtin_profiles() -> ProfileRegistry:
    """The shipped registry (usagegate_core/data/bound_profiles.json)."""
    text = (
        resources.files("usagegate_core").joinpath("data", "bound_profiles.json").read_text("utf-8")
    )
    return load_profiles(text)


def profiles_from(profiles: Iterable[BoundProfile]) -> ProfileRegistry:
    return ProfileRegistry(tuple(profiles))
