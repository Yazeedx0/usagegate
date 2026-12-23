import {
  existsSync,
  mkdirSync,
  openSync,
  closeSync,
  readFileSync,
  readdirSync,
  statSync,
  unlinkSync,
  writeSync,
} from 'node:fs';
import { hostname } from 'node:os';
import { join } from 'node:path';
import type { DatabaseSync as NodeDatabaseSync } from 'node:sqlite';
import { randomUUID } from 'node:crypto';
import { parentPort } from 'node:worker_threads';

import { Fact, canonicalJson, type FactInit } from '../contracts.js';
import { LeaseUnavailableError, type DurabilitySettings } from './protocol.js';

type DatabaseSync = NodeDatabaseSync;

const sqliteModule = (process as unknown as {
  getBuiltinModule(id: string): { DatabaseSync: new (path: string) => NodeDatabaseSync };
}).getBuiltinModule('node:sqlite');
if (sqliteModule === undefined || typeof sqliteModule.DatabaseSync !== 'function') {
  throw new Error('node:sqlite is unavailable; Node.js >= 22.13.0 is required');
}
const SqliteDatabase = sqliteModule.DatabaseSync;

interface RequestMessage {
  readonly id: number;
  readonly cmd: string;
  readonly [key: string]: unknown;
}

interface SpoolHandle {
  readonly path: string;
  readonly lockPath: string;
  readonly lockFd: number;
  readonly db: DatabaseSync;
  instanceId: string;
  readonly adopted: boolean;
  closed: boolean;
  retired: boolean;
}

const MAX_BATCH = 1000;
const MAX_BYTES = 1 << 20;
const LOCK_WAIT_RETRIES = 3;
const DISPATCHING = new Set(['attempt_intent', 'lease_debit', 'unenforced_call']);

const hosts = new Map<string, SpoolHandle>(); // keyed by instanceId
let own: SpoolHandle | null = null;
let ownLimit = 1 << 30;

function pidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    const code = (error as { code?: string }).code;
    return code === 'EPERM';
  }
}

/** Written before this process existed: a restarted container reuses both hostname and pid. */
function fromEarlierProcess(lockPath: string, pid: number): boolean {
  const startedMs = Date.now() - process.uptime() * 1000;
  return pid === process.pid && statSync(lockPath).mtimeMs < startedMs - 1000;
}

function acquireLock(path: string): number | null {
  const lockPath = `${path}.lock`;
  for (let attempt = 0; attempt < LOCK_WAIT_RETRIES; attempt += 1) {
    try {
      const fd = openSync(lockPath, 'wx', 0o600);
      writeSync(fd, JSON.stringify({ pid: process.pid, host: hostname(), path }));
      return fd;
    } catch (error) {
      const code = (error as { code?: string }).code;
      if (code !== 'EEXIST') throw error;
      try {
        const raw = readFileSync(lockPath, 'utf8');
        const parsed = JSON.parse(raw) as { pid?: number; host?: string };
        const sameHost = parsed.host === undefined || parsed.host === hostname();
        if (
          sameHost &&
          parsed.pid !== undefined &&
          pidAlive(parsed.pid) &&
          !fromEarlierProcess(lockPath, parsed.pid)
        ) {
          // Live owner (including another worker thread in this process): never steal.
          return null;
        }
        if (!sameHost && parsed.pid !== undefined && parsed.pid > 0) {
          // Cannot verify liveness across hosts; conservatively treat as owned.
          return null;
        }
      } catch {
        // An unreadable/empty lock (for example another SDK's file lock): never steal it.
        return null;
      }
      try {
        unlinkSync(lockPath);
      } catch {
        return null;
      }
    }
  }
  return null;
}

function releaseLock(lockPath: string, fd: number): void {
  try {
    closeSync(fd);
  } catch {
    // already closed
  }
  try {
    if (existsSync(lockPath)) unlinkSync(lockPath);
  } catch {
    // best effort
  }
}

