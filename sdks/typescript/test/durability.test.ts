import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { chmodSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, describe, expect, it } from 'vitest';

import {
  Bound,
  ConfigurationError,
  Fact,
  UsageGateClient,
  SpoolUnavailable,
  UsageRecord,
  newUuidV7,
} from '../src/index.js';
import { LeaseUnavailableError } from '../src/spool/protocol.js';
import { volatileFilesystem } from '../src/spool/spool.js';
import { FakeUsageGateServer } from './helpers/fake-server.js';

// Vite does not know this builtin yet.
const { DatabaseSync } = process.getBuiltinModule('node:sqlite');

const cleanups: Array<() => Promise<void> | void> = [];
afterEach(async () => {
  while (cleanups.length > 0) {
    try {
      await cleanups.pop()!();
    } catch {
      // ignore
    }
  }
});

function tempDir(prefix = 'ug-durability-'): string {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  cleanups.push(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

async function startServer(options: ConstructorParameters<typeof FakeUsageGateServer>[0] = {}) {
  const server = new FakeUsageGateServer(options);
  await server.start();
  cleanups.push(() => server.stop());
  return server;
}

function makeClient(options: {
  readonly serverUrl: string;
  readonly spoolDir: string;
  readonly ship?: boolean;
  readonly limit?: number;
  readonly durability?: 'durable' | 'ephemeral';
  readonly strict?: boolean;
  readonly failOpen?: boolean;
  readonly onError?: (error: Error) => void;
}) {
  const ug = new UsageGateClient({
    serverUrl: options.serverUrl,
    apiKey: 'test-key',
    spoolDir: options.spoolDir,
    ship: options.ship ?? true,
    ...(options.limit !== undefined ? { spoolLimitBytes: options.limit } : {}),
    ...(options.durability !== undefined ? { durability: options.durability } : {}),
    ...(options.strict !== undefined ? { strict: options.strict } : {}),
    ...(options.failOpen !== undefined ? { failOpen: options.failOpen } : {}),
    ...(options.onError !== undefined ? { onError: options.onError } : {}),
    admissionTimeoutMs: 2000,
    requestTimeoutMs: 2000,
  });
  cleanups.push(() => ug.close(2000));
  return ug;
}

/** Run the crash helper until it dies without closing its client. */
async function crash(args: Record<string, unknown>): Promise<Record<string, unknown>> {
  const script = fileURLToPath(new URL('./helpers/crash-child.mjs', import.meta.url));
  const child = spawn(process.execPath, [script, JSON.stringify(args)]);
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk: Buffer) => (stdout += chunk.toString()));
  child.stderr.on('data', (chunk: Buffer) => (stderr += chunk.toString()));
  const [, signal] = (await once(child, 'close')) as [number | null, string | null];
  expect(signal, stderr).toBe('SIGKILL');
  return JSON.parse(stdout.trim()) as Record<string, unknown>;
}

const usage = new UsageRecord({
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
  status: 'complete',
  confirmed: { 'input.text': 10, 'output.text': 5 },
  attributes: { service_tier: 'default' },
  source: 'response',
});

