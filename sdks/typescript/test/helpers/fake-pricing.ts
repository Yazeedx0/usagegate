import { createHash } from 'node:crypto';

import { canonicalJson } from '../../src/index.js';

// Made-up prices, so that the fake server can answer measured admissions. The arithmetic is
// written out again here, and not taken from the SDK.

export const PRICES = 'prices-1';
export const ENVELOPE_LIFETIME_MS = 600_000;

export interface Priced {
  readonly boundNano: bigint;
  readonly quality: string;
  readonly reasons: readonly string[];
  readonly envelope: Record<string, unknown>;
}

type Wire = Record<string, any>;

const RATE = { input: 150, output: 600 };
const TOKENS = { request: 16, message: 8, tool: 32 };

/** Null for a model without a price. */
export function price(provider: string, api: string, model: string, wire: Wire): Priced | null {
  if (model.startsWith('unknown')) return null;
  const content = {
    v: 1,
    provider,
    api,
    protocol: wire['protocol'],
    model,
    canonical_model: model,
    requested: wire['requested'],
    cache_writes: wire['cache_writes'],
    reasoning_disabled: wire['reasoning_disabled'],
    request_tokens: TOKENS.request,
    message_tokens: TOKENS.message,
    tool_tokens: TOKENS.tool,
    default_output_cap: 1000,
    bills_output: true,
    scale: 1,
    segments: [{ above: 0, rates: [{ label: 'standard', ...RATE }] }],
    quality: 'provisional',
    reasons: ['prices are not provider-verified'],
    catalogs: [],
    profiles: [],
    valid_from: '2020-01-01T00:00:00+00:00',
    valid_until: null,
  };
  const id = `sha256:${createHash('sha256').update(canonicalJson(content)).digest('hex')}`;
  const envelope = { ...content, envelope_id: id };
  const { text_bytes: bytes, token_ids: ids, messages, tools, output_cap: cap, choices } = wire;
  const input = bytes + ids + TOKENS.request + TOKENS.message * messages + TOKENS.tool * tools;
  return {
    boundNano: BigInt(input * RATE.input + (cap ?? content.default_output_cap) * choices * RATE.output),
    quality: wire['unsupported'].length > 0 ? 'partial' : content.quality,
    reasons: content.reasons,
    envelope,
  };
}
