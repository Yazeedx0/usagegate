import asyncio
import contextlib
import logging
import random
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final

import httpx

from usagegate_core.admission import (
    MAX_BOUND_NANO,
    AdmissionResult,
    BoundQuality,
    new_reservation_id,
)
from usagegate_core.bounds import (
    CostEnvelope,
    EnvelopeBound,
    bound_measurement,
    envelope_class,
)
from usagegate_core.bounds.envelope import EnvelopeClass
from usagegate_core.client_leases import FailurePolicy, LeaseSecret, local_lifetime_ns
from usagegate_core.events import Fact
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.spool import Spool

# Failure policies and client leases inside one process (ADR-0023, FAILURE_SEMANTICS §4).
#
# The hot path only calls `claim` and `unenforced`: memory under a lock, no I/O. Everything that
# needs the network (learning a policy, granting, renewing, returning) runs in `step` on the
# shipper's event loop. Memory only decides which lease to try: the debit is checked and numbered
# again in the spool transaction that also writes the dispatch intent.
#
# Policies come only from the server and are kept only in memory. A process that has not learned
# a policy, or can no longer trust it, fails closed.
#
# So do prices. What a call may cost at most is computed from the rates that came with an earlier
# admission of the same class of requests. They are dropped when their lifetime ends, or as soon
# as the server names other prices. Without rates a call is admitted online.

SECOND_NS: Final = 1_000_000_000
POLICY_REFRESH_NS: Final = 60 * SECOND_NS
POLICY_MAX_AGE_NS: Final = 24 * 3600 * SECOND_NS
"""Longest a process may keep acting on a policy that it cannot re-confirm."""
SCOPE_IDLE_NS: Final = 600 * SECOND_NS
MAX_SCOPES: Final = 256
"""Distinct tag selections tracked per process; more fall back to direct, fail-closed admission."""
MAX_RATES: Final = 1024
"""Classes of requests (model, API, price-relevant parameters) whose rates are kept."""
MAX_BACKOFF_S: Final = 60
MAX_UNWRITTEN: Final = 10_000
_TICK_S: Final = 1.0
_LEASES_PER_SCOPE: Final = 2
_log = logging.getLogger("usagegate")


def boot_clock_ns() -> int:
    """Monotonic time that also advances while the machine is suspended, where the OS has one."""
    clock = getattr(time, "CLOCK_BOOTTIME", None) or getattr(time, "CLOCK_MONOTONIC_RAW", None)
    return time.monotonic_ns() if clock is None else time.clock_gettime_ns(clock)


@dataclass(slots=True)
class _Policy:
    policy: FailurePolicy
    suspended: bool
    learned_ns: int


@dataclass(slots=True, eq=False)
class _Lease:
    lease_id: uuid.UUID
    secret: LeaseSecret
    amount_nano: int
    remaining_nano: int
    strict: bool
    renew_ns: int
    expires_ns: int
    used: bool = False
    """Debited since the last renewal: an idle lease is returned instead of renewed."""
    closing: bool = False


@dataclass(slots=True, eq=False)
class _Scope:
    """One selection of budget-relevant tags: one budget chain."""

    tags: dict[str, str]
    used_ns: int
    policy: _Policy | None = None
    leases: list[_Lease] = field(default_factory=list)
    wants_lease: bool = True
    retry_ns: int = 0
    failures: int = 0


@dataclass(frozen=True, slots=True)
class _Rates:
    envelope: CostEnvelope
    expires_ns: int


@dataclass(slots=True)
class _Activation:
    activation_id: uuid.UUID
    calls: int = 0
    bound_nano: int = 0


@dataclass(frozen=True, slots=True)
class Claim:
    lease_id: uuid.UUID
    bound_nano: int


