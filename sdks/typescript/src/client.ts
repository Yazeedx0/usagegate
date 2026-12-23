import { resolve } from 'node:path';

import { AdmissionClient, AdmissionUnknown, type AdmissionSettings } from './admission.js';
import {
  MAX_LEASE_SECONDS,
  characters,
  MAX_TAG_LENGTH,
  MAX_TAGS,
} from './contracts.js';
import type { Conditions } from './contracts.js';
import { Bound } from './contracts.js';
import {
  activeCapabilities,
  capabilitiesForProvider,
  makeCustomCapability,
  requireCapability,
  type Capability,
} from './capabilities.js';
import {
  currentCustomer,
  validateCustomerId,
  withCustomer,
} from './context.js';
import {
  ConfigurationError,
  DurableSpoolRequired,
  EnforcementUnavailable,
  UnboundedRequest,
  UsageError,
} from './errors.js';
import { NO_ENFORCEMENT_STATE, type EnforcementStatus } from './leases.js';
import { RequestShapeError, measureRequest } from './measurement.js';
import {
  loadNonBillableRegistry,
  type NonBillableRegistry,
} from './outcomes.js';
import { Reservation } from './reservation.js';
import {
  SpoolRuntime,
  networkFilesystem,
} from './spool/spool.js';
import { readFileSync } from 'node:fs';
import { dataPath } from './data.js';
import { isUuid } from './uuid.js';
import { CallState } from './lifecycle.js';

const DEFAULT_REQUEST_TIMEOUT_MS = 5000;
const DEFAULT_ADMISSION_TIMEOUT_MS = 10_000;
const EPHEMERAL_ENV = [
  'AWS_LAMBDA_FUNCTION_NAME',
  'VERCEL',
  'NETLIFY',
  'CF_PAGES',
  'AZURE_FUNCTIONS_ENVIRONMENT',
  'FUNCTIONS_WORKER_RUNTIME',
] as const;

export interface UsageGateClientOptions {
  readonly serverUrl: string;
  readonly apiKey: string;
  readonly spoolDir: string;
  readonly tags?: Readonly<Record<string, string>>;
  readonly customer?: string;
  readonly strict?: boolean;
  readonly leaseSeconds?: number;
  readonly admissionTimeoutMs?: number;
  readonly requestTimeoutMs?: number;
  readonly spoolLimitBytes?: number;
  readonly ship?: boolean;
  /**
   * Durable spools are the default. `ephemeral` is an explicit opt-in for environments whose
   * disk disappears with the instance (serverless). Such a spool cannot hold a durable dispatch
   * intent, so it needs `failOpen: true` and is used only for calls whose budgets all have the
   * `fail_open` policy. Every other call is refused before dispatch.
   */
  readonly durability?: 'durable' | 'ephemeral';
  /**
   * Admit calls from capacity reserved in advance, for budgets whose failure policy on the
   * server is `client_lease`. No effect on other budgets. Default false.
   */
  readonly clientLeases?: boolean;
  /**
   * While admission is unavailable, dispatch calls WITHOUT enforcement if the failure policy of
   * their budgets on the server is `fail_open`. UsageGate gives no bound for what they can
   * cost. No effect on other budgets. Default false.
   */
  readonly failOpen?: boolean;
  /**
   * Release batch requests that the provider reports as cancelled, expired or refused, for
   * which its documentation says that nothing is charged. This is the provider's statement and
   * not verified by an experiment (ADR-0025), so by default such requests stay charged as
   * uncertain.
   */
  readonly trustBatchResults?: boolean;
  readonly transport?: typeof fetch;
  readonly nonBillable?: NonBillableRegistry;
  readonly onError?: (error: Error) => void;
  readonly now?: () => Date;
  readonly sample?: () => number;
}

export interface ReserveOptions {
  readonly tags?: Readonly<Record<string, string>>;
  readonly customer?: string;
  readonly reservationId?: string;
  readonly logicalCallId?: string;
  readonly leaseSeconds?: number;
  readonly signal?: AbortSignal;
}

export interface QuoteOptions {
  readonly strict?: boolean;
}

/** Options of earlier releases that computed prices in this process. */
const REMOVED_OPTIONS = ['catalog', 'profiles'] as const;

