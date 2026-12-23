import { existsSync, readFileSync } from 'node:fs';
import { availableParallelism, cpus } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Worker } from 'node:worker_threads';
import { gzip } from 'node:zlib';
import { promisify } from 'node:util';

import { readsReports } from '../admission.js';
import { SpoolUnavailable } from '../errors.js';
import { dataPath } from '../data.js';
import type { Conditions, Fact } from '../contracts.js';
import { LeaseManager, type ControlAnswer } from '../leases.js';
import {
  LEASE_UNAVAILABLE,
  LeaseUnavailableError,
  WorkerRequestError,
  type BatchInfo,
  type DurabilitySettings,
  type StartResult,
  type WorkerReply,
  type WorkerRequest,
} from './protocol.js';

const gzipAsync = promisify(gzip);
const MAX_BATCH = 1000;
const MAX_BYTES = 1 << 20;

function resolveWorkerScript(): string {
  const packageRoot = dirname(dataPath());
  const candidates: string[] = [];
  if (typeof __dirname !== 'undefined') {
    candidates.push(join(__dirname, 'worker.cjs'), join(__dirname, 'worker.js'));
  } else {
    candidates.push(fileURLToPath(new URL('./worker.js', import.meta.url)));
    candidates.push(fileURLToPath(new URL('./worker.cjs', import.meta.url)));
  }
  candidates.push(join(packageRoot, 'dist', 'worker.js'), join(packageRoot, 'dist', 'worker.cjs'));
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate;
  }
  throw new SpoolUnavailable(
    'spool worker script not found; build the package (usagegate-sdk) before use',
  );
}

export interface SpoolRuntimeOptions {
  readonly directory: string;
  readonly serverUrl: string;
  readonly apiKey: string;
  readonly limitBytes?: number;
  readonly ship?: boolean;
  readonly requestTimeoutMs?: number;
  readonly transport?: typeof fetch;
  readonly onError?: (error: Error) => void;
  readonly clientLeases?: boolean;
  readonly failOpen?: boolean;
  /** The spool may disappear with the instance: only `fail_open` calls may rely on it (D20). */
  readonly ephemeral?: boolean;
}

/** Wait for `work`, but no longer than `timeoutMs`. Never leaves a timer behind. */
async function bounded(work: Promise<unknown>, timeoutMs: number): Promise<void> {
  let timer: NodeJS.Timeout | undefined;
  const limit = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, timeoutMs);
  });
  try {
    await Promise.race([work, limit]);
  } finally {
    clearTimeout(timer);
  }
}

/** Process-local ownership of the durable spool and its background shipper. */
export class SpoolRuntime {
  readonly directory: string;
  readonly serverUrl: string;
  readonly apiKey: string;
  readonly limit: number;
  readonly ship: boolean;
  readonly requestTimeoutMs: number;
  readonly transport: typeof fetch;
  readonly onError: (error: Error) => void;
  readonly ephemeral: boolean;
  /** Client leases and failure policies of this process, if enabled. */
  leases: LeaseManager | null;

  /**
   * The server interprets reported usage, by its last answer. False until it says so: usage is
   * never sent to a server that cannot read it, because that would block the whole spool.
   */
  readsReports = false;

  static EARLY_RETRY_MS = 5_000;

  private worker: Worker | null = null;
  private nextId = 1;
  private readonly pending = new Map<
    number,
    { resolve: (value: unknown) => void; reject: (error: Error) => void }
  >();
  private startPromise: Promise<string> | null = null;
  private instanceIdValue: string | null = null;
  private closed = false;
  private shipTimer: NodeJS.Timeout | null = null;
  private shipping: Promise<void> | null = null;
  private shipDelayMs = 500;
  private retryAfterMs = 0;
  /** When the last shipment failed (monotonic), or null while shipments succeed. */
  private failedAt: number | null = null;
  private shipperStopped = false;
  private readonly stopping = new AbortController();

  constructor(options: SpoolRuntimeOptions) {
    this.directory = options.directory;
    this.serverUrl = options.serverUrl.replace(/\/+$/, '');
    this.apiKey = options.apiKey;
    this.limit = options.limitBytes ?? 1 << 30;
    this.ship = options.ship ?? true;
    this.requestTimeoutMs = options.requestTimeoutMs ?? 10_000;
    this.transport = options.transport ?? fetch;
    // Runs inside background work: a throwing hook must not become an unhandled rejection.
    this.onError = (error) => {
      try {
        options.onError?.(error);
      } catch {
        // the operator's hook failed; accounting continues
      }
    };
    this.ephemeral = options.ephemeral ?? false;
    const clientLeases = options.clientLeases ?? false;
    const failOpen = options.failOpen ?? false;
    this.leases =
      clientLeases || failOpen
        ? new LeaseManager({
            spool: this,
            post: (path, body, signal) => this.post(path, body, signal),
            clientLeases,
            failOpen,
            onError: this.onError,
          })
        : null;
  }