function integrityOk(db: DatabaseSync): boolean {
  const rows = db.prepare('PRAGMA integrity_check').all() as Array<Record<string, unknown>>;
  if (rows.length !== 1) return false;
  const values = Object.values(rows[0] ?? {});
  return values.length === 1 && values[0] === 'ok';
}

function pragma(db: DatabaseSync, name: string): unknown {
  return Object.values(db.prepare(`PRAGMA ${name}`).get() ?? {})[0];
}

function durabilitySettings(db: DatabaseSync): DurabilitySettings {
  return {
    journalMode: String(pragma(db, 'journal_mode')),
    synchronous: Number(pragma(db, 'synchronous')),
    fullfsync: Number(pragma(db, 'fullfsync')),
    checkpointFullfsync: Number(pragma(db, 'checkpoint_fullfsync')),
    lockingMode: String(pragma(db, 'locking_mode')),
  };
}

function openDatabase(path: string, adopt: boolean): DatabaseSync {
  const db = new SqliteDatabase(path);
  try {
    return prepareDatabase(db, adopt);
  } catch (error) {
    db.close();
    throw error;
  }
}

function prepareDatabase(db: DatabaseSync, adopt: boolean): DatabaseSync {
  // The Python SDK locks spools with flock(), which Node.js cannot take: without a lock that
  // SQLite itself holds, a Python process in the same directory would adopt a live spool.
  db.exec('PRAGMA locking_mode=EXCLUSIVE');
  const journal = db.prepare('PRAGMA journal_mode=WAL').get() as Record<string, unknown> | undefined;
  const modeValue = journal ? Object.values(journal)[0] : undefined;
  if (String(modeValue).toLowerCase() !== 'wal') {
    throw new Error('SQLite WAL unavailable');
  }
  db.exec('PRAGMA synchronous=FULL');
  // Apple platforms: fsync() does not flush the drive cache. SQLite ignores these elsewhere.
  db.exec('PRAGMA fullfsync=ON');
  db.exec('PRAGMA checkpoint_fullfsync=ON');
  const effective = durabilitySettings(db);
  if (effective.synchronous !== 2 || !effective.fullfsync || !effective.checkpointFullfsync) {
    throw new Error(`SQLite durability settings were not applied: ${JSON.stringify(effective)}`);
  }
  // Also on adoption: a spool written before client leases existed has no such table. The row
  // of an open lease is what allows a debit, and what an adopter returns after a crash.
  db.exec(
    'CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, return_key TEXT NOT NULL, ' +
      'amount INTEGER NOT NULL, used INTEGER NOT NULL, seq INTEGER NOT NULL)',
  );
  if (!adopt) {
    db.exec(`
      CREATE TABLE state(instance TEXT PRIMARY KEY, high INTEGER, ack INTEGER);
      CREATE TABLE queue(seq INTEGER PRIMARY KEY, body BLOB NOT NULL);
      CREATE TABLE waiting(rid TEXT PRIMARY KEY);
      CREATE TABLE dispatched(rid TEXT PRIMARY KEY);
    `);
    const instance = randomUUID().replace(/-/g, '');
    db.exec(`INSERT INTO state VALUES ('${instance}', 0, 0)`);
  }
  const state = db.prepare('SELECT instance, high, ack FROM state').get() as {
    instance: string;
    high: number;
    ack: number;
  };
  if (state === undefined) {
    throw new Error('spool state missing');
  }
  if (!integrityOk(db)) {
    throw new Error('damaged spool');
  }
  const counts = db
    .prepare('SELECT count(*) AS count, min(seq) AS low, max(seq) AS top FROM queue')
    .get() as { count: number; low: number | null; top: number | null };
  if (
    state.ack < 0 ||
    counts.count !== state.high - state.ack ||
    (counts.count > 0 && (counts.low !== state.ack + 1 || counts.top !== state.high))
  ) {
    throw new Error('spool sequence gap');
  }
  return db;
}

function transaction<T>(db: DatabaseSync, fn: () => T): T {
  db.exec('BEGIN IMMEDIATE');
  try {
    const result = fn();
    db.exec('COMMIT');
    return result;
  } catch (error) {
    try {
      db.exec('ROLLBACK');
    } catch {
      // ignore rollback failure
    }
    throw error;
  }
}

