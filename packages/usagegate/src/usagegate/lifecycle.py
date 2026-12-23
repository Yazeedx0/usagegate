import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from importlib.metadata import version
from typing import Any, Final

from usagegate.bounds import Bound, MeasuredCall
from usagegate.errors import (
    BudgetExceeded,
    EnforcementUnavailable,
    IncompatibleServer,
    SpoolUnavailable,
    UnboundedRequest,
    UsageError,
)
from usagegate.leases import Claim, LeaseManager
from usagegate.outcomes import AttemptFailure, classify
from usagegate_core.admission import (
    AdmissionRequest,
    AdmissionResult,
    BoundQuality,
    Decision,
    MeasuredRequest,
    TopUpRequest,
    new_reservation_id,
    normalize_tags,
)
from usagegate_core.bounds import EnvelopeBound
from usagegate_core.client_leases import FailurePolicy, OfflineCall
from usagegate_core.events import AttemptOutcome, Fact, FactKind, UsageFact, usage_outcome
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.nonbillable import NonBillableRegistry
from usagegate_core.providers import interpret
from usagegate_core.report import ReportFact, UsageReport
from usagegate_core.spool import Spool
from usagegate_core.usage import UsageRecord

# The per-call lifecycle (SDK_DESIGN §6.3, §7; FAILURE_SEMANTICS §2.2-2.5), shared by the sync
# and async drivers so both have identical financial semantics. It performs no network I/O;
# every spool write is a synchronous SQLite transaction committed with fsync before it returns
# (deliberately never awaited, so cancellation cannot interrupt it).
#
#   track (spool)  ──►  admission (O1)  ──►  per attempt: P1 top-up, P2 intent, dispatch,
#                                             O5 outcome  ──►  close: final O5 + settled
#
# With client leases or fail_open the admission is local instead: a `lease_debit` or
# `unenforced_call` fact committed in the same transaction as the first intent. Such a call never
# asks the server for more: an attempt its hold does not cover continues in a new reservation of
# the same logical call.
#
# Closing declarations:
#   * no attempt was dispatched  → ``reservation_abandoned`` (proof abandoned_before_dispatch);
#   * otherwise                  → ``reservation_settled(attempts=n)`` with every O5.

EXTEND_MARGIN: Final = timedelta(seconds=30)
"""Extend the reservation lease when less than this remains before an attempt."""
_log = logging.getLogger("usagegate")


class Phase(StrEnum):
    NEW = "new"
    ADMITTED = "admitted"
    CLOSED = "closed"


@dataclass(slots=True)
class AttemptRecord:
    number: int
    intent_id: uuid.UUID
    bound_nano: int
    outcome: AttemptOutcome | None = None
    succeeded: bool = False


SDK: Final = f"usagegate-python {version('usagegate')}"
"""Recorded with reported usage: which reader produced the report."""


def report_fact(
    report: UsageReport, *, model: str, requested: Mapping[str, str], at: datetime
) -> ReportFact:
    return ReportFact(
        report=report,
        model_requested=model,
        requested=frozenset(requested.items()),
        occurred_at=at,
        sdk=SDK,
    )


