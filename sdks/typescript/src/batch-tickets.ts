import { createHash } from 'node:crypto';
import { mkdir, open, readFile, readdir, rename, rm } from 'node:fs/promises';
import { join } from 'node:path';

import { SpoolUnavailable, UsageError } from './errors.js';
import { isRecord } from './json.js';
import { isUuid } from './uuid.js';

// The ticket of a batch is a file that any process using the spool directory can settle from,
// whichever SDK wrote it. Its JSON keys and values are those of the Python SDK (version 1).

export const DIRECTORY = 'batches';

/** Tickets keep digests: a custom id is the application's data and may identify someone. */
export function digest(customId: string): string {
  return createHash('sha256').update(customId, 'utf8').digest('hex').slice(0, 32);
}

/** The requests of one reservation. The position in `items` gives the attempt number. */
export interface TicketGroup {
  readonly reservationId: string;
  readonly model: string;
  deadline: string | null;
  /** Per request: digest of the custom id, intent id, index into `Ticket.requested`. */
  readonly items: ReadonlyArray<readonly [digest: string, intentId: string, requested: number]>;
}

export interface Ticket {
  readonly id: string;
  readonly provider: string;
  readonly api: string;
  readonly tags: Readonly<Record<string, string>>;
  readonly leaseSeconds: number;
  /** ISO 8601 with offset, as written by whichever SDK submitted the batch. */
  readonly submittedAt: string;
  readonly requested: ReadonlyArray<Readonly<Record<string, string>>>;
  readonly groups: TicketGroup[];
  providerBatchId: string | null;
}

export function encodeTicket(ticket: Ticket): string {
  return JSON.stringify({
    id: ticket.id,
    provider: ticket.provider,
    api: ticket.api,
    tags: ticket.tags,
    lease_seconds: ticket.leaseSeconds,
    submitted_at: ticket.submittedAt,
    requested: ticket.requested,
    groups: ticket.groups.map((group) => ({
      reservation_id: group.reservationId,
      model: group.model,
      deadline: group.deadline,
      items: group.items,
    })),
    provider_batch_id: ticket.providerBatchId,
    v: 1,
  });
}

function damaged(id: string, what: string): UsageError {
  return new UsageError(`batch ${id}: the ticket is damaged (${what})`);
}

function stringOf(id: string, source: Record<string, unknown>, name: string): string {
  const value = source[name];
  if (typeof value !== 'string' || value.length === 0) throw damaged(id, `${name} is not text`);
  return value;
}

function nullableString(id: string, source: Record<string, unknown>, name: string): string | null {
  const value = source[name];
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string') throw damaged(id, `${name} is not text`);
  return value;
}

function stringMap(id: string, value: unknown, name: string): Record<string, string> {
  if (!isRecord(value)) throw damaged(id, `${name} is not a mapping`);
  const result: Record<string, string> = {};
  for (const [key, item] of Object.entries(value)) {
    if (typeof item !== 'string') throw damaged(id, `${name} holds a value that is not text`);
    result[key] = item;
  }
  return result;
}

function timestamp(id: string, value: string, name: string): string {
  if (Number.isNaN(Date.parse(value))) throw damaged(id, `${name} is not a timestamp`);
  return value;
}

