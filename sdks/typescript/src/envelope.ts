import { createHash } from 'node:crypto';

import { canonicalJson, parseQuality, parseReasons, type BoundQuality } from './contracts.js';
import { isRecord } from './json.js';
import type { RequestMeasurement } from './measurement.js';
import { MAX_BOUND_NANO, toBigIntLossless } from './money.js';

// What the server computed the bounds of one class of requests from: integer rates per token.
// With them a client lease can admit the next request of the class without asking. The SDK only
// does this arithmetic. Which prices, tiers and safety margins apply was decided by the server
// (contracts/conformance/envelopes.json).

const ENVELOPE_VERSION = 1;
const NO_CAP = 'request sets no output-token cap: only the context window bounds it';
const NO_WINDOW = 'no context window known: output is unbounded';
const QUALITIES: readonly BoundQuality[] = ['verified', 'provisional', 'partial'];

interface Segment {
  /** These rates apply to input counts above this one, up to the next segment. */
  readonly above: bigint;
  readonly rates: ReadonlyArray<{ readonly input: bigint; readonly output: bigint }>;
}

export interface CostEnvelope {
  readonly id: string;
  /** Requests with the same key have the same rates, whatever their size. */
  readonly key: string;
  readonly requestTokens: bigint;
  readonly messageTokens: bigint;
  readonly toolTokens: bigint;
  /** Used when a request sets no output cap: the context window, if it is known. */
  readonly defaultOutputCap: bigint | null;
  readonly billsOutput: boolean;
  /** Rates are in nano-USD / `scale`. */
  readonly scale: bigint;
  readonly segments: readonly Segment[];
  readonly quality: BoundQuality;
  readonly reasons: readonly string[];
  readonly validFromMs: number;
  readonly validUntilMs: number | null;
}

export interface EnvelopeBound {
  readonly holdNano: bigint;
  readonly quality: BoundQuality;
  readonly reasons: readonly string[];
}

/** The provider, model and parameters that decide which rates apply. */
export function rateClass(measured: RequestMeasurement): string {
  return keyOf([
    measured.provider,
    measured.api,
    measured.protocol,
    measured.model,
    measured.requested,
    measured.cacheWrites,
    measured.reasoningDisabled,
  ]);
}

function keyOf(parts: readonly unknown[]): string {
  return canonicalJson(parts);
}

function amount(source: Record<string, unknown>, name: string): bigint {
  const value = toBigIntLossless(source[name], name);
  if (value < 0n) throw new RangeError(`${name} must not be negative`);
  return value;
}

function records(value: unknown, name: string): Record<string, unknown>[] {
  if (!Array.isArray(value) || value.length === 0 || !value.every(isRecord)) {
    throw new TypeError(`${name} must be a list of objects`);
  }
  return value;
}

function instant(value: unknown): number {
  const found = typeof value === 'string' ? Date.parse(value) : Number.NaN;
  if (Number.isNaN(found)) throw new TypeError('not a timestamp');
  return found;
}

/** The server names an envelope by the SHA-256 of its content, as Python's ASCII-only JSON. */
function identify(content: Record<string, unknown>): string {
  const ascii = canonicalJson(content).replace(
    /[\u007f-\uffff]/g,
    (unit) => `\\u${unit.charCodeAt(0).toString(16).padStart(4, '0')}`,
  );
  return `sha256:${createHash('sha256').update(ascii, 'ascii').digest('hex')}`;
}

/** Throws for another version, and for content that does not match its id. */
export function parseEnvelope(data: unknown): CostEnvelope {
  if (!isRecord(data)) throw new TypeError('a cost envelope must be an object');
  const { envelope_id: id, ...content } = data;
  if (content['v'] !== ENVELOPE_VERSION) throw new RangeError('unsupported cost envelope version');
  if (typeof id !== 'string' || identify(content) !== id) {
    throw new RangeError('the cost envelope does not match its id');
  }
  const scale = amount(content, 'scale');
  if (scale === 0n) throw new RangeError('scale must be positive');
  const cap = content['default_output_cap'];
  const until = content['valid_until'];
  return {
    id,
    key: keyOf(
      ['provider', 'api', 'protocol', 'model', 'requested', 'cache_writes', 'reasoning_disabled'].map(
        (name) => content[name] ?? null,
      ),
    ),
    requestTokens: amount(content, 'request_tokens'),
    messageTokens: amount(content, 'message_tokens'),
    toolTokens: amount(content, 'tool_tokens'),
    defaultOutputCap: cap === null ? null : amount(content, 'default_output_cap'),
    billsOutput: content['bills_output'] !== false,
    scale,
    segments: records(content['segments'], 'segments').map((segment) => ({
      above: amount(segment, 'above'),
      rates: records(segment['rates'], 'rates').map((rate) => ({
        input: amount(rate, 'input'),
        output: amount(rate, 'output'),
      })),
    })),
    quality: parseQuality(content['quality']),
    reasons: parseReasons(content['reasons']),
    validFromMs: instant(content['valid_from']),
    validUntilMs: until === null ? null : instant(until),
  };
}

export function covers(envelope: CostEnvelope, measured: RequestMeasurement, atMs: number): boolean {
  return (
    envelope.key === rateClass(measured) &&
    envelope.validFromMs <= atMs &&
    (envelope.validUntilMs === null || atMs < envelope.validUntilMs)
  );
}

/** Upper bound of one attempt. Null if no reservation can be that large. */
export function boundWith(
  envelope: CostEnvelope,
  measured: RequestMeasurement,
): EnvelopeBound | null {
  if (envelope.key !== rateClass(measured)) {
    throw new RangeError('the cost envelope is for another class of requests');
  }
  let weakest = QUALITIES.indexOf(envelope.quality);
  const reasons: string[] = [];
  if (measured.unsupported.length > 0) {
    weakest = QUALITIES.indexOf('partial');
    reasons.push(...measured.unsupported.map((feature) => `no bound covers ${feature}`));
  }
  reasons.push(...envelope.reasons);
  const tokens =
    BigInt(measured.textBytes) +
    BigInt(measured.tokenIds) +
    envelope.requestTokens +
    envelope.messageTokens * BigInt(measured.messages) +
    envelope.toolTokens * BigInt(measured.tools);
  let output = 0n;
  if (envelope.billsOutput) {
    let cap = measured.outputCap === null ? null : BigInt(measured.outputCap);
    if (cap === null) {
      weakest = Math.max(weakest, QUALITIES.indexOf('provisional'));
      reasons.push(NO_CAP);
      cap = envelope.defaultOutputCap;
    }
    if (cap === null) {
      weakest = QUALITIES.indexOf('partial');
      reasons.push(NO_WINDOW);
    }
    output = (cap ?? 0n) * BigInt(measured.choices);
  }
  // A higher tier can be cheaper, so the largest count of every tier below is a candidate too.
  let highest = 0n;
  for (const [index, segment] of envelope.segments.entries()) {
    if (segment.above > 0n && segment.above >= tokens) break;
    const next = envelope.segments[index + 1]?.above;
    const count = next === undefined || tokens < next ? tokens : next;
    for (const rate of segment.rates) {
      const cost = rate.input * count + rate.output * output;
      if (cost > highest) highest = cost;
    }
  }
  const holdNano = (highest + envelope.scale - 1n) / envelope.scale;
  if (holdNano < 1n || holdNano > MAX_BOUND_NANO) return null;
  return { holdNano, quality: QUALITIES[weakest]!, reasons };
}
