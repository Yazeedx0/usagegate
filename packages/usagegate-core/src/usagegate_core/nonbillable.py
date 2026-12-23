import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from importlib import resources
from typing import Final

from usagegate_core.pricing.catalog import require_aware

FORMAT: Final = "usagegate.non-billable-registry/1"


class RegistryError(ValueError):
    """The non-billable registry is malformed or an entry lacks experimental evidence."""


@dataclass(frozen=True, slots=True, kw_only=True)
class NonBillableEntry:
    """A complete provider response verified (E4 X1/X2) never to be billed.

    Mirrors the server's ``non_billable_registry`` table, which re-checks every
    ``rejected_unbilled`` claim at posting time: the SDK claim alone never releases a hold.
    """

    provider: str
    api: str
    http_status: int
    error_type: str
    experiment_ids: tuple[str, ...]
    verified_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if not 400 <= self.http_status <= 499:  # noqa: PLR2004 - HTTP client-error class
            raise RegistryError("only 4xx responses can be registered as non-billable")
        if not self.experiment_ids:
            raise RegistryError("an entry needs controlled-experiment evidence")
        require_aware("verified_at", self.verified_at)
        require_aware("expires_at", self.expires_at)
        if self.expires_at <= self.verified_at:
            raise RegistryError("expires_at must follow verified_at")


@dataclass(frozen=True, slots=True)
class NonBillableRegistry:
    entries: tuple[NonBillableEntry, ...]

    def is_non_billable(
        self, provider: str, api: str, http_status: int, error_type: str, *, at: datetime
    ) -> bool:
        """True only for an unexpired verified entry matching all four keys exactly."""
        require_aware("at", at)
        return any(
            e.provider == provider
            and e.api == api
            and e.http_status == http_status
            and e.error_type == error_type
            and e.verified_at <= at < e.expires_at
            for e in self.entries
        )


def _entry(raw: Mapping[str, object]) -> NonBillableEntry:
    try:
        experiments = raw["experiment_ids"]
        if not isinstance(experiments, list):
            raise RegistryError("experiment_ids must be a list")
        return NonBillableEntry(
            provider=str(raw["provider"]),
            api=str(raw["api"]),
            http_status=int(str(raw["http_status"])),
            error_type=str(raw["error_type"]),
            experiment_ids=tuple(str(e) for e in experiments),
            verified_at=datetime.fromisoformat(str(raw["verified_at"])),
            expires_at=datetime.fromisoformat(str(raw["expires_at"])),
        )
    except (KeyError, ValueError) as error:
        if isinstance(error, RegistryError):
            raise
        raise RegistryError(f"malformed entry: {error}") from error


def load_registry(text: str) -> NonBillableRegistry:
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise RegistryError(f"expected format {FORMAT}")
    entries = data.get("entries")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise RegistryError("entries must be a list of objects")
    return NonBillableRegistry(tuple(_entry(e) for e in entries))


@cache
def builtin_registry() -> NonBillableRegistry:
    """The shipped registry (``data/non_billable_registry.json``); empty until X1/X2 pass."""
    text = (
        resources.files("usagegate_core")
        .joinpath("data", "non_billable_registry.json")
        .read_text("utf-8")
    )
    return load_registry(text)
