import asyncio
import contextvars
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from types import TracebackType
from typing import Final

from usagegate.admission import AdmissionClient, AdmissionUnknown, AsyncAdmissionClient
from usagegate.errors import SpoolUnavailable, UsageError
from usagegate.lifecycle import AttemptRecord, CallState, Phase
from usagegate.outcomes import AttemptFailure, inspect_exception
from usagegate.retry import NO_RETRY, RetryProfile, require_max_retries
from usagegate_core.events import AttemptOutcome
from usagegate_core.report import UsageReport
from usagegate_core.spool import LeaseUnavailableError
from usagegate_core.usage import UsageRecord

Inspector = Callable[[BaseException], AttemptFailure]

GUARDED: Final[contextvars.ContextVar[bool]] = contextvars.ContextVar(
    "usagegate_guarded", default=False
)
"""True while an admitted attempt is being dispatched (read by the transport observer)."""


def _retryable(
    failure: AttemptFailure, profile: RetryProfile, retries_taken: int, max_retries: int
) -> bool:
    """Only transport failures and HTTP error responses are retryable, as in the SDKs."""
    known = failure.failure.transport or failure.failure.status is not None
    return known and retries_taken < max_retries and profile.should_retry(failure.failure)


class _AttemptBase:
    def __init__(self, number: int, retries_taken: int) -> None:
        self.number = number
        self.retries_taken = retries_taken
        """Retries before this attempt (the ``x-stainless-retry-count`` header value)."""
        self.record: AttemptRecord | None = None
        self.retry = False
        self.outcome: AttemptOutcome | None = None
        self._token: contextvars.Token[bool] | None = None

    def _enter_guard(self) -> None:
        self._token = GUARDED.set(True)

    def _exit_guard(self) -> None:
        if self._token is not None:
            GUARDED.reset(self._token)
            self._token = None


class Attempt(_AttemptBase):
    """One potentially billable provider request. Use as a context manager.

    Entering ensures P1 (enough remaining hold, else a top-up admission) and P2 (a durable
    intent). Leaving records the outcome; a retryable failure is suppressed after the
    profile's delay so the loop in :meth:`Reservation.attempts` can make the next attempt.
    """

    def __init__(self, reservation: "Reservation", number: int, retries_taken: int) -> None:
        super().__init__(number, retries_taken)
        self._reservation = reservation

    def __enter__(self) -> "Attempt":
        self.record = self._reservation._begin_attempt()
        self._enter_guard()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> bool:
        self._exit_guard()
        self.retry = self._reservation._finish_attempt(self, error)
        return self.retry


class AsyncAttempt(_AttemptBase):
    """Asynchronous counterpart of :class:`Attempt` (``async with attempt:``)."""

    def __init__(self, reservation: "AsyncReservation", number: int, retries_taken: int) -> None:
        super().__init__(number, retries_taken)
        self._reservation = reservation

    async def __aenter__(self) -> "AsyncAttempt":
        self.record = await self._reservation._begin_attempt()
        self._enter_guard()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> bool:
        self._exit_guard()
        self.retry = await self._reservation._finish_attempt(self, error)
        return self.retry