class CallState:
    """One logical call: one reservation (plus top-ups) covering all of its attempts (R7).

    A call admitted locally may continue in further reservations with the same
    ``logical_call_id``; every attempt belongs to exactly one of them.
    """

    def __init__(
        self,
        *,
        spool: Spool,
        bound: Bound | MeasuredCall,
        tags: Mapping[str, str],
        lease_seconds: int,
        registry: NonBillableRegistry,
        logical_call_id: uuid.UUID | None = None,
        customer: str | None = None,
        leases: LeaseManager | None = None,
        ephemeral: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        reads_reports: Callable[[], bool] = lambda: False,
        estimate: Callable[[RequestMeasurement], EnvelopeBound] | None = None,
    ) -> None:
        """``reads_reports``: the server interprets reported usage. ``estimate``: a bound from
        local prices, for calls that ``fail_open`` lets through without any enforcement."""
        self.spool = spool
        self.bound = bound
        self.measured = bound.measured if isinstance(bound, Bound) else bound
        """What the server computes the bound from. None: the caller's own bound is reserved."""
        self.attempt_nano = 0
        """The bound of one attempt. For a measured call it is known once the call is admitted."""
        self.quality: BoundQuality | None = None
        self.reasons: tuple[str, ...] = ()
        self._envelope_id: str | None = None
        self._asked_ns = 0
        self._estimated = False
        if self.measured is None and isinstance(bound, Bound):
            self.attempt_nano, self.quality = bound.hold_nano, bound.quality
        self.reads_reports = reads_reports
        self._estimate = estimate
        self.tags = dict(tags)
        self.lease_seconds = lease_seconds
        self.registry = registry
        self.customer = customer
        self.leases = leases
        self.ephemeral = ephemeral
        self.now = now
        self._claim: Claim | None = None
        self._activation: uuid.UUID | None = None
        self.reservation_id = new_reservation_id()
        self.logical_call_id = logical_call_id or self.reservation_id
        self.phase = Phase.NEW
        self.hold_nano = 0
        self.committed_nano = 0
        """Bounds of dispatched attempts that may still be billed (count against the hold)."""
        self.deadline: datetime | None = None
        self.attempts: list[AttemptRecord] = []
        self._sequence = 0

    # ------------------------------------------------------------------ spool writes
    def _fact(self, kind: FactKind, **fields: object) -> Fact:
        self._sequence += 1
        return Fact(
            event_id=new_reservation_id(),
            instance_id=self.spool.instance,
            local_seq=1,  # assigned by the spool inside its transaction
            sequence=self._sequence,
            reservation_id=self.reservation_id,
            occurred_at=self.now(),
            kind=kind,
            **fields,  # type: ignore[arg-type]
        )

    def _write(self, *facts: Fact) -> None:
        kept = self._activation is not None and self.leases is not None
        if kept and self.leases is not None and self.leases.has_unwritten():
            self.leases.keep(facts)  # keep the order of facts already waiting in memory
            return
        try:
            self.spool.append(*facts)
        except (OSError, RuntimeError) as error:
            if kept and self.leases is not None:
                self.leases.keep(facts)
                return
            raise SpoolUnavailable(f"spool write failed: {error}") from error

    # ------------------------------------------------------------------ local admission
    @property
    def local(self) -> bool:
        """Admitted by a client lease or not enforced: the server learns of it from the spool."""
        return self._claim is not None or self._activation is not None

    def _all_tags(self) -> dict[str, str]:
        return normalize_tags(self.tags, self.customer)

    def require_new(self) -> None:
        """A closed reservation may already have a durable proof that nothing was dispatched under
        its id. Admitting that id again could release a real charge."""
        if self.phase is not Phase.NEW:
            raise UsageError("a reservation can be opened only once")

    def policy_to_learn(self) -> dict[str, str] | None:
        """Tags whose policy must be learned first, because the spool is ephemeral (D20)."""
        if not self.ephemeral or self.leases is None:
            return None
        tags = self._all_tags()
        return None if self.leases.policy(tags) is FailurePolicy.FAIL_OPEN else tags

    def require_ephemeral_allowed(self, answer: Mapping[str, Any]) -> None:
        """An ephemeral spool can lose the record of a dispatched call (P2 does not hold), so
        only budgets that already accept unbounded exposure may be used with one."""
        tags = self._all_tags()
        if self.leases is not None:
            self.leases.learned(tags, answer)
        policy = FailurePolicy(answer["policy"])
        if policy is not FailurePolicy.FAIL_OPEN:
            raise SpoolUnavailable(
                f"an ephemeral spool is allowed only for budgets with the fail_open policy; "
                f"the policy of this call is {policy}. Use a persistent spool_dir"
            )

    def _bounded_offline(self) -> bool:
        """Whether the bound of one attempt is known without asking the server."""
        if self.measured is None:
            return True
        self._envelope_id = None
        if self.leases is not None and len(self.measured.measurements) == 1:
            found = self.leases.bound(self.measured.measurements[0])
            if found is not None:
                bound, self._envelope_id = found
                self._bounded(bound)
        # Otherwise the server's answer to this same call still holds, but not an estimate.
        return self.quality is not None and not self._estimated

    def _bounded(self, bound: EnvelopeBound, *, estimated: bool = False) -> None:
        self._estimated = estimated
        self.attempt_nano = bound.hold_nano
        self.quality = bound.quality
        self.reasons = bound.reasons

    def _claimed(self) -> Claim | None:
        """Capacity of a client lease for one attempt, if a lease can answer for the server."""
        if self.leases is None:
            return None
        if not self._bounded_offline() or self._refused_by_strict():
            self.leases.wanted(self._all_tags())
            return None
        assert self.quality is not None  # noqa: S101 - established by _bounded_offline
        return self.leases.claim(self._all_tags(), self.attempt_nano, self.quality)

    def _refused_by_strict(self) -> bool:
        return (
            self.measured is not None
            and self.measured.strict
            and self.quality is not BoundQuality.VERIFIED
        )

    def admit_locally(self) -> bool:
        """Admit without the network if a lease covers the call or a fail_open outage is open."""
        if self.leases is None:
            return False
        self._claim = self._claimed()
        if self._claim is None and self.leases.outage():
            self._activation = self._unenforced("admission")
        return self._admitted_locally()

    def admit_unenforced(self, cause: str) -> bool:
        """Apply ``fail_open`` in a fresh reservation, if policy and opt-in allow it."""
        activation = self._unenforced(cause)
        if activation is None:
            return False
        self._restart()
        self._activation = activation
        return self._admitted_locally()

    def _unenforced(self, cause: str) -> uuid.UUID | None:
        """Permission to dispatch without admission. The bound is then only an estimate of the
        exposure, so prices of this package will do if the server never sent any."""
        if self.leases is None or not self.leases.may_fail_open(self._all_tags()):
            return None
        if not self._bounded_offline() and self.measured is not None and self._estimate:
            self._bounded(self._estimate(self.measured.measurements[0]), estimated=True)
        if self.quality is None:
            return None
        if self._refused_by_strict():
            raise UnboundedRequest(self.reasons)
        return self.leases.unenforced(self._all_tags(), self.attempt_nano, cause)

    def _admitted_locally(self) -> bool:
        if not self.local:
            return False
        self.phase = Phase.ADMITTED
        self.hold_nano = self.attempt_nano
        self.deadline = None
        return True

    def _admission_fact(self) -> Fact:
        assert self.quality is not None  # noqa: S101 - a local admission has a bound
        priced = self.measured is not None and self._envelope_id is not None
        call = OfflineCall(
            logical_call_id=self.logical_call_id,
            bound_nano=self.attempt_nano,
            bound_quality=self.quality,
            provider=self.bound.provider,
            api=self.bound.api,
            model=self.bound.model,
            lease_seconds=self.lease_seconds,
            measurement=self.measured.measurements[0] if self.measured and priced else None,
            envelope_id=self._envelope_id if priced else None,
        )
        tags = tuple(sorted(self._all_tags().items()))
        if self._claim is not None:
            return self._fact(
                FactKind.LEASE_DEBIT,
                call=call,
                tags=tags,
                lease_id=self._claim.lease_id,
                lease_seq=1,  # numbered by the spool inside its transaction
            )
        return self._fact(
            FactKind.UNENFORCED_CALL, call=call, tags=tags, activation_id=self._activation
        )

    def lease_lost(self) -> None:
        """The lease was returned between the claim and the debit: admit this call directly."""
        if self._claim is not None and self.leases is not None:
            self.leases.discard(self._claim)
        self._restart()

    def _restart(self) -> None:
        """Continue this logical call in a new reservation. The old one must be closed."""
        self._claim = None
        self._activation = None
        self.reservation_id = new_reservation_id()
        self.phase = Phase.NEW
        self.hold_nano = 0
        self.committed_nano = 0
        self.deadline = None
        self.attempts = []
        self._sequence = 0

    def needs_new_reservation(self) -> bool:
        return self.local and bool(self.attempts) and self.top_up_amount() > 0

    def continue_in_new_reservation(self) -> None:
        self.close()
        self._restart()

    def continue_offline(self) -> bool:
        """The server did not answer an extension or top-up: go on under the failure policy."""
        if self.leases is None:
            return False
        claim = self._claimed()
        activation = None if claim is not None else self._unenforced("admission")
        if claim is None and activation is None:
            return False
        try:
            self.continue_in_new_reservation()
        except BaseException:
            if claim is not None:
                self.leases.unclaim(claim)
            raise
        self._claim, self._activation = claim, activation
        return self._admitted_locally()

    def unavailable(self, detail: str) -> EnforcementUnavailable:
        policy = "fail_closed" if self.leases is None else self.leases.policy(self._all_tags())
        return EnforcementUnavailable(str(policy), detail)

    # ------------------------------------------------------------------ admission (O1)
    def track(self) -> None:
        """Record the reservation before admission, so an adopted spool can prove non-dispatch."""
        try:
            self.spool.track(self.reservation_id)
        except (OSError, RuntimeError, ValueError) as error:
            raise SpoolUnavailable(f"spool cannot track the reservation: {error}") from error

    def wants_rates(self) -> bool:
        """Ask for the rates with this admission, so that a lease can cover the next such call."""
        if self.leases is None or self.measured is None or len(self.measured.measurements) > 1:
            return False
        self._asked_ns = self.leases.now_ns()
        return self.leases.bound(self.measured.measurements[0]) is None

    def admission_request(self) -> AdmissionRequest | MeasuredRequest:
        if self.measured is not None:
            return MeasuredRequest(
                reservation_id=self.reservation_id,
                logical_call_id=self.logical_call_id,
                tags=self.tags,
                measurements=self.measured.measurements,
                require_verified=self.measured.strict,
                lease_seconds=self.lease_seconds,
                customer=self.customer,
            )
        assert self.quality is not None  # noqa: S101 - the caller's own bound
        return AdmissionRequest(
            reservation_id=self.reservation_id,
            logical_call_id=self.logical_call_id,
            tags=self.tags,
            bound_nano=self.attempt_nano,
            bound_quality=self.quality,
            provider=self.bound.provider,
            api=self.bound.api,
            model=self.bound.model,
            lease_seconds=self.lease_seconds,
            customer=self.customer,
        )

    def admitted(self, result: AdmissionResult) -> None:
        if self.measured is not None:
            if result.bound_nano is None or result.bound_quality is None:
                self.abandon()
                raise IncompatibleServer("measurement")
            self.attempt_nano = result.bound_nano
            self.quality = result.bound_quality
            self._estimated = False
            self.reasons = result.reasons
            if self.leases is not None:
                self.leases.learn_rates(result, self._asked_ns)
        if result.decision is Decision.DENIED:
            self.abandon()
            raise BudgetExceeded(
                reservation_id=self.reservation_id,
                node=result.denied_node,
                reason=result.denied_reason,
                requested_nano=self.attempt_nano,
            )
        self.phase = Phase.ADMITTED
        self.hold_nano = result.hold_nano
        self.deadline = result.deadline

    def admission_unknown(self, detail: str) -> EnforcementUnavailable | None:
        """The admission may have committed: release it later with an abandonment proof.

        Returns the error to raise, or None if ``fail_open`` lets the call proceed (under a new
        reservation id: the abandoned one stays proven undispatched).
        """
        try:
            self.abandon()
        except SpoolUnavailable:
            # Its `waiting` row is still there and proves the same thing to an adopter.
            if self.admit_unenforced("admission"):
                return None
            raise
        return None if self.admit_unenforced("admission") else self.unavailable(detail)

    def abandon(self) -> None:
        """Nothing was dispatched: the abandonment proof is durable before control returns."""
        if self.phase is not Phase.CLOSED:
            self.phase = Phase.CLOSED
            if self.local:  # nothing was written yet, here or on the server
                if self._claim is not None and self.leases is not None:
                    self.leases.unclaim(self._claim)
                return
            self._write(self._fact(FactKind.RESERVATION_ABANDONED))

    # ------------------------------------------------------------------ attempts
    def needs_extension(self) -> bool:
        return self.deadline is not None and self.deadline - self.now() < EXTEND_MARGIN

    def extended(self, result: AdmissionResult) -> None:
        self.deadline = result.deadline

    def top_up_amount(self) -> int:
        """P1: additional hold needed before the next attempt (0 if the remainder covers it)."""
        return max(0, self.attempt_nano - (self.hold_nano - self.committed_nano))

    def top_up_request(self, amount: int) -> TopUpRequest:
        return TopUpRequest(
            reservation_id=self.reservation_id,
            topup_id=new_reservation_id(),
            amount_nano=amount,
        )

    def topped_up(self, result: AdmissionResult, amount: int) -> None:
        if result.decision is Decision.DENIED:
            raise BudgetExceeded(
                reservation_id=self.reservation_id,
                node=result.denied_node,
                reason=result.denied_reason,
                requested_nano=amount,
            )
        self.hold_nano = result.hold_nano
        self.deadline = result.deadline or self.deadline

    def begin_attempt(self) -> AttemptRecord:
        """P2: the intent is durable before the attempt may be dispatched."""
        if self.phase is not Phase.ADMITTED:
            raise UsageError("attempts need an open, admitted reservation")
        if self.attempts and not self._last_failed():
            raise UsageError("an attempt already succeeded; settle the reservation instead")
        record = AttemptRecord(len(self.attempts) + 1, new_reservation_id(), self.attempt_nano)
        admission = [self._admission_fact()] if self.local and not self.attempts else []
        self._write(
            *admission,
            self._fact(
                FactKind.ATTEMPT_INTENT, attempt_no=record.number, intent_id=record.intent_id
            ),
        )
        self.attempts.append(record)
        self.committed_nano += record.bound_nano
        return record

    def _last_failed(self) -> bool:
        return self.attempts[-1].outcome is not None and not self.attempts[-1].succeeded

    def attempt_failed(self, record: AttemptRecord, failure: AttemptFailure) -> AttemptOutcome:
        """O5 for a failed attempt, durable immediately. Only proofs free its bound."""
        outcome = classify(
            failure,
            provider=self.bound.provider,
            api=self.bound.api,
            registry=self.registry,
            at=self.now(),
        )
        record.outcome = outcome
        self._write(
            self._fact(
                FactKind.ATTEMPT_FINISHED,
                attempt_no=record.number,
                intent_id=record.intent_id,
                outcome=outcome,
                http_status=failure.failure.status,
                provider_request_id=_clip(failure.request_id),
                error_class=failure.error_type[:256],
            )
        )
        if outcome in (AttemptOutcome.NOT_DISPATCHED, AttemptOutcome.REJECTED_UNBILLED):
            self.committed_nano -= record.bound_nano
        return outcome

    def attempt_interrupted(self, record: AttemptRecord, error: BaseException) -> None:
        """Cancellation or an unclassifiable error: the attempt may have been billed."""
        record.outcome = AttemptOutcome.UNCERTAIN
        self._write(
            self._fact(
                FactKind.ATTEMPT_FINISHED,
                attempt_no=record.number,
                intent_id=record.intent_id,
                outcome=AttemptOutcome.UNCERTAIN,
                error_class=type(error).__name__[:256],
            )
        )

    def attempt_succeeded(self, record: AttemptRecord) -> None:
        """The provider answered; its O5 is written at close, together with the usage."""
        record.succeeded = True
        record.outcome = AttemptOutcome.UNCERTAIN  # until usage is recorded

    # ------------------------------------------------------------------ close
    def close(
        self,
        usage: UsageRecord | UsageReport | None = None,
        *,
        http_status: int | None = None,
        provider_request_id: str | None = None,
    ) -> AttemptOutcome | None:
        """Write the closing declaration. Idempotent. Returns the final attempt's outcome."""
        if self.phase is Phase.CLOSED:
            return None
        if self.phase is Phase.NEW:
            self.abandon()
            return None
        if not self.attempts:
            self.abandon()
            return None
        facts: list[Fact] = []
        last = self.attempts[-1]
        final: AttemptOutcome | None = None
        if last.succeeded:
            final, evidence = self._evidence(usage)
            last.outcome = final
            facts.append(
                self._fact(
                    FactKind.ATTEMPT_FINISHED,
                    attempt_no=last.number,
                    intent_id=last.intent_id,
                    outcome=final,
                    http_status=http_status,
                    provider_request_id=_clip(provider_request_id),
                    **evidence,
                )
            )
        elif last.outcome is None:
            # Intent written, no outcome observed (e.g. the caller left the attempt block
            # through an exception that bypassed it): billable cannot be excluded.
            last.outcome = AttemptOutcome.UNCERTAIN
            facts.append(
                self._fact(
                    FactKind.ATTEMPT_FINISHED,
                    attempt_no=last.number,
                    intent_id=last.intent_id,
                    outcome=AttemptOutcome.UNCERTAIN,
                )
            )
        facts.append(
            self._fact(
                FactKind.RESERVATION_SETTLED,
                attempts=len(self.attempts),
                tags=tuple(sorted(self.tags.items())),
            )
        )
        self.phase = Phase.CLOSED
        self._write(*facts)
        return final

    def _evidence(
        self, usage: UsageRecord | UsageReport | None
    ) -> tuple[AttemptOutcome, dict[str, object]]:
        """What the final attempt's fact says about its usage."""
        if usage is None:
            return AttemptOutcome.UNCERTAIN, {}
        if (usage.provider, usage.api) != (self.bound.provider, self.bound.api):
            _log.error(
                "usage for %s/%s does not match the reservation's %s/%s: recorded uncertain",
                usage.provider,
                usage.api,
                self.bound.provider,
                self.bound.api,
            )
            return AttemptOutcome.UNCERTAIN, {}
        return usage_evidence(
            usage,
            model=self.bound.model,
            requested=self.bound.requested,
            at=self.now(),
            reads_reports=self.reads_reports(),
        )


def usage_evidence(
    usage: UsageRecord | UsageReport,
    *,
    model: str,
    requested: Mapping[str, str],
    at: datetime,
    reads_reports: bool,
) -> tuple[AttemptOutcome, dict[str, object]]:
    """The outcome and the fields of a fact with this usage.

    What a provider reported is interpreted by the server. A server that cannot do that yet gets
    the interpretation of this package, which is the same code.
    """
    if isinstance(usage, UsageReport):
        if reads_reports:
            fact = report_fact(usage, model=model, requested=requested, at=at)
            return AttemptOutcome.REPORTED, {"report": fact}
        usage = interpret(usage)
    fact_usage = UsageFact.from_record(
        usage, model_requested=model, occurred_at=at, requested=dict(requested)
    )
    return usage_outcome(usage), {"usage": fact_usage}


def _clip(value: str | None) -> str | None:
    if not value:
        return None
    return value[:256]
