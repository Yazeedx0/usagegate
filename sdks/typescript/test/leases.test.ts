import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { generateText, wrapLanguageModel } from 'ai';
import OpenAI from 'openai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  AdmissionRejected,
  Bound,
  BudgetExceeded,
  ConfigurationError,
  DurableSpoolRequired,
  EnforcementUnavailable,
  Fact,
  FactError,
  UsageGateClient,
  SpoolUnavailable,
  UsageError,
  parseJsonLossless,
  type FactInit,
  type UsageGateClientOptions,
  type OfflineCall,
  type Reservation,
} from '../src/index.js';
import {
  LeaseManager,
  MAX_SCOPES,
  POLICY_MAX_AGE_MS,
  leaseSecret,
  localLifetimeMs,
  suspendAwareClock,
  type ControlPost,
} from '../src/leases.js';
import { openai } from '../src/openai.js';
import { SpoolRuntime } from '../src/spool/spool.js';
import { usagegateMiddleware } from '../src/vercel.js';
import {
  ControlServer,
  FakeUsageGateServer,
  type ControlState,
  type FakeUsageGateOptions,
  type RecordedFact,
} from './helpers/fake-server.js';

const BOUND = 1_000_000n;
const TEAM = { team: 'a' };

const cleanups: Array<() => Promise<unknown> | unknown> = [];
const unhandled: unknown[] = [];
const onUnhandled = (reason: unknown): void => {
  unhandled.push(reason);
};
beforeEach(() => {
  process.on('unhandledRejection', onUnhandled);
});
afterEach(async () => {
  while (cleanups.length > 0) await cleanups.pop()!();
  process.off('unhandledRejection', onUnhandled);
  expect(unhandled.splice(0)).toEqual([]);
});

