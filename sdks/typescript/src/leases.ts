import { createHash, randomBytes } from 'node:crypto';

import type { BoundQuality, Conditions, Fact } from './contracts.js';
import {
  boundWith,
  covers,
  parseEnvelope,
  rateClass,
  type CostEnvelope,
  type EnvelopeBound,
} from './envelope.js';
import { isRecord, parseJsonLossless } from './json.js';
import type { RequestMeasurement } from './measurement.js';
import { stringifyJsonLossless, toBigIntLossless } from './money.js';
import { newUuidV7 } from './uuid.js';

// Failure policies and client leases inside one process (ADR-0023, FAILURE_SEMANTICS §4).
//
// The hot path only calls `claim` and `unenforced`: memory, no I/O. Everything that needs the
// network (learning a policy, granting, renewing, returning) runs in `step`. Memory only decides
// which lease to try: the debit is checked and numbered again in the spool transaction that also
// writes the dispatch intent.
//
// Policies come only from the server and are kept only in memory. A process that has not learned
// a policy, or can no longer trust it, fails closed.
//
// So do prices. What a call may cost at most is computed from the rates that came with an earlier
// admission of the same class of requests. They are dropped as soon as the server names other
// prices, and admit nothing after their lifetime. Without rates a call is admitted online.

/** What a call may do while admission is unavailable. The strictest on the chain applies. */
export type FailurePolicy = 'fail_closed' | 'client_lease' | 'fail_open';
export type OutageCause = 'admission' | 'spool';

export const POLICY_REFRESH_MS = 60_000;
/** Longest a process may keep acting on a policy that it cannot re-confirm. */
export const POLICY_MAX_AGE_MS = 24 * 3_600_000;
const SCOPE_IDLE_MS = 600_000;
/** Distinct tag selections tracked per process; more fall back to direct, fail-closed admission. */
export const MAX_SCOPES = 256;
/** Classes of requests (model, API, price-relevant parameters) whose rates are kept. */
const MAX_RATES = 1024;
const MAX_BACKOFF_S = 60;
const MAX_UNWRITTEN = 10_000;
const TICK_MS = 1000;
const LEASES_PER_SCOPE = 2;
const MAX_CONCURRENT_REQUESTS = 64;
const MAX_LEASE_LIFETIME_MS = 86_400_000;
const CLOCK_MARGIN_MS = 2000;
const SUSPENSION_MS = 100;

/**
 * Monotonic milliseconds that also count time spent suspended.
 *
 * `process.hrtime` stops while some systems sleep, and the wall clock can be set. Time by which
 * the wall clock runs ahead is therefore added, and a wall clock that is set back is ignored: a
 * lease or a policy can expire early, but not late.
 */
export function suspendAwareClock(
  monotonic: () => number = () => Number(process.hrtime.bigint()) / 1e6,
  wall: () => number = Date.now,
): () => number {
  let skipped = 0;
  let offset = wall() - monotonic();
  return () => {
    const now = monotonic();
    const ahead = wall() - now - offset;
    // Smaller differences are clock resolution and slewing. They stay in `offset`, so a slow
    // drift still counts once it adds up.
    if (ahead < 0 || ahead > SUSPENSION_MS) {
      offset += ahead;
      skipped += Math.max(0, ahead);
    }
    return now + skipped;
  };
}

/**
 * How long a holder may debit, counted from *before* it sent the request: the server's lifetime
 * minus 1 % clock-rate drift and a fixed margin. Expiring early only costs a direct admission.
 */
export function localLifetimeMs(lifetimeMs: number): number {
  if (!Number.isInteger(lifetimeMs) || lifetimeMs < 0 || lifetimeMs > MAX_LEASE_LIFETIME_MS) {
    throw new RangeError(`lifetime_ms must be an integer in [0, ${MAX_LEASE_LIFETIME_MS}]`);
  }
  return Math.max(0, lifetimeMs - Math.ceil(lifetimeMs / 100) - CLOCK_MARGIN_MS);
}

/**
 * Proof that a renewal or a return comes from the lease's holder. `value` renews and stays in
 * memory. `returnKey` = SHA-256(value) is kept in the spool so that an adopting process can
 * return the lease. The server stores only `verifier` = SHA-256(returnKey).
 */