function capacity(db: DatabaseSync, limit: number): void {
  const page = (db.prepare('PRAGMA page_size').get() as { page_size: number }).page_size;
  const used = (db.prepare('PRAGMA page_count').get() as { page_count: number }).page_count;
  const free = (db.prepare('PRAGMA freelist_count').get() as { freelist_count: number }).freelist_count;
  if ((used - free) * page >= limit) {
    throw new Error('spool full');
  }
}

/** Number a debit and take its bound from the lease, in the caller's transaction. */
function debited(db: DatabaseSync, payload: Record<string, unknown>): Record<string, unknown> {
  const lease = String(payload['lease_id']);
  const bound = (payload['call'] as Record<string, unknown> | undefined)?.['bound_nano'];
  if (typeof bound !== 'bigint' || bound < 1n) throw new Error('not a lease debit');
  const updated = db
    .prepare('UPDATE leases SET used = used + ?, seq = seq + 1 WHERE id = ? AND used + ? <= amount')
    .run(bound, lease, bound);
  if (Number(updated.changes) !== 1) {
    throw new LeaseUnavailableError(`client lease ${lease} cannot cover the debit`);
  }
  const { seq } = db.prepare('SELECT seq FROM leases WHERE id = ?').get(lease) as { seq: number };
  return { ...payload, lease_seq: seq };
}

function returnLease(handle: SpoolHandle, lease: string): void {
  const db = handle.db;
  const row = db.prepare('SELECT return_key, seq FROM leases WHERE id = ?').get(lease) as
    | { return_key: string; seq: number }
    | undefined;
  if (row === undefined) return;
  db.prepare('DELETE FROM leases WHERE id = ?').run(lease);
  insertFact(handle, {
    kind: 'lease_returned',
    reservationId: lease,
    leaseSeq: row.seq,
    returnKey: row.return_key,
  });
}

/** A fact that the spool states itself, not on behalf of a call. */
function insertFact(
  handle: SpoolHandle,
  fields: Pick<FactInit, 'kind' | 'reservationId' | 'evidence' | 'leaseSeq' | 'returnKey'>,
): void {
  const fact = new Fact({
    ...fields,
    instanceId: handle.instanceId,
    localSeq: 1,
    sequence: 1,
    occurredAt: new Date(),
  });
  insertPayload(handle, fact.toJsonDict());
}

function insertPayload(handle: SpoolHandle, fields: Record<string, unknown>): number {
  const db = handle.db;
  const payload = fields['kind'] === 'lease_debit' ? debited(db, fields) : fields;
  const row = db.prepare('SELECT high + 1 AS next FROM state').get() as { next: number };
  const seq = row.next;
  const body = { ...payload, instance_id: handle.instanceId, local_seq: seq };
  const encoded = Buffer.from(canonicalJson(body), 'utf8');
  if (encoded.length > MAX_BYTES - 2) {
    throw new Error('fact exceeds transport size');
  }
  db.prepare('INSERT INTO queue(seq, body) VALUES (?, ?)').run(seq, encoded);
  db.prepare('UPDATE state SET high = ?').run(seq);
  const kind = String(payload['kind'] ?? '');
  const rid = String(payload['reservation_id'] ?? '');
  if (kind === 'attempt_intent' || kind === 'attempt_finished') {
    db.prepare('INSERT OR IGNORE INTO dispatched(rid) VALUES (?)').run(rid);
  } else if (kind === 'reservation_settled') {
    db.prepare('DELETE FROM dispatched WHERE rid = ?').run(rid);
  }
  db.prepare('DELETE FROM waiting WHERE rid = ?').run(rid);
  return seq;
}

