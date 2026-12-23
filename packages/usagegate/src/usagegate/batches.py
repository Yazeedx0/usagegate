import hashlib
import json
import logging
import os
import time
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from usagegate.admission import AdmissionUnknown
from usagegate.bounds import Bound, MeasuredCall
from usagegate.errors import AdmissionRejected, SpoolUnavailable, UsageError, UsageGateError
from usagegate.integrations.base import Endpoint
from usagegate.integrations.batch_drivers import (
    DRIVERS,
    BatchDriver,
    BatchStatus,
    Item,
    ItemResult,
    Job,
    run,
    run_async,
)
from usagegate.lifecycle import CallState, usage_evidence
from usagegate.outcomes import inspect_exception
from usagegate_core.admission import (
    MAX_BOUND_NANO,
    MAX_LEASE_SECONDS,
    AdmissionResult,
    BoundQuality,
    new_reservation_id,
)
from usagegate_core.events import AttemptOutcome, Fact, FactKind, usage_outcome
from usagegate_core.providers import interpret
from usagegate_core.report import UsageReport

if TYPE_CHECKING:
    from usagegate.client import AsyncClient, Client, _Base

# Provider batches (ADR-0025). Many requests are submitted at once and answered hours later,
# possibly to another process.
#
#   bound every request ─► reserve ─► upload ─► ticket (fsync) ─► intents (fsync) ─► create once
#   poll: extend the reservations    results: one outcome per request ─► close ─► remove ticket
#
# One reservation holds up to GROUP_SIZE requests of one model, and each request is one attempt
# with its own identity. The ticket is a file next to the spool that any process can settle from.
# Settling twice has no effect: the server keeps the first exact outcome of an attempt.
#
# The hold uses standard prices. Usage is priced with processing=batch, and the rest is released.

DIRECTORY: Final = "batches"
_QUALITY: Final = (BoundQuality.VERIFIED, BoundQuality.PROVISIONAL, BoundQuality.PARTIAL)
GROUP_SIZE: Final = 100
"""Requests per reservation. While one request of a reservation is uncertain, the server keeps
everything the others did not use. Smaller groups keep less, and need more admissions."""
_WRITE_EVERY: Final = 200
_NO_BATCH: Final = frozenset({400, 401, 403, 404, 413, 422, 429})
"""Answers to the creation request which say that no batch was created."""
_log = logging.getLogger("usagegate")


def _digest(custom_id: str) -> str:
    """Tickets keep digests: a custom_id is the application's data and may identify someone."""
    return hashlib.sha256(custom_id.encode()).hexdigest()[:32]


@dataclass(slots=True)
class Group:
    """The requests of one reservation. The position in ``items`` gives the attempt number."""

    reservation_id: str
    model: str
    deadline: str | None
    items: list[list[Any]]
    """Per request: digest of the custom_id, intent id, index into ``Ticket.requested``."""


@dataclass(slots=True)
class Ticket:
    id: str
    provider: str
    api: str
    tags: dict[str, str]
    lease_seconds: int
    submitted_at: str
    requested: list[dict[str, str]]
    groups: list[Group]
    provider_batch_id: str | None = None
    v: int = 1


