import type { AdmissionClient } from './admission.js';
import { AdmissionUnknown } from './admission.js';
import { SpoolUnavailable, UsageError } from './errors.js';
import {
  CallState,
  type AttemptRecord,
  type Enforcement,
  type Phase,
} from './lifecycle.js';
import { inspectException, type AttemptFailure } from './outcomes.js';
import {
  NO_RETRY,
  requireMaxRetries,
  type RetryProfile,
} from './retry.js';
import { LeaseUnavailableError } from './spool/protocol.js';
import type { SpoolRuntime } from './spool/spool.js';
import type { AdmissionResult, AttemptOutcome, BoundQuality, UsageRecord } from './contracts.js';
import type { UsageReport } from './report.js';
import {
  currentGuardContext,
  runWithGuardedContext,
  type GuardContext,
} from './context.js';

export async function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    throw signal.reason ?? new DOMException('This operation was aborted', 'AbortError');
  }
  await new Promise<void>((resolve, reject) => {
    const onAbort = (): void => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException('This operation was aborted', 'AbortError'));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

export type Inspector = (error: unknown) => AttemptFailure;

export interface AttemptOptions {
  readonly profile?: RetryProfile;
  readonly maxRetries?: number;
  readonly inspect?: Inspector;
  readonly signal?: AbortSignal;
  readonly sample?: () => number;
}

export class Attempt {
  readonly number: number;
  readonly retriesTaken: number;
  readonly reservation: Reservation;
  record: AttemptRecord | null = null;
  retry = false;
  outcome: AttemptOutcome | null = null;
  private began = false;
  private finished = false;

  constructor(reservation: Reservation, number: number, retriesTaken: number) {
    this.reservation = reservation;
    this.number = number;
    this.retriesTaken = retriesTaken;
  }

  /** Enter P1 (extension/top-up) and P2 (durable dispatch intent). */
  async begin(): Promise<this> {
    if (this.began) throw new UsageError('attempt already begun');
    this.record = await this.reservation.beginAttemptRecord(this, this.retriesTaken);
    this.began = true;
    return this;
  }

  /** Record the attempt outcome. Returns true when the caller should retry. */
  async finish(error?: unknown): Promise<boolean> {
    if (!this.began) throw new UsageError('attempt has not begun');
    if (this.finished) throw new UsageError('attempt already finished');
    this.finished = true;
    this.retry = await this.reservation.finishAttemptRecord(this, error);
    return this.retry;
  }
}

export class Reservation {
  readonly state: CallState;
  readonly admission: AdmissionClient;
  private readonly sample: () => number;
  private opened = false;

  constructor(params: {
    readonly state: CallState;
    readonly admission: AdmissionClient;
    readonly sample?: () => number;
  }) {
    this.state = params.state;
    this.admission = params.admission;
    this.sample = params.sample ?? Math.random;
  }

  get reservationId(): string {
    return this.state.reservationId;
  }

  get logicalCallId(): string {
    return this.state.logicalCallId;
  }

  get holdNano(): bigint {
    return this.state.holdNano;
  }

  /** The bound of one attempt, once the reservation is open: what the server computed. */
  get attemptNano(): bigint {
    return this.state.attemptNano;
  }

  /** How well that bound covers the request. Null until the reservation is open. */
  get quality(): BoundQuality | null {
    return this.state.quality;
  }

  get phase(): Phase {
    return this.state.phase;
  }

  get deadline(): Date | null {
    return this.state.deadline;
  }

  /** What allowed the call. Only `admission` calls have a deadline and can be topped up. */
  get enforcement(): Enforcement {
    return this.state.enforcement;
  }

  /** Attempts of the current reservation (a retry under a lease may start a new one). */
  get attemptRecords(): readonly AttemptRecord[] {
    return this.state.attempts;
  }

  isExpired(now: Date = new Date()): boolean {
    return this.state.deadline !== null && now.getTime() > this.state.deadline.getTime();
  }

  /** Admit the reservation (O1). Idempotent for an already-open reservation. */
  async open(signal?: AbortSignal): Promise<this> {
    if (this.opened) return this;
    if (this.state.phase !== 'new') {
      // Its abandonment may already be recorded, which would release a later dispatch.
      throw new UsageError('this reservation is closed; reserve again');
    }
    await this.admit(signal);
    this.opened = true;
    return this;
  }

  private async admit(signal?: AbortSignal): Promise<void> {
    await this.state.requireDurability();
    if (!(await this.state.admitLocally())) {
      await this.admitDirectly(signal);
    } else if (signal?.aborted) {
      await this.state.abandon();
      throw signal.reason;
    }
  }

  private async admitDirectly(signal?: AbortSignal): Promise<void> {
    const state = this.state;
    try {
      await state.track();
    } catch (error) {
      if (error instanceof SpoolUnavailable && state.admitUnenforced('spool')) return;
      throw error;
    }
    let result: AdmissionResult;
    try {
      result = await this.admission.admit(state.admissionRequest(), signal);
    } catch (error) {
      if (error instanceof AdmissionUnknown) {
        const refusal = await state.admissionUnknown(`no decision for ${error.message}`);
        if (refusal === null) return;
        throw refusal;
      }
      await state.abandon(); // rejected or cancelled: nothing was dispatched
      throw error;
    }
    await state.admitted(result);
  }

  /** P1 + P2 for one attempt. Usually driven by `attempts()` or `run()`. */
  async beginAttemptRecord(_attempt: Attempt, retriesTaken: number): Promise<AttemptRecord> {
    const state = this.state;
    if (state.needsNewReservation()) {
      await state.continueInNewReservation();
      await this.admit(this.currentSignal);
    }
    if (state.phase !== 'admitted') {
      throw new UsageError('attempts need an open, admitted reservation');
    }
    const guardContext: GuardContext = {
      reservationId: state.reservationId,
      attemptNo: state.attempts.length + 1,
      provider: state.bound.provider,
      api: state.bound.api,
    };
    return runWithGuardedContext(guardContext, async () => {
      try {
        if (state.local) return await state.beginAttempt();
        if (state.needsExtension()) {
          const result: AdmissionResult = await this.admission.extend(
            state.reservationId,
            state.leaseSeconds,
            this.currentSignal,
          );
          state.extended(result);
        }
        const amount = state.topUpAmount();
        if (amount > 0n) {
          const result = await this.admission.topUp(state.topUpRequest(amount), this.currentSignal);
          state.toppedUp(result, amount);
        }
      } catch (error) {
        if (error instanceof LeaseUnavailableError) {
          state.leaseLost();
          await this.admitDirectly(this.currentSignal);
        } else if (error instanceof AdmissionUnknown) {
          if (!(await state.continueOffline())) {
            throw state.unavailable(`no decision for ${error.message}`);
          }
        } else {
          throw error;
        }
      }
      void retriesTaken;
      return state.beginAttempt();
    });
  }

  async finishAttemptRecord(attempt: Attempt, error: unknown): Promise<boolean> {
    const state = this.state;
    const record = attempt.record;
    if (record === null) return false;
    if (error === undefined) {
      state.attemptSucceeded(record);
      return false;
    }
    if (error instanceof Error) {
      // A caller-supplied AbortSignal cancellation is recorded as uncertain after intent.
      const failure = inspectException(error);
      const outcome = await state.attemptFailed(record, failure);
      attempt.outcome = outcome;
      const maxRetries = this.currentMaxRetries;
      const profile = this.currentProfile;
      const known =
        failure.failure.transport || failure.failure.status !== null;
      if (
        known &&
        !this.currentSignal?.aborted &&
        attempt.retriesTaken < maxRetries &&
        profile.shouldRetry(failure.failure)
      ) {
        const delaySeconds = profile.delay(
          attempt.retriesTaken,
          failure.failure,
          this.sample(),
        );
        await sleepWithSignal(delaySeconds * 1000, this.currentSignal);
        attempt.retry = true;
        return true;
      }
      return false;
    }
    await state.attemptInterrupted(record, error);
    return false;
  }

  private currentProfile: RetryProfile = NO_RETRY;
  private currentMaxRetries = 0;
  private currentSignal: AbortSignal | undefined;

  /** Iterate attempts under a retry profile. Configure via `configureAttempts` or pass options. */
  async *attempts(options: AttemptOptions = {}): AsyncGenerator<Attempt, void, void> {
    this.configureAttempts(options);
    let retries = 0;
    for (;;) {
      const attempt = new Attempt(this, this.state.attemptsMade + 1, retries);
      yield attempt;
      if (!attempt.retry) return;
      retries += 1;
    }
  }

  private configureAttempts(options: AttemptOptions): void {
    if (this.state.phase !== 'admitted') {
      throw new UsageError('attempts() needs an open, admitted reservation');
    }
    this.currentProfile = options.profile ?? NO_RETRY;
    this.currentMaxRetries = requireMaxRetries(options.maxRetries ?? 0);
    this.currentSignal = options.signal;
  }

  /**
   * Run one logical call: iterate attempts with UsageGate-owned retries and return the
   * first successful result. The caller records usage with `settle()` afterwards.
   */
  async run<T>(
    fn: (attempt: Attempt) => Promise<T>,
    options: AttemptOptions = {},
  ): Promise<T> {
    if (!this.opened) await this.open(options.signal);
    this.configureAttempts(options);
    let retries = 0;
    for (;;) {
      const attempt = new Attempt(this, this.state.attemptsMade + 1, retries);
      await attempt.begin();
      try {
        const value = await fn(attempt);
        await attempt.finish();
        return value;
      } catch (error) {
        const shouldRetry = await attempt.finish(error);
        if (!shouldRetry) throw error;
      }
      retries += 1;
    }
  }

  /** Healthy explicit extension (lease heartbeat). */
  async extend(seconds: number = this.state.leaseSeconds, signal?: AbortSignal): Promise<AdmissionResult> {
    this.requireServerHold();
    const result = await this.admission.extend(this.state.reservationId, seconds, signal);
    this.state.extended(result);
    return result;
  }

  /** Healthy explicit top-up. Defaults to the amount the next attempt needs (P1). */
  async topUp(amount?: bigint, signal?: AbortSignal): Promise<AdmissionResult> {
    this.requireServerHold();
    const requested = amount ?? (this.state.topUpAmount() > 0n ? this.state.topUpAmount() : this.state.attemptNano);
    const result = await this.admission.topUp(
      this.state.topUpRequest(requested),
      signal,
    );
    this.state.toppedUp(result, requested);
    return result;
  }

  private requireServerHold(): void {
    if (this.state.local) {
      throw new UsageError(
        'this call was admitted locally: the server does not know it yet, so it cannot be ' +
          'extended or topped up (and needs neither)',
      );
    }
  }

  /**
   * Record the successful attempt's usage and close the reservation. A `UsageReport` (from
   * `usageReporter`) is what the provider answered, and the server interprets it. A `UsageRecord`
   * holds quantities that you vouch for.
   */
  async settle(
    usage: UsageRecord | UsageReport | null,
    options: {
      readonly httpStatus?: number | null;
      readonly providerRequestId?: string | null;
    } = {},
  ): Promise<AttemptOutcome | null> {
    if (this.state.attempts.length === 0) {
      throw new UsageError('settle() needs a successful attempt');
    }
    const last = this.state.attempts[this.state.attempts.length - 1]!;
    if (!last.succeeded) {
      throw new UsageError('settle() needs a successful attempt');
    }
    return this.state.close(usage, options);
  }

  /** Commit/close without usage: abandon if nothing was dispatched, else settle as recorded. */
  async close(): Promise<void> {
    await this.state.close();
  }

  /** Release a reservation that was never dispatched (abandonment proof). */
  async release(): Promise<void> {
    if (this.state.attempts.length > 0) {
      throw new UsageError('cannot release after dispatch; settle instead');
    }
    await this.state.abandon();
  }

  /** Alias for close(), matching "commit" feedback in some integrations. */
  async commit(
    usage: UsageRecord | UsageReport | null = null,
    options: {
      readonly httpStatus?: number | null;
      readonly providerRequestId?: string | null;
    } = {},
  ): Promise<AttemptOutcome | null> {
    if (usage === null && this.state.attempts.every((attempt) => !attempt.succeeded)) {
      await this.state.close(null, options);
      return null;
    }
    return this.settle(usage, options);
  }

  get guardContext(): GuardContext | undefined {
    return currentGuardContext();
  }
}

export type { SpoolRuntime };
