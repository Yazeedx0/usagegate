// Synthetic price catalog for the development demo, in the server's
// `usagegate.price-catalog/1` snapshot format. Prices are illustrative, NOT authoritative.

export interface DemoModel {
  provider: "openai" | "anthropic" | "google";
  model: string;
  api: string;
  /** nano-USD per token by billable dimension */
  rates: Record<string, bigint>;
}

export const MODELS: DemoModel[] = [
  { provider: "openai", model: "gpt-4.1", api: "chat.completions", rates: { "input.text": 2000n, "input.cache_read.text": 500n, "output.text": 8000n } },
  { provider: "openai", model: "gpt-4.1-mini", api: "chat.completions", rates: { "input.text": 400n, "input.cache_read.text": 100n, "output.text": 1600n } },
  { provider: "openai", model: "gpt-5", api: "responses", rates: { "input.text": 1250n, "input.cache_read.text": 125n, "output.text": 10000n, "output.reasoning": 10000n } },
  { provider: "openai", model: "text-embedding-3-small", api: "embeddings", rates: { "input.text": 20n } },
  { provider: "anthropic", model: "claude-sonnet-4.5", api: "messages", rates: { "input.text": 3000n, "input.cache_read.text": 300n, "input.cache_write.text": 3750n, "output.text": 15000n } },
  { provider: "anthropic", model: "claude-haiku-4.5", api: "messages", rates: { "input.text": 1000n, "input.cache_read.text": 100n, "output.text": 5000n } },
  { provider: "google", model: "gemini-2.5-pro", api: "generate_content", rates: { "input.text": 1250n, "output.text": 10000n, "output.reasoning": 10000n } },
  { provider: "google", model: "gemini-2.5-flash", api: "generate_content", rates: { "input.text": 300n, "output.text": 2500n } },
  // Appears in traffic but is deliberately absent from the catalog: produces unpriced usage.
  { provider: "openai", model: "gpt-4.1-nano", api: "chat.completions", rates: {} },
];

export const MODEL_INDEX = new Map(MODELS.map((m, i) => [m.model, i]));

/** Gemini 2.5 Flash input price changed 30 days ago (historical pricing preserved). */
export const FLASH_OLD_INPUT = 375n;
export const PRICE_CHANGE_DAYS_AGO = 30;

function usdPerMillion(nanoPerToken: bigint): string {
  // nano/token × 1e6 tokens / 1e9 = USD per 1M tokens (exact decimal)
  const micro = nanoPerToken * 1_000_000n; // nano per block
  const whole = micro / 1_000_000_000n;
  const frac = (micro % 1_000_000_000n).toString().padStart(9, "0").replace(/0+$/, "");
  return frac ? `${whole}.${frac}` : `${whole}`;
}

export function catalogSnapshot(orgId: string, now: Date, candidate = false): string {
  const changed = new Date(now.getTime() - PRICE_CHANGE_DAYS_AGO * 86400000);
  const start = "2026-06-01T00:00:00.000000Z";
  const rules: unknown[] = [];
  for (const m of MODELS) {
    for (const [dimension, rate] of Object.entries(m.rates)) {
      const base = {
        dimension,
        model: m.model,
        provider: m.provider,
        tier_basis: [],
        tiers: [],
        unit_block: 1000000,
        when: {},
        provenance: {
          effective_basis: "upstream_declared",
          note: "Synthetic demo catalog — not authoritative",
          source_id: "demo-prices",
          verification: m.provider === "google" ? "organization_override" : "upstream_unverified",
          verified_against: null,
          verified_at: null,
        },
      };
      if (m.model === "gemini-2.5-flash" && dimension === "input.text") {
        rules.push({ ...base, rule_id: `demo:${m.model}:${dimension}:v1`, effective: { start, end: changed.toISOString() }, usd_per_block: usdPerMillion(FLASH_OLD_INPUT) });
        rules.push({ ...base, rule_id: `demo:${m.model}:${dimension}:v2`, effective: { start: changed.toISOString(), end: null }, usd_per_block: usdPerMillion(rate) });
      } else {
        const r = candidate && m.model === "claude-haiku-4.5" && dimension === "output.text" ? 4000n : rate;
        rules.push({ ...base, rule_id: `demo:${m.model}:${dimension}:v1`, effective: { start, end: null }, usd_per_block: usdPerMillion(r) });
      }
    }
  }
  return JSON.stringify({
    catalog_id: "demo",
    currency: "USD",
    fingerprint: candidate ? "sha256:demo-candidate-7d1e" : "sha256:demo-active-41c0",
    format: "usagegate.price-catalog/1",
    layer: "organization",
    multipliers: [],
    organization_id: orgId,
    published_at: now.toISOString(),
    rules,
    models: MODELS.filter((m) => Object.keys(m.rates).length).map((m) => ({ provider: m.provider, model: m.model, aliases: [], patterns: [], prefixes: [], context_window: null })),
    sources: [{ source_id: "demo-prices", name: "UsageGate demo fixtures", license: "Apache-2.0", revision: "demo", retrieved_at: now.toISOString(), uri: null }],
    version: candidate ? "demo-2" : "demo-1",
  });
}
