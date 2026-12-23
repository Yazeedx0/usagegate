import {
  AdmissionRequest,
  Bound,
  Fact,
  type FactInit,
  UsageFact,
  UsageRecord,
  validateInstanceId,
  type AdmissionResult,
  type AttemptOutcome,
  type BoundQuality,
  type Conditions,
  type FactKind,
  type OfflineCall,
  type ReleaseEvidence,
  type ReportedUsage,
  type TopUpRequest,
} from './contracts.js';
import {
  BudgetExceeded,
  DurableSpoolRequired,
  EnforcementUnavailable,
  IncompatibleServer,
  SpoolUnavailable,
  UnboundedRequest,
  UsageError,
} from './errors.js';
import { classify, type AttemptFailure } from './outcomes.js';
import type { NonBillableRegistry } from './outcomes.js';
import type { Claim, LeaseManager, LocalBound, OutageCause } from './leases.js';
import type { RequestMeasurement } from './measurement.js';
import { isUsageReport, type UsageReport } from './report.js';
import { LeaseUnavailableError } from './spool/protocol.js';
import type { SpoolRuntime } from './spool/spool.js';
import { newUuidV7 } from './uuid.js';

// The per-call lifecycle (SDK_DESIGN §6.3, §7; FAILURE_SEMANTICS §2.2-2.5).
//
// With client leases or fail_open the admission is local: a `lease_debit` or `unenforced_call`
// fact committed in the same transaction as the first intent. Such a call never asks the server
// for more: an attempt its hold does not cover continues in a new reservation of the same
// logical call.
//
// The bound of a measured call is known once the server has admitted it, or in advance from rates
// that came with an earlier admission. What the provider reports goes to the server as it is.

export type Phase = 'new' | 'admitted' | 'closed';
/** What allowed the call: the server, capacity reserved in advance, or nothing (`fail_open`). */
export type Enforcement = 'admission' | 'client_lease' | 'unenforced';

export interface AttemptRecord {
  readonly number: number;
  readonly intentId: string;
  readonly boundNano: bigint;
  outcome: AttemptOutcome | null;
  succeeded: boolean;
}

export function usageOutcome(record: UsageRecord): AttemptOutcome {
  if (record.status === 'complete' && Object.keys(record.confirmed).length > 0) {
    return 'exact';
  }
  if (
    record.status === 'partial' &&
    (Object.keys(record.confirmed).length > 0 || Object.keys(record.lowerBounds).length > 0)
  ) {
    return 'lower_bound';
  }
  return 'uncertain';
}

function clip(value: string | null | undefined): string | null {
  if (value === null || value === undefined || value.length === 0) return null;
  return value.slice(0, 256);
}

/** What a fact says about the usage of an attempt that the provider answered. */
export function usageEvidence(
  usage: UsageRecord | UsageReport,
  context: Omit<ReportedUsage, 'report'>,
): { readonly outcome: AttemptOutcome; readonly fields: Partial<FactInit> } {
  if (isUsageReport(usage)) {
    return { outcome: 'reported', fields: { report: { report: usage, ...context } } };
  }
  return { outcome: usageOutcome(usage), fields: { usage: UsageFact.fromRecord(usage, context) } };
}

/**
 * One logical call: one reservation (plus top-ups) covering all of its attempts (R7). A call
 * admitted locally may continue in further reservations with the same `logicalCallId`; every
 * attempt belongs to exactly one of them.
 */
export class CallState {
  readonly runtime: SpoolRuntime;
  readonly bound: Bound;
  readonly tags: Conditions;
  readonly leaseSeconds: number;
  readonly registry: NonBillableRegistry;
  readonly customer: string | null;
  readonly now: () => Date;
  readonly leases: LeaseManager | null;
  reservationId: string;
  readonly logicalCallId: string;
  phase: Phase = 'new';
  /** The bound of one attempt. For a measured call it is known once the call is admitted. */
  attemptNano = 0n;
  quality: BoundQuality | null = null;
  /** Why the bound is not verified, if it is not. */
  reasons: readonly string[] = [];
  holdNano = 0n;
  committedNano = 0n;
  deadline: Date | null = null;
  /** Attempts of the current reservation. */
  attempts: AttemptRecord[] = [];
  /** Attempts of this call in reservations that are already closed. */
  private earlierAttempts = 0;
  private claim: Claim | null = null;
  /** Rates that the bound was computed from here. Null if the server or the caller gave it. */
  private envelopeId: string | null = null;
  private askedMs = 0;
  /** The bound comes from rates that are too old to admit anything. */
  private estimated = false;
  private activation: string | null = null;
  private sequence = 0;
  private instanceId: string;