function tempDir(): string {
  const dir = mkdtempSync(join(tmpdir(), 'ug-leases-'));
  cleanups.push(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

class ManualClock {
  now = 1_000_000;
  readonly read = (): number => this.now;
  advance(seconds: number): void {
    this.now += seconds * 1000;
  }
}

interface Bench {
  readonly control: ControlServer;
  readonly clock: ManualClock;
  readonly manager: LeaseManager;
  readonly runtime: SpoolRuntime;
  readonly errors: string[];
  down: boolean;
  /** Runs before each request is answered. */
  onRequest: (path: string) => void | Promise<void>;
  step(times?: number): Promise<void>;
  /** Learn the policy of a selection and, under client_lease, obtain its lease. */
  warm(tags: Record<string, string>): Promise<void>;
}

/** A manager driven by the test: its background loop is never started. */
function bench(
  runtime: SpoolRuntime,
  state: Partial<ControlState> = {},
  options: { readonly clientLeases?: boolean; readonly failOpen?: boolean } = {},
): Bench {
  const control = new ControlServer(state);
  const clock = new ManualClock();
  const errors: string[] = [];
  const post: ControlPost = async (path, body) => {
    await made.onRequest(path);
    if (made.down) {
      control.calls.push({ path, body: JSON.parse(body) as Record<string, unknown> });
      return null;
    }
    return control.answer(path, body);
  };
  const made: Bench = {
    control,
    clock,
    runtime,
    errors,
    down: false,
    onRequest: () => {},
    manager: new LeaseManager({
      spool: runtime,
      post,
      clientLeases: options.clientLeases ?? true,
      failOpen: options.failOpen ?? true,
      onError: (error) => errors.push(error.message),
      clock: clock.read,
    }),
    async step(times = 1) {
      for (let i = 0; i < times; i += 1) await made.manager.step();
    },
    async warm(tags) {
      made.manager.claim(tags, BOUND, 'verified');
      await made.step();
    },
  };
  return made;
}

async function spoolBench(state: Partial<ControlState> = {}): Promise<Bench> {
  const runtime = new SpoolRuntime({
    directory: tempDir(),
    serverUrl: 'http://127.0.0.1:9',
    apiKey: 'k',
    ship: false,
  });
  cleanups.push(() => runtime.close(1000));
  await runtime.start();
  return bench(runtime, state);
}

async function queued(runtime: SpoolRuntime): Promise<RecordedFact[]> {
  const batch = await runtime.nextBatch();
  if (batch === null) return [];
  return parseJsonLossless(Buffer.from(batch.body).toString('utf8')) as RecordedFact[];
}

function kinds(facts: readonly RecordedFact[]): string[] {
  return facts.map((fact) =>
    fact['kind'] === 'attempt_finished'
      ? `attempt_finished:${String(fact['outcome'])}`
      : String(fact['kind']),
  );
}

describe('lease manager', () => {
  it('shares a lease between the calls of one budget chain', async () => {
    const b = await spoolBench();
    expect(b.manager.claim({ team: 'a', request: '1' }, BOUND, 'verified')).toBeNull();
    await b.step();
    const first = b.manager.claim({ team: 'a', request: '2' }, BOUND, 'verified');
    const second = b.manager.claim(TEAM, BOUND, 'verified');
    expect(first).not.toBeNull();
    expect(second?.leaseId).toBe(first?.leaseId);
    expect(b.manager.claim({ team: 'b' }, BOUND, 'verified')).toBeNull();
    const grant = b.control.calls.find((call) => call.path === '/v1/client-leases')!.body;
    expect(grant['tags']).toEqual(TEAM);
    expect(grant['holder_instance_id']).toBe(b.runtime.instanceId);
    expect(b.manager.status()).toMatchObject({ leases: 1, leaseRemainingNano: 8n * BOUND });
  });

  it('never exceeds its capacity and is refilled ahead of exhaustion', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    for (let i = 0; i < 6; i += 1) expect(b.manager.claim(TEAM, BOUND, 'verified')).not.toBeNull();
    await b.step(2);
    expect(b.control.count('client-leases')).toBe(2);
    let claimed = 0;
    while (b.manager.claim(TEAM, BOUND, 'verified') !== null) claimed += 1;
    expect(claimed).toBe(14); // 4 + 10
    expect(b.manager.status().leaseRemainingNano).toBe(0n);
  });

  it('replaces a lease that is too small for a call by its successor', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    const first = b.manager.claim(TEAM, 7n * BOUND, 'verified');
    await b.step();
    const second = b.manager.claim(TEAM, 7n * BOUND, 'verified');
    expect(second?.leaseId).not.toBe(first?.leaseId);
    await b.step();
    const facts = await queued(b.runtime);
    expect(kinds(facts)).toEqual(['lease_returned']);
    expect(facts[0]!['reservation_id']).toBe(first?.leaseId);
  });

  it('covers only verified bounds with a strict lease', async () => {
    const b = await spoolBench({ strict: true });
    await b.warm(TEAM);
    expect(b.manager.claim(TEAM, BOUND, 'provisional')).toBeNull();
    expect(b.manager.claim(TEAM, BOUND, 'verified')).not.toBeNull();
  });

  it('stops debits at the local deadline', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    b.manager.claim(TEAM, BOUND, 'verified');
    b.down = true;
    b.clock.advance(591); // 600 s minus 1 % drift minus 2 s = 592 s
    await b.step();
    expect(b.manager.claim(TEAM, BOUND, 'verified')).not.toBeNull();
    b.clock.advance(1);
    expect(b.manager.claim(TEAM, BOUND, 'verified')).toBeNull();
    await b.step();
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned']);
  });

  it('counts the lifetime from before the request', async () => {
    const b = await spoolBench();
    b.onRequest = (path) => {
      if (path === '/v1/client-leases') b.clock.advance(500);
    };
    await b.warm(TEAM);
    b.clock.advance(91);
    expect(b.manager.claim(TEAM, BOUND, 'verified')).not.toBeNull();
    b.clock.advance(1);
    expect(b.manager.claim(TEAM, BOUND, 'verified')).toBeNull();
  });

  it('renews used leases and returns idle ones', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    b.manager.claim(TEAM, BOUND, 'verified');
    b.clock.advance(300);
    await b.step();
    expect(b.control.count('/renew')).toBe(1);
    const secret = String(b.control.calls.at(-1)!.body['secret']);
    const grant = b.control.calls.find((call) => call.path === '/v1/client-leases')!.body;
    expect(leaseSecret(Buffer.from(secret, 'hex')).verifier).toBe(grant['verifier']);
    b.clock.advance(300); // unused since the renewal
    await b.step(2);
    expect(b.control.count('/renew')).toBe(1);
    expect(b.control.count('client-leases')).toBe(1); // not requested again while idle
    const facts = await queued(b.runtime);
    expect(kinds(facts)).toEqual(['lease_returned']);
    expect(facts[0]!['return_key']).toBe(leaseSecret(Buffer.from(secret, 'hex')).returnKey);
    expect(JSON.stringify(facts)).not.toContain(secret);
  });

  it('ends a lease at once when its renewal is refused', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    b.manager.claim(TEAM, BOUND, 'verified');
    b.control.state.refuse = 'lease_policy';
    b.clock.advance(300);
    await b.step();
    expect(b.manager.claim(TEAM, BOUND, 'verified')).toBeNull();
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned']);
  });

  it.each(['refused', 'unanswered', 'malformed'])('returns and backs off after a %s grant', async (how) => {
    const b = await spoolBench();
    b.onRequest = (path) => {
      b.down = how === 'unanswered' && path === '/v1/client-leases';
    };
    if (how === 'refused') b.control.state.refuse = 'lease_capacity';
    if (how === 'malformed') b.control.state.lifetimeMs = -1;
    await b.warm(TEAM);
    await b.step(3);
    expect(b.control.count('client-leases')).toBe(1);
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned']);
    expect(b.manager.status().leases).toBe(0);
    b.onRequest = () => {
      b.down = false;
    };
    Object.assign(b.control.state, { refuse: null, lifetimeMs: 600_000 });
    b.clock.advance(5);
    await b.step();
    expect(b.manager.claim(TEAM, BOUND, 'verified')).not.toBeNull();
  });

  it('regroups and returns leases when the selector keys change', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    b.control.state.selectorKeys = ['team', 'user'];
    b.clock.advance(61);
    b.manager.claim(TEAM, BOUND, 'verified');
    await b.step();
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned']);
    await b.warm({ team: 'a', user: 'u' });
    expect(b.control.calls.at(-1)!.body['tags']).toEqual({ team: 'a', user: 'u' });
  });

  it('tracks a bounded number of selections', async () => {
    const b = await spoolBench();
    for (let i = 0; i < MAX_SCOPES + 5; i += 1) b.manager.claim({ team: `${i}` }, BOUND, 'verified');
    expect(b.errors).toHaveLength(1);
    b.control.state.policy = 'fail_open';
    await b.step();
    expect(b.control.count('failure-policy')).toBe(MAX_SCOPES);
    expect(b.manager.policy({ team: `${MAX_SCOPES + 1}` })).toBe('fail_closed');
    // A caller that has to know the policy is still answered.
    expect(await b.manager.learn({ team: `${MAX_SCOPES + 1}` })).toBe('fail_open');
    b.clock.advance(601);
    b.manager.claim({ team: 'new' }, BOUND, 'verified');
    await b.step();
    expect(b.manager.policy({ team: 'new' })).toBe('fail_open');
  });

  it('fails open only with the policy, the opt-in and a recent answer', async () => {
    const b = await spoolBench({ policy: 'fail_open' });
    expect(b.manager.unenforced(TEAM, BOUND, 'admission')).toBeNull(); // not learned
    await b.step();
    const activation = b.manager.unenforced(TEAM, BOUND, 'admission');
    expect(activation).not.toBeNull();
    expect(b.manager.unenforced(TEAM, BOUND, 'admission')).toBe(activation);
    expect(b.manager.status()).toMatchObject({
      failOpenActive: true,
      unenforcedCalls: 2,
      unenforcedBoundNano: 2n * BOUND,
    });
    await b.step(); // the server answers again: the episode ends
    expect(b.manager.status().failOpenActive).toBe(false);
    expect(b.errors.join('\n')).toMatch(/WITHOUT budget enforcement[^]*resumed after 2 unenforced/);
    b.clock.now += POLICY_MAX_AGE_MS + 1;
    expect(b.manager.unenforced(TEAM, BOUND, 'admission')).toBeNull(); // outdated

    const optedOut = bench(b.runtime, { policy: 'fail_open' }, { failOpen: false });
    await optedOut.warm(TEAM);
    expect(optedOut.manager.policy(TEAM)).toBe('fail_open');
    expect(optedOut.manager.unenforced(TEAM, BOUND, 'admission')).toBeNull();
  });

  it.each<Partial<ControlState>>([
    { policy: 'fail_closed' },
    { policy: 'client_lease' },
    { policy: 'a_future_policy' },
    { policy: 'fail_open', suspended: true },
  ])('never fails open under %o', async (state) => {
    const b = await spoolBench(state);
    await b.warm(TEAM);
    expect(b.manager.unenforced(TEAM, BOUND, 'admission')).toBeNull();
    expect(b.manager.status().unenforcedCalls).toBe(0);
  });

  it('probes an outage with back-off', async () => {
    const b = await spoolBench({ policy: 'fail_open' });
    await b.warm(TEAM);
    b.down = true;
    b.manager.unenforced(TEAM, BOUND, 'admission');
    const before = b.control.calls.length;
    await b.step(10);
    expect(b.control.calls.length).toBe(before + 1);
  });

  it('returns every lease when it closes', async () => {
    const b = await spoolBench();
    await b.warm(TEAM);
    await b.warm({ team: 'b' });
    await b.manager.close();
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned', 'lease_returned']);
  });

  it('returns a lease whose grant is still in flight when it closes', async () => {
    const b = await spoolBench();
    let closing: Promise<void> | null = null;
    b.onRequest = (path) => {
      if (path === '/v1/client-leases') closing = b.manager.close();
    };
    await b.warm(TEAM);
    await closing;
    expect(b.manager.status().leases).toBe(0);
    expect(kinds(await queued(b.runtime))).toEqual(['lease_returned']);
  });
});

