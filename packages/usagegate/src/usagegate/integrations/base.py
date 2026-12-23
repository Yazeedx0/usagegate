import inspect
import logging
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Generic, TypeVar

from usagegate.reservation import AsyncReservation, Reservation
from usagegate.retry import RetryProfile
from usagegate_core.providers import UsageAdapter, adapter_for, interpret
from usagegate_core.report import UsageReport
from usagegate_core.usage import UsageRecord

# Guarded calls (ADR-0008, SDK_DESIGN §2): the caller's own provider client is invoked with its
# hidden SDK retries disabled, inside a UsageGate reservation whose attempt loop reproduces the
# SDK's retry semantics. Responses and stream events are the provider SDK's native objects.
# Of an answer, only the counters and labels that decide its price are read and recorded.

T = TypeVar("T")
E = TypeVar("E")
_log = logging.getLogger("usagegate")


@dataclass(frozen=True, slots=True, kw_only=True)
class Endpoint:
    """A (provider, api) pair as UsageGate accounts for it."""

    provider: str
    api: str
    protocol: str
    """Native provider whose adapters and shapers serve this endpoint."""
    ignored: frozenset[str] = frozenset()

    def adapter(self) -> UsageAdapter:
        """What reads the usage of one answer from this endpoint."""
        return adapter_for(self.protocol, self.api, provider=self.provider, ignored=self.ignored)


def request_id(response: object) -> str | None:
    for name in ("_request_id", "request_id"):
        value = getattr(response, name, None)
        if isinstance(value, str) and value:
            return value
    headers = getattr(getattr(response, "response", None), "headers", None)
    if headers is not None:
        found = headers.get("x-request-id") or headers.get("request-id")
        return str(found) if found else None
    return None


def run_sync(
    reservation: Reservation,
    call: Callable[[int], T],
    usage: Callable[[T], UsageReport],
    *,
    profile: RetryProfile,
    max_retries: int,
) -> T:
    """Dispatch with UsageGate-owned retries and settle with the final response's usage."""
    with reservation:
        response: T | None = None
        for attempt in reservation.attempts(profile=profile, max_retries=max_retries):
            with attempt:
                response = call(attempt.retries_taken)
        if response is None:  # pragma: no cover - the loop either returns or raises
            raise RuntimeError("guarded call finished without a response")
        reservation.settle(
            _usage_or_none(usage, response), provider_request_id=request_id(response)
        )
        return response


async def run_async(
    reservation: AsyncReservation,
    call: Callable[[int], Awaitable[T]],
    usage: Callable[[T], UsageReport],
    *,
    profile: RetryProfile,
    max_retries: int,
) -> T:
    async with reservation:
        response: T | None = None
        async for attempt in reservation.attempts(profile=profile, max_retries=max_retries):
            async with attempt:
                response = await call(attempt.retries_taken)
        if response is None:  # pragma: no cover
            raise RuntimeError("guarded call finished without a response")
        try:
            body = await parsed_async(response)
        except Exception:  # noqa: BLE001 - accounting must never break a successful call
            _log.exception("reading the response failed: the attempt is recorded uncertain")
            body = None
        reservation.settle(_usage_or_none(usage, body), provider_request_id=request_id(response))
        return response


def parsed(response: Any) -> Any:
    """The provider's response object, also if the caller asked for the raw HTTP response."""
    raw = hasattr(response, "http_response") and callable(getattr(response, "parse", None))
    return response.parse() if raw else response


async def parsed_async(response: Any) -> Any:
    """As :func:`parsed`; some asynchronous SDK clients parse with a coroutine."""
    body = parsed(response)
    return await body if inspect.iscoroutine(body) else body


def stream_events(response: Any) -> Iterator[Any]:
    events: Iterator[Any] = iter(parsed(response))
    return events


async def stream_events_async(response: Any) -> AsyncIterator[Any]:
    async for event in await parsed_async(response):
        yield event


def stream_closer(response: Any) -> Any:
    """How to close the HTTP response of a stream, also if the raw response was asked for."""
    http = getattr(response, "http_response", None)
    return getattr(response if http is None else http, "close", None)