  constructor(params: {
    readonly runtime: SpoolRuntime;
    readonly bound: Bound;
    readonly tags: Conditions;
    readonly leaseSeconds: number;
    readonly registry: NonBillableRegistry;
    readonly logicalCallId?: string;
    readonly reservationId?: string;
    readonly customer?: string | null;
    readonly now?: () => Date;
  }) {
    this.runtime = params.runtime;
    this.leases = params.runtime.leases;
    this.bound = params.bound;
    if (params.bound.measured === null) {
      this.attemptNano = params.bound.holdNano;
      this.quality = params.bound.quality;
      this.reasons = params.bound.reasons;
    }
    this.tags = { ...params.tags };
    this.leaseSeconds = params.leaseSeconds;
    this.registry = params.registry;
    this.customer = params.customer ?? null;
    this.now = params.now ?? (() => new Date());
    this.reservationId = params.reservationId ?? newUuidV7();
    this.logicalCallId = params.logicalCallId ?? this.reservationId;
    this.instanceId = 'unstarted!';
  }

  private async ensureStart(): Promise<void> {
    this.instanceId = validateInstanceId(await this.runtime.start());
  }

  private fact(kind: FactKind, fields: Partial<FactInit> = {}): Fact {
    this.sequence += 1;
    return new Fact({
      eventId: newUuidV7(),
      instanceId: this.instanceId,
      localSeq: 1,
      sequence: this.sequence,
      reservationId: this.reservationId,
      occurredAt: this.now(),
      kind,
      attemptNo: fields.attemptNo ?? null,
      intentId: fields.intentId ?? null,
      outcome: fields.outcome ?? null,
      httpStatus: fields.httpStatus ?? null,
      providerRequestId: clip(fields.providerRequestId ?? null),
      errorClass: clip(fields.errorClass ?? null),
      usage: fields.usage ?? null,
      report: fields.report ?? null,
      attempts: fields.attempts ?? null,
      tags: fields.tags ?? null,
      evidence: fields.evidence ?? null,
      call: fields.call ?? null,
      leaseId: fields.leaseId ?? null,
      leaseSeq: fields.leaseSeq ?? null,
      activationId: fields.activationId ?? null,
    });
  }

  private async write(...facts: Fact[]): Promise<void> {
    const keeper = this.activation === null ? null : this.leases;
    if (keeper?.hasUnwritten()) {
      keeper.keep(facts); // keep the order of facts already waiting in memory
      return;
    }
    try {
      await this.runtime.append(facts);
    } catch (error) {
      if (error instanceof LeaseUnavailableError) throw error;
      if (keeper !== null) {
        keeper.keep(facts);
        return;
      }
      throw new SpoolUnavailable(
        `spool write failed: ${error instanceof Error ? error.message : String(error)}`,
        { cause: error },
      );
    }
  }

  // ------------------------------------------------------------------ local admission

  get enforcement(): Enforcement {
    if (this.claim !== null) return 'client_lease';
    return this.activation === null ? 'admission' : 'unenforced';
  }

  /** Admitted by a client lease or not enforced: the server learns of it from the spool. */
  get local(): boolean {
    return this.enforcement !== 'admission';
  }

  get attemptsMade(): number {
    return this.earlierAttempts + this.attempts.length;
  }

  /** D20: only budgets that accept unenforced calls accept a spool that may disappear. */
  async requireDurability(): Promise<void> {
    if (!this.runtime.ephemeral) return;
    await this.ensureStart();
    const policy = (await this.leases?.learn(this.tags)) ?? null;
    if (policy === 'fail_open') return;
    this.phase = 'closed'; // nothing was written or requested
    throw policy === null
      ? new EnforcementUnavailable(
          'fail_closed',
          'the failure policy is unknown, and an ephemeral spool is only allowed under fail_open',
        )
      : new DurableSpoolRequired(policy);
  }

  /** Admit without the network if a lease covers the call or a fail_open outage is open. */
  async admitLocally(): Promise<boolean> {
    if (this.leases === null) return false;
    await this.ensureStart();
    if (!this.runtime.readsReports) {
      // No answer of the server has said yet that it can interpret what this SDK reports.
      this.leases.wanted(this.tags);
      return false;
    }
    this.claim = this.claimed();
    if (this.claim === null && this.leases.outage()) {
      this.activation = this.permission('admission');
    }
    return this.admittedLocally();
  }

  /** Apply `fail_open` in a fresh reservation, if policy and opt-in allow it. */
  admitUnenforced(cause: OutageCause): boolean {
    const activation = this.permission(cause);
    if (activation === null) return false;
    this.restart();
    this.activation = activation;
    return this.admittedLocally();
  }

