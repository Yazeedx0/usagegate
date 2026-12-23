import { AdmissionUnknown } from './admission.js';
import {
  driverFor,
  type BatchDriver,
  type BatchRequest,
  type BatchStatus,
  type ItemResult,
  type Job,
} from './batch-drivers.js';
import { TicketStore, digest, type Ticket, type TicketGroup } from './batch-tickets.js';
import type { UsageGateClient } from './client.js';
import {
  Bound,
  Fact,
  MAX_LEASE_SECONDS,
  canonicalJson,
  formatIsoTimestamp,
  type AttemptOutcome,
  type FactInit,
  type FactKind,
} from './contracts.js';
import {
  AdmissionRejected,
  EnforcementUnavailable,
  IncompatibleServer,
  UsageGateError,
  SpoolUnavailable,
  UsageError,
} from './errors.js';
import { usageEvidence, type CallState } from './lifecycle.js';
import type { RequestMeasurement } from './measurement.js';
import { inspectException } from './outcomes.js';
import {
  bindingFor,
  endpointFor,
  reporterFor,
  resolveBound,
  type Endpoint,
} from './provider-bindings.js';
import type { UsageReport } from './report.js';
import { sleepWithSignal } from './reservation.js';
import { newUuidV7 } from './uuid.js';

// Provider batches (ADR-0025). Many requests are submitted at once and answered hours later,
// possibly to another process.
//
//   bound every request ─► reserve ─► upload ─► ticket (fsync) ─► intents (fsync) ─► create once
//   poll: extend the reservations    results: one outcome per request ─► close ─► remove ticket
//
// One reservation holds up to GROUP_SIZE requests of one model, and each request is one attempt
// with its own identity. The ticket is a file next to the spool that any process can settle
// from. Settling twice has no effect: the server keeps the first exact outcome of an attempt.
//
// The hold uses standard prices. Usage is priced with processing=batch, and the rest is released.

/**
 * Requests per reservation. While one request of a reservation is uncertain, the server keeps
 * everything the others did not use. Smaller groups keep less, and need more admissions.
 */
export const GROUP_SIZE = 100;
const WRITE_EVERY = 200;
/** Answers to the creation request which say that no batch was created. */
const NO_BATCH: ReadonlySet<number> = new Set([400, 401, 403, 404, 413, 422, 429]);

export type BatchOutcomes = Readonly<Partial<Record<AttemptOutcome, number>>>;

/** The result of one request of a batch, after it was accounted for. */
export interface BatchItem {
  readonly customId: string;
  /**
   * What was recorded: `reported` if the provider answered, and then the server decides what its
   * usage proves. null if the result belongs to no request of this batch.
   */
  readonly outcome: AttemptOutcome | null;
  /** The provider's response: an SDK object, or the decoded JSON body for OpenAI. */
  readonly response: unknown;
  readonly error: unknown;
  readonly errorType: string | null;
}

export interface WaitOptions {
  /** Time between two requests for the state of the batch. Default 60 000. */
  readonly pollMs?: number;
  /** Give up with a `TimeoutError` after this long. Default: wait for ever. */
  readonly timeoutMs?: number;
  readonly signal?: AbortSignal;
}

export interface SubmitBatchOptions {
  /** The provider's API, if it has several batch endpoints (OpenAI: `responses`, `embeddings`). */
  readonly api?: string;
  readonly tags?: Readonly<Record<string, string>>;
  readonly strict?: boolean;
  /** Passed to the SDK's batch creation call (completion window, metadata, ...). */
  readonly createOptions?: Readonly<Record<string, unknown>>;
}

/** Accounting state while the results of one batch are read. */
interface Reading {
  readonly positions: Map<string, { readonly group: number; readonly index: number }>;
  readonly done: Set<string>;
  waiting: Fact[];
}