export function leaseSecret(value: Buffer = randomBytes(32)): {
  readonly value: string;
  readonly returnKey: string;
  readonly verifier: string;
} {
  const digest = (data: Buffer): Buffer => createHash('sha256').update(data).digest();
  const returnKey = digest(value);
  return {
    value: value.toString('hex'),
    returnKey: returnKey.toString('hex'),
    verifier: digest(returnKey).toString('hex'),
  };
}

export interface ControlAnswer {
  readonly status: number;
  readonly text: string;
}

/** The bound of one attempt, computed here from rates that the server sent. */
export interface LocalBound extends EnvelopeBound {
  /** Id of the rates, or null if they may no longer be used to admit a call. */
  readonly envelopeId: string | null;
}

interface KnownRates {
  readonly envelope: CostEnvelope;
  readonly expiresMs: number;
}

/** Sends one request. Null means that the server could not decide: retry later. */
export type ControlPost = (
  path: string,
  body: string,
  signal: AbortSignal,
) => Promise<ControlAnswer | null>;

/** The parts of the spool that leases need. Every write is durable when its promise resolves. */
export interface LeaseSpool {
  readonly instanceId: string | null;
  append(facts: readonly Fact[]): Promise<void>;
  openLease(lease: string, returnKey: string): Promise<void>;
  activateLease(lease: string, amount: bigint): Promise<void>;
  returnLease(lease: string): Promise<void>;
}

export interface Claim {
  readonly leaseId: string;
  readonly boundNano: bigint;
}

/** What this process may currently do without the admission API. */
export interface EnforcementStatus {
  readonly leases: number;
  readonly leaseRemainingNano: bigint;
  /** True while calls are being dispatched without budget enforcement. */
  readonly failOpenActive: boolean;
  readonly unenforcedCalls: number;
  /** Totals since the process started. The bound is of admitted maximum cost, not spend. */
  readonly unenforcedBoundNano: bigint;
  /** Facts of unenforced calls kept only in memory because the spool cannot be written. */
  readonly unwrittenFacts: number;
}

export const NO_ENFORCEMENT_STATE: EnforcementStatus = {
  leases: 0,
  leaseRemainingNano: 0n,
  failOpenActive: false,
  unenforcedCalls: 0,
  unenforcedBoundNano: 0n,
  unwrittenFacts: 0,
};

interface KnownPolicy {
  readonly policy: FailurePolicy;
  readonly suspended: boolean;
  readonly learnedMs: number;
}

interface Lease {
  readonly leaseId: string;
  readonly secret: string;
  readonly amountNano: bigint;
  remainingNano: bigint;
  readonly strict: boolean;
  renewMs: number;
  expiresMs: number;
  /** Debited since the last renewal: an idle lease is returned instead of renewed. */
  used: boolean;
  closing: boolean;
}

/** One selection of budget-relevant tags: one budget chain. */
interface Scope {
  tags: Conditions;
  usedMs: number;
  policy: KnownPolicy | null;
  leases: Lease[];
  wantsLease: boolean;
  retryMs: number;
  failures: number;
  refreshing: Promise<void> | null;
}

function newScope(tags: Conditions, usedMs: number): Scope {
  return {
    tags,
    usedMs,
    policy: null,
    leases: [],
    wantsLease: true,
    retryMs: 0,
    failures: 0,
    refreshing: null,
  };
}

interface Activation {
  readonly id: string;
  calls: number;
  boundNano: bigint;
}

function scopeKey(tags: Conditions): string {
  return JSON.stringify(Object.keys(tags).sort().map((key) => [key, tags[key]]));
}

function select(tags: Conditions, keys: ReadonlySet<string> | null): Conditions {
  return Object.fromEntries(Object.entries(tags).filter(([key]) => keys === null || keys.has(key)));
}

function parseBody(answer: ControlAnswer): Record<string, unknown> {
  const body = parseJsonLossless(answer.text);
  if (!isRecord(body)) throw new TypeError('the control API answer is not a JSON object');
  return body;
}

export interface LeaseManagerOptions {
  readonly spool: LeaseSpool;
  readonly post: ControlPost;
  readonly clientLeases: boolean;
  readonly failOpen: boolean;
  /** Told about every activation and end of `fail_open`, and about failed maintenance. */
  readonly onError?: (error: Error) => void;
  readonly clock?: () => number;
}