describe('client lease facts', () => {
  const id = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f';
  const common = {
    reservationId: id,
    instanceId: '0123456789abcdef0123456789abcdef',
    localSeq: 1,
    sequence: 1,
    occurredAt: new Date(0),
  };
  const call: OfflineCall = {
    logicalCallId: id,
    boundNano: BOUND,
    boundQuality: 'verified',
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    leaseSeconds: 600,
  };
  const debit = { kind: 'lease_debit', call, tags: TEAM, leaseId: id, leaseSeq: 1 } as const;
  const returned = { kind: 'lease_returned', leaseSeq: 0, returnKey: 'ab'.repeat(32) } as const;
  const unenforced = { kind: 'unenforced_call', call, tags: {}, activationId: id } as const;

  it.each([debit, returned, unenforced])('accepts a complete $kind', (fields) => {
    expect(new Fact({ ...common, ...fields }).kind).toBe(fields.kind);
  });

  it.each<Partial<FactInit> & Pick<FactInit, 'kind'>>([
    { ...debit, leaseSeq: 0 },
    { ...debit, leaseId: '7d444840-9dc0-41d1-b245-5ffdce74fad2' },
    { ...debit, tags: null },
    { ...debit, call: null },
    { ...debit, call: { ...call, boundNano: 0n } },
    { ...debit, call: { ...call, boundNano: 1000 as unknown as bigint } },
    { ...debit, call: { ...call, leaseSeconds: 3601 } },
    { ...debit, activationId: id },
    { ...returned, returnKey: 'AB'.repeat(32) },
    { ...returned, leaseSeq: null },
    { ...returned, leaseId: id },
    { ...unenforced, activationId: null },
    { ...unenforced, leaseSeq: 1 },
    { kind: 'reservation_abandoned', leaseSeq: 1 },
    { kind: 'attempt_intent', attemptNo: 1, intentId: id, call },
  ])('refuses a malformed fact %#', (fields) => {
    expect(() => new Fact({ ...common, ...fields })).toThrow(FactError);
  });
});

