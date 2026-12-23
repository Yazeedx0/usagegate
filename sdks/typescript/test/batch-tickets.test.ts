import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterEach, describe, expect, it } from 'vitest';

import { TicketStore, decodeTicket, digest, encodeTicket } from '../src/batch-tickets.js';
import { UsageError } from '../src/index.js';
import { PYTHON_TICKET } from './helpers/python-ticket.js';

const ID = '019b4a1c-7e2a-7c3e-9d41-5a6b7c8d9e0f';
const directories: string[] = [];

afterEach(() => {
  for (const directory of directories.splice(0)) rmSync(directory, { recursive: true, force: true });
});

function spool(): string {
  const directory = mkdtempSync(join(tmpdir(), 'ug-tickets-'));
  directories.push(directory);
  return directory;
}

describe('batch tickets shared with the Python SDK', () => {
  it('parses a ticket that Python wrote', () => {
    const ticket = decodeTicket(ID, JSON.parse(PYTHON_TICKET));
    expect(ticket).toEqual({
      id: ID,
      provider: 'openai',
      api: 'chat.completions',
      tags: { team: 'search', customer: 'c-1' },
      leaseSeconds: 3600,
      submittedAt: '2026-12-22T09:41:07.123456+00:00',
      requested: [{ service_tier: 'default' }, {}],
      groups: [
        {
          reservationId: '019b4a1c-7e2b-7a10-8b52-1c2d3e4f5a6b',
          model: 'gpt-4o-mini',
          deadline: '2026-12-22T09:51:07.654321+00:00',
          items: [
            ['ca978112ca1bbdcafac231b39a23dc4d', '019b4a1c-7e2b-7b21-9c63-2d3e4f5a6b7c', 0],
            ['3e23e8160039594a33894f6564e1b134', '019b4a1c-7e2b-7c32-8d74-3e4f5a6b7c8d', 1],
          ],
        },
      ],
      providerBatchId: 'batch_py_1',
    });
    expect(Date.parse(ticket.submittedAt)).toBe(Date.UTC(2026, 11, 22, 9, 41, 7, 123));
  });

  it('writes the same bytes that Python writes', () => {
    expect(encodeTicket(decodeTicket(ID, JSON.parse(PYTHON_TICKET)))).toBe(PYTHON_TICKET);
  });

  it('keeps null fields as Python does', () => {
    const raw = JSON.parse(PYTHON_TICKET) as Record<string, unknown>;
    raw['provider_batch_id'] = null;
    (raw['groups'] as Array<Record<string, unknown>>)[0]!['deadline'] = null;
    const ticket = decodeTicket(ID, raw);
    expect(ticket.providerBatchId).toBeNull();
    expect(JSON.parse(encodeTicket(ticket))).toEqual(raw);
  });

  it('uses the first 32 hex characters of the SHA-256 of a custom id', () => {
    expect(digest('a')).toBe('ca978112ca1bbdcafac231b39a23dc4d');
    expect(digest('b')).toBe('3e23e8160039594a33894f6564e1b134');
    expect(digest('café')).toMatch(/^[0-9a-f]{32}$/);
  });

  it('refuses a newer version and damaged tickets', () => {
    const raw = JSON.parse(PYTHON_TICKET) as Record<string, unknown>;
    expect(() => decodeTicket(ID, { ...raw, v: 2 })).toThrow(/newer UsageGate version/);
    expect(() => decodeTicket(ID, { ...raw, groups: 'x' })).toThrow(UsageError);
    expect(() => decodeTicket(ID, { ...raw, submitted_at: 'yesterday' })).toThrow(/damaged/);
    expect(() => decodeTicket(ID, { ...raw, id: '019b4a1c-0000-7c3e-9d41-5a6b7c8d9e0f' })).toThrow(/damaged/);
    const groups = (raw['groups'] as Array<Record<string, unknown>>).map((g) => ({ ...g, items: [['d', 'i', 9]] }));
    expect(() => decodeTicket(ID, { ...raw, groups })).toThrow(/damaged/);
  });
});

describe('the ticket store', () => {
  it('saves atomically with private modes and loads what it saved', async () => {
    const directory = spool();
    const store = new TicketStore(directory);
    const ticket = decodeTicket(ID, JSON.parse(PYTHON_TICKET));
    await store.save(ticket);
    expect(statSync(store.directory).mode & 0o777).toBe(0o700);
    expect(statSync(join(store.directory, `${ID}.json`)).mode & 0o777).toBe(0o600);
    expect(readdirSync(store.directory)).toEqual([`${ID}.json`]);
    expect(readFileSync(join(store.directory, `${ID}.json`), 'utf8')).toBe(PYTHON_TICKET);
    expect(await store.load(ID)).toEqual(ticket);
    expect(await store.openIds()).toEqual([ID]);
    await store.remove(ID);
    await store.remove(ID);
    expect(await store.openIds()).toEqual([]);
    await expect(store.load(ID)).rejects.toThrow(/no open batch/);
  });

  it('has no open batches before anything was saved, and refuses ids that are no UUID', async () => {
    const store = new TicketStore(spool());
    expect(await store.openIds()).toEqual([]);
    await expect(store.load('../../etc/passwd')).rejects.toThrow(UsageError);
  });

  it('lists open batches oldest first', async () => {
    const store = new TicketStore(spool());
    const later = '019b4a1c-8e2a-7c3e-9d41-5a6b7c8d9e0f';
    for (const id of [later, ID]) {
      await store.save({ ...decodeTicket(ID, JSON.parse(PYTHON_TICKET)), id });
    }
    expect(await store.openIds()).toEqual([ID, later]);
  });
});
