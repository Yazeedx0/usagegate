import { randomBytes } from 'node:crypto';

const UUID_V7_VERSION = 7;
const UUID_V7_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** RFC 9562 UUIDv7: 48-bit Unix ms, version, variant, 74 random bits. */
export function newUuidV7(): string {
  const bytes = randomBytes(16);
  const millis = BigInt(Date.now());
  bytes[0] = Number((millis >> 40n) & 0xffn);
  bytes[1] = Number((millis >> 32n) & 0xffn);
  bytes[2] = Number((millis >> 24n) & 0xffn);
  bytes[3] = Number((millis >> 16n) & 0xffn);
  bytes[4] = Number((millis >> 8n) & 0xffn);
  bytes[5] = Number(millis & 0xffn);
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x70;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  return formatUuid(bytes);
}

function formatUuid(bytes: Uint8Array): string {
  const hex = Buffer.from(bytes).toString('hex');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function isUuidV7(value: string): boolean {
  return UUID_V7_RE.test(value);
}

export function isUuid(value: string): boolean {
  return UUID_RE.test(value);
}

export function requireUuidV7(value: string, label: string): string {
  if (!isUuidV7(value)) {
    throw new RangeError(`${label} must be a UUIDv7, got ${JSON.stringify(value)}`);
  }
  return value;
}

export function requireUuid(value: string, label: string): string {
  if (!isUuid(value)) {
    throw new RangeError(`${label} must be a UUID, got ${JSON.stringify(value)}`);
  }
  return value.toLowerCase();
}

export function uuidVersion(value: string): number {
  const match = /^[0-9a-f]{8}-[0-9a-f]{4}-([0-9a-f])[0-9a-f]{3}-/i.exec(value);
  return match ? Number.parseInt(match[1] ?? '0', 16) : 0;
}

export const UUIDV7_VERSION = UUID_V7_VERSION;