describe('durable spool and recovery', () => {
  it('adopts and ships a crashed process spool (settled facts)', async () => {
    const server = await startServer({ providerDefault: { inputTokens: 20, outputTokens: 5 } });
    const spool = tempDir();
    ug: {
      const childScript = fileURLToPath(new URL('./helpers/crash-child.mjs', import.meta.url));
      const child = spawn(process.execPath, [
        childScript,
        JSON.stringify({ serverUrl: server.url, spoolDir: spool, mode: 'settled', tag: 'settled' }),
      ]);
      let stdout = '';
      let stderr = '';
      child.stdout.on('data', (chunk: Buffer) => {
        stdout += chunk.toString();
      });
      child.stderr.on('data', (chunk: Buffer) => {
        stderr += chunk.toString();
      });
      const exitCode = await new Promise<number>((resolve) => child.on('exit', (code) => resolve(code ?? 1)));
      expect(exitCode, stderr).toBe(0);
      const info = JSON.parse(stdout.trim()) as { instanceId: string; reservationId: string };
      expect(info.instanceId).toBeTruthy();
    }
    expect(server.ingestBatches).toHaveLength(0);
    const survivor = makeClient({ serverUrl: server.url, spoolDir: spool });
    await survivor.start();
    expect(await survivor.flush(5000)).toBe(true);
    const facts = server.ingestBatches.flat();
    expect(facts.map((fact) => fact['kind'])).toContain('attempt_intent');
    expect(facts.map((fact) => fact['kind'])).toContain('attempt_finished');
    expect(facts.map((fact) => fact['kind'])).toContain('reservation_settled');
    const finished = facts.find((fact) => fact['kind'] === 'attempt_finished');
    expect(finished?.['outcome']).toBe('exact');
    await survivor.close(2000);
    expect(readdirSync(spool).filter((name) => name.endsWith('.spool.sqlite3'))).toHaveLength(0);
  });

  it('adopts a crashed spool with a waiting reservation and emits release evidence', async () => {
    const server = await startServer();
    const spool = tempDir();
    const childScript = fileURLToPath(new URL('./helpers/crash-child.mjs', import.meta.url));
    const child = spawn(process.execPath, [
      childScript,
      JSON.stringify({ serverUrl: server.url, spoolDir: spool, mode: 'waiting', tag: 'waiting' }),
    ]);
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString();
    });
    child.stderr.on('data', (chunk: Buffer) => {
      stderr += chunk.toString();
    });
    const waitingCode = await new Promise<number>((resolve) => child.on('exit', (code) => resolve(code ?? 1)));
    expect(waitingCode, stderr).toBe(0);
    const info = JSON.parse(stdout.trim()) as { instanceId: string; reservationId: string };
    const survivor = makeClient({ serverUrl: server.url, spoolDir: spool });
    await survivor.start();
    expect(await survivor.flush(5000)).toBe(true);
    const released = server.ingestBatches.flat().find((fact) => fact['kind'] === 'reservation_released');
    expect(released).toBeDefined();
    expect(released?.['reservation_id']).toBe(info.reservationId);
    const evidence = released?.['evidence'] as Record<string, unknown>;
    expect(evidence).toMatchObject({
      spool_instance_id: info.instanceId,
      integrity_ok: true,
      gap_free: true,
    });
    expect(Number(evidence['highest_local_seq'])).toBeGreaterThanOrEqual(0);
  });

  it('replays the same batch after a lost acknowledgement and deletes it after the ack', async () => {
    const server = await startServer({ lostAckOnce: true });
    const spool = tempDir();
    const ug = makeClient({ serverUrl: server.url, spoolDir: spool });
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    await reservation.settle(usage);
    expect(await ug.flush(6000)).toBe(true);
    expect(server.ingestBatches).toHaveLength(2);
    expect(server.ingestBatches[0]).toEqual(server.ingestBatches[1]);
    const firstIds = server.ingestBatches[0]!.map((fact) => fact['event_id']);
    const secondIds = server.ingestBatches[1]!.map((fact) => fact['event_id']);
    expect(secondIds).toEqual(firstIds);
    await ug.close(2000);
    expect(readdirSync(spool).filter((name) => name.endsWith('.spool.sqlite3'))).toHaveLength(0);
  });

  it('rejects an unwritable spool directory', async () => {
    const server = await startServer();
    const spool = tempDir();
    chmodSync(spool, 0o500);
    cleanups.push(() => chmodSync(spool, 0o700));
    const ug = makeClient({ serverUrl: server.url, spoolDir: spool });
    await expect(ug.start()).rejects.toBeInstanceOf(SpoolUnavailable);
  });

  it('rejects a spool that exceeds its configured size limit before dispatch', async () => {
    const server = await startServer();
    const spool = tempDir();
    const ug = makeClient({ serverUrl: server.url, spoolDir: spool, limit: 1024 });
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await expect(reservation.open()).rejects.toBeInstanceOf(SpoolUnavailable);
    expect(server.admissions).toHaveLength(0);
  });

  it('skips a corrupt orphaned spool file without blocking recovery', async () => {
    const server = await startServer();
    const spool = tempDir();
    writeFileSync(join(spool, 'corrupt.spool.sqlite3'), 'not a sqlite database');
    const ug = makeClient({ serverUrl: server.url, spoolDir: spool });
    await ug.start();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    await reservation.settle(usage);
    expect(await ug.flush(3000)).toBe(true);
    expect(server.ingestBatches.flat().length).toBeGreaterThan(0);
  });

  it('rejects serverless default durability and strict ephemeral configurations', () => {
    const previous = process.env['VERCEL'];
    process.env['VERCEL'] = '1';
    cleanups.push(() => {
      if (previous === undefined) delete process.env['VERCEL'];
      else process.env['VERCEL'] = previous;
    });
    const spool = tempDir();
    expect(
      () => new UsageGateClient({ serverUrl: 'http://x', apiKey: 'k', spoolDir: spool }),
    ).toThrow(ConfigurationError);
    expect(
      () =>
        new UsageGateClient({
          serverUrl: 'http://x',
          apiKey: 'k',
          spoolDir: spool,
          durability: 'ephemeral',
          strict: true,
        }),
    ).toThrow(ConfigurationError);
  });

  it('requires an explicit spool directory', () => {
    expect(
      () =>
        new UsageGateClient({
          serverUrl: 'http://x',
          apiKey: 'k',
          spoolDir: '',
        }),
    ).toThrow(ConfigurationError);
  });

  it('honours an explicit ephemeral opt-in in a serverless environment', async () => {
    const server = await startServer({ control: { policy: 'fail_open' } });
    const spool = tempDir();
    const previous = process.env['VERCEL'];
    process.env['VERCEL'] = '1';
    cleanups.push(() => {
      if (previous === undefined) delete process.env['VERCEL'];
      else process.env['VERCEL'] = previous;
    });
    const warned = once(process, 'warning');
    const ug = makeClient({
      serverUrl: server.url,
      spoolDir: spool,
      durability: 'ephemeral',
      failOpen: true,
    });
    const [warning] = (await warned) as [Error];
    expect(warning.message).toMatch(/fail_open/);
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    await reservation.settle(usage);
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
  });

  it('commits with full synchronization, read back from SQLite', async () => {
    const server = await startServer();
    const ug = makeClient({ serverUrl: server.url, spoolDir: tempDir() });
    expect(await ug.runtime.durabilitySettings()).toEqual({
      journalMode: 'wal',
      synchronous: 2, // FULL
      fullfsync: 1,
      checkpointFullfsync: 1,
      lockingMode: 'exclusive',
    });
  });

  it('recognises memory filesystems, which cannot hold a durable intent', () => {
    const mounts = [
      '1 0 8:1 / / rw - ext4 /dev/sda1 rw',
      '2 1 0:5 / /scratch rw shared:1 - tmpfs tmpfs rw',
      '3 2 8:2 / /scratch/disk rw - xfs /dev/sdb rw',
    ].join('\n');
    expect(volatileFilesystem('/scratch/spool', mounts)).toBe('tmpfs');
    expect(volatileFilesystem('/scratch/disk/spool', mounts)).toBeNull();
    expect(volatileFilesystem('/scratchpad', mounts)).toBeNull();
  });

  it('enforces bounded concurrent processes without stealing a live owner spool', async () => {
    const server = await startServer();
    const spool = tempDir();
    const first = makeClient({ serverUrl: server.url, spoolDir: spool, ship: false });
    await first.start();
    const second = makeClient({ serverUrl: server.url, spoolDir: spool, ship: false });
    await second.start();
    const ids = [first.runtime.instanceId, second.runtime.instanceId];
    expect(new Set(ids).size).toBe(2);
    expect(readdirSync(spool).filter((name) => name.endsWith('.spool.sqlite3')).length).toBeGreaterThanOrEqual(2);
  });

  it('returns the open lease of a crashed process, with its debits', async () => {
    const server = await startServer();
    const spool = tempDir();
    const info = await crash({ serverUrl: server.url, spoolDir: spool, mode: 'leased' });
    expect(server.ingestBatches).toHaveLength(0);
    const survivor = makeClient({ serverUrl: server.url, spoolDir: spool });
    await survivor.start();
    expect(await survivor.flush(5000)).toBe(true);
    const facts = server.ingestBatches.flat();
    // Two debits, one of them with an outcome. The claim that never dispatched left no trace.
    expect(facts.map((fact) => fact['kind'])).toEqual([
      'lease_debit',
      'attempt_intent',
      'attempt_finished',
      'reservation_settled',
      'lease_debit',
      'attempt_intent',
      'lease_returned',
    ]);
    const returned = facts.at(-1)!;
    expect(returned).toMatchObject({
      instance_id: info['instanceId'],
      reservation_id: facts[0]!['lease_id'],
      lease_seq: 2,
    });
    const grant = server.control.calls.find((call) => call.path === '/v1/client-leases')!.body;
    const digest = createHash('sha256').update(Buffer.from(String(returned['return_key']), 'hex'));
    expect(digest.digest('hex')).toBe(grant['verifier']);
    await survivor.close(2000);
    expect(readdirSync(spool)).toEqual([]);
  });

  it('adopts a spool written before client leases existed', async () => {
    const server = await startServer();
    const spool = tempDir();
    const rid = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f';
    const old = new DatabaseSync(join(spool, 'old.spool.sqlite3'));
    old.exec(`PRAGMA journal_mode=WAL;
      CREATE TABLE state(instance TEXT PRIMARY KEY, high INTEGER, ack INTEGER);
      CREATE TABLE queue(seq INTEGER PRIMARY KEY, body BLOB NOT NULL);
      CREATE TABLE waiting(rid TEXT PRIMARY KEY);
      CREATE TABLE dispatched(rid TEXT PRIMARY KEY);
      INSERT INTO state VALUES ('0123456789abcdef0123456789abcdef', 3, 3);
      INSERT INTO waiting VALUES ('${rid}');`);
    old.close();
    const ug = makeClient({ serverUrl: server.url, spoolDir: spool });
    await ug.start();
    expect(await ug.flush(5000)).toBe(true);
    const facts = server.ingestBatches.flat();
    expect(facts).toHaveLength(1);
    expect(facts[0]).toMatchObject({
      kind: 'reservation_released',
      reservation_id: rid,
      local_seq: 4,
      evidence: { highest_local_seq: 4 },
    });
    await ug.close(2000);
    expect(readdirSync(spool)).toEqual([]);
  });

  it('keeps the file of a cleanly closed process while a lease is open', async () => {
    const server = await startServer();
    const spool = tempDir();
    const first = makeClient({ serverUrl: server.url, spoolDir: spool });
    await first.start();
    const lease = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f';
    await first.runtime.openLease(lease, 'ab'.repeat(32));
    await first.close(2000);
    expect(readdirSync(spool).filter((name) => name.endsWith('.spool.sqlite3'))).toHaveLength(1);
    const second = makeClient({ serverUrl: server.url, spoolDir: spool });
    await second.start();
    expect(await second.flush(5000)).toBe(true);
    expect(server.ingestBatches.flat()).toMatchObject([
      { kind: 'lease_returned', reservation_id: lease, lease_seq: 0, return_key: 'ab'.repeat(32) },
    ]);
  });

  it('checks and numbers a debit again in the transaction that dispatches', async () => {
    const server = await startServer();
    const ug = makeClient({ serverUrl: server.url, spoolDir: tempDir() });
    const instanceId = await ug.start();
    const lease = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f';
    const debit = (boundNano: bigint): Fact =>
      new Fact({
        kind: 'lease_debit',
        reservationId: newUuidV7(),
        instanceId,
        localSeq: 1,
        sequence: 1,
        occurredAt: new Date(),
        tags: {},
        leaseId: lease,
        leaseSeq: 1,
        call: {
          logicalCallId: newUuidV7(),
          boundNano,
          boundQuality: 'verified',
          provider: 'openai',
          api: 'chat.completions',
          model: 'gpt-4o-mini',
          leaseSeconds: 600,
        },
      });
    const amount = 2n ** 53n + 1n;
    await ug.runtime.openLease(lease, 'ab'.repeat(32));
    await expect(ug.runtime.append([debit(1n)])).rejects.toBeInstanceOf(LeaseUnavailableError);
    await ug.runtime.activateLease(lease, amount);
    await ug.runtime.append([debit(amount - 1n)]);
    await expect(ug.runtime.append([debit(2n)])).rejects.toBeInstanceOf(LeaseUnavailableError);
    await ug.runtime.append([debit(1n)]);
    await expect(ug.runtime.append([debit(1n)])).rejects.toBeInstanceOf(LeaseUnavailableError);
    await ug.runtime.returnLease(lease);
    await ug.runtime.returnLease(lease);
    expect(await ug.flush(5000)).toBe(true);
    const facts = server.ingestBatches.flat();
    expect(facts.map((fact) => [fact['kind'], fact['lease_seq'], fact['local_seq']])).toEqual([
      ['lease_debit', 1, 1],
      ['lease_debit', 2, 2],
      ['lease_returned', 2, 3],
    ]);
    expect((facts[0]!['call'] as Record<string, unknown>)['bound_nano']).toBe(2n ** 53n);
  });
});