@dataclass(frozen=True, slots=True, kw_only=True)
class EnforcementStatus:
    """What this process may currently do without the admission API."""

    leases: int
    lease_remaining_nano: int
    fail_open_active: bool
    """True while calls are being dispatched without budget enforcement."""
    unenforced_calls: int
    unenforced_bound_nano: int
    """Totals since the process started. The bound is of admitted maximum cost, not spend."""
    unwritten_facts: int
    """Facts of unenforced calls kept only in memory because the spool cannot be written."""


class LeaseManager:
    """Owns this process's client leases, its knowledge of failure policies and any active
    ``fail_open`` episode. A forked child gets a new manager and never uses its parent's leases."""

    def __init__(
        self,
        spool: Spool,
        *,
        client_leases: bool,
        fail_open: bool,
        clock: Callable[[], int] = boot_clock_ns,
        on_answer: Callable[[Mapping[str, str]], None] = lambda _headers: None,
    ) -> None:
        self._on_answer = on_answer
        self._rates: OrderedDict[EnvelopeClass, _Rates] = OrderedDict()
        self._prices: tuple[str, int] | None = None
        """The server's name for its current prices, and when it was asked."""
        self.spool = spool
        self.client_leases = client_leases
        self.fail_open = fail_open
        self._clock = clock
        self._lock = threading.Lock()
        self._scopes: dict[tuple[tuple[str, str], ...], _Scope] = {}
        self._selector_keys: frozenset[str] | None = None
        self._activations: dict[str, _Activation] = {}
        self._unwritten: deque[tuple[Fact, ...]] = deque(maxlen=MAX_UNWRITTEN)
        self._totals = [0, 0]
        self._full_logged = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = threading.Event()
        self._closed = False

    # ------------------------------------------------------------------ rates (any thread)
    def now_ns(self) -> int:
        return self._clock()

    def bound(self, measurement: RequestMeasurement) -> tuple[EnvelopeBound, str] | None:
        """The bound of one attempt and the id of its rates, or None if only the server knows."""
        with self._lock:
            known = self._rates.get(envelope_class(measurement))
        if (
            known is None
            or known.expires_ns <= self._clock()
            or not known.envelope.covers(measurement, datetime.now(UTC))
        ):
            return None
        bound = bound_measurement(known.envelope, measurement)
        if not 1 <= bound.hold_nano <= MAX_BOUND_NANO:
            return None
        return bound, known.envelope.envelope_id

    def learn_rates(self, result: AdmissionResult, asked_ns: int) -> None:
        """Keep the rates of an online admission that was sent at ``asked_ns``."""
        if result.envelope is None or result.prices is None:
            return
        with self._lock:
            if not self._current(result.prices, asked_ns):
                return
            key = envelope_class(result.envelope)
            expires = asked_ns + result.envelope_lifetime_ms * 1_000_000
            self._rates[key] = _Rates(result.envelope, expires)
            self._rates.move_to_end(key)
            if len(self._rates) > MAX_RATES:
                self._rates.popitem(last=False)

    def _current(self, prices: str, asked_ns: int) -> bool:
        """Whether ``prices`` are the newest known ones. Newer ones replace all rates."""
        if self._prices is not None and prices != self._prices[0]:
            if asked_ns < self._prices[1]:
                return False  # an answer that was overtaken by a later one
            self._rates.clear()
        self._prices = (prices, asked_ns)
        return True

    # ------------------------------------------------------------------ hot path (any thread)
    def claim(self, tags: Mapping[str, str], bound: int, quality: BoundQuality) -> Claim | None:
        """Take ``bound`` from a live lease that covers these tags, or None to admit directly."""
        now = self._clock()
        with self._lock:
            scope = self._scope(tags, now)
            if scope is None or not self.client_leases:
                return None
            scope.wants_lease = True
            for lease in scope.leases:
                if lease.closing or lease.expires_ns <= now:
                    continue
                if lease.strict and quality is not BoundQuality.VERIFIED:
                    return None  # the server refuses it with the reason
                if lease.remaining_nano < bound:
                    # Too small for this call. With a successor available it has served its time.
                    lease.closing = len(scope.leases) > 1
                    continue
                lease.remaining_nano -= bound
                lease.used = True
                if self._wants_grant(scope, now):
                    self._wake()
                return Claim(lease.lease_id, bound)
            if self._wants_grant(scope, now):
                self._wake()
            return None

    def wanted(self, tags: Mapping[str, str]) -> None:
        """A call that no lease could cover: these budgets are in use, so get ready for more."""
        now = self._clock()
        with self._lock:
            scope = self._scope(tags, now)
            if scope is not None and self.client_leases:
                scope.wants_lease = True
                if self._wants_grant(scope, now):
                    self._wake()

    def unclaim(self, claim: Claim) -> None:
        """The claimed capacity was not debited: nothing was dispatched."""
        with self._lock:
            for lease in (le for scope in self._scopes.values() for le in scope.leases):
                if lease.lease_id == claim.lease_id:
                    lease.remaining_nano += claim.bound_nano

    def discard(self, claim: Claim) -> None:
        """The spool no longer has this lease: stop offering it."""
        with self._lock:
            for scope in self._scopes.values():
                scope.leases = [le for le in scope.leases if le.lease_id != claim.lease_id]

    def policy(self, tags: Mapping[str, str]) -> FailurePolicy:
        """The policy to apply without the server. Unknown or outdated means ``fail_closed``, and
        so does a budget that was suspended when the server last answered."""
        now = self._clock()
        with self._lock:
            scope = self._scope(tags, now)
            if (
                scope is None
                or scope.policy is None
                or now - scope.policy.learned_ns > POLICY_MAX_AGE_NS
            ):
                return FailurePolicy.FAIL_CLOSED
            if scope.policy.suspended and scope.policy.policy is FailurePolicy.FAIL_OPEN:
                return FailurePolicy.FAIL_CLOSED
            return scope.policy.policy

    def learned(self, tags: Mapping[str, str], answer: Mapping[str, Any]) -> None:
        """Record a policy the caller asked the server for itself."""
        now = self._clock()
        with self._lock:
            scope = self._scope(tags, now)
        if scope is not None:
            self._learned(scope, answer, now)

    def outage(self) -> bool:
        """True while a ``fail_open`` episode is open because admission did not answer."""
        return "admission" in self._activations

    def may_fail_open(self, tags: Mapping[str, str]) -> bool:
        return self.fail_open and self.policy(tags) is FailurePolicy.FAIL_OPEN

    def unenforced(self, tags: Mapping[str, str], bound: int, cause: str) -> uuid.UUID | None:
        """Permission to dispatch without admission: the activation id, or None to refuse.

        Requires this client's opt-in *and* a ``fail_open`` policy learned from the server for
        the whole budget chain. ``cause`` is ``admission`` or ``spool``.
        """
        if not self.may_fail_open(tags):
            return None
        with self._lock:
            active = self._activations.get(cause)
            if active is None:
                active = _Activation(new_reservation_id())
                self._activations[cause] = active
                _log.error(
                    "%s is unavailable: calls now proceed WITHOUT budget enforcement "
                    "(fail_open, activation %s); exposure is unbounded until it recovers",
                    cause,
                    active.activation_id,
                )
                self._wake()
            active.calls += 1
            active.bound_nano += bound
            self._totals[0] += 1
            self._totals[1] += bound
            return active.activation_id

    def keep(self, facts: tuple[Fact, ...]) -> None:
        """Hold facts of an unenforced call that the spool refused, and retry writing them."""
        with self._lock:
            if len(self._unwritten) == MAX_UNWRITTEN:
                _log.error("dropping the oldest unwritten fact group of an unenforced call")
            self._unwritten.append(facts)

    def has_unwritten(self) -> bool:
        return bool(self._unwritten)

    def status(self) -> EnforcementStatus:
        now = self._clock()
        with self._lock:
            live = [
                lease
                for scope in self._scopes.values()
                for lease in scope.leases
                if not lease.closing and lease.expires_ns > now
            ]
            return EnforcementStatus(
                leases=len(live),
                lease_remaining_nano=sum(lease.remaining_nano for lease in live),
                fail_open_active=bool(self._activations),
                unenforced_calls=self._totals[0],
                unenforced_bound_nano=self._totals[1],
                unwritten_facts=sum(len(group) for group in self._unwritten),
            )

    def _scope(self, tags: Mapping[str, str], now: int) -> _Scope | None:
        keys = self._selector_keys
        chosen = {k: v for k, v in tags.items() if keys is None or k in keys}
        key = tuple(sorted(chosen.items()))
        scope = self._scopes.get(key)
        if scope is None:
            if len(self._scopes) >= MAX_SCOPES and not self._evict(now):
                if not self._full_logged:
                    self._full_logged = True
                    _log.warning(
                        "more than %d distinct budget selections: the others use direct "
                        "admission and fail closed",
                        MAX_SCOPES,
                    )
                return None
            scope = self._scopes[key] = _Scope(chosen, now)
            self._wake()
        scope.used_ns = now
        return scope

    def _evict(self, now: int) -> bool:
        idle = [
            key
            for key, scope in self._scopes.items()
            if not scope.leases and now - scope.used_ns > SCOPE_IDLE_NS
        ]
        for key in idle:
            del self._scopes[key]
        return bool(idle)

    def _tracked(self, scope: _Scope) -> bool:
        return any(known is scope for known in self._scopes.values())

    def _wake(self) -> None:
        if self._loop is not None and self._event is not None:
            with contextlib.suppress(RuntimeError):  # the loop is shutting down
                self._loop.call_soon_threadsafe(self._event.set)

    # ------------------------------------------------------------------ background
    async def run(self, client: httpx.AsyncClient) -> None:
        self._loop = asyncio.get_running_loop()
        self._event = asyncio.Event()
        self._task = asyncio.current_task()
        try:
            while not self._closed:
                self._event.clear()
                try:
                    await self.step(client)
                except Exception:  # noqa: BLE001 - maintenance must outlive one bad answer
                    _log.exception("client lease maintenance failed; retrying")
                delay = _TICK_S if self._scopes or self._unwritten else None
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(delay):
                        await self._event.wait()
        finally:
            self._return_all()
            self._stopped.set()

    async def step(self, client: httpx.AsyncClient) -> None:
        """One maintenance pass over every tracked selection."""
        self._write_kept()
        with self._lock:
            scopes = list(self._scopes.values())
        await asyncio.gather(*(self._maintain(client, scope) for scope in scopes))

    def close(self, timeout: float = 10.0) -> None:
        """Return every lease (into the spool, before its final flush)."""
        self._closed = True
        task, loop = self._task, self._loop
        if task is not None and loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
                self._stopped.wait(timeout)
        self._return_all()
        self._write_kept()
        if self._unwritten:
            _log.error("%d unenforced fact groups were never written", len(self._unwritten))

    def _write_kept(self) -> None:
        while self._unwritten:
            with self._lock:
                group = self._unwritten[0]
            try:
                self.spool.append(*group)
            except (OSError, RuntimeError):
                return
            with self._lock:
                if self._unwritten and self._unwritten[0] is group:
                    self._unwritten.popleft()
        self._recovered("spool")

    def _recovered(self, cause: str) -> None:
        with self._lock:
            ended = self._activations.pop(cause, None)
        if ended is not None:
            _log.error(
                "%s recovered: budget enforcement resumed after %d unenforced calls "
                "(maximum cost %d nano-USD, activation %s)",
                cause,
                ended.calls,
                ended.bound_nano,
                ended.activation_id,
            )

    def _return_all(self) -> None:
        with self._lock:
            leases = [lease for scope in self._scopes.values() for lease in scope.leases]
            for scope in self._scopes.values():
                scope.leases = []
        for lease in leases:
            self._return(lease.lease_id)

    def _return(self, lease_id: uuid.UUID) -> None:
        # If the spool cannot be written, its lease row stays: the process that adopts the file
        # returns the lease, or the server reclaims it as uncertain. Never released unproven.
        try:
            self.spool.return_lease(lease_id)
        except (OSError, RuntimeError):
            _log.warning("could not record the return of client lease %s", lease_id)

    async def _maintain(self, client: httpx.AsyncClient, scope: _Scope) -> None:
        now = self._clock()
        await self._refresh_policy(client, scope, now)
        for lease in list(scope.leases):
            now = self._clock()
            idle = lease.renew_ns <= now and not lease.used
            if lease.closing or idle or lease.expires_ns <= now:
                with self._lock:
                    scope.leases = [le for le in scope.leases if le is not lease]
                    scope.wants_lease = scope.wants_lease and not idle
                self._return(lease.lease_id)
            elif lease.renew_ns <= now:
                await self._renew(client, scope, lease)
        with self._lock:
            wanted = self._wants_grant(scope, self._clock()) and self._tracked(scope)
        if wanted:
            await self._grant(client, scope)

    async def _refresh_policy(self, client: httpx.AsyncClient, scope: _Scope, now: int) -> None:
        known = scope.policy
        age = None if known is None else now - known.learned_ns
        in_use = now - scope.used_ns < POLICY_REFRESH_NS
        if scope.retry_ns > now:
            return
        if not self.outage() and not (in_use and (age is None or age > POLICY_REFRESH_NS)):
            return
        response = await self._post(client, "/v1/failure-policy", {"tags": scope.tags})
        if response is None:
            self._back_off(scope, max_seconds=5)
            return
        self._recovered("admission")
        if response.status_code != HTTPStatus.OK:
            # Definitive: no budget for these tags, no permission. Act as if never learned.
            scope.policy = None
            self._back_off(scope, max_seconds=MAX_BACKOFF_S)
            return
        try:
            self._learned(scope, response.json(), now)
        except (KeyError, TypeError, ValueError):
            # Not an answer this version understands: no permission to act on, and no hot loop.
            _log.error("the server sent an unusable failure policy; failing closed")
            scope.policy = None
            self._back_off(scope, max_seconds=MAX_BACKOFF_S)

    def _learned(self, scope: _Scope, answer: Mapping[str, Any], now: int) -> None:
        policy = _Policy(
            policy=FailurePolicy(answer["policy"]),
            suspended=bool(answer["suspended"]),
            learned_ns=now,
        )
        keys = frozenset(answer["selector_keys"])
        prices = answer.get("prices")
        if isinstance(prices, str):
            with self._lock:
                self._current(prices, now)
        scope.failures = 0
        scope.policy = policy
        self._select(keys, scope)

    def _select(self, keys: frozenset[str], learned: _Scope) -> None:
        """Which tags select budgets changed (or was just learned): regroup the scopes.

        Leases granted under other keys no longer say which calls they cover, so they are
        returned; the server refuses to renew them for the same reason.
        """
        with self._lock:
            if keys == self._selector_keys:
                return
            first, self._selector_keys = self._selector_keys is None, keys
            old = list(self._scopes.values())
            self._scopes = {}
            stale = [] if first else [lease for scope in old for lease in scope.leases]
            for scope in old:
                scope.tags = {k: v for k, v in scope.tags.items() if k in keys}
                if not first:
                    scope.leases = []
                    if scope is not learned:
                        scope.policy = None
                key = tuple(sorted(scope.tags.items()))
                if key not in self._scopes or scope is learned:
                    self._scopes[key] = scope
        for lease in stale:
            self._return(lease.lease_id)

    def _wants_grant(self, scope: _Scope, now: int) -> bool:
        """The first lease, or a successor once half of the newest one is used."""
        policy = scope.policy
        if (
            self._closed
            or not self.client_leases
            or not scope.wants_lease
            or policy is None
            or policy.policy is not FailurePolicy.CLIENT_LEASE
            or policy.suspended
            or scope.retry_ns > now
        ):
            return False
        newest = scope.leases[-1] if scope.leases else None
        return newest is None or (
            len(scope.leases) < _LEASES_PER_SCOPE and newest.remaining_nano * 2 < newest.amount_nano
        )

    async def _grant(self, client: httpx.AsyncClient, scope: _Scope) -> None:
        """Request one lease, once. An unanswered request is given up and returned: if it was
        granted, the return releases it, and the next attempt uses a new id."""
        lease_id, secret = new_reservation_id(), LeaseSecret.new()
        try:
            self.spool.open_lease(lease_id, secret.return_key)
        except (OSError, RuntimeError):
            self._back_off(scope, max_seconds=5)
            return
        started = self._clock()
        granted = False
        try:
            response = await self._post(
                client,
                "/v1/client-leases",
                {
                    "lease_id": str(lease_id),
                    "tags": scope.tags,
                    "holder_instance_id": self.spool.instance,
                    "verifier": secret.verifier.hex(),
                },
            )
            if response is not None and response.status_code == HTTPStatus.OK:
                body = response.json()
                amount = int(body["amount_nano"])
                self.spool.activate_lease(lease_id, amount)
                lifetime = local_lifetime_ns(int(body["lifetime_ms"]))
                with self._lock:
                    if not self._closed and self._tracked(scope):
                        scope.leases.append(
                            _Lease(
                                lease_id=lease_id,
                                secret=secret,
                                amount_nano=amount,
                                remaining_nano=amount,
                                strict=bool(body["strict"]),
                                renew_ns=started + lifetime // 2,
                                expires_ns=started + lifetime,
                            )
                        )
                        scope.failures = 0
                        granted = True
        finally:  # also on cancellation: the lease row never outlives an unused grant
            if not granted:
                self._back_off(scope, max_seconds=MAX_BACKOFF_S)
                self._return(lease_id)

    async def _renew(self, client: httpx.AsyncClient, scope: _Scope, lease: _Lease) -> None:
        started = self._clock()
        response = await self._post(
            client,
            f"/v1/client-leases/{lease.lease_id}/renew",
            {"holder_instance_id": self.spool.instance, "secret": lease.secret.value.hex()},
        )
        with self._lock:
            if response is None:
                # Unreachable: keep using the lease until its local expiry, and keep trying.
                lease.renew_ns = started + 5 * SECOND_NS
                return
            if response.status_code == HTTPStatus.OK:
                lifetime = local_lifetime_ns(int(response.json()["lifetime_ms"]))
                lease.expires_ns = max(lease.expires_ns, started + lifetime)
                lease.renew_ns = started + max(lifetime // 2, SECOND_NS)
                lease.used = False
                return
            # Refused: the budget changed or admission is paused. Stop using it now.
            scope.leases = [le for le in scope.leases if le is not lease]
            scope.policy = None
        self._return(lease.lease_id)

    def _back_off(self, scope: _Scope, *, max_seconds: int) -> None:
        delay = min(max_seconds, 1 << min(scope.failures, 6)) * SECOND_NS
        scope.failures += 1
        # Jitter: the processes of one deployment lose and regain the server together.
        scope.retry_ns = self._clock() + delay - random.randrange(delay // 4)  # noqa: S311

    async def _post(
        self, client: httpx.AsyncClient, path: str, body: dict[str, Any]
    ) -> httpx.Response | None:
        """The definitive response, or None if the server could not decide (retry later)."""
        try:
            response = await client.post(path, json=body)
        except httpx.TransportError:
            return None
        if (
            response.status_code == HTTPStatus.TOO_MANY_REQUESTS
            or response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
        ):
            return None
        if response.status_code == HTTPStatus.OK:
            self._on_answer(response.headers)
        return response