/** No process will dispatch from this file again: prove what was not sent, return its leases. */
function recover(handle: SpoolHandle): void {
  const db = handle.db;
  transaction(db, () => {
    const rows = db.prepare('SELECT rid FROM waiting').all() as Array<{ rid: string }>;
    const { high } = db.prepare('SELECT high FROM state').get() as { high: number };
    for (const { rid } of rows) {
      insertFact(handle, {
        kind: 'reservation_released',
        reservationId: rid,
        evidence: {
          spoolInstanceId: handle.instanceId,
          highestLocalSeq: high + rows.length,
          integrityOk: true,
          gapFree: true,
        },
      });
    }
    const leases = db.prepare('SELECT id FROM leases').all() as Array<{ id: string }>;
    for (const { id } of leases) returnLease(handle, id);
  });
}

function openSpoolFile(path: string, adopt: boolean): SpoolHandle | null {
  const lockFd = acquireLock(path);
  if (lockFd === null) return null;
  let db: DatabaseSync | null = null;
  try {
    if (adopt && !existsSync(path)) {
      releaseLock(`${path}.lock`, lockFd);
      return null;
    }
    if (!adopt) {
      const fd = openSync(path, 'wx', 0o600);
      closeSync(fd);
    }
    db = openDatabase(path, adopt);
    const state = db.prepare('SELECT instance FROM state').get() as { instance: string };
    const handle: SpoolHandle = {
      path,
      lockPath: `${path}.lock`,
      lockFd,
      db,
      instanceId: state.instance,
      adopted: adopt,
      closed: false,
      retired: false,
    };
    if (adopt) recover(handle);
    return handle;
  } catch (error) {
    db?.close();
    releaseLock(`${path}.lock`, lockFd);
    throw error;
  }
}

function retireHandle(handle: SpoolHandle): boolean {
  if (handle.closed) return false;
  const db = handle.db;
  const pending = (db.prepare('SELECT count(*) AS count FROM queue').get() as { count: number }).count;
  let openCalls = 0;
  if (!handle.adopted) {
    const waiting = (db.prepare('SELECT count(*) AS count FROM waiting').get() as { count: number }).count;
    const dispatched = (db.prepare('SELECT count(*) AS count FROM dispatched').get() as { count: number }).count;
    const leases = (db.prepare('SELECT count(*) AS count FROM leases').get() as { count: number }).count;
    openCalls = waiting + dispatched + leases;
  }
  if (pending > 0 || openCalls > 0) return false;
  try {
    db.close();
  } catch {
    // ignore
  }
  for (const suffix of ['', '-wal', '-shm', '.lock']) {
    try {
      if (existsSync(handle.path + suffix)) unlinkSync(handle.path + suffix);
    } catch {
      // best effort under our held lock
    }
  }
  try {
    closeSync(handle.lockFd);
  } catch {
    // ignore
  }
  handle.closed = true;
  handle.retired = true;
  hosts.delete(handle.instanceId);
  return true;
}

function closeHandle(handle: SpoolHandle): void {
  if (handle.closed) return;
  try {
    handle.db.close();
  } catch {
    // ignore
  }
  releaseLock(handle.lockPath, handle.lockFd);
  handle.closed = true;
  hosts.delete(handle.instanceId);
}

function startOwn(directory: string, limit: number): { instanceId: string; adopted: string[] } {
  if (own !== null && !own.closed) {
    return { instanceId: own.instanceId, adopted: [...hosts.keys()].filter((id) => id !== own?.instanceId) };
  }
  try {
    mkdirSync(directory, { recursive: true, mode: 0o700 });
  } catch (error) {
    throw new Error(`cannot create spool directory ${directory}: ${String(error)}`);
  }
  const path = join(directory, `${randomUUID().replace(/-/g, '')}.spool.sqlite3`);
  const handle = openSpoolFile(path, false);
  if (handle === null) {
    throw new Error('cannot acquire own spool lock');
  }
  own = handle;
  ownLimit = limit;
  hosts.set(handle.instanceId, handle);
  const adopted: string[] = [];
  // Adopt orphaned spools (owned by dead processes or left by this process before crash).
  let entries: string[] = [];
  try {
    entries = readdirSync(directory);
  } catch {
    entries = [];
  }
  for (const name of entries) {
    if (!name.endsWith('.spool.sqlite3')) continue;
    const candidatePath = join(directory, name);
    if (candidatePath === handle.path) continue;
    let adoptedHandle: SpoolHandle | null = null;
    try {
      adoptedHandle = openSpoolFile(candidatePath, true);
    } catch {
      continue; // corrupt or unreadable spool: skip without blocking recovery
    }
    if (adoptedHandle === null) continue;
    const pending = (adoptedHandle.db.prepare('SELECT count(*) AS count FROM queue').get() as { count: number }).count;
    if (pending === 0) {
      if (!retireHandle(adoptedHandle)) closeHandle(adoptedHandle);
      continue;
    }
    hosts.set(adoptedHandle.instanceId, adoptedHandle);
    adopted.push(adoptedHandle.instanceId);
  }
  return { instanceId: handle.instanceId, adopted };
}