describe('lease time', () => {
  it('shortens the server lifetime', () => {
    expect(localLifetimeMs(600_000)).toBe(592_000);
    expect(localLifetimeMs(1000)).toBe(0);
    for (const bad of [-1, 1.5, 86_400_001, Number.NaN]) expect(() => localLifetimeMs(bad)).toThrow(RangeError);
  });

  it('ignores a wall clock that is set back and counts suspension', () => {
    let monotonic = 5000;
    let wall = 1_700_000_000_000;
    const clock = suspendAwareClock(() => monotonic, () => wall);
    const start = clock();
    const elapse = (mono: number, real: number): number => {
      monotonic += mono;
      wall += real;
      return clock() - start;
    };
    expect(elapse(1000, 1000)).toBe(1000);
    expect(elapse(1000, 1000 - 3_600_000)).toBe(2000); // set back one hour
    expect(elapse(1000, 1000)).toBe(3000);
    expect(elapse(0, 60_000)).toBe(63_000); // asleep for a minute, hrtime stopped
    expect(elapse(1000, 1000 + 3_600_000)).toBe(3_664_000); // set forward: expires early, not late
  });

  it('accumulates drift that is too small to notice at once', () => {
    let monotonic = 0;
    const clock = suspendAwareClock(() => monotonic, () => monotonic * 1.01);
    clock();
    let last = 0;
    for (let i = 0; i < 1000; i += 1) {
      monotonic += 1000;
      const now = clock();
      expect(now).toBeGreaterThan(last);
      last = now;
    }
    expect(last).toBeGreaterThan(1_009_800);
  });
});

// ------------------------------------------------------------------ through the client

const manual = (nano = BOUND, quality: 'verified' | 'provisional' = 'verified'): Bound =>
  new Bound({
    holdNano: nano,
    quality,
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
  });

async function setup(
  server: FakeUsageGateOptions = {},
  options: Partial<UsageGateClientOptions> = {},
): Promise<{ readonly server: FakeUsageGateServer; readonly ug: UsageGateClient; readonly errors: string[] }> {
  const fake = new FakeUsageGateServer(server);
  await fake.start();
  cleanups.push(() => fake.stop());
  const errors: string[] = [];
  const ug = new UsageGateClient({
    serverUrl: fake.url,
    apiKey: 'k',
    spoolDir: tempDir(),
    tags: TEAM,
    admissionTimeoutMs: 1,
    requestTimeoutMs: 2000,
    onError: (error) => errors.push(error.message),
    ...options,
  });
  cleanups.push(() => ug.close(2000));
  await ug.start();
  return { server: fake, ug, errors };
}

/** A client whose manager is driven by the test, with its lease or policy already known. */
async function attached(
  state: Partial<ControlState> = {},
  server: FakeUsageGateOptions = {},
): Promise<{
  readonly server: FakeUsageGateServer;
  readonly ug: UsageGateClient;
  readonly b: Bench;
}> {
  const { server: fake, ug } = await setup(server);
  const b = bench(ug.runtime, state);
  ug.runtime.leases = b.manager;
  ug.runtime.readsReports = true; // as after any earlier answer
  await b.warm(TEAM);
  return { server: fake, ug, b };
}

async function shipped(ug: UsageGateClient, server: FakeUsageGateServer): Promise<RecordedFact[]> {
  expect(await ug.flush(5000)).toBe(true);
  return server.ingestBatches.flat();
}

async function oneCall(ug: UsageGateClient, bound = manual()): Promise<Reservation> {
  const reservation = await ug.reserve(bound).open();
  await reservation.run(async () => 'ok');
  await reservation.settle(null);
  return reservation;
}