  /** The request, if one attempt of it can be bounded in this process. */
  private get single(): RequestMeasurement | null {
    const measured = this.bound.measured?.measurements ?? [];
    return measured.length === 1 ? measured[0]! : null;
  }

  /** Whether the bound of one attempt is known without asking the server. */
  private boundedOffline(): boolean {
    if (this.bound.measured !== null) {
      this.envelopeId = null;
      this.take(this.single === null ? null : (this.leases?.bound(this.single) ?? null));
    }
    // Otherwise the server's answer to this same call still holds, but not an estimate.
    return this.quality !== null && !this.estimated;
  }

  private take(bound: LocalBound | null): void {
    if (bound === null) return;
    this.attemptNano = bound.holdNano;
    this.quality = bound.quality;
    this.reasons = bound.reasons;
    this.envelopeId = bound.envelopeId;
    this.estimated = bound.envelopeId === null;
  }

  private refusedByStrict(): boolean {
    return this.bound.measured?.strict === true && this.quality !== 'verified';
  }

  /** Capacity of a client lease for one attempt, if a lease can answer for the server. */
  private claimed(): Claim | null {
    if (this.leases === null) return null;
    if (!this.boundedOffline() || this.refusedByStrict()) {
      this.leases.wanted(this.tags);
      return null;
    }
    return this.leases.claim(this.tags, this.attemptNano, this.quality!);
  }

  /**
   * Permission to dispatch without admission. The bound then only says how large the exposure
   * is, so older rates will do. A class of requests that this process never had admitted has
   * none, and an amount is not invented: such a call is refused.
   */
  private permission(cause: OutageCause): string | null {
    if (!this.runtime.readsReports || this.leases?.mayFailOpen(this.tags) !== true) return null;
    if (!this.boundedOffline() && this.single !== null) this.take(this.leases.estimate(this.single));
    if (this.quality === null) return null;
    if (this.refusedByStrict()) throw new UnboundedRequest(this.reasons);
    return this.leases.unenforced(this.tags, this.attemptNano, cause);
  }

  private admittedLocally(): boolean {
    if (!this.local) return false;
    this.phase = 'admitted';
    this.holdNano = this.attemptNano;
    this.deadline = null;
    return true;
  }

  private admissionFact(): Fact {
    const call: OfflineCall = {
      logicalCallId: this.logicalCallId,
      boundNano: this.attemptNano,
      boundQuality: this.quality!,
      provider: this.bound.provider,
      api: this.bound.api,
      model: this.bound.model,
      leaseSeconds: this.leaseSeconds,
      ...(this.single !== null && this.envelopeId !== null
        ? { measurement: this.single, envelopeId: this.envelopeId }
        : {}),
    };
    if (this.claim !== null) {
      // The spool assigns the real sequence number inside its transaction.
      const leaseId = this.claim.leaseId;
      return this.fact('lease_debit', { call, tags: this.tags, leaseId, leaseSeq: 1 });
    }
    return this.fact('unenforced_call', { call, tags: this.tags, activationId: this.activation });
  }

  /** The lease was returned between the claim and the debit: admit this call directly. */
  leaseLost(): void {
    if (this.claim !== null) this.leases?.discard(this.claim);
    this.restart();
  }

  /** Continue this logical call in a new reservation. The old one must be closed. */
  private restart(): void {
    this.claim = null;
    this.activation = null;
    this.reservationId = newUuidV7();
    this.phase = 'new';
    this.holdNano = 0n;
    this.committedNano = 0n;
    this.deadline = null;
    this.earlierAttempts += this.attempts.length;
    this.attempts = [];
    this.sequence = 0;
  }

  needsNewReservation(): boolean {
    return this.local && this.attempts.length > 0 && this.topUpAmount() > 0n;
  }

  async continueInNewReservation(): Promise<void> {
    await this.close();
    this.restart();
  }

  /** The server did not answer an extension or top-up: go on under the failure policy. */
  async continueOffline(): Promise<boolean> {
    if (this.leases === null) return false;
    const claim = this.claimed();
    const activation = claim === null ? this.permission('admission') : null;
    if (claim === null && activation === null) return false;
    try {
      await this.continueInNewReservation();
    } catch (error) {
      if (claim !== null) this.leases.unclaim(claim);
      throw error;
    }
    this.claim = claim;
    this.activation = activation;
    return this.admittedLocally();
  }

  unavailable(detail: string): EnforcementUnavailable {
    return new EnforcementUnavailable(this.leases?.policy(this.tags) ?? 'fail_closed', detail);
  }