/**
 * Owns this process's client leases, its knowledge of failure policies and any active
 * `fail_open` episode.
 */
export class LeaseManager {
  readonly clientLeases: boolean;
  readonly failOpen: boolean;
  private readonly spool: LeaseSpool;
  private readonly post: ControlPost;
  private readonly report: (error: Error) => void;
  private readonly clock: () => number;
  private readonly scopes = new Map<string, Scope>();
  /** By class of requests, least recently learned first. */
  private readonly rates = new Map<string, KnownRates>();
  /** The server's name for its current prices, and when it was asked. */
  private prices: { readonly name: string; readonly askedMs: number } | null = null;
  private selectorKeys: ReadonlySet<string> | null = null;
  private readonly activations = new Map<OutageCause, Activation>();
  private readonly unwritten: Array<readonly Fact[]> = [];
  private writing: Promise<void> | null = null;
  private unenforcedCalls = 0;
  private unenforcedBoundNano = 0n;
  private fullReported = false;
  private started = false;
  private closed = false;
  private woken = false;
  /** A pass is due now. Later wake-ups must not push it back. */
  private due = false;
  private timer: NodeJS.Timeout | null = null;
  private running: Promise<void> | null = null;
  private readonly stopping = new AbortController();

  constructor(options: LeaseManagerOptions) {
    this.spool = options.spool;
    this.post = options.post;
    this.clientLeases = options.clientLeases;
    this.failOpen = options.failOpen;
    this.report = options.onError ?? (() => {});
    this.clock = options.clock ?? suspendAwareClock();
  }

  // ------------------------------------------------------------------ rates (no I/O)

  now(): number {
    return this.clock();
  }

  /** The bound of one attempt, or null if only the server can compute it. */
  bound(measured: RequestMeasurement): LocalBound | null {
    const known = this.rates.get(rateClass(measured));
    if (
      known === undefined ||
      known.expiresMs <= this.clock() ||
      !covers(known.envelope, measured, Date.now())
    ) {
      return null;
    }
    const bound = boundWith(known.envelope, measured);
    return bound === null ? null : { ...bound, envelopeId: known.envelope.id };
  }

  /**
   * What a call can cost at most by the last known rates, even if they are too old to admit it.
   * Only for calls that are not enforced: it says how large the exposure is, and limits nothing.
   */
  estimate(measured: RequestMeasurement): LocalBound | null {
    const envelope = this.rates.get(rateClass(measured))?.envelope;
    const bound = envelope === undefined ? null : boundWith(envelope, measured);
    if (bound === null) return null;
    const quality = bound.quality === 'verified' ? 'provisional' : bound.quality;
    return { ...bound, quality, envelopeId: null };
  }

  /** Keep the rates of an online admission that was sent at `askedMs`. */
  learnRates(rates: unknown, askedMs: number): void {
    if (!isRecord(rates)) return;
    let envelope: CostEnvelope;
    let lifetimeMs: number;
    const name = rates['prices'];
    try {
      envelope = parseEnvelope(rates['envelope']);
      lifetimeMs = Number(toBigIntLossless(rates['envelope_lifetime_ms'], 'envelope_lifetime_ms'));
      if (typeof name !== 'string') throw new TypeError('prices is not a string');
    } catch (error) {
      this.report(
        new Error('the server sent rates that this version cannot use: admission stays online', {
          cause: error,
        }),
      );
      return;
    }
    if (!this.current(name, askedMs)) return;
    this.rates.delete(envelope.key);
    this.rates.set(envelope.key, { envelope, expiresMs: askedMs + lifetimeMs });
    if (this.rates.size > MAX_RATES) this.rates.delete(this.rates.keys().next().value!);
  }

  /** Whether `name` names the newest known prices. Newer ones replace all rates. */
  private current(name: string, askedMs: number): boolean {
    if (this.prices !== null && name !== this.prices.name) {
      if (askedMs < this.prices.askedMs) return false; // overtaken by a later answer
      this.rates.clear();
    }
    this.prices = { name, askedMs };
    return true;
  }

  // ------------------------------------------------------------------ hot path (no I/O)