function checkNodeVersion(): void {
  if (typeof process === 'undefined' || !process.versions?.node) {
    throw new ConfigurationError(
      'UsageGate TypeScript SDK requires Node.js >= 22.13.0; Edge and browser runtimes ' +
        'have no durable SQLite spool and are not supported. Use a Node.js server runtime.',
    );
  }
  const parts = process.versions.node.split('.').map(Number);
  const major = parts[0] ?? 0;
  const minor = parts[1] ?? 0;
  if (major < 22 || (major === 22 && minor < 13)) {
    throw new ConfigurationError(
      `UsageGate requires Node.js >= 22.13.0 for the built-in node:sqlite module ` +
        `(detected ${process.versions.node}). Upgrade Node.js or run the SDK in a supported ` +
        'container; durable enforcement is never silently downgraded.',
    );
  }
}

function isEphemeralEnvironment(): string | null {
  if (typeof process === 'undefined' || !process.env) return null;
  for (const name of EPHEMERAL_ENV) {
    if (process.env[name]) return name;
  }
  return null;
}

function validateTags(tags: Readonly<Record<string, string>>, label: string): Record<string, string> {
  const entries = Object.entries(tags);
  if (entries.length > MAX_TAGS) {
    throw new UsageError(`${label}: tags must have at most ${MAX_TAGS} entries`);
  }
  const result: Record<string, string> = {};
  for (const [key, value] of entries) {
    if (typeof key !== 'string' || typeof value !== 'string') {
      throw new UsageError(`${label}: tag keys and values must be strings`);
    }
    if (key.length === 0 || characters(key) > MAX_TAG_LENGTH || value.length === 0 || characters(value) > MAX_TAG_LENGTH) {
      throw new UsageError(
        `${label}: tag keys and values must be non-empty strings of at most ${MAX_TAG_LENGTH} characters`,
      );
    }
    if (value === '*') {
      throw new UsageError(`${label}: '*' is reserved for template selectors`);
    }
    result[key] = value;
  }
  return result;
}

let nonBillableCache: NonBillableRegistry | null = null;
function defaultNonBillableRegistry(): NonBillableRegistry {
  if (nonBillableCache === null) {
    const raw = JSON.parse(readFileSync(dataPath('non_billable_registry.json'), 'utf8')) as {
      entries?: Array<Record<string, unknown>>;
    };
    nonBillableCache = loadNonBillableRegistry(raw);
  }
  return nonBillableCache;
}

/**
 * The UsageGate TypeScript client. One client per process is typical; all methods are
 * safe to call concurrently from one event loop and use AsyncLocalStorage for identity.
 */
export class UsageGateClient {
  readonly serverUrl: string;
  readonly defaultTags: Conditions;
  readonly customer: string | null;
  readonly strict: boolean;
  readonly leaseSeconds: number;
  readonly durability: 'durable' | 'ephemeral';
  readonly trustBatchResults: boolean;
  readonly runtime: SpoolRuntime;
  readonly admission: AdmissionClient;
  readonly nonBillable: NonBillableRegistry;
  readonly now: () => Date;
  readonly sample: () => number;
  readonly onError: (error: Error) => void;
  private readonly customCapabilities = new Map<string, Capability>();
  private closed = false;