const providerError = (): Error => Object.assign(new Error('scripted'), { status: 500 });
const RETRY = {
  maxRetries: 2,
  profile: { shouldRetry: () => true, delay: () => 0 },
} as unknown as Parameters<Reservation['run']>[1];

describe('calls admitted by a client lease', () => {
  it('need no network and commit the debit with the intent', async () => {
    const { server, ug, b } = await attached();
    const reservation = await oneCall(ug);
    expect(reservation.enforcement).toBe('client_lease');
    expect(server.admissions).toHaveLength(0);
    const facts = await shipped(ug, server);
    expect(kinds(facts)).toEqual([
      'lease_debit',
      'attempt_intent',
      'attempt_finished:uncertain',
      'reservation_settled',
    ]);
    expect(facts[0]).toMatchObject({
      reservation_id: reservation.reservationId,
      lease_seq: 1,
      tags: TEAM,
      call: { bound_nano: Number(BOUND), bound_quality: 'verified', provider: 'openai' },
    });
    expect(b.manager.status().leaseRemainingNano).toBe(9n * BOUND);
  });

  it('leave no trace when nothing was dispatched', async () => {
    const { server, ug, b } = await attached();
    const reservation = await ug.reserve(manual()).open();
    await reservation.release();
    expect(await shipped(ug, server)).toEqual([]);
    expect(b.manager.status().leaseRemainingNano).toBe(10n * BOUND);
  });

  it('keep amounts above 2^53 exact in memory and in SQLite', async () => {
    const amount = 900_000_000_000_000_001n;
    const { server, ug, b } = await attached({ amount });
    const bound = 2n ** 53n + 1n;
    await oneCall(ug, manual(bound));
    expect(b.manager.status().leaseRemainingNano).toBe(amount - bound);
    const rest = amount - bound;
    await oneCall(ug, manual(rest));
    const facts = await shipped(ug, server);
    const bounds = facts
      .filter((fact) => fact['kind'] === 'lease_debit')
      .map((fact) => (fact['call'] as Record<string, unknown>)['bound_nano']);
    expect(bounds).toEqual([bound, rest]);
    expect(b.manager.status().leaseRemainingNano).toBe(0n);
  });

  it('fall back to direct admission when the lease was returned after the claim', async () => {
    const { server, ug, b } = await attached();
    const reservation = await ug.reserve(manual()).open();
    expect(reservation.enforcement).toBe('client_lease');
    await b.manager.close();
    await reservation.run(async () => 'ok');
    await reservation.settle(null);
    expect(reservation.enforcement).toBe('admission');
    expect(server.admissions).toHaveLength(1);
    expect(kinds(await shipped(ug, server))).not.toContain('lease_debit');
  });

  it('settle the race between debits and a return: the spool decides', async () => {
    const { server, ug, b } = await attached();
    const reservations = await Promise.all(Array.from({ length: 10 }, () => ug.reserve(manual()).open()));
    await Promise.all([
      ...reservations.map(async (reservation) => {
        await reservation.run(async () => 'ok');
        await reservation.settle(null);
      }),
      b.manager.close(),
    ]);
    const facts = await shipped(ug, server);
    const debits = facts.filter((fact) => fact['kind'] === 'lease_debit');
    const returned = facts.findIndex((fact) => fact['kind'] === 'lease_returned');
    expect(debits.length + server.admissions.length).toBe(10);
    expect(debits.map((fact) => fact['lease_seq'])).toEqual(debits.map((_, i) => i + 1));
    expect(facts[returned]!['lease_seq']).toBe(debits.length);
    expect(facts.slice(returned).some((fact) => fact['kind'] === 'lease_debit')).toBe(false);
  });

  it('fail closed in an outage once the lease is used up', async () => {
    const { server, ug } = await attached();
    server.down = true;
    for (let i = 0; i < 10; i += 1) await oneCall(ug);
    const refused = ug.reserve(manual()).open();
    await expect(refused).rejects.toMatchObject({ name: 'EnforcementUnavailable', policy: 'client_lease' });
    await expect(refused).rejects.toBeInstanceOf(EnforcementUnavailable);
    server.down = false;
  });

  it('continue a retry beyond the hold in a new debit of the same logical call', async () => {
    const { server, ug } = await attached();
    const reservation = await ug.reserve(manual()).open();
    const numbers: number[] = [];
    await reservation.run(async (attempt) => {
      numbers.push(attempt.number);
      if (attempt.number < 3) throw providerError(); // may have been billed: its hold stays
    }, RETRY);
    await reservation.settle(null);
    expect(numbers).toEqual([1, 2, 3]);
    expect(server.admissions).toHaveLength(0);
    const facts = await shipped(ug, server);
    const debits = facts.filter((fact) => fact['kind'] === 'lease_debit');
    expect(debits.map((fact) => fact['lease_seq'])).toEqual([1, 2, 3]);
    expect(new Set(debits.map((fact) => fact['reservation_id'])).size).toBe(3);
    expect(
      new Set(debits.map((fact) => (fact['call'] as Record<string, unknown>)['logical_call_id'])).size,
    ).toBe(1);
    expect(
      facts.filter((fact) => fact['kind'] === 'reservation_settled').map((fact) => fact['attempts']),
    ).toEqual([1, 1, 1]);
    expect(
      facts.filter((fact) => fact['kind'] === 'attempt_intent').map((fact) => fact['attempt_no']),
    ).toEqual([1, 1, 1]);
  });

  it('record a cancelled attempt as uncertain and give an undispatched one back', async () => {
    const { server, ug, b } = await attached();
    const controller = new AbortController();
    const reservation = await ug.reserve(manual()).open(controller.signal);
    await expect(
      reservation.run(
        async () => {
          controller.abort();
          throw controller.signal.reason;
        },
        { signal: controller.signal },
      ),
    ).rejects.toThrow();
    await expect(ug.reserve(manual()).open(controller.signal)).rejects.toThrow();
    expect(b.manager.status().leaseRemainingNano).toBe(9n * BOUND);
    expect(server.admissions).toHaveLength(0);
    expect(kinds(await shipped(ug, server)).slice(0, 3)).toEqual([
      'lease_debit',
      'attempt_intent',
      'attempt_finished:uncertain',
    ]);
  });

  it('cannot be extended or topped up, and cannot be opened again', async () => {
    const { server, ug } = await attached();
    const reservation = await ug.reserve(manual()).open();
    await expect(reservation.extend(60)).rejects.toBeInstanceOf(UsageError);
    await expect(reservation.topUp(1n)).rejects.toBeInstanceOf(UsageError);
    await reservation.release();
    expect(server.topUps).toHaveLength(0);

    server.down = true;
    const refused = ug.reserve(manual(20n * BOUND));
    await expect(refused.open()).rejects.toBeInstanceOf(EnforcementUnavailable);
    server.down = false;
    // Its abandonment is recorded: admitting the same id again could hide a dispatch.
    await expect(refused.open()).rejects.toBeInstanceOf(UsageError);
    expect(server.admissions).toHaveLength(0);
  });
});