  /** One authenticated request. The timeout also covers the body. Rejects if there is no answer. */
  private async request(
    path: string,
    headers: Record<string, string>,
    body: string | Buffer<ArrayBuffer>,
    signal?: AbortSignal,
  ): Promise<{ status: number; headers: Headers; text: string }> {
    const controller = new AbortController();
    const abort = (): void => controller.abort();
    const timer = setTimeout(abort, this.requestTimeoutMs);
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    try {
      const response = await this.transport(`${this.serverUrl}${path}`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${this.apiKey}`,
          'Content-Type': 'application/json',
          ...headers,
        },
        body,
        signal: controller.signal,
      });
      return { status: response.status, headers: response.headers, text: await response.text() };
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
    }
  }

  private async post(path: string, body: string, signal: AbortSignal): Promise<ControlAnswer | null> {
    try {
      const { status, headers, text } = await this.request(path, {}, body, signal);
      if (status === 200) this.serverAnswered(headers);
      return status === 429 || status >= 500 ? null : { status, text };
    } catch {
      return null;
    }
  }

  /**
   * Whether the server interprets reported usage. Asks it, without reserving anything, if none of
   * its answers has said so yet. Null if it does not answer.
   */
  async askReadsReports(tags: Conditions): Promise<boolean | null> {
    if (this.readsReports) return true;
    try {
      const body = JSON.stringify({ tags });
      const { status, headers } = await this.request('/v1/failure-policy', {}, body);
      if (status === 429 || status >= 500) return null;
      this.readsReports = readsReports(headers);
      return this.readsReports;
    } catch {
      return null;
    }
  }

  private call<T>(cmd: string, payload: Record<string, unknown> = {}): Promise<T> {
    if (this.closed) {
      return Promise.reject(new SpoolUnavailable('the UsageGate client is closed'));
    }
    const worker = this.worker;
    if (worker === null) {
      return Promise.reject(new SpoolUnavailable('the spool worker is not started'));
    }
    const id = this.nextId++;
    const message: WorkerRequest = { id, cmd, ...payload };
    return new Promise<T>((resolve, reject) => {
      this.pending.set(id, {
        resolve: (value) => resolve(value as T),
        reject,
      });
      try {
        worker.postMessage(message);
      } catch (error) {
        this.pending.delete(id);
        reject(new SpoolUnavailable(`spool worker message failed: ${String(error)}`));
      }
    });
  }

  private spawnWorker(): void {
    const script = resolveWorkerScript();
    const worker = new Worker(script);
    this.worker = worker;
    worker.on('message', (raw: unknown) => {
      const reply = raw as WorkerReply;
      const entry = this.pending.get(reply.id);
      if (entry === undefined) return;
      this.pending.delete(reply.id);
      if (reply.ok) {
        entry.resolve(reply.result);
      } else {
        entry.reject(new WorkerRequestError(reply.error));
      }
    });
    // A message to a worker that is gone is never answered, so later calls must not send one.
    worker.on('error', (error: Error) => {
      if (this.worker === worker) this.worker = null;
      this.failPending(new SpoolUnavailable(`spool worker failed: ${error.message}`, { cause: error }));
    });
    worker.on('exit', (code: number) => {
      if (this.worker === worker) this.worker = null;
      this.failPending(new SpoolUnavailable(`spool worker exited with code ${code}`));
    });
  }

  private failPending(error: Error): void {
    for (const entry of this.pending.values()) {
      entry.reject(error);
    }
    this.pending.clear();
  }

  async start(): Promise<string> {
    if (this.instanceIdValue !== null) return this.instanceIdValue;
    if (this.closed) throw new SpoolUnavailable('the UsageGate client is closed');
    if (this.startPromise === null) {
      this.startPromise = (async () => {
        try {
          const volatile = volatileFilesystem(this.directory);
          if (volatile !== null && !this.ephemeral) {
            throw new Error(
              `it is on ${volatile}, which loses dispatched calls on a restart; use persistent ` +
                "storage, or durability: 'ephemeral' for budgets with the fail_open policy",
            );
          }
          this.spawnWorker();
          const result = await this.call<StartResult>('start', {
            directory: this.directory,
            limit: this.limit,
          });
          this.instanceIdValue = result.instanceId;
          if (this.ship) {
            this.scheduleShip(250);
          }
          this.leases?.start();
          return result.instanceId;
        } catch (error) {
          this.startPromise = null;
          const message = error instanceof Error ? error.message : String(error);
          throw new SpoolUnavailable(`cannot create spool in ${this.directory}: ${message}`, {
            cause: error,
          });
        }
      })();
    }
    return this.startPromise;
  }

  get instanceId(): string | null {
    return this.instanceIdValue;
  }

  async track(reservationId: string): Promise<void> {
    await this.start();
    await this.call('track', { rid: reservationId });
  }

  async append(facts: readonly Fact[]): Promise<void> {
    await this.start();
    const payloads = facts.map((fact) => {
      const dict = fact.toJsonDict();
      if (dict['instance_id'] !== this.instanceIdValue) {
        dict['instance_id'] = this.instanceIdValue;
      }
      delete dict['local_seq'];
      return dict;
    });
    try {
      await this.call('append', { facts: payloads });
    } catch (error) {
      if (error instanceof WorkerRequestError && error.code === LEASE_UNAVAILABLE) {
        throw new LeaseUnavailableError(error.message);
      }
      throw error;
    }
  }

  async openLease(lease: string, returnKey: string): Promise<void> {
    await this.call('openLease', { lease, returnKey });
  }

  async activateLease(lease: string, amount: bigint): Promise<void> {
    await this.call('activateLease', { lease, amount });
  }

  /** End local use of a lease. No debit can follow; repeating the call does nothing. */
  async returnLease(lease: string): Promise<void> {
    await this.call('returnLease', { lease });
  }

  async durabilitySettings(): Promise<DurabilitySettings> {
    await this.start();
    return this.call<DurabilitySettings>('durability');
  }

  async nextBatch(): Promise<BatchInfo | null> {
    if (this.instanceIdValue === null) return null;
    return this.call<BatchInfo | null>('nextBatch');
  }

  async acknowledge(instanceId: string, end: number): Promise<void> {
    await this.call('acknowledge', { instanceId, end });
  }

  async hasPending(): Promise<boolean> {
    if (this.instanceIdValue === null) return false;
    return this.call<boolean>('hasPending');
  }

  // ------------------------------------------------------------------ shipper

  private scheduleShip(delayMs: number): void {
    if (this.closed || this.shipperStopped || !this.ship || this.shipTimer !== null) return;
    this.shipTimer = setTimeout(() => {
      this.shipTimer = null;
      void this.shipNow();
    }, delayMs);
    this.shipTimer.unref?.();
  }

  /** Ship everything recorded so far. Never rejects; joins a shipment that is already running. */
  private shipNow(): Promise<void> {
    this.shipping ??= this.shipLoop()
      .then(
        () => {
          this.shipDelayMs = 500;
          this.retryAfterMs = 0;
          this.failedAt = null;
        },
        (error: unknown) => {
          this.shipDelayMs = Math.min(this.shipDelayMs * 2, 60_000);
          this.failedAt = performance.now();
          this.onError(error instanceof Error ? error : new Error(String(error)));
        },
      )
      .finally(() => {
        this.shipping = null;
        // Jitter: processes that failed together must not all return together.
        const jitter = this.failedAt === null ? 1 : 0.5 + Math.random() / 2;
        this.scheduleShip(Math.max(this.shipDelayMs * jitter, this.retryAfterMs));
      });
    return this.shipping;
  }

  /**
   * An admission was answered, so the server may be back: do not leave the backlog waiting for
   * up to a minute. Ingestion can still be what fails, hence at most one early retry per
   * `EARLY_RETRY_MS`, and never before the time that the server asked for.
   */
  serverAnswered(headers: Headers): void {
    this.readsReports = readsReports(headers);
    if (this.failedAt === null || this.shipTimer === null) return;
    const waited = performance.now() - this.failedAt;
    if (waited < Math.max(SpoolRuntime.EARLY_RETRY_MS, this.retryAfterMs)) return;
    clearTimeout(this.shipTimer);
    this.shipTimer = null;
    void this.shipNow();
  }

  private async shipLoop(): Promise<void> {
    for (;;) {
      if (this.closed || this.shipperStopped) return;
      const batch = await this.nextBatch();
      if (batch === null) return;
      const compressed = await gzipAsync(Buffer.from(batch.body), { level: 1 });
      this.retryAfterMs = 0;
      let response: { status: number; headers: Headers; text: string };
      try {
        response = await this.request(
          '/v1/ingest',
          { 'Content-Encoding': 'gzip' },
          compressed,
          this.stopping.signal,
        );
      } catch (error) {
        throw new Error(
          `ingest request failed: ${error instanceof Error ? error.message : String(error)}`,
        );
      }
      if (response.status !== 200) {
        const retryAfter = response.headers.get('retry-after') ?? '';
        this.retryAfterMs = /^\d+$/.test(retryAfter) ? Number(retryAfter) * 1000 : 0;
        throw new Error(`ingest returned HTTP ${response.status}`);
      }
      let ack: unknown;
      try {
        ack = JSON.parse(response.text) as unknown;
      } catch {
        throw new Error('unexpected ingest acknowledgement (invalid JSON)');
      }
      if (
        typeof ack !== 'object' ||
        ack === null ||
        (ack as Record<string, unknown>)['instance_id'] !== batch.instanceId ||
        (ack as Record<string, unknown>)['local_seq'] !== batch.end
      ) {
        throw new Error('unexpected acknowledgement');
      }
      await this.acknowledge(batch.instanceId, batch.end);
    }
  }

  async flush(timeoutMs: number): Promise<boolean> {
    if (this.instanceIdValue === null) return true;
    if (!this.ship || this.shipperStopped) return !(await this.hasPending());
    const deadline = performance.now() + timeoutMs;
    for (;;) {
      if (!(await this.hasPending())) return true;
      const remaining = deadline - performance.now();
      if (remaining <= 0) return false;
      await bounded(this.shipNow(), remaining);
      if (!(await this.hasPending())) return true;
      const pause = Math.min(Math.max(250, this.retryAfterMs), deadline - performance.now());
      if (pause > 0) await new Promise((resolve) => setTimeout(resolve, pause));
    }
  }

  async close(timeoutMs: number): Promise<void> {
    if (this.closed) return;
    // Before the final flush, so that it reports the returned leases.
    await this.leases?.close(timeoutMs);
    if (this.instanceIdValue !== null && this.ship && !this.shipperStopped) {
      const flushed = await this.flush(timeoutMs).catch(() => false);
      if (!flushed) {
        this.onError(
          new Error('closing with unshipped facts; a successor process will adopt them'),
        );
      }
    }
    this.shipperStopped = true;
    if (this.shipTimer !== null) {
      clearTimeout(this.shipTimer);
      this.shipTimer = null;
    }
    // A batch cut off here is sent again by the next process: ingest is idempotent.
    this.stopping.abort();
    await this.shipping;
    if (this.worker === null) {
      this.closed = true;
      return;
    }
    try {
      await this.call<unknown>('close', { ship: this.ship }).catch(() => undefined);
    } finally {
      this.closed = true;
      this.failPending(new SpoolUnavailable('the UsageGate client is closed'));
      const worker = this.worker;
      this.worker = null;
      await worker.terminate().catch(() => undefined);
    }
  }
}

const NETWORK_FILESYSTEMS = new Set([
  'nfs',
  'nfs4',
  'cifs',
  'smb3',
  'smbfs',
  'fuse.sshfs',
  '9p',
  'afs',
  'ceph',
  'glusterfs',
]);
const VOLATILE_FILESYSTEMS = new Set(['tmpfs', 'ramfs']);

/** The type of `path`'s filesystem if it is a network filesystem (Linux only). */
export function networkFilesystem(path: string): string | null {
  const kind = filesystem(path);
  return kind !== null && NETWORK_FILESYSTEMS.has(kind) ? kind : null;
}

/** The type of `path`'s filesystem if its files live only in memory (Linux only). */
export function volatileFilesystem(path: string, mountinfo?: string): string | null {
  const kind = filesystem(path, mountinfo);
  return kind !== null && VOLATILE_FILESYSTEMS.has(kind) ? kind : null;
}

function filesystem(path: string, mountinfo?: string): string | null {
  let text = mountinfo;
  try {
    text ??= readFileSync('/proc/self/mountinfo', 'utf8');
  } catch {
    return null; // not Linux
  }
  let best = '';
  let bestKind: string | null = null;
  const target = resolve(path);
  for (const line of text.split('\n')) {
    const marker = line.indexOf(' - ');
    if (marker < 0) continue;
    const mount = line.slice(0, marker).split(' ')[4];
    if (!mount) continue;
    const kind = line.slice(marker + 3).split(' ')[0] ?? '';
    if (
      (target === mount || target.startsWith(mount.replace(/\/+$/, '') + '/')) &&
      mount.length > best.length
    ) {
      best = mount;
      bestKind = kind;
    }
  }
  return bestKind;
}

export function availableWorkerCount(): number {
  try {
    return Math.min(availableParallelism(), cpus().length);
  } catch {
    return 1;
  }
}

export const SPOOL_MAX_BATCH = MAX_BATCH;
export const SPOOL_MAX_BYTES = MAX_BYTES;