  // ------------------------------------------------------------------ admission (O1)

  async track(): Promise<void> {
    try {
      await this.ensureStart();
      await this.runtime.track(this.reservationId);
    } catch (error) {
      if (error instanceof SpoolUnavailable) throw error;
      throw new SpoolUnavailable(
        `spool cannot track the reservation: ${error instanceof Error ? error.message : String(error)}`,
        { cause: error },
      );
    }
  }

  /** Whether to ask for rates, so that a lease can cover the next call of this class. */
  private wantsRates(): boolean {
    if (this.leases === null || this.single === null) return false;
    this.askedMs = this.leases.now();
    return this.leases.bound(this.single) === null;
  }

  admissionRequest(): AdmissionRequest {
    const { measured } = this.bound;
    return new AdmissionRequest({
      reservationId: this.reservationId,
      logicalCallId: this.logicalCallId,
      tags: this.tags,
      boundNano: measured === null ? this.attemptNano : null,
      boundQuality: measured === null ? this.quality : null,
      measured,
      rates: this.wantsRates(),
      provider: this.bound.provider,
      api: this.bound.api,
      model: this.bound.model,
      leaseSeconds: this.leaseSeconds,
      customer: this.customer,
    });
  }

  /** An older server ignores a measurement, or could not read what the provider reports. */
  private async requireContracts(result: AdmissionResult): Promise<void> {
    const missing =
      this.bound.measured !== null && (result.boundNano === null || result.boundQuality === null)
        ? 'measurement'
        : this.runtime.readsReports
          ? null
          : 'report';
    if (missing === null) return;
    await this.abandon();
    throw new IncompatibleServer(missing);
  }

  async admitted(result: AdmissionResult): Promise<void> {
    await this.requireContracts(result);
    if (this.bound.measured !== null) {
      this.attemptNano = result.boundNano!;
      this.quality = result.boundQuality;
      this.reasons = result.reasons;
      this.estimated = false;
      this.leases?.learnRates(result.rates, this.askedMs);
    }
    if (result.decision === 'denied') {
      await this.abandon();
      throw new BudgetExceeded({
        reservationId: this.reservationId,
        node: result.deniedNode,
        reason: result.deniedReason,
        requestedNano: this.attemptNano,
      });
    }
    this.phase = 'admitted';
    this.holdNano = result.holdNano;
    this.deadline = result.deadline;
  }

  /**
   * The admission may have committed: release it later with an abandonment proof. Returns the
   * error to raise, or null if `fail_open` lets the call proceed (under a new reservation id:
   * the abandoned one stays proven undispatched).
   */
  async admissionUnknown(detail: string): Promise<EnforcementUnavailable | null> {
    try {
      await this.abandon();
    } catch (error) {
      // Its `waiting` row is still there and proves the same thing to an adopter.
      if (error instanceof SpoolUnavailable && this.admitUnenforced('admission')) return null;
      throw error;
    }
    return this.admitUnenforced('admission') ? null : this.unavailable(detail);
  }

  async abandon(): Promise<void> {
    if (this.phase !== 'closed') {
      if (this.local) {
        // Nothing was written yet, here or on the server.
        this.phase = 'closed';
        if (this.claim !== null) this.leases?.unclaim(this.claim);
        return;
      }
      await this.ensureStart();
      this.phase = 'closed';
      await this.write(this.fact('reservation_abandoned'));
    }
  }

  // ------------------------------------------------------------------ attempts

  needsExtension(): boolean {
    return (
      this.deadline !== null && this.deadline.getTime() - this.now().getTime() < 30_000
    );
  }

  extended(result: AdmissionResult): void {
    if (result.deadline !== null) this.deadline = result.deadline;
  }

  topUpAmount(): bigint {
    const remaining = this.holdNano - this.committedNano;
    return this.attemptNano > remaining ? this.attemptNano - remaining : 0n;
  }

  topUpRequest(amount: bigint): TopUpRequest {
    return { reservationId: this.reservationId, topupId: newUuidV7(), amountNano: amount };
  }

  toppedUp(result: AdmissionResult, amount: bigint): void {
    if (result.decision === 'denied') {
      throw new BudgetExceeded({
        reservationId: this.reservationId,
        node: result.deniedNode,
        reason: result.deniedReason,
        requestedNano: amount,
      });
    }
    this.holdNano = result.holdNano;
    this.deadline = result.deadline ?? this.deadline;
  }