class _ReservationBase:
    def __init__(
        self,
        state: CallState,
        *,
        sample: Callable[[], float] = random.random,
    ) -> None:
        self.state = state
        self._sample = sample
        self._profile: RetryProfile = NO_RETRY
        self._max_retries = 0
        self._inspect: Inspector = inspect_exception
        self._delay = 0.0
        self._last_status: int | None = None
        self._request_id: str | None = None

    @property
    def reservation_id(self) -> object:
        return self.state.reservation_id

    @property
    def hold_nano(self) -> int:
        return self.state.hold_nano

    def _configure(self, profile: RetryProfile, max_retries: int, inspect: Inspector) -> None:
        if self.state.phase is not Phase.ADMITTED:
            raise UsageError("attempts() needs an open, admitted reservation")
        self._profile = profile
        self._max_retries = require_max_retries(max_retries)
        self._inspect = inspect

    def _record_failure(self, attempt: _AttemptBase, error: BaseException | None) -> bool:
        """Record the attempt's outcome; True if the loop should retry (delay in _delay)."""
        record = attempt.record
        if record is None:
            return False
        if error is None:
            self.state.attempt_succeeded(record)
            return False
        if not isinstance(error, Exception):  # cancellation, interpreter exit
            self.state.attempt_interrupted(record, error)
            return False
        failure = self._inspect(error)
        outcome = self.state.attempt_failed(record, failure)
        attempt.outcome = outcome
        if not _retryable(failure, self._profile, attempt.retries_taken, self._max_retries):
            return False
        self._delay = self._profile.delay(attempt.retries_taken, failure.failure, self._sample())
        return True

    def settle(
        self,
        usage: UsageRecord | UsageReport | None,
        *,
        http_status: int | None = None,
        provider_request_id: str | None = None,
    ) -> AttemptOutcome | None:
        """Record the successful attempt's provider-reported usage and close the reservation.

        Pass what the provider reported (a ``UsageReport`` of ``usagegate_core.providers``), or
        usage that you normalized yourself.

        ``usage=None`` records the attempt as uncertain (the hold settles by evidence or
        policy). Returns the recorded outcome. The spool write is durable on return.
        """
        if not self.state.attempts or not self.state.attempts[-1].succeeded:
            raise UsageError("settle() needs a successful attempt")
        return self.state.close(
            usage, http_status=http_status, provider_request_id=provider_request_id
        )

    def close(self) -> None:
        """Close without usage: abandon if nothing was dispatched, else settle as recorded."""
        self.state.close()


class Reservation(_ReservationBase):
    """A synchronous reservation (``with client.reserve(...) as r:``)."""

    def __init__(
        self,
        state: CallState,
        admission: AdmissionClient,
        *,
        sleep: Callable[[float], None] = time.sleep,
        sample: Callable[[], float] = random.random,
    ) -> None:
        super().__init__(state, sample=sample)
        self._admission = admission
        self._sleep = sleep

    def open(self) -> "Reservation":
        self.state.require_new()
        tags = self.state.policy_to_learn()
        if tags is not None:
            try:
                answer = self._admission.failure_policy(tags)
            except AdmissionUnknown as error:
                raise self.state.unavailable(f"no answer for {error}") from None
            self.state.require_ephemeral_allowed(answer)
        if not self.state.admit_locally():
            self._admit()
        return self

    def _admit(self) -> None:
        try:
            self.state.track()
        except SpoolUnavailable:
            if self.state.admit_unenforced("spool"):
                return
            raise
        try:
            rates = self.state.wants_rates()
            result = self._admission.admit(self.state.admission_request(), rates=rates)
        except AdmissionUnknown as error:
            refusal = self.state.admission_unknown(f"no decision for {error}")
            if refusal is None:
                return
            raise refusal from None
        except BaseException:  # rejected, interrupted: nothing was dispatched
            self.state.abandon()
            raise
        self.state.admitted(result)

    def __enter__(self) -> "Reservation":
        return self.open()

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.state.close()

    def attempts(
        self,
        *,
        profile: RetryProfile = NO_RETRY,
        max_retries: int = 0,
        inspect: Inspector = inspect_exception,
    ) -> Iterator[Attempt]:
        """Attempts of this call under ``profile``; stops after a success or a final failure."""
        self._configure(profile, max_retries, inspect)
        retries = 0
        while True:
            attempt = Attempt(self, retries + 1, retries)
            yield attempt
            if not attempt.retry:
                return
            retries += 1

    def _begin_attempt(self) -> AttemptRecord:
        if self.state.needs_new_reservation():
            self.state.continue_in_new_reservation()
            self.open()
        try:
            if self.state.local:
                return self.state.begin_attempt()
            if self.state.needs_extension():
                self.state.extended(
                    self._admission.extend(self.state.reservation_id, self.state.lease_seconds)
                )
            amount = self.state.top_up_amount()
            if amount:
                self.state.topped_up(
                    self._admission.top_up(self.state.top_up_request(amount)), amount
                )
        except LeaseUnavailableError:
            self.state.lease_lost()
            self._admit()
        except AdmissionUnknown as error:
            if not self.state.continue_offline():
                raise self.state.unavailable(f"no decision for {error}") from None
        return self.state.begin_attempt()

    def _finish_attempt(self, attempt: Attempt, error: BaseException | None) -> bool:
        retry = self._record_failure(attempt, error)
        if retry:
            self._sleep(self._delay)
        return retry