export function decodeTicket(id: string, data: unknown): Ticket {
  if (!isRecord(data)) throw damaged(id, 'not an object');
  if (data['v'] !== 1) {
    throw new UsageError(`batch ${id} was written by a newer UsageGate version`);
  }
  const leaseSeconds = data['lease_seconds'];
  if (typeof leaseSeconds !== 'number' || !Number.isInteger(leaseSeconds) || leaseSeconds < 1) {
    throw damaged(id, 'lease_seconds');
  }
  const requested = data['requested'];
  const groups = data['groups'];
  if (!Array.isArray(requested) || !Array.isArray(groups)) throw damaged(id, 'requested or groups');
  const ticket: Ticket = {
    id: stringOf(id, data, 'id'),
    provider: stringOf(id, data, 'provider'),
    api: stringOf(id, data, 'api'),
    tags: stringMap(id, data['tags'], 'tags'),
    leaseSeconds,
    submittedAt: timestamp(id, stringOf(id, data, 'submitted_at'), 'submitted_at'),
    requested: requested.map((entry) => stringMap(id, entry, 'requested')),
    groups: groups.map((raw): TicketGroup => {
      if (!isRecord(raw) || !Array.isArray(raw['items'])) throw damaged(id, 'group');
      const deadline = nullableString(id, raw, 'deadline');
      return {
        reservationId: stringOf(id, raw, 'reservation_id'),
        model: stringOf(id, raw, 'model'),
        deadline: deadline === null ? null : timestamp(id, deadline, 'deadline'),
        items: raw['items'].map((item): [string, string, number] => {
          const [custom, intent, index] = Array.isArray(item) ? item : [];
          if (
            typeof custom !== 'string' ||
            typeof intent !== 'string' ||
            typeof index !== 'number' ||
            requested[index] === undefined
          ) {
            throw damaged(id, 'item');
          }
          return [custom, intent, index];
        }),
      };
    }),
    providerBatchId: nullableString(id, data, 'provider_batch_id'),
  };
  if (ticket.id !== id) throw damaged(id, 'id does not match the file');
  return ticket;
}

async function syncDirectory(directory: string): Promise<void> {
  // Windows cannot open a directory; NTFS journals the rename itself.
  if (process.platform === 'win32') return;
  const handle = await open(directory, 'r');
  try {
    await handle.sync();
  } finally {
    await handle.close();
  }
}

export class TicketStore {
  readonly directory: string;

  constructor(spoolDirectory: string) {
    this.directory = join(spoolDirectory, DIRECTORY);
  }

  private path(ticketId: string): string {
    if (!isUuid(ticketId)) throw new UsageError(`${JSON.stringify(ticketId)} is not a batch id`);
    return join(this.directory, `${ticketId.toLowerCase()}.json`);
  }

  /** Atomic and durable: a crash leaves the old ticket or the new one. */
  async save(ticket: Ticket): Promise<void> {
    const path = this.path(ticket.id);
    const temporary = `${path.slice(0, -'.json'.length)}.tmp`;
    try {
      await mkdir(this.directory, { recursive: true, mode: 0o700 });
      const file = await open(temporary, 'w', 0o600);
      try {
        await file.writeFile(encodeTicket(ticket), 'utf8');
        await file.sync();
      } finally {
        await file.close();
      }
      await rename(temporary, path);
      await syncDirectory(this.directory);
    } catch (error) {
      throw new SpoolUnavailable(
        `cannot save the batch ticket: ${error instanceof Error ? error.message : String(error)}`,
        { cause: error },
      );
    }
  }

  async load(ticketId: string): Promise<Ticket> {
    const path = this.path(ticketId);
    let data: unknown;
    try {
      data = JSON.parse(await readFile(path, 'utf8'));
    } catch (error) {
      const unreadable = (error as NodeJS.ErrnoException).code === 'ENOENT' || error instanceof SyntaxError;
      if (!unreadable) throw error;
      throw new UsageError(`no open batch ${ticketId} in ${this.directory}`, { cause: error });
    }
    return decodeTicket(ticketId.toLowerCase(), data);
  }

  /** Ids of open batches, oldest first (ids are UUIDv7). */
  async openIds(): Promise<string[]> {
    let names: string[];
    try {
      names = await readdir(this.directory);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
      throw error;
    }
    return names
      .filter((name) => name.endsWith('.json'))
      .map((name) => name.slice(0, -'.json'.length))
      .sort();
  }

  async remove(ticketId: string): Promise<void> {
    await rm(this.path(ticketId), { force: true });
  }
}