  /** Take `bound` from a live lease that covers these tags, or null to admit directly. */
  claim(tags: Conditions, bound: bigint, quality: BoundQuality): Claim | null {
    const now = this.clock();
    const scope = this.scope(tags, now);
    if (scope === null || !this.clientLeases) return null;
    scope.wantsLease = true;
    let claimed: Claim | null = null;
    for (const lease of scope.leases) {
      if (lease.closing || lease.expiresMs <= now) continue;
      // The server refuses the call with the reason.
      if (lease.strict && quality !== 'verified') return null;
      if (lease.remainingNano < bound) {
        // Too small for this call. With a successor available it has served its time.
        lease.closing = scope.leases.length > 1;
        continue;
      }
      lease.remainingNano -= bound;
      lease.used = true;
      claimed = { leaseId: lease.leaseId, boundNano: bound };
      break;
    }
    if (this.wantsGrant(scope, now)) this.wake();
    return claimed;
  }

  /** A call that no lease could cover: these budgets are in use, so get ready for more. */
  wanted(tags: Conditions): void {
    const now = this.clock();
    const scope = this.scope(tags, now);
    if (scope === null || !this.clientLeases) return;
    scope.wantsLease = true;
    if (this.wantsGrant(scope, now)) this.wake();
  }

  /** The claimed capacity was not debited: nothing was dispatched. */
  unclaim(claim: Claim): void {
    for (const scope of this.scopes.values()) {
      for (const lease of scope.leases) {
        if (lease.leaseId === claim.leaseId) lease.remainingNano += claim.boundNano;
      }
    }
  }

  /** The spool no longer has this lease: stop offering it. */
  discard(claim: Claim): void {
    for (const scope of this.scopes.values()) {
      scope.leases = scope.leases.filter((lease) => lease.leaseId !== claim.leaseId);
    }
  }

  /** The policy to apply without the server. Unknown or outdated means `fail_closed`. */
  policy(tags: Conditions): FailurePolicy {
    return this.known(tags)?.policy ?? 'fail_closed';
  }

  /** True while a `fail_open` episode is open because admission did not answer. */
  outage(): boolean {
    return this.activations.has('admission');
  }

  /** Whether opt-in and policy let calls with these tags proceed while admission is down. */
  mayFailOpen(tags: Conditions): boolean {
    const known = this.known(tags);
    return this.failOpen && known?.policy === 'fail_open' && !known.suspended;
  }

  /**
   * Permission to dispatch without admission: the activation id, or null to refuse. Requires
   * this client's opt-in *and* a `fail_open` policy learned from the server for the whole
   * budget chain. A budget that was suspended when last seen stays refused.
   */
  unenforced(tags: Conditions, bound: bigint, cause: OutageCause): string | null {
    if (!this.mayFailOpen(tags)) return null;
    let active = this.activations.get(cause);
    if (active === undefined) {
      active = { id: newUuidV7(), calls: 0, boundNano: 0n };
      this.activations.set(cause, active);
      this.announce(
        `${cause} is unavailable: calls now proceed WITHOUT budget enforcement (fail_open, ` +
          `activation ${active.id}); exposure is unbounded until it recovers`,
      );
      this.wake();
    }
    active.calls += 1;
    active.boundNano += bound;
    this.unenforcedCalls += 1;
    this.unenforcedBoundNano += bound;
    return active.id;
  }

  /** Hold facts of an unenforced call that the spool refused, and retry writing them. */
  keep(facts: readonly Fact[]): void {
    if (this.unwritten.length >= MAX_UNWRITTEN) {
      this.report(new Error('dropping the oldest unwritten fact group of an unenforced call'));
      this.unwritten.shift();
    }
    this.unwritten.push(facts);
    this.wake();
  }

  hasUnwritten(): boolean {
    return this.unwritten.length > 0;
  }

  status(): EnforcementStatus {
    const now = this.clock();
    const live = [...this.scopes.values()]
      .flatMap((scope) => scope.leases)
      .filter((lease) => !lease.closing && lease.expiresMs > now);
    return {
      leases: live.length,
      leaseRemainingNano: live.reduce((sum, lease) => sum + lease.remainingNano, 0n),
      failOpenActive: this.activations.size > 0,
      unenforcedCalls: this.unenforcedCalls,
      unenforcedBoundNano: this.unenforcedBoundNano,
      unwrittenFacts: this.unwritten.reduce((sum, group) => sum + group.length, 0),
    };
  }