function emptyReading(): Reading {
  return { positions: new Map(), done: new Set(), waiting: [] };
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * A submitted batch: poll it with `wait()` or `refresh()`, then read `results()`.
 *
 * The reservations are extended while it is polled. If nobody polls for longer than the lease
 * (an hour) they become uncertain: still counted against the budgets, and settled normally when
 * the results are read.
 */
export class Batch {
  private readonly ug: UsageGateClient;
  private readonly sdk: unknown;
  private readonly ticket: Ticket;
  private readonly store: TicketStore;
  private readonly driver: BatchDriver;
  private readonly endpoint: Endpoint;
  private job: Job | null = null;
  private open = true;
  private instanceId: string | null = null;
  private counted: Partial<Record<AttemptOutcome, number>> = {};

  constructor(ug: UsageGateClient, sdk: unknown, ticket: Ticket, store: TicketStore) {
    this.ug = ug;
    this.sdk = sdk;
    this.ticket = ticket;
    this.store = store;
    this.driver = driverFor(ticket.provider);
    const capability = ug.capability(ticket.provider, ticket.api);
    const protocol = capability.protocol || ticket.provider;
    this.endpoint = endpointFor(ticket.provider, ticket.api, protocol, capability.ignoredUsageCounters);
  }

  /** UsageGate's id, for `batch(client, id)` in this or another process. */
  get id(): string {
    return this.ticket.id;
  }

  /** The provider's id. null if the answer to the creation request was lost. */
  get providerBatchId(): string | null {
    return this.ticket.providerBatchId;
  }

  /** The provider's batch object as of the last request. */
  get providerBatch(): unknown {
    return this.job === null ? null : this.job.raw;
  }

  get status(): BatchStatus | null {
    return this.job === null ? null : this.job.status;
  }

  /** Every request has a recorded outcome, and nothing is left to do. */
  get settled(): boolean {
    return !this.open;
  }

  /** How many requests were recorded with each outcome, once the results were read. */
  get outcomes(): BatchOutcomes {
    return { ...this.counted };
  }

  /** Name the provider's batch after its creation was not answered. */
  async attach(providerBatchId: string): Promise<void> {
    const current = this.ticket.providerBatchId;
    if (current !== null && current !== providerBatchId) {
      throw new UsageError('this batch already has another provider batch id');
    }
    this.ticket.providerBatchId = providerBatchId;
    await this.store.save(this.ticket);
  }

  private providerId(): string {
    if (this.ticket.providerBatchId === null) {
      throw new UsageError(
        `the provider did not confirm batch ${this.id}. Look for it in the provider's batch ` +
          'list and call attach(id), or call forget() to leave its cost uncertain',
      );
    }
    return this.ticket.providerBatchId;
  }

  private requireOpen(): void {
    if (!this.open) throw new UsageError('this batch is settled');
  }

  // ---------------------------------------------------------------------- submission

  /**
   * The creation request is sent once, without SDK retries; its answer decides what is left.
   * @internal Part of `submitBatch`.
   */
  async submit(prepared: unknown, options: Readonly<Record<string, unknown>>): Promise<void> {
    let job: Job;
    try {
      job = await this.driver.create(this.sdk, this.id, this.ticket.api, prepared, options);
    } catch (error) {
      await this.creationFailed(error);
      throw error;
    }
    this.job = job;
    await this.attach(job.id);
  }

  /** Close the reservations if there is certainly no batch to follow, else keep the ticket. */
  private async creationFailed(error: unknown): Promise<void> {
    const failure = inspectException(error);
    try {
      if (failure.preConnect) {
        await this.finish('not_dispatched', failure.errorType, emptyReading());
        return;
      }
      if (failure.failure.status !== null && NO_BATCH.has(failure.failure.status)) {
        await this.finish(this.reportedFree(), 'batch:not_created', emptyReading());
        return;
      }
    } catch (closing) {
      // The ticket stays, and the provider's own error is the one to raise.
      this.ug.reportError(closing instanceof Error ? closing : new Error(String(closing)));
    }
    const note =
      `UsageGate: the batch may exist and is kept as ${this.id}. Do not submit it again ` +
      'before batches(client) has looked for it.';
    if (typeof error === 'object' && error !== null && Object.isExtensible(error)) {
      Object.defineProperty(error, 'usagegateNotes', { value: [note], enumerable: false, configurable: true });
    }
    this.ug.reportError(new Error(note));
  }

  // ------------------------------------------------------------------ reservations

  private expiring(): TicketGroup[] {
    const limit = this.ug.now().getTime() + (this.ticket.leaseSeconds * 1000) / 2;
    return this.ticket.groups.filter((g) => g.deadline !== null && Date.parse(g.deadline) < limit);
  }

  private async extend(): Promise<void> {
    const groups = this.expiring();
    for (const group of groups) {
      try {
        const result = await this.ug.admission.extend(group.reservationId, this.ticket.leaseSeconds);
        group.deadline = result.deadline === null ? null : formatIsoTimestamp(result.deadline);
      } catch (error) {
        if (error instanceof AdmissionUnknown) break; // try again with the next poll
        // A reservation that expired becomes uncertain, and the results still settle it.
        if (!(error instanceof AdmissionRejected)) throw error;
        group.deadline = null;
      }
    }
    if (groups.length > 0) await this.store.save(this.ticket);
  }

  // ------------------------------------------------------------------------ polling

  /** Ask the provider for the state of the batch, and keep the reservations open. */
  async refresh(): Promise<BatchStatus> {
    this.requireOpen();
    if (this.ticket.providerBatchId === null) {
      const found = await this.driver.find(this.sdk, this.id);
      if (found !== null) await this.attach(found);
    }
    const job = await this.driver.get(this.sdk, this.providerId());
    this.job = job;
    await this.extend();
    return job.status;
  }

  /** Ask the provider to stop. Requests that already ran are still charged and settled. */
  async cancel(): Promise<BatchStatus> {
    this.requireOpen();
    const job = await this.driver.cancel(this.sdk, this.providerId());
    this.job = job;
    return job.status;
  }

  /** Poll until the batch has ended. Rejects with a `TimeoutError` after `timeoutMs`. */
  async wait(options: WaitOptions = {}): Promise<BatchStatus> {
    const pollMs = options.pollMs ?? 60_000;
    if (!Number.isFinite(pollMs) || pollMs < 0) {
      throw new UsageError('pollMs must be a non-negative number');
    }
    const end = options.timeoutMs === undefined ? null : performance.now() + options.timeoutMs;
    for (;;) {
      const status = await this.refresh();
      if (status === 'ended') return status;
      if (end !== null && performance.now() + pollMs > end) {
        throw new DOMException(`batch ${this.id} is still ${status}`, 'TimeoutError');
      }
      await sleepWithSignal(pollMs, options.signal);
    }
  }

  // --------------------------------------------------------------------- accounting

  private async fact(
    group: TicketGroup,
    sequence: number,
    kind: FactKind,
    fields: Partial<FactInit> = {},
  ): Promise<Fact> {
    this.instanceId ??= await this.ug.runtime.start();
    return new Fact({
      eventId: newUuidV7(),
      instanceId: this.instanceId,
      localSeq: 1, // assigned by the spool
      sequence,
      reservationId: group.reservationId,
      occurredAt: this.ug.now(),
      kind,
      ...fields,
    });
  }

  private async write(facts: readonly Fact[]): Promise<void> {
    if (facts.length === 0) return;
    try {
      await this.ug.runtime.append(facts);
    } catch (error) {
      throw new SpoolUnavailable(`spool write failed: ${describe(error)}`, { cause: error });
    }
  }

  /**
   * P2: every intent is durable before the batch can exist.
   * @internal Part of `submitBatch`.
   */
  async writeIntents(): Promise<void> {
    const facts: Fact[] = [];
    for (const group of this.ticket.groups) {
      for (const [position, item] of group.items.entries()) {
        const number = position + 1;
        facts.push(
          await this.fact(group, number, 'attempt_intent', { attemptNo: number, intentId: item[1] }),
        );
      }
    }
    await this.write(facts);
  }

  private async outcomeFact(
    group: TicketGroup,
    index: number,
    outcome: AttemptOutcome,
    fields: Partial<FactInit> = {},
  ): Promise<Fact> {
    this.counted[outcome] = (this.counted[outcome] ?? 0) + 1;
    return this.fact(group, group.items.length + index + 1, 'attempt_finished', {
      attemptNo: index + 1,
      intentId: group.items[index]![1],
      outcome,
      ...fields,
    });
  }

  /** Give every request without a result the same outcome, and close the reservations. */
  private async finish(outcome: AttemptOutcome, reason: string, reading: Reading): Promise<void> {
    const facts = [...reading.waiting];
    for (const [g, group] of this.ticket.groups.entries()) {
      for (let index = 0; index < group.items.length; index += 1) {
        if (!reading.done.has(`${g}:${index}`)) {
          facts.push(await this.outcomeFact(group, index, outcome, { errorClass: reason.slice(0, 256) }));
        }
      }
      facts.push(
        await this.fact(group, 2 * group.items.length + 1, 'reservation_settled', {
          attempts: group.items.length,
          tags: this.ticket.tags,
        }),
      );
    }
    await this.write(facts);
    reading.waiting = [];
    await this.store.remove(this.id);
    this.open = false;
  }

  private reading(): Reading {
    this.requireOpen();
    if (this.job === null || this.job.status !== 'ended') {
      throw new UsageError('the batch has not ended; call refresh() or wait() first');
    }
    this.counted = {};
    const reading = emptyReading();
    for (const [g, group] of this.ticket.groups.entries()) {
      for (const [index, item] of group.items.entries()) {
        reading.positions.set(item[0], { group: g, index });
      }
    }
    return reading;
  }

  private report(response: unknown): UsageReport | null {
    try {
      // The provider ran it as a batch, whether or not the response repeats that.
      return { ...reporterFor(this.endpoint).respond(response), batch: true };
    } catch (error) {
      // Accounting must not lose the remaining results.
      this.ug.reportError(new Error(`usage of a batch request cannot be read: recorded uncertain (${describe(error)})`));
      return null;
    }
  }

  private async account(result: ItemResult, reading: Reading): Promise<BatchItem> {
    const position = reading.positions.get(digest(result.customId));
    const key = position === undefined ? '' : `${position.group}:${position.index}`;
    const item = (outcome: AttemptOutcome | null): BatchItem => ({
      customId: result.customId,
      outcome,
      response: result.response,
      error: result.error,
      errorType: result.errorType,
    });
    if (position === undefined || reading.done.has(key)) {
      this.ug.reportError(
        new Error(`batch ${this.id} has a repeated or unknown result: not accounted for`),
      );
      return item(null);
    }
    const group = this.ticket.groups[position.group]!;
    const fields: { -readonly [K in keyof FactInit]?: FactInit[K] } = {};
    let outcome: AttemptOutcome = 'uncertain';
    if (result.response !== undefined && result.response !== null) {
      const report = this.report(result.response);
      if (report !== null) {
        const evidence = usageEvidence(report, {
          modelRequested: group.model,
          occurredAt: new Date(this.ticket.submittedAt),
          requested: this.ticket.requested[group.items[position.index]![2]]!,
        });
        outcome = evidence.outcome;
        Object.assign(fields, evidence.fields);
      }
    } else {
      outcome = this.failed(result);
      fields.errorClass = (outcome === 'rejected_unbilled' ? result.errorType! : `batch:${result.errorType ?? 'error'}`).slice(0, 256);
    }
    if (result.httpStatus !== null && result.httpStatus >= 100 && result.httpStatus <= 599) {
      fields.httpStatus = result.httpStatus;
    }
    reading.waiting.push(await this.outcomeFact(group, position.index, outcome, fields));
    reading.done.add(key);
    if (reading.waiting.length >= WRITE_EVERY) await this.saveProgress(reading);
    return item(outcome);
  }

  private failed(result: ItemResult): AttemptOutcome {
    if (result.unbilled && this.ug.trustBatchResults) return 'not_dispatched';
    if (
      result.httpStatus !== null &&
      result.errorType !== null &&
      this.ug.nonBillable.isNonBillable(
        this.ticket.provider,
        this.ticket.api,
        result.httpStatus,
        result.errorType,
        this.ug.now().getTime(),
      )
    ) {
      return 'rejected_unbilled';
    }
    return 'uncertain';
  }

  private async saveProgress(reading: Reading): Promise<void> {
    const facts = reading.waiting;
    if (facts.length === 0) return;
    await this.write(facts);
    reading.waiting = [];
  }

  private async allRead(reading: Reading): Promise<void> {
    if (this.job!.nothingRan) {
      await this.finish(this.reportedFree(), 'batch:refused', reading);
      return;
    }
    const missing = this.ticket.groups.reduce((sum, g) => sum + g.items.length, 0) - reading.done.size;
    if (missing > 0) {
      this.ug.reportError(
        new Error(`batch ${this.id} ended without a result for ${missing} requests: recorded uncertain`),
      );
    }
    await this.finish('uncertain', 'batch:missing', reading);
  }

  /** For requests that did not run according to the provider, but not to our own proof. */
  private reportedFree(): AttemptOutcome {
    return this.ug.trustBatchResults ? 'not_dispatched' : 'uncertain';
  }

  // ------------------------------------------------------------------------ results

  /**
   * Read each result once, in the provider's order, and record its outcome. The batch is
   * settled when the iterator is exhausted. If reading stops early, the batch stays open and
   * `results()` can be called again.
   */
  async *results(): AsyncGenerator<BatchItem, void, undefined> {
    const reading = this.reading();
    // This process may not have talked to the server yet. If it does not answer now, the facts
    // wait in the spool as always.
    if ((await this.ug.runtime.askReadsReports(this.ticket.tags)) === false) {
      throw new IncompatibleServer('report');
    }
    try {
      for await (const result of this.driver.results(this.sdk, this.job!)) {
        yield await this.account(result, reading);
      }
    } finally {
      await this.saveProgress(reading);
    }
    await this.allRead(reading);
  }

  /** Read and record all results without keeping them. */
  async settle(): Promise<BatchOutcomes> {
    for await (const item of this.results()) void item;
    return this.outcomes;
  }

  /**
   * Stop following this batch. Its requests stay charged as uncertain until evidence or the
   * resolution policy settles them; nothing is released.
   */
  async forget(): Promise<void> {
    this.requireOpen();
    this.counted = {};
    await this.finish('uncertain', 'batch:forgotten', emptyReading());
  }
}

// ------------------------------------------------------------------------ submission

interface Plan {
  readonly driver: BatchDriver;
  readonly api: string;
  readonly items: readonly BatchRequest[];
  readonly states: readonly CallState[];
  readonly ticket: Ticket;
}

async function plan(
  ug: UsageGateClient,
  provider: string,
  items: readonly BatchRequest[],
  options: SubmitBatchOptions,
  sdk: unknown,
): Promise<Plan> {
  const driver = driverFor(provider);
  const api = options.api ?? driver.apis[0]!;
  if (!driver.apis.includes(api)) {
    throw new UsageError(`${provider} batches support ${driver.apis.join(', ')}, not ${JSON.stringify(api)}`);
  }
  if (ug.durability === 'ephemeral') {
    throw new UsageError('a batch outlives the process, so it needs a durable spool directory');
  }
  if (items.length === 0) throw new UsageError('a batch needs at least one request');
  const ids = items.map(([customId]) => customId);
  if (new Set(ids).size !== ids.length || ids.some((id) => typeof id !== 'string' || id.length === 0)) {
    throw new UsageError('every request of a batch needs its own custom_id');
  }
  driver.check(sdk, items);

  const capability = ug.capability(provider, api);
  const protocol = capability.protocol || provider;
  const binding = bindingFor(protocol, api);
  const byModel = new Map<string, Array<{ measured: RequestMeasurement; customId: string }>>();
  const strict = options.strict ?? ug.strict;
  for (const [customId, request] of items) {
    if (request['stream']) {
      throw new UsageError(`request ${JSON.stringify(customId)}: a batch cannot stream`);
    }
    const { bound } = resolveBound(ug, provider, api, protocol, { ...request }, { strict: options.strict }, binding);
    const entries = byModel.get(bound.model) ?? [];
    entries.push({ measured: bound.measured!.measurements[0]!, customId });
    byModel.set(bound.model, entries);
  }

  const ticketId = newUuidV7();
  const requested: Array<Readonly<Record<string, string>>> = [];
  const known = new Map<string, number>();
  const states: CallState[] = [];
  const groups: TicketGroup[] = [];
  for (const [model, entries] of byModel) {
    for (let start = 0; start < entries.length; start += GROUP_SIZE) {
      const part = entries.slice(start, start + GROUP_SIZE);
      const bound = Bound.of({ measurements: part.map((entry) => entry.measured), strict });
      // Hours of exposure need an answer from the server: no client lease, no fail_open.
      const reservation = ug.reserve(bound, {
        tags: options.tags,
        logicalCallId: ticketId,
        leaseSeconds: MAX_LEASE_SECONDS,
      });
      states.push(reservation.state);
      const rows: Array<[string, string, number]> = [];
      for (const { measured, customId } of part) {
        const asked = canonicalJson(measured.requested);
        let index = known.get(asked);
        if (index === undefined) {
          index = requested.push({ ...measured.requested }) - 1;
          known.set(asked, index);
        }
        rows.push([digest(customId), newUuidV7(), index]);
      }
      groups.push({ reservationId: reservation.reservationId, model, deadline: null, items: rows });
    }
  }
  return {
    driver,
    api,
    items,
    states,
    ticket: {
      id: ticketId,
      provider,
      api,
      tags: { ...states[0]!.tags },
      leaseSeconds: MAX_LEASE_SECONDS,
      submittedAt: formatIsoTimestamp(ug.now()),
      requested,
      groups,
      providerBatchId: null,
    },
  };
}

async function abandon(ug: UsageGateClient, states: readonly CallState[]): Promise<void> {
  for (const state of states) {
    try {
      await state.abandon();
    } catch (error) {
      // The reservation expires, or its `waiting` row releases it.
      if (!(error instanceof UsageGateError)) throw error;
      ug.reportError(error);
    }
  }
}

/**
 * Submit many requests as one provider batch. Every request is bounded and reserved, at
 * standard prices, before anything is uploaded or created; if one group is denied, nothing is
 * submitted.
 */
export async function submitBatch(
  ug: UsageGateClient,
  provider: string,
  sdk: unknown,
  items: readonly BatchRequest[],
  options: SubmitBatchOptions = {},
): Promise<Batch> {
  const ready = await plan(ug, provider, items, options, sdk);
  const store = new TicketStore(ug.runtime.directory);
  let batch: Batch;
  let prepared: unknown;
  try {
    for (const state of ready.states) {
      await state.track();
      try {
        await state.admitted(await ug.admission.admit(state.admissionRequest()));
      } catch (error) {
        if (error instanceof AdmissionUnknown) {
          throw new EnforcementUnavailable('fail_closed', `no decision for ${error.message}`);
        }
        throw error;
      }
    }
    prepared = await ready.driver.upload(sdk, ready.ticket.id, ready.api, ready.items);
    for (const [index, group] of ready.ticket.groups.entries()) {
      const deadline = ready.states[index]!.deadline;
      group.deadline = deadline === null ? null : formatIsoTimestamp(deadline);
    }
    await store.save(ready.ticket);
    batch = new Batch(ug, sdk, ready.ticket, store);
    await batch.writeIntents();
  } catch (error) {
    await abandon(ug, ready.states);
    await store.remove(ready.ticket.id);
    throw error;
  }
  await batch.submit(prepared, options.createOptions ?? {});
  return batch;
}

/** An open batch by its UsageGate id, also after a restart or in another process. */
export async function openBatch(
  ug: UsageGateClient,
  provider: string,
  sdk: unknown,
  batchId: string,
): Promise<Batch> {
  const store = new TicketStore(ug.runtime.directory);
  const ticket = await store.load(batchId);
  if (ticket.provider !== provider) {
    throw new UsageError(`batch ${batchId} belongs to ${ticket.provider}`);
  }
  return new Batch(ug, sdk, ticket, store);
}

/** Every batch of this provider that is not settled yet, oldest first. */
export async function openBatches(
  ug: UsageGateClient,
  provider: string,
  sdk: unknown,
): Promise<Batch[]> {
  const store = new TicketStore(ug.runtime.directory);
  const tickets = await Promise.all((await store.openIds()).map((id) => store.load(id)));
  return tickets.filter((t) => t.provider === provider).map((t) => new Batch(ug, sdk, t, store));
}