  constructor(options: UsageGateClientOptions) {
    checkNodeVersion();
    if (typeof options.serverUrl !== 'string' || options.serverUrl.length === 0) {
      throw new ConfigurationError('serverUrl is required');
    }
    if (typeof options.apiKey !== 'string' || options.apiKey.length === 0) {
      throw new ConfigurationError('apiKey is required');
    }
    if (typeof options.spoolDir !== 'string' || options.spoolDir.length === 0) {
      throw new ConfigurationError(
        'spoolDir is required: UsageGate records durable dispatch intents and usage facts ' +
          'before dispatching (use a local persistent directory or an explicit ephemeral volume)',
      );
    }
    for (const name of REMOVED_OPTIONS) {
      if ((options as unknown as Record<string, unknown>)[name] !== undefined) {
        throw new ConfigurationError(
          `the ${name} option was removed: the server computes bounds and charges. Upload prices of ` +
            'your organization there (POST /v1/manage/catalog/stage), and they apply to every client',
        );
      }
    }
    const leaseSeconds = options.leaseSeconds ?? 600;
    if (!Number.isInteger(leaseSeconds) || leaseSeconds < 1 || leaseSeconds > MAX_LEASE_SECONDS) {
      throw new ConfigurationError(`leaseSeconds must be in [1, ${MAX_LEASE_SECONDS}]`);
    }
    const durability = options.durability ?? 'durable';
    if (durability !== 'durable' && durability !== 'ephemeral') {
      throw new ConfigurationError("durability must be 'durable' or 'ephemeral'");
    }
    const clientLeases = options.clientLeases ?? false;
    const failOpen = options.failOpen ?? false;
    const ship = options.ship ?? true;
    if ((clientLeases || failOpen) && !ship) {
      throw new ConfigurationError('clientLeases and failOpen need background shipping (ship: true)');
    }
    const ephemeral = isEphemeralEnvironment();
    if (ephemeral !== null && durability === 'durable') {
      throw new ConfigurationError(
        `ephemeral/serverless environment detected (${ephemeral}). The default durable spool ` +
          'requires local persistent storage and process continuity; move to a persistent Node.js ' +
          "server/container with a volume, or opt in explicitly with durability: 'ephemeral' and " +
          'failOpen: true (facts may be lost when the instance ends; only budgets with the ' +
          'fail_open policy accept that).',
      );
    }
    const strict = options.strict ?? false;
    if (strict && durability !== 'durable') {
      throw new ConfigurationError(
        "strict budgets require durability: 'durable'; ephemeral spools cannot prove durable " +
          'dispatch intents and are rejected',
      );
    }
    if (durability === 'ephemeral' && clientLeases) {
      throw new ConfigurationError(
        "clientLeases requires durability: 'durable'; consumption of a lease must survive a crash",
      );
    }
    if (durability === 'ephemeral' && !failOpen) {
      throw new ConfigurationError(
        "durability: 'ephemeral' requires failOpen: true; an ephemeral spool cannot hold a durable " +
          'dispatch intent, so only calls under a fail_open policy may use it',
      );
    }
    const customer = options.customer;
    if (customer !== undefined) validateCustomerId(customer);
    const defaultTags = validateTags(options.tags ?? {}, 'client');
    if (
      customer !== undefined &&
      defaultTags['customer'] !== undefined &&
      defaultTags['customer'] !== customer
    ) {
      throw new ConfigurationError('customer conflicts with the configured customer tag');
    }
    if (defaultTags['customer'] !== undefined) {
      defaultTags['customer'] = customer ?? defaultTags['customer']!;
    }
    const spoolDir = resolve(options.spoolDir);
    const limit = options.spoolLimitBytes ?? 1 << 30;
    if (!Number.isInteger(limit) || limit < 1024) {
      throw new ConfigurationError('spoolLimitBytes must be an integer >= 1024');
    }
    const networkFs = networkFilesystem(spoolDir);
    if (networkFs !== null) {
      process.emitWarning(
        `spool directory ${spoolDir} is on a ${networkFs} network filesystem: fsync semantics ` +
          'may not hold (assumption S6); use local storage',
        'UsageGateWarning',
      );
    }
    if (durability === 'ephemeral') {
      process.emitWarning(
        "durability: 'ephemeral' selected explicitly: spooled facts are not guaranteed to " +
          'survive instance loss, and only calls under a fail_open policy are dispatched',
        'UsageGateWarning',
      );
    }
    const transport = options.transport ?? fetch;
    const requestTimeoutMs = options.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;
    const admissionTimeoutMs = options.admissionTimeoutMs ?? DEFAULT_ADMISSION_TIMEOUT_MS;
    if (!Number.isFinite(requestTimeoutMs) || requestTimeoutMs <= 0) {
      throw new ConfigurationError('requestTimeoutMs must be a positive number');
    }
    if (!Number.isFinite(admissionTimeoutMs) || admissionTimeoutMs <= 0) {
      throw new ConfigurationError('admissionTimeoutMs must be a positive number');
    }
    const admissionSettings: AdmissionSettings = {
      serverUrl: options.serverUrl,
      apiKey: options.apiKey,
      timeoutMs: admissionTimeoutMs,
      requestTimeoutMs,
      transport,
    };
    this.serverUrl = options.serverUrl;
    this.defaultTags = defaultTags;
    this.customer = customer ?? null;
    this.strict = strict;
    this.leaseSeconds = leaseSeconds;
    this.durability = durability;
    this.trustBatchResults = options.trustBatchResults ?? false;
    this.nonBillable = options.nonBillable ?? defaultNonBillableRegistry();
    this.now = options.now ?? (() => new Date());
    this.sample = options.sample ?? Math.random;
    this.onError = options.onError ?? (() => {});
    this.admission = new AdmissionClient(admissionSettings, (headers) =>
      this.runtime.serverAnswered(headers),
    );
    this.runtime = new SpoolRuntime({
      directory: spoolDir,
      serverUrl: options.serverUrl,
      apiKey: options.apiKey,
      limitBytes: limit,
      ship,
      requestTimeoutMs,
      transport,
      onError: options.onError ?? (() => {}),
      clientLeases,
      failOpen,
      ephemeral: durability === 'ephemeral',
    });
  }