describe('fail_open', () => {
  it('dispatches and records unenforced calls during an outage only', async () => {
    const { server, ug, b } = await attached({ policy: 'fail_open' });
    expect((await oneCall(ug)).enforcement).toBe('admission'); // healthy: enforced as usual
    server.down = true;
    expect((await oneCall(ug)).enforcement).toBe('unenforced');
    await oneCall(ug);
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: true, unenforcedCalls: 2 });
    server.down = false;
    await b.step();
    expect((await oneCall(ug)).enforcement).toBe('admission');
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: false, unenforcedCalls: 2 });
    const facts = await shipped(ug, server);
    const calls = facts.filter((fact) => fact['kind'] === 'unenforced_call');
    expect(calls).toHaveLength(2);
    expect(new Set(calls.map((fact) => fact['activation_id'])).size).toBe(1);
    // The admission that may have committed is proven undispatched, under its own id. The
    // second call knew about the outage and did not ask.
    const abandoned = facts.filter((fact) => fact['kind'] === 'reservation_abandoned');
    expect(abandoned).toHaveLength(1);
    expect(calls.map((fact) => fact['reservation_id'])).not.toContain(abandoned[0]!['reservation_id']);
  });

  it('never applies to denials and rejections', async () => {
    const { server, ug } = await attached({ policy: 'fail_open' }, { deny: true });
    await expect(ug.reserve(manual()).open()).rejects.toBeInstanceOf(BudgetExceeded);
    server.admissionStatuses.push(403); // e.g. an operator paused admission
    await expect(ug.reserve(manual()).open()).rejects.toBeInstanceOf(AdmissionRejected);
    expect(ug.enforcementStatus().unenforcedCalls).toBe(0);
  });

  it('continues a call whose retry meets an outage', async () => {
    const { server, ug } = await attached({ policy: 'fail_open' });
    const reservation = await ug.reserve(manual()).open();
    await reservation.run(async (attempt) => {
      if (attempt.number === 1) {
        server.down = true;
        throw providerError();
      }
    }, RETRY);
    await reservation.settle(null);
    server.down = false;
    expect(kinds(await shipped(ug, server))).toEqual([
      'attempt_intent',
      'attempt_finished:uncertain',
      'reservation_settled',
      'unenforced_call',
      'attempt_intent',
      'attempt_finished:uncertain',
      'reservation_settled',
    ]);
  });

  it('keeps facts in memory while the spool cannot be written', async () => {
    const { server, ug, b } = await attached({ policy: 'fail_open' });
    const full = new Error('spool full');
    const append = vi.spyOn(ug.runtime, 'append').mockRejectedValue(full);
    const track = vi.spyOn(ug.runtime, 'track').mockRejectedValue(new SpoolUnavailable('spool full'));
    await oneCall(ug);
    await oneCall(ug);
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: true, unwrittenFacts: 8 });
    await b.step();
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: true, unwrittenFacts: 8 });
    append.mockRestore();
    track.mockRestore();
    await Promise.all([b.step(), b.step()]); // concurrent passes write each group once
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: false, unwrittenFacts: 0 });
    const group = [
      'unenforced_call',
      'attempt_intent',
      'attempt_finished:uncertain',
      'reservation_settled',
    ];
    expect(kinds(await shipped(ug, server))).toEqual([...group, ...group]);
  });

  it('refuses calls under other policies when the spool cannot be written', async () => {
    const { ug } = await attached();
    vi.spyOn(ug.runtime, 'append').mockRejectedValue(new Error('spool full'));
    let dispatched = false;
    const reservation = await ug.reserve(manual()).open();
    await expect(
      reservation.run(async () => {
        dispatched = true;
      }),
    ).rejects.toBeInstanceOf(SpoolUnavailable);
    expect(dispatched).toBe(false);
  });
});