class TicketStore:
    def __init__(self, spool_dir: Path) -> None:
        self.directory = spool_dir / DIRECTORY

    def _path(self, ticket_id: str) -> Path:
        return self.directory / f"{uuid.UUID(ticket_id)}.json"

    def save(self, ticket: Ticket) -> None:
        """Atomic and durable: a crash leaves the old ticket or the new one."""
        path = self._path(ticket.id)
        temporary = path.with_suffix(".tmp")
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(handle, "w") as file:
                json.dump(asdict(ticket), file, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)
            self._sync_directory()
        except OSError as error:
            raise SpoolUnavailable(f"cannot save the batch ticket: {error}") from error

    def _sync_directory(self) -> None:
        handle = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    def load(self, ticket_id: str) -> Ticket:
        try:
            data = json.loads(self._path(ticket_id).read_text())
        except (FileNotFoundError, ValueError) as error:
            raise UsageError(f"no open batch {ticket_id} in {self.directory}") from error
        if data.get("v") != 1:
            raise UsageError(f"batch {ticket_id} was written by a newer UsageGate version")
        data["groups"] = [Group(**group) for group in data["groups"]]
        return Ticket(**data)

    def open_ids(self) -> list[str]:
        """Ids of open batches, oldest first."""
        return sorted(p.stem for p in self.directory.glob("*.json"))

    def remove(self, ticket_id: str) -> None:
        self._path(ticket_id).unlink(missing_ok=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class BatchItem:
    """The result of one request of a batch, after it was accounted for."""

    custom_id: str
    outcome: AttemptOutcome | None
    """What the result proves about the usage. None if it belongs to no request of this batch."""
    response: Any = None
    """The provider's response: an SDK object, or the decoded JSON body for OpenAI."""
    error: Any = None
    error_type: str | None = None


@dataclass(slots=True)
class _Reading:
    """Accounting state while the results of one batch are read."""

    positions: dict[str, tuple[int, int]]
    done: set[tuple[int, int]] = field(default_factory=set)
    waiting: list[Fact] = field(default_factory=list)


class _BatchBase:
    def __init__(self, ug: "_Base", ticket: Ticket, store: TicketStore) -> None:
        self._ug = ug
        self._ticket = ticket
        self._store = store
        self._driver: BatchDriver = DRIVERS[ticket.provider]
        self._endpoint: Endpoint = ug._endpoint(ticket.provider, ticket.api)[0]
        self._job: Job | None = None
        self._open = True
        self.outcomes: Counter[AttemptOutcome] = Counter()
        """How many requests were recorded with each outcome, once the results were read."""

    @property
    def id(self) -> str:
        """UsageGate's id, for ``batch(client, id)`` in this or another process."""
        return self._ticket.id

    @property
    def provider_batch_id(self) -> str | None:
        """The provider's id. None if the answer to the creation request was lost."""
        return self._ticket.provider_batch_id

    @property
    def provider_batch(self) -> Any:
        """The provider's batch object as of the last request."""
        return None if self._job is None else self._job.raw

    @property
    def status(self) -> BatchStatus | None:
        return None if self._job is None else self._job.status

    @property
    def settled(self) -> bool:
        """Every request has a recorded outcome, and nothing is left to do."""
        return not self._open

    def attach(self, provider_batch_id: str) -> None:
        """Name the provider's batch after its creation was not answered."""
        if self._ticket.provider_batch_id not in (None, provider_batch_id):
            raise UsageError("this batch already has another provider batch id")
        self._ticket.provider_batch_id = provider_batch_id
        self._store.save(self._ticket)

    def _provider_id(self) -> str:
        if self._ticket.provider_batch_id is None:
            raise UsageError(
                f"the provider did not confirm batch {self.id}. Look for it in the provider's "
                "batch list and call attach(id), or call forget() to leave its cost uncertain"
            )
        return self._ticket.provider_batch_id

    def _require_open(self) -> None:
        if not self._open:
            raise UsageError("this batch is settled")

    # ------------------------------------------------------------------ reservations
    def _expiring(self) -> list[Group]:
        limit = datetime.now(UTC) + timedelta(seconds=self._ticket.lease_seconds / 2)
        return [
            g
            for g in self._ticket.groups
            if g.deadline is not None and datetime.fromisoformat(g.deadline) < limit
        ]

    def _extended(self, group: Group, result: AdmissionResult | None) -> None:
        """A reservation that expired becomes uncertain, and the results still settle it."""
        deadline = None if result is None else result.deadline
        group.deadline = None if deadline is None else deadline.isoformat()

    # -------------------------------------------------------------------- accounting
    def _fact(self, group: Group, sequence: int, kind: FactKind, **fields: Any) -> Fact:
        return Fact(
            event_id=new_reservation_id(),
            instance_id=self._ug.runtime.spool.instance,
            local_seq=1,  # assigned by the spool
            sequence=sequence,
            reservation_id=uuid.UUID(group.reservation_id),
            occurred_at=datetime.now(UTC),
            kind=kind,
            **fields,
        )

    def _write(self, facts: Sequence[Fact]) -> None:
        try:
            self._ug.runtime.spool.append(*facts)
        except (OSError, RuntimeError) as error:
            raise SpoolUnavailable(f"spool write failed: {error}") from error

    def _write_intents(self) -> None:
        """P2: every intent is durable before the batch can exist."""
        self._write(
            [
                self._fact(
                    group,
                    number,
                    FactKind.ATTEMPT_INTENT,
                    attempt_no=number,
                    intent_id=uuid.UUID(intent),
                )
                for group in self._ticket.groups
                for number, (_, intent, _) in enumerate(group.items, 1)
            ]
        )

    def _finished(self, group: Group, index: int, outcome: AttemptOutcome, **fields: Any) -> Fact:
        return self._fact(
            group,
            len(group.items) + index + 1,
            FactKind.ATTEMPT_FINISHED,
            attempt_no=index + 1,
            intent_id=uuid.UUID(group.items[index][1]),
            outcome=outcome,
            **fields,
        )

    def _finish(self, outcome: AttemptOutcome, reason: str, reading: _Reading) -> None:
        """Give every request without a result the same outcome, and close the reservations."""
        facts = reading.waiting
        for g, group in enumerate(self._ticket.groups):
            for index in range(len(group.items)):
                if (g, index) not in reading.done:
                    self.outcomes[outcome] += 1
                    facts.append(self._finished(group, index, outcome, error_class=reason))
            facts.append(
                self._fact(
                    group,
                    2 * len(group.items) + 1,
                    FactKind.RESERVATION_SETTLED,
                    attempts=len(group.items),
                    tags=tuple(sorted(self._ticket.tags.items())),
                )
            )
        self._write(facts)
        reading.waiting = []
        self._store.remove(self.id)
        self._open = False

    def _reading(self) -> _Reading:
        self._require_open()
        if self._job is None or self._job.status is not BatchStatus.ENDED:
            raise UsageError("the batch has not ended; call refresh() or wait() first")
        self.outcomes.clear()
        return _Reading(
            {
                item[0]: (g, index)
                for g, group in enumerate(self._ticket.groups)
                for index, item in enumerate(group.items)
            }
        )

    def _report(self, response: Any) -> UsageReport:
        # The provider ran it as a batch, whether or not the response repeats that.
        return replace(self._endpoint.adapter().respond(response), batch=True)

    def _account(self, result: ItemResult, reading: _Reading) -> BatchItem:
        position = reading.positions.get(_digest(result.custom_id))
        if position is None or position in reading.done:
            _log.error("batch %s has a repeated or unknown result: not accounted for", self.id)
            return BatchItem(
                custom_id=result.custom_id,
                outcome=None,
                response=result.response,
                error=result.error,
                error_type=result.error_type,
            )
        group = self._ticket.groups[position[0]]
        index = position[1]
        fields: dict[str, Any] = {}
        if result.response is not None:
            report = self._report(result.response)
            recorded, fields = usage_evidence(
                report,
                model=group.model,
                requested=self._ticket.requested[group.items[index][2]],
                at=datetime.fromisoformat(self._ticket.submitted_at),
                reads_reports=self._ug.runtime.reads_reports,
            )
            outcome = usage_outcome(interpret(report))
        else:
            recorded = outcome = self._failed(result)
            fields["error_class"] = f"batch:{result.error_type or 'error'}"[:256]
            if outcome is AttemptOutcome.REJECTED_UNBILLED:
                fields["error_class"] = result.error_type
        if result.http_status is not None:
            fields["http_status"] = result.http_status
        self.outcomes[outcome] += 1
        reading.waiting.append(self._finished(group, index, recorded, **fields))
        reading.done.add(position)
        if len(reading.waiting) >= _WRITE_EVERY:
            self._save_progress(reading)
        return BatchItem(
            custom_id=result.custom_id,
            outcome=outcome,
            response=result.response,
            error=result.error,
            error_type=result.error_type,
        )

    def _failed(self, result: ItemResult) -> AttemptOutcome:
        if result.unbilled and self._ug.trust_batch_results:
            return AttemptOutcome.NOT_DISPATCHED
        if (
            result.http_status is not None
            and result.error_type is not None
            and self._ug.non_billable.is_non_billable(
                self._ticket.provider,
                self._ticket.api,
                result.http_status,
                result.error_type,
                at=datetime.now(UTC),
            )
        ):
            return AttemptOutcome.REJECTED_UNBILLED
        return AttemptOutcome.UNCERTAIN

    def _save_progress(self, reading: _Reading) -> None:
        if reading.waiting:
            self._write(reading.waiting)
            reading.waiting = []

    def _all_read(self, reading: _Reading) -> None:
        assert self._job is not None  # noqa: S101 - established by _reading
        if self._job.nothing_ran:
            self._finish(self._reported_free(), "batch:refused", reading)
            return
        missing = sum(len(g.items) for g in self._ticket.groups) - len(reading.done)
        if missing:
            _log.warning(
                "batch %s ended without a result for %d requests: recorded uncertain",
                self.id,
                missing,
            )
        self._finish(AttemptOutcome.UNCERTAIN, "batch:missing", reading)

    def _reported_free(self) -> AttemptOutcome:
        """For requests that did not run according to the provider, but not to our own proof."""
        trusted = self._ug.trust_batch_results
        return AttemptOutcome.NOT_DISPATCHED if trusted else AttemptOutcome.UNCERTAIN

    def _creation_failed(self, error: BaseException) -> None:
        """Close the reservations if there is certainly no batch to follow, else keep the ticket."""
        failure = inspect_exception(error)
        if failure.pre_connect:
            self._finish(AttemptOutcome.NOT_DISPATCHED, failure.error_type, _Reading({}))
            return
        if failure.failure.status in _NO_BATCH:
            self._finish(self._reported_free(), "batch:not_created", _Reading({}))
            return
        error.add_note(
            f"UsageGate: the batch may exist and is kept as {self.id}. Do not submit it again "
            "before batches(client) has looked for it."
        )

    def forget(self) -> None:
        """Stop following this batch. Its requests stay charged as uncertain until evidence or
        the resolution policy settles them; nothing is released."""
        self._require_open()
        self.outcomes.clear()
        self._finish(AttemptOutcome.UNCERTAIN, "batch:forgotten", _Reading({}))


class Batch(_BatchBase):
    """A submitted batch: poll it with ``wait()`` or ``refresh()``, then read ``results()``.

    The reservations are extended while it is polled. If nobody polls for longer than
    ``lease_seconds`` they become uncertain: still counted against the budgets, and settled
    normally when the results are read.
    """

    _ug: "Client"

    def __init__(self, ug: "Client", sdk: Any, ticket: Ticket, store: TicketStore) -> None:
        super().__init__(ug, ticket, store)
        self._sdk = sdk

    def _submit(self, prepared: Any, options: Mapping[str, Any]) -> None:
        try:
            job = run(self._driver.create(self._sdk, self.id, self._ticket.api, prepared, options))
        except BaseException as error:
            self._creation_failed(error)
            raise
        self._job = job
        self.attach(job.id)

    def refresh(self) -> BatchStatus:
        """Ask the provider for the state of the batch, and keep the reservations open."""
        self._require_open()
        if self.provider_batch_id is None:
            found = run(self._driver.find(self._sdk, self.id))
            if found is not None:
                self.attach(found)
        self._job = run(self._driver.get(self._sdk, self._provider_id()))
        self._extend()
        return self._job.status

    def _extend(self) -> None:
        groups = self._expiring()
        for group in groups:
            try:
                result = self._ug.admission.extend(
                    uuid.UUID(group.reservation_id), self._ticket.lease_seconds
                )
            except AdmissionUnknown:
                return  # try again with the next poll
            except AdmissionRejected:
                self._extended(group, None)
            else:
                self._extended(group, result)
        if groups:
            self._store.save(self._ticket)

    def cancel(self) -> BatchStatus:
        """Ask the provider to stop. Requests that already ran are still charged and settled."""
        self._require_open()
        self._job = run(self._driver.cancel(self._sdk, self._provider_id()))
        return self._job.status

    def wait(self, *, poll: float = 60.0, timeout: float | None = None) -> BatchStatus:
        """Poll until the batch has ended. Raises ``TimeoutError`` after ``timeout`` seconds."""
        end = None if timeout is None else time.monotonic() + timeout
        while (status := self.refresh()) is not BatchStatus.ENDED:
            if end is not None and time.monotonic() + poll > end:
                raise TimeoutError(f"batch {self.id} is still {status.value}")
            self._ug._sleep(poll)
        return status

    def results(self) -> "Generator[BatchItem]":
        """Read each result once, in the provider's order, and record its outcome.

        The batch is settled when the iterator is exhausted. If reading stops early, the batch
        stays open and ``results()`` can be called again.
        """
        reading = self._reading()
        assert self._job is not None  # noqa: S101 - established by _reading
        try:
            for result in self._driver.results(self._sdk, self._job):
                yield self._account(result, reading)
        finally:
            self._save_progress(reading)
        self._all_read(reading)

    def settle(self) -> Mapping[AttemptOutcome, int]:
        """Read and record all results without keeping them."""
        for _ in self.results():
            pass
        return dict(self.outcomes)


class AsyncBatch(_BatchBase):
    """Asynchronous counterpart of :class:`Batch`."""

    _ug: "AsyncClient"

    def __init__(self, ug: "AsyncClient", sdk: Any, ticket: Ticket, store: TicketStore) -> None:
        super().__init__(ug, ticket, store)
        self._sdk = sdk

    async def _submit(self, prepared: Any, options: Mapping[str, Any]) -> None:
        try:
            job = await run_async(
                self._driver.create(self._sdk, self.id, self._ticket.api, prepared, options)
            )
        except BaseException as error:
            self._creation_failed(error)
            raise
        self._job = job
        self.attach(job.id)

    async def refresh(self) -> BatchStatus:
        self._require_open()
        if self.provider_batch_id is None:
            found = await run_async(self._driver.find(self._sdk, self.id))
            if found is not None:
                self.attach(found)
        self._job = await run_async(self._driver.get(self._sdk, self._provider_id()))
        await self._extend()
        return self._job.status

    async def _extend(self) -> None:
        groups = self._expiring()
        for group in groups:
            try:
                result = await self._ug._admission.extend(
                    uuid.UUID(group.reservation_id), self._ticket.lease_seconds
                )
            except AdmissionUnknown:
                return
            except AdmissionRejected:
                self._extended(group, None)
            else:
                self._extended(group, result)
        if groups:
            self._store.save(self._ticket)

    async def cancel(self) -> BatchStatus:
        self._require_open()
        self._job = await run_async(self._driver.cancel(self._sdk, self._provider_id()))
        return self._job.status

    async def wait(self, *, poll: float = 60.0, timeout: float | None = None) -> BatchStatus:
        end = None if timeout is None else time.monotonic() + timeout
        while (status := await self.refresh()) is not BatchStatus.ENDED:
            if end is not None and time.monotonic() + poll > end:
                raise TimeoutError(f"batch {self.id} is still {status.value}")
            await self._ug._sleep(poll)
        return status

    async def results(self) -> "AsyncGenerator[BatchItem]":
        reading = self._reading()
        assert self._job is not None  # noqa: S101 - established by _reading
        try:
            async for result in self._driver.results_async(self._sdk, self._job):
                yield self._account(result, reading)
        finally:
            self._save_progress(reading)
        self._all_read(reading)

    async def settle(self) -> Mapping[AttemptOutcome, int]:
        async for _ in self.results():
            pass
        return dict(self.outcomes)


# ------------------------------------------------------------------------------ submission
def driver_for(provider: str) -> BatchDriver:
    driver = DRIVERS.get(provider)
    if driver is None:
        raise UsageError(
            f"batches of {provider!r} are not supported (supported: {', '.join(DRIVERS)})"
        )
    return driver


@dataclass(slots=True)
class Plan:
    """A batch before submission: bounded and grouped, with nothing reserved yet."""

    driver: BatchDriver
    api: str
    items: list[Item]
    calls: list[CallState]
    ticket: Ticket


def plan(
    ug: "_Base",
    provider: str,
    items: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    api: str | None,
    tags: Mapping[str, str] | None,
    strict: bool | None,
) -> Plan:
    driver = driver_for(provider)
    api = api or driver.apis[0]
    if api not in driver.apis:
        raise UsageError(f"{provider} batches support {', '.join(driver.apis)}, not {api!r}")
    if ug.ephemeral:
        raise UsageError("a batch outlives the process, so it needs a durable spool directory")
    if not items:
        raise UsageError("a batch needs at least one request")
    if len({custom_id for custom_id, _ in items}) != len(items) or not all(c for c, _ in items):
        raise UsageError("every request of a batch needs its own custom_id")

    ticket_id = new_reservation_id()
    requested: list[dict[str, str]] = []
    by_model: dict[str, list[tuple[str, Bound | MeasuredCall]]] = {}
    for custom_id, request in items:
        if request.get("stream"):
            raise UsageError(f"request {custom_id!r}: a batch cannot stream")
        _, _, bound = ug._prepare(provider, api, dict(request), bound=None, strict=strict)
        by_model.setdefault(bound.model, []).append((custom_id, bound))
    calls: list[CallState] = []
    groups: list[Group] = []
    for model, entries in by_model.items():
        for start in range(0, len(entries), GROUP_SIZE):
            part = entries[start : start + GROUP_SIZE]
            call = ug._state(
                _together([bound for _, bound in part]), tags, ticket_id, MAX_LEASE_SECONDS
            )
            call.leases = None  # hours of exposure need an answer from the server
            calls.append(call)
            group = Group(str(call.reservation_id), model, None, [])
            for custom_id, item in part:
                asked = dict(item.requested)
                if asked not in requested:
                    requested.append(asked)
                group.items.append(
                    [_digest(custom_id), str(new_reservation_id()), requested.index(asked)]
                )
            groups.append(group)
    return Plan(
        driver,
        api,
        list(items),
        calls,
        Ticket(
            id=str(ticket_id),
            provider=provider,
            api=api,
            tags=dict(calls[0].tags),
            lease_seconds=MAX_LEASE_SECONDS,
            submitted_at=datetime.now(UTC).isoformat(),
            requested=requested,
            groups=groups,
        ),
    )


def _together(bounds: Sequence[Bound | MeasuredCall]) -> Bound | MeasuredCall:
    """One reservation for these requests, which use one model."""
    measured = [b for b in bounds if isinstance(b, MeasuredCall)]
    if len(measured) == len(bounds):
        return MeasuredCall(
            measurements=tuple(m for call in measured for m in call.measurements),
            strict=measured[0].strict,
        )
    own = [b for b in bounds if isinstance(b, Bound)]
    total = sum(b.hold_nano for b in own)
    if total > MAX_BOUND_NANO:
        raise UsageError("the batch exceeds the largest admissible hold; split it")
    return Bound(
        provider=own[0].provider,
        api=own[0].api,
        model=own[0].model,
        hold_nano=total,
        quality=max((b.quality for b in own), key=_QUALITY.index),
    )


def _abandon(calls: Sequence[CallState]) -> None:
    for call in calls:
        try:
            call.abandon()
        except UsageGateError:  # the reservation expires, or its `waiting` row releases it
            _log.exception("cannot record that a batch reservation was abandoned")


def _reserved(ug: "_Base", ready: Plan) -> TicketStore:
    """Everything is admitted: make the ticket durable."""
    for group, call in zip(ready.ticket.groups, ready.calls, strict=True):
        group.deadline = None if call.deadline is None else call.deadline.isoformat()
    store = TicketStore(ug.runtime.directory)
    store.save(ready.ticket)
    return store


def submit(
    ug: "Client",
    provider: str,
    sdk: Any,
    items: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    api: str | None,
    tags: Mapping[str, str] | None,
    strict: bool | None,
    options: Mapping[str, Any],
) -> Batch:
    ready = plan(ug, provider, items, api=api, tags=tags, strict=strict)
    try:
        for call in ready.calls:
            call.track()
            try:
                call.admitted(ug.admission.admit(call.admission_request()))
            except AdmissionUnknown as error:
                raise call.unavailable(f"no decision for {error}") from None
        prepared = run(ready.driver.upload(sdk, ready.ticket.id, ready.api, ready.items))
        batch = Batch(ug, sdk, ready.ticket, _reserved(ug, ready))
        batch._write_intents()
    except BaseException:
        _abandon(ready.calls)
        TicketStore(ug.runtime.directory).remove(ready.ticket.id)
        raise
    batch._submit(prepared, options)
    return batch


async def submit_async(
    ug: "AsyncClient",
    provider: str,
    sdk: Any,
    items: Sequence[tuple[str, Mapping[str, Any]]],
    *,
    api: str | None,
    tags: Mapping[str, str] | None,
    strict: bool | None,
    options: Mapping[str, Any],
) -> AsyncBatch:
    ready = plan(ug, provider, items, api=api, tags=tags, strict=strict)
    try:
        for call in ready.calls:
            call.track()
            try:
                call.admitted(await ug._admission.admit(call.admission_request()))
            except AdmissionUnknown as error:
                raise call.unavailable(f"no decision for {error}") from None
        prepared = await run_async(
            ready.driver.upload(sdk, ready.ticket.id, ready.api, ready.items)
        )
        batch = AsyncBatch(ug, sdk, ready.ticket, _reserved(ug, ready))
        batch._write_intents()
    except BaseException:
        _abandon(ready.calls)
        TicketStore(ug.runtime.directory).remove(ready.ticket.id)
        raise
    await batch._submit(prepared, options)
    return batch