  // ------------------------------------------------------------------ providers

  registerProvider(
    provider: string,
    options: {
      readonly protocol?: string;
      readonly apis?: readonly string[];
      readonly name?: string;
      readonly baseUrl?: string;
      readonly selfHosted?: boolean;
      readonly ignoredUsageCounters?: readonly string[];
    } = {},
  ): void {
    const protocol = options.protocol ?? 'openai';
    const apis = options.apis ?? ['chat.completions'];
    for (const api of apis) {
      const capability = makeCustomCapability({
        provider,
        api,
        protocol,
        name: options.name,
        baseUrl: options.baseUrl ?? null,
        selfHosted: options.selfHosted ?? false,
        ignoredUsageCounters: options.ignoredUsageCounters,
      });
      if (activeCapabilities(this.customCapabilities, provider, api) !== null) {
        throw new UsageError(`${provider}/${api} is already registered`);
      }
      this.customCapabilities.set(`${provider}/${api}`, capability);
    }
  }

  capability(provider: string, api: string): Capability {
    return requireCapability(this.customCapabilities, provider, api);
  }

  capabilities(provider: string): Capability[] {
    return capabilitiesForProvider(this.customCapabilities, provider);
  }

  private capabilityMap(): ReadonlyMap<string, Capability> {
    return this.customCapabilities;
  }

  /**
   * Measure `request` for `reserve()`: sizes and price-relevant parameters, never content (pure,
   * no network I/O). What it can cost is computed by the server when it is admitted; to see the
   * amount before that, use `fetchQuote`.
   */
  quote(
    provider: string,
    api: string,
    request: Record<string, unknown>,
    options: QuoteOptions = {},
  ): Bound {
    const capability = this.capability(provider, api);
    this.requireDurableIfStrict(options.strict);
    try {
      return Bound.of({
        measurements: [measureRequest(provider, api, request, capability.protocol || null)],
        strict: options.strict ?? this.strict,
      });
    } catch (error) {
      if (error instanceof RequestShapeError) throw new UnboundedRequest([error.message]);
      throw error;
    }
  }

  /**
   * The bound that the server would reserve now for one attempt of `request`. One round trip
   * that reserves nothing. No guarded call needs it.
   */
  async fetchQuote(
    provider: string,
    api: string,
    request: Record<string, unknown>,
    options: QuoteOptions & { readonly signal?: AbortSignal } = {},
  ): Promise<Bound> {
    const { model, requested, measured } = this.quote(provider, api, request, options);
    try {
      const answer = await this.admission.quote(measured!.measurements[0]!, options.signal);
      return new Bound({
        provider,
        api,
        model,
        requested,
        measured: measured!,
        holdNano: answer.boundNano,
        quality: answer.quality,
        reasons: answer.reasons,
      });
    } catch (error) {
      if (!(error instanceof AdmissionUnknown)) throw error;
      throw new EnforcementUnavailable('fail_closed', error.message);
    }
  }

  /** Strict enforcement rests on durable dispatch intents (FAILURE_SEMANTICS §4.6). */
  requireDurableIfStrict(strict: boolean | undefined): void {
    if (strict && this.durability === 'ephemeral') throw new DurableSpoolRequired('strict');
  }

  // ------------------------------------------------------------------ reservations

