import { period, useRecords, useSpending } from "@/api/queries";
import type { BudgetNodeRow, CounterRow } from "@/api/types";
import { divHalfEven, formatUsd, nanoOrZero } from "@/lib/money";
import { DAY, fmtDate } from "@/lib/time";
import { useBudgetNodes } from "./filters";

export function isOpenWindow(c: { window_start?: string | null; window_end?: string | null }, now: number): boolean {
  return (!c.window_start || Date.parse(c.window_start) <= now) && (!c.window_end || Date.parse(c.window_end) > now);
}

/**
 * Counters are retained after their window closes and after a window redefinition. Only the
 * window that is open now, under the node's current revision, limits new requests.
 */
export function openCounters(node: BudgetNodeRow, counters: CounterRow[], now: number): CounterRow[] {
  const revision = node.window_revision ?? 0;
  return counters.filter((c) => {
    if (c.node_id !== node.node_id) return false;
    if (Number(/:r(\d+)$/.exec(c.window_id)?.[1] ?? 0) !== revision) return false;
    return isOpenWindow(c, now);
  });
}

/** Aggregates counters for one node (summing per-scope rows) and projects the window end. */
export function useBudgetStatus(nodeId?: string) {
  const { nodes, isPending } = useBudgetNodes();
  const counters = useRecords("counters", { limit: 500 });
  const node = nodeId ? nodes.find((n) => n.node_id === nodeId) : nodes.find((n) => n.parent_id === null);
  const rows = node ? openCounters(node, (counters.data?.items ?? []) as CounterRow[], Date.now()) : [];
  const perScope = rows.length > 1;
  const sumOf = (k: keyof CounterRow) => rows.reduce((s, r) => s + nanoOrZero(r[k] as string), 0n);
  const spent = sumOf("spent_nano");
  const held = sumOf("held_nano");
  const uncertain = sumOf("uncertain_nano");
  const provisional = sumOf("provisional_nano");
  const limit = node ? nanoOrZero(node.limit_nano) * BigInt(Math.max(1, perScope ? rows.length : 1)) : 0n;
  const remaining = limit - spent - held - uncertain;

  const now = Date.now();
  const dayStart = Math.floor(now / DAY) * DAY;
  const burnQ = useSpending(period({ start: new Date(dayStart - 7 * DAY).toISOString(), end: new Date(dayStart).toISOString() }, { node: node?.node_id ?? null, group: "day" }), Boolean(node));
  const burn = burnQ.data ? divHalfEven((burnQ.data.points ?? []).reduce((s, p) => s + nanoOrZero(p.confirmed_nano), 0n), 7n) : null;
  const windowEnd = rows[0]?.window_end ? Date.parse(rows[0].window_end) : null;
  let projection = "";
  if (burn !== null && burn > 0n) {
    const daysLeft = remaining > 0n ? Number(remaining / burn) : 0;
    const exhaust = now + daysLeft * DAY;
    if (remaining <= 0n) projection = "Limit reached for this window";
    else if (windowEnd && exhaust >= windowEnd) projection = `On track · resets ${fmtDate(windowEnd)} at the 7-day average of ${formatUsd(burn, { digits: 2 })}/day`;
    else projection = `Projected to run out ≈ ${fmtDate(exhaust)} at ${formatUsd(burn, { digits: 2 })}/day (7-day avg)`;
  } else if (burn === 0n) projection = "No spend in the last 7 days";
  return { node, spent, held, uncertain, provisional, limit, remaining, projection, loading: isPending || counters.isPending, perScope, windowEnd };
}

export function safeScope(key: string | null | undefined): string {
  if (!key) return "all";
  try {
    const o = JSON.parse(key) as Record<string, string>;
    return Object.entries(o).map(([k, v]) => `${k}=${v}`).join(", ");
  } catch {
    return key;
  }
}