class AsyncReservation(_ReservationBase):
    """An asynchronous reservation (``async with client.reserve(...) as r:``).

    Cancellation is a normal outcome: before dispatch the abandonment proof is written
    synchronously (never awaited) and ``CancelledError`` is re-raised; after an intent the
    attempt is recorded uncertain. ``CancelledError`` is never swallowed.
    """

    def __init__(
        self,
        state: CallState,
        admission: AsyncAdmissionClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        sample: Callable[[], float] = random.random,
    ) -> None:
        super().__init__(state, sample=sample)
        self._admission = admission
        self._sleep = sleep

    async def open(self) -> "AsyncReservation":
        self.state.require_new()
        tags = self.state.policy_to_learn()
        if tags is not None:
            try:
                answer = await self._admission.failure_policy(tags)
            except AdmissionUnknown as error:
                raise self.state.unavailable(f"no answer for {error}") from None
            self.state.require_ephemeral_allowed(answer)
        if not self.state.admit_locally():
            await self._admit()
        return self

    async def _admit(self) -> None:
        try:
            self.state.track()
        except SpoolUnavailable:
            if self.state.admit_unenforced("spool"):
                return
            raise
        try:
            rates = self.state.wants_rates()
            result = await self._admission.admit(self.state.admission_request(), rates=rates)
        except AdmissionUnknown as error:
            refusal = self.state.admission_unknown(f"no decision for {error}")
            if refusal is None:
                return
            raise refusal from None
        except BaseException:
            self.state.abandon()
            raise
        self.state.admitted(result)

    async def __aenter__(self) -> "AsyncReservation":
        return await self.open()

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.state.close()

    async def attempts(
        self,
        *,
        profile: RetryProfile = NO_RETRY,
        max_retries: int = 0,
        inspect: Inspector = inspect_exception,
    ) -> AsyncIterator[AsyncAttempt]:
        self._configure(profile, max_retries, inspect)
        retries = 0
        while True:
            attempt = AsyncAttempt(self, retries + 1, retries)
            yield attempt
            if not attempt.retry:
                return
            retries += 1

    async def _begin_attempt(self) -> AttemptRecord:
        if self.state.needs_new_reservation():
            self.state.continue_in_new_reservation()
            await self.open()
        try:
            if self.state.local:
                return self.state.begin_attempt()
            if self.state.needs_extension():
                self.state.extended(
                    await self._admission.extend(
                        self.state.reservation_id, self.state.lease_seconds
                    )
                )
            amount = self.state.top_up_amount()
            if amount:
                self.state.topped_up(
                    await self._admission.top_up(self.state.top_up_request(amount)), amount
                )
        except LeaseUnavailableError:
            self.state.lease_lost()
            await self._admit()
        except AdmissionUnknown as error:
            if not self.state.continue_offline():
                raise self.state.unavailable(f"no decision for {error}") from None
        return self.state.begin_attempt()

    async def _finish_attempt(self, attempt: AsyncAttempt, error: BaseException | None) -> bool:
        retry = self._record_failure(attempt, error)
        if retry:
            await self._sleep(self._delay)
        return retry