describe('background maintenance and integrations', () => {
  const LEASED = { clientLeases: true } as const;

  it('gets a lease by itself and returns it on close, before the final flush', async () => {
    const { server, ug } = await setup({}, { ...LEASED, admissionTimeoutMs: 2000 });
    await oneCall(ug); // admitted directly; the first use asks for a lease
    await vi.waitFor(() => expect(ug.enforcementStatus().leases).toBe(1));
    await oneCall(ug);
    expect(server.admissions).toHaveLength(1);
    await ug.close(5000);
    const facts = server.ingestBatches.flat();
    expect(kinds(facts).at(-1)).toBe('lease_returned');
    expect(facts.at(-1)!['lease_seq']).toBe(1);
    expect(ug.enforcementStatus().leases).toBe(0);
  });

  it('leaves no timer behind after close, even in an outage', async () => {
    const before = process.getActiveResourcesInfo().filter((name) => name === 'Timeout').length;
    const { server, ug } = await setup({}, LEASED);
    await expect(oneCall(ug)).resolves.toBeDefined();
    server.down = true;
    await ug.close(300);
    const after = process.getActiveResourcesInfo().filter((name) => name === 'Timeout').length;
    expect(after).toBeLessThanOrEqual(before);
  });

  it('survives an onError hook that throws', async () => {
    const { server, ug } = await setup(
      {},
      {
        ...LEASED,
        onError: () => {
          throw new Error('broken hook');
        },
      },
    );
    server.control.state.lifetimeMs = -1;
    await oneCall(ug);
    await vi.waitFor(() => expect(server.control.count('client-leases')).toBe(1));
    expect(await ug.flush(5000)).toBe(true);
  });

  it('accounts for provider streams, retries and the AI SDK per attempt', async () => {
    const { server, ug } = await setup(
      {
        providerSteps: [{}, {}, {}, { status: 500 }],
        providerDefault: { inputTokens: 20, outputTokens: 5 },
        control: { amount: 1_000_000_000n },
      },
      { ...LEASED, admissionTimeoutMs: 2000 },
    );
    await oneCall(ug);
    await vi.waitFor(() => expect(ug.enforcementStatus().leases).toBe(1));
    const client = new OpenAI({ apiKey: 'sk', baseURL: `${server.url}/v1` });
    const request = {
      model: 'gpt-4o-mini',
      max_tokens: 10,
      messages: [{ role: 'user' as const, content: 'hi' }],
    };
    // The first request of its class is admitted by the server, whose answer has the rates.
    await openai(ug).chat(client, { ...request, max_tokens: 20 });
    expect(server.admissions).toHaveLength(2);
    server.admissions.length = 0;
    const stream = await openai(ug).chatStream(client, request);
    for await (const chunk of stream) expect(chunk.id).toBe('chatcmpl-fake');

    const cut = await openai(ug).chatStream(client, request);
    for await (const chunk of cut) {
      expect(chunk.id).toBe('chatcmpl-fake');
      break; // the caller stops reading: billable, not measured completely
    }

    // The provider fails once: the retry is a new attempt with its own debit.
    const completion = await openai(ug).chat(client, request);
    expect(completion.id).toBe('chatcmpl-fake');

    let generated = 0;
    const model = wrapLanguageModel({
      model: {
        specificationVersion: 'v4',
        provider: 'openai.chat',
        modelId: 'gpt-4o-mini',
        supportedUrls: {},
        doGenerate: async () => {
          generated += 1;
          return {
            content: [{ type: 'text', text: 'ok' }],
            finishReason: { unified: 'stop', raw: 'stop' },
            usage: {
              inputTokens: { total: 20, noCache: 20, cacheRead: 0, cacheWrite: 0 },
              outputTokens: { total: 5, text: 5, reasoning: 0 },
              raw: { service_tier: 'default' },
            },
            warnings: [],
          };
        },
        doStream: async () => {
          throw new Error('not used');
        },
      } as never,
      middleware: usagegateMiddleware(ug) as never,
    });
    await generateText({ model, prompt: 'hi', maxOutputTokens: 10 });
    expect(generated).toBe(1);
    expect(server.providerRequests).toHaveLength(5);

    expect(server.admissions).toHaveLength(0);
    const facts = await shipped(ug, server);
    const debits = facts.filter((fact) => fact['kind'] === 'lease_debit');
    expect(debits.map((fact) => fact['lease_seq'])).toEqual([1, 2, 3, 4, 5]);
    const ids = new Set(debits.map((fact) => fact['reservation_id']));
    const outcomes = facts
      .filter((fact) => fact['kind'] === 'attempt_finished' && ids.has(fact['reservation_id']))
      .map((fact) => fact['outcome']);
    expect(outcomes).toEqual(['reported', 'reported', 'uncertain', 'reported', 'reported']);
    for (const debit of debits) {
      expect(debit['v']).toBe(2);
      expect(debit['call']).toMatchObject({
        envelope_id: expect.stringMatching(/^sha256:/),
        measurement: { messages: 1, output_cap: 10 },
      });
    }
    const calls = debits.map((fact) => (fact['call'] as Record<string, unknown>)['logical_call_id']);
    expect(calls[2]).toBe(calls[3]);
    expect(new Set(calls).size).toBe(4);
  });

  it('does not wait for a spool worker that died', async () => {
    const { ug } = await setup({}, LEASED);
    const { worker } = ug.runtime as unknown as { worker: { terminate(): Promise<number> } };
    await worker.terminate();
    await expect(ug.reserve(manual()).open()).rejects.toBeInstanceOf(SpoolUnavailable);
  });

  it('needs background shipping', () => {
    for (const option of [{ clientLeases: true }, { failOpen: true }]) {
      expect(
        () => new UsageGateClient({ serverUrl: 'http://x', apiKey: 'k', spoolDir: tempDir(), ship: false, ...option }),
      ).toThrow(/background shipping/);
    }
  });

  it('has both options off by default', async () => {
    const { server, ug } = await setup({}, { admissionTimeoutMs: 2000 });
    await oneCall(ug);
    server.down = true;
    await expect(ug.reserve(manual()).open()).rejects.toMatchObject({ policy: 'fail_closed' });
    expect(server.control.calls).toEqual([]);
    expect(ug.enforcementStatus()).toMatchObject({ leases: 0, failOpenActive: false });
    server.down = false;
  });
});