  reserve(bound: Bound, options: ReserveOptions = {}): Reservation {
    if (this.closed) {
      throw new ConfigurationError('the UsageGate client is closed');
    }
    if (!(bound instanceof Bound)) {
      throw new UsageError('reserve() needs a Bound from quote() or Bound.manual()');
    }
    const mergedTags: Record<string, string> = { ...this.defaultTags, ...(options.tags ?? {}) };
    const validatedTags = validateTags(mergedTags, 'reserve');
    let customer: string | null = null;
    if (options.customer !== undefined) {
      customer = validateCustomerId(options.customer);
    } else if (currentCustomer() !== undefined) {
      customer = validateCustomerId(currentCustomer()!);
    } else if (this.customer !== null) {
      customer = this.customer;
    }
    if (customer !== null) {
      if (validatedTags['customer'] !== undefined && validatedTags['customer'] !== customer) {
        throw new UsageError(
          'trusted customer identity conflicts with the customer tag; user-controlled tags ' +
            'cannot replace trusted customer identity',
        );
      }
      validatedTags['customer'] = customer;
    }
    if (
      options.reservationId !== undefined &&
      (!isUuid(options.reservationId) || !/^[0-9a-f]{8}-[0-9a-f]{4}-7/i.test(options.reservationId))
    ) {
      throw new UsageError('reservationId must be a UUIDv7');
    }
    if (options.logicalCallId !== undefined && !isUuid(options.logicalCallId)) {
      throw new UsageError('logicalCallId must be a UUID');
    }
    const leaseSeconds = options.leaseSeconds ?? this.leaseSeconds;
    if (!Number.isInteger(leaseSeconds) || leaseSeconds < 1 || leaseSeconds > MAX_LEASE_SECONDS) {
      throw new UsageError(`leaseSeconds must be in [1, ${MAX_LEASE_SECONDS}]`);
    }
    const state = new CallState({
      runtime: this.runtime,
      bound,
      tags: validatedTags,
      leaseSeconds,
      registry: this.nonBillable,
      logicalCallId: options.logicalCallId,
      reservationId: options.reservationId,
      customer,
      now: this.now,
    });
    return new Reservation({
      state,
      admission: this.admission,
      sample: this.sample,
    });
  }

  /** Run a callback with a trusted customer identity bound to async context. */
  runWithCustomer<T>(customer: string, fn: () => T): T {
    return withCustomer(customer, fn);
  }

  /** A scoped facade bound to one trusted customer and optional default tags. */
  forCustomer(customer: string, tags: Readonly<Record<string, string>> = {}): ScopedClient {
    return new ScopedClient(this, customer, tags);
  }

  /** Explicitly start the durable spool worker (and adopt orphaned spools). */
  async start(): Promise<string> {
    if (this.closed) throw new ConfigurationError('the UsageGate client is closed');
    return this.runtime.start();
  }

  /** Leases held and `fail_open` activity of this process (for metrics and alerts). */
  enforcementStatus(): EnforcementStatus {
    return this.runtime.leases?.status() ?? NO_ENFORCEMENT_STATE;
  }

  reportError(error: Error): void {
    try {
      this.onError(error);
    } catch {
      // operator hooks must never break accounting or the caller's call
    }
  }

  async flush(timeoutMs = 10_000): Promise<boolean> {
    if (!Number.isFinite(timeoutMs) || timeoutMs < 0) {
      throw new UsageError('timeoutMs must be a non-negative number');
    }
    return this.runtime.flush(timeoutMs);
  }

  async close(timeoutMs = 10_000): Promise<void> {
    if (this.closed) return;
    this.closed = true;
    await this.runtime.close(timeoutMs);
  }

  async [Symbol.asyncDispose](): Promise<void> {
    await this.close();
  }

  get closedState(): boolean {
    return this.closed;
  }

  get internalCapabilities(): ReadonlyMap<string, Capability> {
    return this.capabilityMap();
  }
}

export class ScopedClient {
  readonly client: UsageGateClient;
  readonly customer: string;
  readonly tags: Readonly<Record<string, string>>;

  constructor(
    client: UsageGateClient,
    customer: string,
    tags: Readonly<Record<string, string>> = {},
  ) {
    this.client = client;
    this.customer = validateCustomerId(customer);
    this.tags = validateTags(tags, 'scoped client');
    if (this.tags['customer'] !== undefined && this.tags['customer'] !== this.customer) {
      throw new UsageError('scoped customer conflicts with the customer tag');
    }
  }

  reserve(bound: Bound, options: ReserveOptions = {}): Reservation {
    return this.client.reserve(bound, {
      ...options,
      customer: this.customer,
      tags: { ...this.tags, ...(options.tags ?? {}) },
    });
  }

  quote(
    provider: string,
    api: string,
    request: Record<string, unknown>,
    options: QuoteOptions = {},
  ): Bound {
    return this.client.quote(provider, api, request, options);
  }

  fetchQuote(
    provider: string,
    api: string,
    request: Record<string, unknown>,
    options: QuoteOptions & { readonly signal?: AbortSignal } = {},
  ): Promise<Bound> {
    return this.client.fetchQuote(provider, api, request, options);
  }

  capability(provider: string, api: string): Capability {
    return this.client.capability(provider, api);
  }
}