def _usage_or_none(usage: Callable[[T], UsageReport], response: T) -> UsageReport | None:
    """What the provider reported. If it cannot be read, the attempt is uncertain, never free."""
    try:
        return usage(response)
    except Exception:  # noqa: BLE001 - accounting must never break a successful call
        _log.exception("usage extraction failed: the attempt is recorded uncertain")
        return None


class _StreamState:
    """Shared bookkeeping of a guarded stream: read its counters, then settle exactly once."""

    def __init__(self, adapter: UsageAdapter) -> None:
        self.adapter = adapter
        self.finished = False

    def feed(self, event: object) -> None:
        try:
            self.adapter.feed(event)
        except Exception:  # noqa: BLE001 - adapters never raise; stay defensive
            _log.exception("stream accounting failed for one event")

    def result(self, *, interrupted: bool) -> UsageReport:
        return self.adapter.report(interrupted=interrupted)

    def usage(self) -> UsageRecord | None:
        return interpret(self.adapter.report()) if self.finished else None


class GuardedStream(Generic[E]):
    """A provider stream whose usage is accounted when it ends, however it ends.

    Iterate it like the SDK stream it wraps; events are the SDK's own objects, never buffered
    (one primed event at most, see below). Exhaustion settles with the final usage. ``close()``,
    leaving the ``with`` block early, an exception or cancellation settle with the usage
    observed so far: provider-reported partial counters are lower bounds and the rest of the
    hold stays uncertain (SDK_DESIGN §7). A stream that is garbage-collected unclosed emits a
    ``ResourceWarning`` and is settled the same way.

    The first event is read while the attempt is still open ("priming"), so failures that
    occur before any data arrives are retried under the provider's retry profile, exactly
    like a non-streaming request. Failures after the first event are never retried.
    """

    def __init__(
        self,
        reservation: Reservation,
        stream: Iterator[E],
        *,
        state: _StreamState,
        first: list[E],
        close: Callable[[], None] | None,
        response_id: str | None,
    ) -> None:
        self._reservation = reservation
        self._stream = stream
        self._state = state
        self._pending = first
        self._close = close
        self._request_id = response_id
        self.opened: Any = None
        """What the SDK returned when the stream was opened."""

    @property
    def usage(self) -> UsageRecord | None:
        """What the provider reported, normalized, once the stream has ended."""
        return self._state.usage()

    def __iter__(self) -> Iterator[E]:
        return self

    def __next__(self) -> E:
        if self._pending:
            return self._pending.pop()
        if self._state.finished:
            raise StopIteration
        try:
            event = next(self._stream)
        except StopIteration:
            self._settle(interrupted=False)
            raise
        except BaseException:
            self._settle(interrupted=True)
            raise
        self._state.feed(event)
        return event

    def _settle(self, *, interrupted: bool) -> None:
        if self._state.finished:
            return
        self._state.finished = True
        report = self._state.result(interrupted=interrupted)
        self._reservation.settle(report, provider_request_id=self._request_id)

    def close(self) -> None:
        """Stop reading, settle with the usage observed so far and close the HTTP response."""
        try:
            self._settle(interrupted=True)
        finally:
            if self._close is not None:
                self._close()

    def __enter__(self) -> "GuardedStream[E]":
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        state = getattr(self, "_state", None)
        if state is not None and not state.finished:
            warnings.warn(
                "UsageGate stream was not closed; settling with the usage observed so far",
                ResourceWarning,
                stacklevel=1,
            )
            try:
                self._settle(interrupted=True)
            except Exception:  # noqa: BLE001 - never raise from a finalizer
                _log.exception("settling an unclosed stream failed; the deadline will apply")


