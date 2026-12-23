from collections.abc import Mapping
from typing import Any, ClassVar

from usagegate_core.providers.payload import Payload, is_object, read_text
from usagegate_core.report import (
    MAX_ITEMS,
    StreamEnd,
    UnreadableUsageError,
    UsageReport,
    project,
    storable,
)
from usagegate_core.usage import LeafBuilder

# One adapter per provider API, in two halves that meet in a UsageReport:
#
#   collecting    where the API puts its usage, in a response or in the events of a stream.
#                 Runs next to the provider call, in every SDK in its own language.
#   interpreting  what the counters mean: which are nested, exclusive, billed elsewhere.
#                 Runs on the server, only here.


class StreamClosedError(RuntimeError):
    """An event was fed after the report was made: a caller bug, not a provider condition."""


class UsageAdapter:
    PROTOCOL: ClassVar[str]
    API: ClassVar[str]
    DIMENSIONS: ClassVar[tuple[str, ...]]
    """Everything this API can bill. All of it stays unknown while usage is not final."""
    SELF_CONTAINED: ClassVar[bool] = False
    """The closing event holds the whole usage, so nothing that came before it matters."""

    def __init__(self, *, provider: str = "", ignored: frozenset[str] = frozenset()) -> None:
        self._provider = provider or self.PROTOCOL
        self._ignored = ignored
        self._model: str | None = None
        self._usage: dict[str, Any] | None = None
        self._service_tier: str | None = None
        self._status: str | None = None
        self._items: dict[str, int] = {}
        self._unreadable = 0
        self._errored = self._ended = self._totals = False
        self._report: UsageReport | None = None

    # ------------------------------------------------------------------------------ collecting
    def respond(self, response: object) -> UsageReport:
        """The report of an answer that was not streamed."""
        if is_object(response):
            self._read(response)
        else:
            self._unreadable += 1
        return self._close(None)

    def feed(self, event: object) -> None:
        """Take note of one stream event. Unexpected data never raises, because accounting must
        not break the caller's iteration: it is counted, and then usage is not final."""
        if self._report is not None:
            raise StreamClosedError("the stream was already reported")
        if is_object(event):
            self._consume(event)
        else:
            self._unreadable += 1

    def report(self, *, interrupted: bool = False) -> UsageReport:
        """Close the stream. Idempotent. ``interrupted``: the caller stopped reading, was
        cancelled, or lost the connection."""
        if self._report is None:
            self._report = self._close(
                StreamEnd(
                    interrupted=interrupted,
                    errored=self._errored,
                    ended=self._ended,
                    totals=self._totals,
                )
            )
        return self._report

    def _close(self, stream: StreamEnd | None) -> UsageReport:
        return UsageReport(
            provider=self._provider,
            api=self.API,
            protocol=self.PROTOCOL,
            model=self._model,
            usage=self._usage,
            service_tier=self._service_tier,
            status=self._status,
            items=tuple(self._items.items()),
            unreadable=min(self._unreadable, MAX_ITEMS),
            stream=stream,
            ignored=tuple(self._ignored),
        )

    def _name_model(self, source: object, *names: str) -> None:
        if self._model is None and (name := read_text(source, *names)) is not None:
            self._model = storable(name) or None

    def _snapshot(self, usage: object) -> bool:
        """Usage objects are snapshots of the whole answer, never deltas: a later one replaces."""
        if usage is None:
            return False
        try:
            self._usage = project(usage)
        except UnreadableUsageError:
            self._unreadable += 1
            return False
        return True

    def _read(self, response: object) -> None:
        raise NotImplementedError

    def _consume(self, event: object) -> None:
        raise NotImplementedError

    # ---------------------------------------------------------------------------- interpreting
    @classmethod
    def leaves(cls, usage: Payload, items: Mapping[str, int]) -> LeafBuilder:
        """Exclusive quantities. Raises ``UsageError`` for counters that contradict each other."""
        raise NotImplementedError

    @classmethod
    def attributes(cls, usage: Payload, service_tier: str | None) -> dict[str, str]:
        """Executed price-relevant attributes, exactly as reported."""
        raise NotImplementedError

    @classmethod
    def unrecognized(
        cls, usage: Payload, items: Mapping[str, int], ignored: frozenset[str]
    ) -> tuple[str, ...]:
        """Reported quantities that ``leaves`` does not account for."""
        del usage, items, ignored
        return ()