  private known(tags: Conditions): KnownPolicy | null {
    return this.trusted(this.scope(tags, this.clock())?.policy ?? null);
  }

  private trusted(policy: KnownPolicy | null): KnownPolicy | null {
    return policy !== null && this.clock() - policy.learnedMs <= POLICY_MAX_AGE_MS ? policy : null;
  }

  private scope(tags: Conditions, now: number): Scope | null {
    const chosen = select(tags, this.selectorKeys);
    const key = scopeKey(chosen);
    let scope = this.scopes.get(key);
    if (scope === undefined) {
      if (this.scopes.size >= MAX_SCOPES && !this.evict(now)) {
        if (!this.fullReported) {
          this.fullReported = true;
          this.report(
            new Error(
              `more than ${MAX_SCOPES} distinct budget selections: the others use direct ` +
                'admission and fail closed',
            ),
          );
        }
        return null;
      }
      scope = newScope(chosen, now);
      this.scopes.set(key, scope);
      this.wake();
    }
    scope.usedMs = now;
    return scope;
  }

  private evict(now: number): boolean {
    const before = this.scopes.size;
    for (const [key, scope] of this.scopes) {
      if (scope.leases.length === 0 && now - scope.usedMs > SCOPE_IDLE_MS) this.scopes.delete(key);
    }
    return this.scopes.size < before;
  }

  private tracked(scope: Scope): boolean {
    return this.scopes.get(scopeKey(scope.tags)) === scope;
  }

  /** The first lease, or a successor once half of the newest one is used. */
  private wantsGrant(scope: Scope, now: number): boolean {
    if (
      this.closed ||
      !this.clientLeases ||
      !scope.wantsLease ||
      scope.policy?.policy !== 'client_lease' ||
      scope.policy.suspended ||
      scope.retryMs > now
    ) {
      return false;
    }
    const newest = scope.leases.at(-1);
    return (
      newest === undefined ||
      (scope.leases.length < LEASES_PER_SCOPE && newest.remainingNano * 2n < newest.amountNano)
    );
  }

  private announce(message: string): void {
    process.emitWarning(message, 'UsageGateWarning');
    this.report(new Error(message));
  }

  // ------------------------------------------------------------------ background

  /** Begin maintenance. The spool must be open. */
  start(): void {
    this.started = true;
    this.wake();
  }

  private wake(): void {
    if (this.running !== null) this.woken = true;
    else if (!this.due) this.schedule(0);
  }