function ensureOwn(): SpoolHandle {
  if (own === null || own.closed) throw new Error('spool is not open');
  return own;
}

function nextBatch(): { instanceId: string; end: number; body: Uint8Array } | null {
  // Own spool first, then adopted spools in insertion order.
  const ordered: SpoolHandle[] = [];
  if (own !== null && !own.closed) ordered.push(own);
  for (const handle of hosts.values()) {
    if (handle !== own && !handle.closed) ordered.push(handle);
  }
  for (const handle of ordered) {
    let rows: Array<{ seq: number; body: Uint8Array }> = [];
    let end = 0;
    let size = 2;
    try {
      const candidates = handle.db
        .prepare('SELECT seq, body FROM queue ORDER BY seq LIMIT ?')
        .all(MAX_BATCH) as Array<{ seq: number; body: Uint8Array }>;
      for (const row of candidates) {
        const length = row.body.byteLength;
        if (size + length > MAX_BYTES) break;
        rows.push(row);
        end = row.seq;
        size += length + 1;
      }
    } catch {
      continue;
    }
    if (rows.length === 0) {
      if (handle.adopted) {
        if (!retireHandle(handle)) closeHandle(handle);
      }
      continue;
    }
    const parts: Uint8Array[] = [];
    for (let i = 0; i < rows.length; i += 1) {
      const row = rows[i]!;
      parts.push(row.body, Buffer.from(i + 1 === rows.length ? '' : ','));
    }
    const body = Buffer.concat([Buffer.from('['), ...parts, Buffer.from(']')]);
    return { instanceId: handle.instanceId, end, body: new Uint8Array(body) };
  }
  return null;
}

function acknowledge(instanceId: string, end: number): void {
  const handle = hosts.get(instanceId);
  if (handle === undefined || handle.closed) {
    throw new Error('unknown spool acknowledgement');
  }
  const db = handle.db;
  transaction(db, () => {
    const row = db.prepare('SELECT 1 AS found FROM queue WHERE seq = ?').get(end);
    if (row === undefined) {
      throw new Error('unknown acknowledgement');
    }
    db.prepare('DELETE FROM queue WHERE seq <= ?').run(end);
    db.prepare('UPDATE state SET ack = ?').run(end);
  });
  if (handle.adopted) {
    const pending = (db.prepare('SELECT count(*) AS count FROM queue').get() as { count: number }).count;
    if (pending === 0) {
      if (!retireHandle(handle)) closeHandle(handle);
    }
  }
}

function hasPending(): boolean {
  const handles: SpoolHandle[] = [];
  if (own !== null && !own.closed) handles.push(own);
  for (const handle of hosts.values()) {
    if (handle !== own && !handle.closed) handles.push(handle);
  }
  for (const handle of handles) {
    try {
      const count = (handle.db.prepare('SELECT count(*) AS count FROM queue').get() as { count: number }).count;
      if (count > 0) return true;
    } catch {
      // ignore closed/retired handle
    }
  }
  return false;
}

function closeAll(ship: boolean): { retired: boolean; pending: boolean } {
  let retired = false;
  const currentOwn = own;
  if (currentOwn !== null && !currentOwn.closed) {
    if (ship) {
      retired = retireHandle(currentOwn);
    }
    if (!retired) {
      closeHandle(currentOwn);
    }
  }
  own = null;
  for (const handle of [...hosts.values()]) {
    if (!handle.closed) {
      const pending = (handle.db.prepare('SELECT count(*) AS count FROM queue').get() as { count: number }).count;
      if (ship && pending === 0 && retireHandle(handle)) continue;
      closeHandle(handle);
    }
  }
  hosts.clear();
  return { retired, pending: false };
}