  async beginAttempt(): Promise<AttemptRecord> {
    if (this.phase !== 'admitted') {
      throw new UsageError('attempts need an open, admitted reservation');
    }
    if (this.attempts.length > 0 && !this.lastFailed()) {
      throw new UsageError('an attempt already succeeded; settle the reservation instead');
    }
    await this.ensureStart();
    const record: AttemptRecord = {
      number: this.attempts.length + 1,
      intentId: newUuidV7(),
      boundNano: this.attemptNano,
      outcome: null,
      succeeded: false,
    };
    const admission = this.local && this.attempts.length === 0 ? [this.admissionFact()] : [];
    await this.write(
      ...admission,
      this.fact('attempt_intent', {
        attemptNo: record.number,
        intentId: record.intentId,
      }),
    );
    this.attempts.push(record);
    this.committedNano += record.boundNano;
    return record;
  }

  private lastFailed(): boolean {
    const last = this.attempts[this.attempts.length - 1];
    return last !== undefined && last.outcome !== null && !last.succeeded;
  }

  async attemptFailed(record: AttemptRecord, failure: AttemptFailure): Promise<AttemptOutcome> {
    const outcome = classify(failure, {
      provider: this.bound.provider,
      api: this.bound.api,
      registry: this.registry,
      at: this.now().getTime(),
    });
    record.outcome = outcome;
    await this.write(
      this.fact('attempt_finished', {
        attemptNo: record.number,
        intentId: record.intentId,
        outcome,
        httpStatus: failure.failure.status,
        providerRequestId: clip(failure.requestId),
        errorClass: failure.errorType.slice(0, 256),
      }),
    );
    if (outcome === 'not_dispatched' || outcome === 'rejected_unbilled') {
      this.committedNano -= record.boundNano;
    }
    return outcome;
  }

  async attemptInterrupted(record: AttemptRecord, error: unknown): Promise<void> {
    record.outcome = 'uncertain';
    const name =
      error instanceof Error ? error.name : typeof error === 'string' ? error : 'Error';
    await this.write(
      this.fact('attempt_finished', {
        attemptNo: record.number,
        intentId: record.intentId,
        outcome: 'uncertain',
        errorClass: name.slice(0, 256),
      }),
    );
  }

  attemptSucceeded(record: AttemptRecord): void {
    record.succeeded = true;
    record.outcome = 'uncertain';
  }

  // ------------------------------------------------------------------ close

  async close(
    usage: UsageRecord | UsageReport | null = null,
    options: {
      readonly httpStatus?: number | null;
      readonly providerRequestId?: string | null;
    } = {},
  ): Promise<AttemptOutcome | null> {
    if (this.phase === 'closed') return null;
    if (this.phase === 'new') {
      await this.abandon();
      return null;
    }
    if (this.attempts.length === 0) {
      await this.abandon();
      return null;
    }
    await this.ensureStart();
    const facts: Fact[] = [];
    const last = this.attempts[this.attempts.length - 1]!;
    let final: AttemptOutcome | null = null;
    if (last.succeeded) {
      const { outcome, fields } = this.evidence(usage);
      final = outcome;
      last.outcome = final;
      facts.push(
        this.fact('attempt_finished', {
          attemptNo: last.number,
          intentId: last.intentId,
          outcome: final,
          httpStatus: options.httpStatus ?? null,
          providerRequestId: options.providerRequestId ?? null,
          ...fields,
        }),
      );
    } else if (last.outcome === null) {
      last.outcome = 'uncertain';
      facts.push(
        this.fact('attempt_finished', {
          attemptNo: last.number,
          intentId: last.intentId,
          outcome: 'uncertain',
        }),
      );
    }
    const sortedTags: Record<string, string> = {};
    for (const key of Object.keys(this.tags).sort()) {
      sortedTags[key] = this.tags[key]!;
    }
    facts.push(
      this.fact('reservation_settled', {
        attempts: this.attempts.length,
        tags: sortedTags,
      }),
    );
    this.phase = 'closed';
    await this.write(...facts);
    return final;
  }

  private evidence(usage: UsageRecord | UsageReport | null): ReturnType<typeof usageEvidence> {
    if (usage !== null && usage.provider === this.bound.provider && usage.api === this.bound.api) {
      return usageEvidence(usage, {
        modelRequested: this.bound.model,
        requested: this.bound.requested,
        occurredAt: this.now(),
      });
    }
    if (usage !== null) {
      this.runtime.onError(
        new Error(
          `usage of ${usage.provider}/${usage.api} does not belong to a reservation for ` +
            `${this.bound.provider}/${this.bound.api}: recorded uncertain`,
        ),
      );
    }
    return { outcome: 'uncertain', fields: {} };
  }
}

export type { ReleaseEvidence };
