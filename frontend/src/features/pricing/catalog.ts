import { divHalfEven } from "@/lib/money";
import { parseJson } from "@/lib/json";
import type { AuditRow } from "@/api/types";

export interface PriceRule {
  rule_id: string;
  provider: string;
  model: string;
  dimension: string;
  usd_per_block: string;
  unit_block: number;
  effective: { start: string; end: string | null };
  provenance?: { verification?: string; source_id?: string; note?: string; verified_at?: string | null; effective_basis?: string };
}

export interface CatalogSnapshot {
  catalog_id: string;
  fingerprint: string;
  version: string;
  layer: string;
  published_at: string;
  rules: PriceRule[];
  models: { provider: string; model: string }[];
  sources: { source_id: string; name: string; license?: string; revision?: string; retrieved_at?: string; uri?: string | null }[];
}

export interface CatalogRow {
  row: AuditRow;
  kind: "active" | "candidate";
  snapshot: CatalogSnapshot | null;
  changes: [string, string, boolean][];
}

export function parseCatalog(row: AuditRow): CatalogRow {
  const raw = row.configuration.snapshot;
  let snapshot: CatalogSnapshot | null;
  try {
    snapshot = (typeof raw === "string" ? parseJson(raw) : raw) as CatalogSnapshot;
  } catch {
    snapshot = null;
  }
  return { row, kind: row.resource === "active" ? "active" : "candidate", snapshot, changes: (row.configuration.changes as [string, string, boolean][] | undefined) ?? [] };
}

const SCALE = 10n ** 12n;

/**
 * Parses a decimal string exactly into a value scaled by 1e12 (no floats). Returns null when the
 * value has non-zero digits beyond 12 decimal places, so callers show the raw text instead of a
 * silently truncated price.
 */
export function decimalScaled(text: string): bigint | null {
  const m = /^(-)?(\d+)(?:\.(\d+))?$/.exec(text.trim());
  if (!m) return null;
  if (/[1-9]/.test((m[3] ?? "").slice(12))) return null;
  const frac = (m[3] ?? "").slice(0, 12).padEnd(12, "0");
  const v = BigInt(m[2]!) * SCALE + BigInt(frac);
  return m[1] ? -v : v;
}

/** Display digits for per-million prices; rounding happens only here, half-even. */
const PER_MILLION_DIGITS = 6;

/** USD per one million units, computed exactly and rounded half-even to 6 decimals for display. */
export function perMillion(rule: Pick<PriceRule, "usd_per_block" | "unit_block">): string {
  const v = decimalScaled(rule.usd_per_block);
  if (v === null || !rule.unit_block || rule.unit_block <= 0) return rule.usd_per_block;
  const micros = divHalfEven(v * 1_000_000n * 10n ** BigInt(PER_MILLION_DIGITS), BigInt(rule.unit_block) * SCALE);
  const negative = micros < 0n;
  const abs = negative ? -micros : micros;
  const unit = 10n ** BigInt(PER_MILLION_DIGITS);
  const frac = (abs % unit).toString().padStart(PER_MILLION_DIGITS, "0").replace(/0+$/, "").padEnd(2, "0");
  return `${negative ? "-" : ""}$${(abs / unit).toLocaleString("en-US")}.${frac}`;
}

export function ruleKey(r: Pick<PriceRule, "provider" | "model" | "dimension">): string {
  return `${r.provider}/${r.model}/${r.dimension}`;
}

export function currentRules(s: CatalogSnapshot | null, at = Date.now()): PriceRule[] {
  return (s?.rules ?? []).filter((r) => Date.parse(r.effective.start) <= at && (!r.effective.end || Date.parse(r.effective.end) > at));
}

export interface RuleDiff { key: string; before: PriceRule | null; after: PriceRule | null }

export function diffCatalogs(active: CatalogSnapshot | null, candidate: CatalogSnapshot | null): RuleDiff[] {
  const a = new Map(currentRules(active).map((r) => [ruleKey(r), r]));
  const b = new Map(currentRules(candidate).map((r) => [ruleKey(r), r]));
  const out: RuleDiff[] = [];
  for (const [k, r] of b) {
    const prev = a.get(k) ?? null;
    if (!prev || decimalScaled(prev.usd_per_block)! * BigInt(r.unit_block) !== decimalScaled(r.usd_per_block)! * BigInt(prev.unit_block)) out.push({ key: k, before: prev, after: r });
  }
  for (const [k, r] of a) if (!b.has(k)) out.push({ key: k, before: r, after: null });
  return out.sort((x, y) => x.key.localeCompare(y.key));
}