  private schedule(delayMs: number): void {
    if (!this.started || this.closed) return;
    if (this.timer !== null) clearTimeout(this.timer);
    this.due = delayMs === 0;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.due = false;
      this.woken = false;
      this.running = this.step().finally(() => {
        this.running = null;
        if (this.woken) this.schedule(0);
        else if (this.scopes.size > 0 || this.unwritten.length > 0) this.schedule(TICK_MS);
      });
    }, delayMs);
    this.timer.unref();
  }

  /** One maintenance pass over every tracked selection. Never rejects. */
  async step(): Promise<void> {
    await this.writeKept();
    const waiting = [...this.scopes.values()];
    const work = async (): Promise<void> => {
      for (let scope = waiting.pop(); scope !== undefined; scope = waiting.pop()) {
        try {
          await this.maintain(scope);
        } catch (error) {
          this.report(
            new Error(`client lease maintenance failed; retrying: ${String(error)}`, { cause: error }),
          );
        }
      }
    };
    await Promise.all(Array.from({ length: Math.min(waiting.length, MAX_CONCURRENT_REQUESTS) }, work));
  }

  /** Return every lease (into the spool, before its final flush). */
  async close(timeoutMs = 10_000): Promise<void> {
    this.closed = true;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    this.stopping.abort();
    let limit: NodeJS.Timeout | undefined;
    await Promise.race([
      this.running,
      new Promise((resolve) => {
        limit = setTimeout(resolve, timeoutMs);
      }),
    ]);
    clearTimeout(limit);
    const leases = [...this.scopes.values()].flatMap((scope) => scope.leases);
    for (const scope of this.scopes.values()) scope.leases = [];
    await Promise.all(leases.map((lease) => this.giveBack(lease.leaseId)));
    await this.writeKept();
    if (this.unwritten.length > 0) {
      this.report(new Error(`${this.unwritten.length} unenforced fact groups were never written`));
    }
  }

  /**
   * The policy of these tags for a caller that must know it: the known one if it is `fail_open`,
   * otherwise what the server answers now. Null if it did not answer. Unlike the hot path this
   * waits for the network, and it does not depend on the number of tracked selections.
   */
  async learn(tags: Conditions): Promise<FailurePolicy | null> {
    if (this.policy(tags) === 'fail_open') return 'fail_open';
    const scope = this.scope(tags, this.clock()) ?? newScope(tags, this.clock());
    if (scope.retryMs <= this.clock()) await this.refreshPolicy(scope);
    else if (scope.failures > 0) return null;
    return this.trusted(scope.policy)?.policy ?? null;
  }

  private writeKept(): Promise<void> {
    // One writer at a time: a group must not be appended twice.
    this.writing ??= (async () => {
      for (let group = this.unwritten[0]; group !== undefined; group = this.unwritten[0]) {
        try {
          await this.spool.append(group);
        } catch {
          return;
        }
        if (this.unwritten[0] === group) this.unwritten.shift();
      }
      this.recovered('spool');
    })().finally(() => {
      this.writing = null;
    });
    return this.writing;
  }

  private recovered(cause: OutageCause): void {
    const ended = this.activations.get(cause);
    if (ended === undefined) return;
    this.activations.delete(cause);
    this.announce(
      `${cause} recovered: budget enforcement resumed after ${ended.calls} unenforced calls ` +
        `(maximum cost ${ended.boundNano} nano-USD, activation ${ended.id})`,
    );
  }

  private async giveBack(leaseId: string): Promise<void> {
    // If the spool cannot be written, its lease row stays: the process that adopts the file
    // returns the lease, or the server reclaims it as uncertain. Never released unproven.
    try {
      await this.spool.returnLease(leaseId);
    } catch (error) {
      this.report(new Error(`could not record the return of client lease ${leaseId}`, { cause: error }));
    }
  }

  private async maintain(scope: Scope): Promise<void> {
    const now = this.clock();
    const age = scope.policy === null ? Infinity : now - scope.policy.learnedMs;
    const inUse = now - scope.usedMs < POLICY_REFRESH_MS;
    if (scope.retryMs <= now && (this.outage() || (inUse && age > POLICY_REFRESH_MS))) {
      await this.refreshPolicy(scope);
    }
    for (const lease of [...scope.leases]) {
      const at = this.clock();
      const idle = lease.renewMs <= at && !lease.used;
      if (lease.closing || idle || lease.expiresMs <= at) {
        scope.leases = scope.leases.filter((other) => other !== lease);
        if (idle) scope.wantsLease = false;
        await this.giveBack(lease.leaseId);
      } else if (lease.renewMs <= at) {
        await this.renew(scope, lease);
      }
    }
    if (this.wantsGrant(scope, this.clock()) && this.tracked(scope)) await this.grant(scope);
  }

  private refreshPolicy(scope: Scope): Promise<void> {
    scope.refreshing ??= this.fetchPolicy(scope).finally(() => {
      scope.refreshing = null;
    });
    return scope.refreshing;
  }

  private async fetchPolicy(scope: Scope): Promise<void> {
    const asked = this.clock();
    const answer = await this.send('/v1/failure-policy', { tags: scope.tags });
    if (answer === null) {
      this.backOff(scope, 5);
      return;
    }
    this.recovered('admission');
    if (answer.status !== 200) {
      // Definitive: no budget for these tags, no permission. Act as if never learned.
      scope.policy = null;
      this.backOff(scope, MAX_BACKOFF_S);
      return;
    }
    let keys: ReadonlySet<string>;
    try {
      const body = parseBody(answer);
      const { policy, suspended, selector_keys: names } = body;
      if (!Array.isArray(names) || typeof suspended !== 'boolean') {
        throw new TypeError('malformed failure policy');
      }
      keys = new Set(names.map(String));
      // A policy this version does not know is treated as the strictest one.
      const known = policy === 'client_lease' || policy === 'fail_open' ? policy : 'fail_closed';
      scope.policy = { policy: known, suspended, learnedMs: asked };
      if (typeof body['prices'] === 'string') this.current(body['prices'], asked);
    } catch (error) {
      scope.policy = null;
      this.backOff(scope, MAX_BACKOFF_S);
      throw error;
    }
    scope.failures = 0;
    await this.regroup(keys, scope);
  }

  /**
   * Which tags select budgets changed (or was just learned): regroup the scopes. Leases granted
   * under other keys no longer say which calls they cover, so they are returned; the server
   * refuses to renew them for the same reason.
   */
  private async regroup(keys: ReadonlySet<string>, learned: Scope): Promise<void> {
    const previous = this.selectorKeys;
    if (previous !== null && previous.size === keys.size && [...keys].every((key) => previous.has(key))) {
      return;
    }
    this.selectorKeys = keys;
    const scopes = [...this.scopes.values()];
    const stale = previous === null ? [] : scopes.flatMap((scope) => scope.leases);
    this.scopes.clear();
    for (const scope of scopes) {
      scope.tags = select(scope.tags, keys);
      if (previous !== null) {
        scope.leases = [];
        if (scope !== learned) scope.policy = null;
      }
      const key = scopeKey(scope.tags);
      if (scope === learned || !this.scopes.has(key)) this.scopes.set(key, scope);
    }
    await Promise.all(stale.map((lease) => this.giveBack(lease.leaseId)));
  }

  /**
   * Request one lease, once. An unanswered request is given up and returned: if it was granted,
   * the return releases it, and the next attempt uses a new id.
   */
  private async grant(scope: Scope): Promise<void> {
    const leaseId = newUuidV7();
    const secret = leaseSecret();
    try {
      await this.spool.openLease(leaseId, secret.returnKey);
    } catch {
      this.backOff(scope, 5);
      return;
    }
    const started = this.clock();
    let granted = false;
    try {
      const answer = await this.send('/v1/client-leases', {
        lease_id: leaseId,
        tags: scope.tags,
        holder_instance_id: this.spool.instanceId,
        verifier: secret.verifier,
      });
      if (answer?.status !== 200) return;
      const body = parseBody(answer);
      const amount = toBigIntLossless(body['amount_nano'], 'amount_nano');
      const lifetime = localLifetimeMs(body['lifetime_ms'] as number);
      await this.spool.activateLease(leaseId, amount);
      if (this.closed || !this.tracked(scope)) return;
      scope.leases.push({
        leaseId,
        secret: secret.value,
        amountNano: amount,
        remainingNano: amount,
        strict: body['strict'] !== false,
        renewMs: started + lifetime / 2,
        expiresMs: started + lifetime,
        used: false,
        closing: false,
      });
      scope.failures = 0;
      granted = true;
    } finally {
      if (!granted) {
        this.backOff(scope, MAX_BACKOFF_S);
        await this.giveBack(leaseId);
      }
    }
  }

  private async renew(scope: Scope, lease: Lease): Promise<void> {
    const started = this.clock();
    lease.renewMs = started + 5000; // unless the answer says otherwise
    const answer = await this.send(`/v1/client-leases/${lease.leaseId}/renew`, {
      holder_instance_id: this.spool.instanceId,
      secret: lease.secret,
    });
    // Unreachable: keep using the lease until its local expiry, and keep trying.
    if (answer === null) return;
    if (answer.status === 200) {
      const lifetime = localLifetimeMs(parseBody(answer)['lifetime_ms'] as number);
      lease.expiresMs = Math.max(lease.expiresMs, started + lifetime);
      lease.renewMs = started + Math.max(lifetime / 2, 1000);
      lease.used = false;
      return;
    }
    // Refused: the budget changed or admission is paused. Stop using it now.
    scope.leases = scope.leases.filter((other) => other !== lease);
    scope.policy = null;
    await this.giveBack(lease.leaseId);
  }

  private backOff(scope: Scope, maxSeconds: number): void {
    const delay = Math.min(maxSeconds, 2 ** Math.min(scope.failures, 6)) * 1000;
    scope.failures += 1;
    // Jitter: the processes of one deployment lose and regain the server together.
    scope.retryMs = this.clock() + delay - Math.random() * (delay / 4);
  }

  private send(path: string, body: Record<string, unknown>): Promise<ControlAnswer | null> {
    return this.post(path, stringifyJsonLossless(body), this.stopping.signal);
  }
}