function wrapError(error: unknown): { name: string; message: string; code?: string } {
  if (error instanceof Error) {
    const code = (error as { code?: string }).code;
    return { name: error.name, message: error.message, ...(code ? { code } : {}) };
  }
  return { name: 'Error', message: String(error) };
}

function handleMessage(message: RequestMessage): unknown {
  switch (message.cmd) {
    case 'start': {
      const directory = String(message['directory'] ?? '');
      const limit = Number(message['limit'] ?? 1 << 30);
      if (!directory) throw new Error('spool directory is required');
      if (!Number.isInteger(limit) || limit < 1024) throw new Error('spool limit must be an integer >= 1024');
      const result = startOwn(directory, limit);
      return result;
    }
    case 'track': {
      const handle = ensureOwn();
      const rid = String(message['rid'] ?? '');
      transaction(handle.db, () => {
        capacity(handle.db, ownLimit);
        const exists = handle.db.prepare('SELECT 1 AS found FROM dispatched WHERE rid = ?').get(rid);
        if (exists !== undefined) throw new Error('dispatch already recorded');
        handle.db.prepare('INSERT INTO waiting(rid) VALUES (?)').run(rid);
      });
      return null;
    }
    case 'append': {
      const handle = ensureOwn();
      const facts = message['facts'];
      if (!Array.isArray(facts)) throw new Error('facts must be an array');
      transaction(handle.db, () => {
        for (const item of facts) {
          const payload = item as Record<string, unknown>;
          const kind = String(payload['kind'] ?? '');
          if (DISPATCHING.has(kind)) {
            capacity(handle.db, ownLimit);
          }
          insertPayload(handle, payload);
          if (kind === 'attempt_intent') {
            capacity(handle.db, ownLimit);
          }
        }
      });
      return null;
    }
    case 'openLease': {
      // Before the request, so that a crash at any later point returns the lease.
      const handle = ensureOwn();
      transaction(handle.db, () => {
        capacity(handle.db, ownLimit);
        handle.db
          .prepare('INSERT INTO leases VALUES (?, ?, 0, 0, 0)')
          .run(String(message['lease']), String(message['returnKey']));
      });
      return null;
    }
    case 'activateLease': {
      // Until its amount is recorded the lease cannot be debited.
      const { db } = ensureOwn();
      const amount = message['amount'];
      if (typeof amount !== 'bigint' || amount < 1n) throw new Error('lease amount must be a positive bigint');
      transaction(db, () => {
        db.prepare('UPDATE leases SET amount = ? WHERE id = ?').run(amount, String(message['lease']));
      });
      return null;
    }
    case 'returnLease': {
      const handle = ensureOwn();
      transaction(handle.db, () => returnLease(handle, String(message['lease'])));
      return null;
    }
    case 'durability':
      return durabilitySettings(ensureOwn().db);
    case 'nextBatch':
      return nextBatch();
    case 'acknowledge':
      acknowledge(String(message['instanceId'] ?? ''), Number(message['end'] ?? 0));
      return null;
    case 'hasPending':
      return hasPending();
    case 'close':
      return closeAll(Boolean(message['ship'] ?? true));
    case 'instanceId':
      return ensureOwn().instanceId;
    default:
      throw new Error(`unknown spool command ${String(message.cmd)}`);
  }
}

if (parentPort === null) {
  throw new Error('spool worker must be started as a worker thread');
}
const port = parentPort;
port.on('message', (raw: unknown) => {
  const message = raw as RequestMessage;
  if (message === null || typeof message !== 'object' || typeof message.id !== 'number') return;
  try {
    const result = handleMessage(message);
    port.postMessage({ id: message.id, ok: true, result });
  } catch (error) {
    port.postMessage({ id: message.id, ok: false, error: wrapError(error) });
  }
});