describe('ephemeral spool (D20)', () => {
  const EPHEMERAL = { durability: 'ephemeral', failOpen: true, admissionTimeoutMs: 100 } as const;

  it('serves budgets with the fail_open policy, enforced while the server answers', async () => {
    const { server, ug } = await setup({ control: { policy: 'fail_open' } }, EPHEMERAL);
    expect((await oneCall(ug)).enforcement).toBe('admission');
    server.down = true;
    expect((await oneCall(ug)).enforcement).toBe('unenforced');
    server.down = false;
    expect(server.admissions).toHaveLength(1);
  });

  it.each(['fail_closed', 'client_lease'])('refuses %s budgets before any admission', async (policy) => {
    const { server, ug } = await setup({ control: { policy } }, EPHEMERAL);
    const refused = ug.reserve(manual()).open();
    await expect(refused).rejects.toBeInstanceOf(DurableSpoolRequired);
    await expect(refused).rejects.toMatchObject({ policy, code: 'durable_spool_required' });
    await expect(refused).rejects.toBeInstanceOf(SpoolUnavailable);
    expect(server.admissions).toHaveLength(0);
    expect(await shipped(ug, server)).toEqual([]);
  });

  it('fails closed while the policy is unknown', async () => {
    const { server, ug } = await setup({ control: { policy: 'fail_open' } }, EPHEMERAL);
    server.down = true;
    await expect(ug.reserve(manual()).open()).rejects.toMatchObject({
      name: 'EnforcementUnavailable',
      policy: 'fail_closed',
    });
    server.down = false;
    expect(server.admissions).toHaveLength(0);
  });

  it('refuses strict calls before any network I/O', async () => {
    const { server, ug } = await setup({ control: { policy: 'fail_open' } }, EPHEMERAL);
    const params = {
      model: 'gpt-4o-mini',
      max_tokens: 5,
      messages: [{ role: 'user' as const, content: 'hi' }],
    };
    expect(() => ug.quote('openai', 'chat.completions', params, { strict: true })).toThrow(DurableSpoolRequired);
    const client = new OpenAI({ apiKey: 'sk', baseURL: `${server.url}/v1` });
    await expect(
      (async () => openai(ug).chat(client, params, { strict: true, bound: manual() }))(),
    ).rejects.toBeInstanceOf(DurableSpoolRequired);
    expect(server.providerRequests).toHaveLength(0);
    expect(server.admissions).toHaveLength(0);
  });

  it('excludes options that rest on durability', () => {
    const base = { serverUrl: 'http://x', apiKey: 'k', spoolDir: tempDir(), durability: 'ephemeral' } as const;
    for (const options of [{}, { failOpen: true, clientLeases: true }, { failOpen: true, strict: true }]) {
      expect(() => new UsageGateClient({ ...base, ...options })).toThrow(ConfigurationError);
    }
  });
});
