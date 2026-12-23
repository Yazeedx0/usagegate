from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from usagegate_core.money import INT64_MAX
from usagegate_core.pricing.catalog import Conditions, conditions
from usagegate_core.pricing.engine import BillableUsage

Facets = frozenset[tuple[str, str]]


class UsageError(Exception):
    """Base class for usage normalization failures."""


class InvalidUsageError(UsageError, ValueError):
    """A provider payload is malformed: wrong type, negative or out-of-range count."""


class InconsistentUsageError(UsageError):
    """Nested counters contradict their parent (e.g. cached tokens > prompt tokens)."""


class UsageNotFinalError(UsageError):
    """Billable usage was requested from a record that is not COMPLETE."""


@dataclass(frozen=True, slots=True)
class DimensionSpec:
    name: str
    facets: Facets
    description: str


def _spec(name: str, description: str, **facets: str) -> DimensionSpec:
    return DimensionSpec(name, frozenset(facets.items()), description)


_MODALITIES: Final = ("text", "audio", "image", "video")


def _token_dimensions() -> list[DimensionSpec]:
    specs: list[DimensionSpec] = []
    tokens = {"family": "tokens"}
    for m in _MODALITIES:
        specs += [
            _spec(
                f"input.{m}", f"uncached {m} input tokens", **tokens, direction="input", modality=m
            ),
            _spec(
                f"input.cache_read.{m}",
                f"{m} input tokens read from a prompt cache",
                **tokens,
                direction="input",
                token_type="cache_read",
                modality=m,
            ),
            _spec(
                f"input.tool.{m}",
                f"{m} tool-execution results fed back to the model as input",
                **tokens,
                direction="input",
                token_type="tool",
                modality=m,
            ),
        ]
    specs.append(
        _spec(
            "input.cache_write.text",
            "input tokens written to a prompt cache, retention not reported",
            **tokens,
            direction="input",
            token_type="cache_write",
            modality="text",
        )
    )
    for ttl in ("5m", "30m", "1h", "12h"):
        specs.append(
            _spec(
                f"input.cache_write_{ttl}.text",
                f"input tokens written to a prompt cache with {ttl} retention",
                **tokens,
                direction="input",
                token_type="cache_write",
                cache_ttl=ttl,
                modality="text",
            )
        )
    specs.append(
        _spec(
            "output.reasoning",
            "output tokens spent on internal reasoning / thinking (billed as output)",
            **tokens,
            direction="output",
            token_type="reasoning",
        )
    )
    specs += [
        _spec(
            f"output.{m}",
            f"{m} output tokens (excluding reasoning)",
            **tokens,
            direction="output",
            modality=m,
        )
        for m in _MODALITIES
    ]
    return specs


DIMENSIONS: Final[Mapping[str, DimensionSpec]] = {
    spec.name: spec
    for spec in (
        *_token_dimensions(),
        _spec(
            "tool.web_search.calls",
            "provider-executed web searches",
            family="tool_calls",
            tool_type="web_search",
        ),
        _spec(
            "tool.web_fetch.calls",
            "provider-executed web page fetches",
            family="tool_calls",
            tool_type="web_fetch",
        ),
        _spec(
            "tool.file_search.calls",
            "provider-executed file / vector-store searches",
            family="tool_calls",
            tool_type="storage_search",
        ),
        _spec(
            "tool.code_interpreter.sessions",
            "provider-hosted code execution sessions",
            family="tool_calls",
            tool_type="code_interpreter",
        ),
        _spec(
            "tool.image_generation.calls",
            "provider-executed image generation tool calls",
            family="tool_calls",
            tool_type="image_generation",
        ),
        _spec(
            "storage.cache.token_hours",
            "explicit prompt-cache storage, token-hours (billed outside individual requests)",
            family="storage",
            token_type="cache",
        ),
    )
}
"""Registry of every billable leaf dimension UsageGate understands."""


def require_dimension(name: object) -> str:
    if not isinstance(name, str) or name not in DIMENSIONS:
        raise InvalidUsageError(f"unknown billable dimension {name!r}")
    return name


def require_count(label: str, value: object) -> int:
    """A provider-reported count: an int (not bool) in [0, 2^63-1]."""
    if type(value) is not int or not 0 <= value <= INT64_MAX:
        raise InvalidUsageError(f"{label} must be an integer in [0, 2^63-1], got {value!r}")
    return value


class UsageStatus(StrEnum):
    COMPLETE = "complete"
    """Final provider-reported usage for every billable dimension of the request."""

    PARTIAL = "partial"
    """Some provider-reported quantities exist, but final usage is unknown."""

    MISSING = "missing"
    """No provider-reported usage at all (e.g. stream cut before any usage event)."""