class AsyncGuardedStream(Generic[E]):
    """Asynchronous counterpart of :class:`GuardedStream` (``async for`` / ``async with``)."""

    def __init__(
        self,
        reservation: AsyncReservation,
        stream: AsyncIterator[E],
        *,
        state: _StreamState,
        first: list[E],
        close: Callable[[], Awaitable[None]] | None,
        response_id: str | None,
    ) -> None:
        self._reservation = reservation
        self._stream = stream
        self._state = state
        self._pending = first
        self._close = close
        self._request_id = response_id
        self.opened: Any = None
        """What the SDK returned when the stream was opened."""

    @property
    def usage(self) -> UsageRecord | None:
        return self._state.usage()

    def __aiter__(self) -> AsyncIterator[E]:
        return self

    async def __anext__(self) -> E:
        if self._pending:
            return self._pending.pop()
        if self._state.finished:
            raise StopAsyncIteration
        try:
            event = await self._stream.__anext__()
        except StopAsyncIteration:
            self._settle(interrupted=False)
            raise
        except BaseException:  # includes CancelledError: settle synchronously, re-raise
            self._settle(interrupted=True)
            raise
        self._state.feed(event)
        return event

    def _settle(self, *, interrupted: bool) -> None:
        if self._state.finished:
            return
        self._state.finished = True
        report = self._state.result(interrupted=interrupted)
        self._reservation.settle(report, provider_request_id=self._request_id)

    async def aclose(self) -> None:
        try:
            self._settle(interrupted=True)
        finally:
            if self._close is not None:
                await self._close()

    async def __aenter__(self) -> "AsyncGuardedStream[E]":
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __del__(self) -> None:
        state = getattr(self, "_state", None)
        if state is not None and not state.finished:
            warnings.warn(
                "UsageGate stream was not closed; settling with the usage observed so far",
                ResourceWarning,
                stacklevel=1,
            )
            try:
                self._settle(interrupted=True)
            except Exception:  # noqa: BLE001
                _log.exception("settling an unclosed stream failed; the deadline will apply")


def open_stream_sync(
    reservation: Reservation,
    open_call: Callable[[int], Any],
    adapter: UsageAdapter,
    *,
    profile: RetryProfile,
    max_retries: int,
    iterate: Callable[[Any], Iterator[E]] = iter,
    closer: Callable[[Any], Callable[[], None] | None] = lambda s: getattr(s, "close", None),
) -> GuardedStream[E]:
    """Admit, open the stream with owned retries (priming the first event), then hand it over.

    The reservation stays open until the returned stream ends; on any failure before that,
    it is closed here.
    """
    reservation.open()
    state = _StreamState(adapter)
    try:
        raw: Any = None
        events: Iterator[E] | None = None
        first: list[E] = []
        for attempt in reservation.attempts(profile=profile, max_retries=max_retries):
            with attempt:
                raw = open_call(attempt.retries_taken)
                events = iterate(raw)
                first = _prime(events, state)
        assert events is not None  # noqa: S101 - the loop either assigned or raised
    except BaseException:
        reservation.close()
        raise
    if not first:  # the stream was empty: it is already exhausted
        empty: GuardedStream[E] = GuardedStream(
            reservation,
            iter(()),
            state=state,
            first=[],
            close=closer(raw),
            response_id=request_id(raw),
        )
        empty.opened = raw
        empty._settle(interrupted=False)
        return empty
    stream = GuardedStream(
        reservation,
        events,
        state=state,
        first=first,
        close=closer(raw),
        response_id=request_id(raw),
    )
    stream.opened = raw
    return stream


def _prime(events: Iterator[E], state: _StreamState) -> list[E]:
    try:
        event = next(events)
    except StopIteration:
        return []
    state.feed(event)
    return [event]


async def open_stream_async(
    reservation: AsyncReservation,
    open_call: Callable[[int], Awaitable[Any]],
    adapter: UsageAdapter,
    *,
    profile: RetryProfile,
    max_retries: int,
    iterate: Callable[[Any], AsyncIterator[E]] = lambda s: s.__aiter__(),
    closer: Callable[[Any], Callable[[], Awaitable[None]] | None] = lambda s: getattr(
        s, "close", None
    ),
) -> AsyncGuardedStream[E]:
    await reservation.open()
    state = _StreamState(adapter)
    try:
        raw: Any = None
        events: AsyncIterator[E] | None = None
        first: list[E] = []
        async for attempt in reservation.attempts(profile=profile, max_retries=max_retries):
            async with attempt:
                raw = await open_call(attempt.retries_taken)
                events = iterate(raw)
                try:
                    event = await events.__anext__()
                    state.feed(event)
                    first = [event]
                except StopAsyncIteration:
                    first = []
        assert events is not None  # noqa: S101
    except BaseException:
        reservation.close()
        raise
    stream = AsyncGuardedStream(
        reservation,
        events,
        state=state,
        first=first,
        close=closer(raw),
        response_id=request_id(raw),
    )
    stream.opened = raw
    if not first:
        stream._settle(interrupted=False)
    return stream


def without(kwargs: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if k not in names}