Quantities = tuple[tuple[str, int], ...]


def _quantities(label: str, items: Iterable[tuple[str, int]]) -> Quantities:
    pairs = sorted(items)
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise InvalidUsageError(f"{label}: duplicate dimensions {names}")
    for name, quantity in pairs:
        require_dimension(name)
        require_count(f"{label}[{name}]", quantity)
    return tuple(pairs)


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageRecord:
    """Normalized usage of one provider attempt, with its evidence class kept explicit."""

    provider: str
    api: str
    model: str | None
    """Model name reported by the provider (may differ from the requested alias)."""
    status: UsageStatus
    confirmed: Quantities = ()
    lower_bounds: Quantities = ()
    estimated: Quantities = ()
    unknown: tuple[str, ...] = ()
    attributes: Conditions = frozenset()
    """Price-relevant facts reported by the provider (service tier, batch, speed, ...)."""
    source: str
    """Where the usage came from, e.g. ``response``, ``stream:final``, ``stream:interrupted``."""
    notes: tuple[str, ...] = ()
    """Explicit statements about defaults applied while normalizing (never silent)."""
    _all: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", UsageStatus(self.status))
        object.__setattr__(self, "confirmed", _quantities("confirmed", self.confirmed))
        object.__setattr__(self, "lower_bounds", _quantities("lower_bounds", self.lower_bounds))
        object.__setattr__(self, "estimated", _quantities("estimated", self.estimated))
        unknown = tuple(sorted(set(self.unknown)))
        for name in unknown:
            require_dimension(name)
        object.__setattr__(self, "unknown", unknown)
        object.__setattr__(self, "attributes", conditions(dict(self.attributes)))
        reported = [n for n, _ in self.confirmed] + [n for n, _ in self.lower_bounds]
        if len(reported) != len(set(reported)):
            raise InvalidUsageError("a dimension cannot be both confirmed and a lower bound")
        if self.status is UsageStatus.COMPLETE and (self.lower_bounds or self.unknown):
            raise InvalidUsageError(
                "COMPLETE usage cannot carry lower bounds or unknown dimensions"
            )
        if self.status is UsageStatus.PARTIAL and not (self.lower_bounds or self.unknown):
            raise InvalidUsageError("PARTIAL usage must name lower bounds or unknown dimensions")
        if self.status is UsageStatus.MISSING and (self.confirmed or self.lower_bounds):
            raise InvalidUsageError("MISSING usage cannot carry provider-reported quantities")
        object.__setattr__(self, "_all", frozenset(reported))

    def quantity(self, dimension: str) -> int | None:
        """Confirmed quantity of a dimension; ``None`` if it was not confirmed (not zero)."""
        return dict(self.confirmed).get(require_dimension(dimension))

    def billable(self) -> BillableUsage:
        """Usage for settlement. Only final provider-reported usage is billable (R8)."""
        if self.status is not UsageStatus.COMPLETE:
            raise UsageNotFinalError(f"usage is {self.status.value}; final usage is unknown")
        return BillableUsage(self.confirmed)

    def lower_bound_billable(self) -> BillableUsage:
        """Provider-reported quantities that are certainly billed (confirmed + lower bounds).

        For PARTIAL usage this prices the certain part of the charge; the rest of the hold stays
        uncertain (FAILURE_SEMANTICS §2.5). Client estimates are never included.
        """
        if self.status is UsageStatus.MISSING:
            return BillableUsage(())
        return BillableUsage(tuple(sorted((*self.confirmed, *self.lower_bounds))))

    def pricing_attributes(self) -> dict[str, str]:
        return dict(self.attributes)


class LeafBuilder:
    """Collects exclusive leaf quantities while normalizing one provider payload.

    ``take(parent_label, parent, children)`` subtracts nested children from a parent counter and
    raises :class:`InconsistentUsageError` instead of clamping when they exceed it.
    """

    def __init__(self) -> None:
        self._leaves: dict[str, int] = {}
        self.notes: list[str] = []

    def add(self, dimension: str, quantity: int) -> None:
        require_dimension(dimension)
        require_count(dimension, quantity)
        total = self._leaves.get(dimension, 0) + quantity
        self._leaves[dimension] = require_count(dimension, total)

    def remainder(self, parent_label: str, parent: int, children: Mapping[str, int]) -> int:
        """``parent - Σ children`` for counters nested inside ``parent``; never negative."""
        nested = sum(children.values())
        if nested > parent:
            detail = ", ".join(f"{name}={value}" for name, value in children.items() if value)
            raise InconsistentUsageError(f"{detail} exceed {parent_label}={parent}")
        return parent - nested

    def quantities(self) -> Quantities:
        return tuple(sorted(self._leaves.items()))
