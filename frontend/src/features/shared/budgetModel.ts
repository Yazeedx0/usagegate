import { useMemo } from "react";
import { useRecords } from "@/api/queries";
import type { AuditRow, BudgetNodeRow, CounterRow } from "@/api/types";
import { nanoOrZero, shareTenths } from "@/lib/money";
import { safeScope, openCounters } from "./budget";
import { useBudgetNodes } from "./filters";

/** Used only for on-screen emphasis when a budget has no configured alert threshold. */
const DEFAULT_NEAR_PERCENT = 80;
const COUNTER_PAGE = 500;

/** What occupies a limit. The four amounts are disjoint and add up to `committed`. */
export interface Usage {
  confirmed: bigint;
  provisional: bigint;
  held: bigint;
  uncertain: bigint;
  committed: bigint;
}

export interface ScopeUsage extends Usage {
  key: string;
  label: string;
  share: bigint | null;
}

/** For per-scope budgets the usage fields describe the fullest scope: the limit applies to each. */
export interface NodeStatus extends Usage {
  node: BudgetNodeRow;
  depth: number;
  children: string[];
  counters: CounterRow[];
  scopes: ScopeUsage[];
  perScope: boolean;
  limit: bigint;
  available: bigint;
  share: bigint | null;
  threshold: number | null;
  thresholdVersion: number;
  archived: boolean;
  windowEnd: string | null;
}

export type Condition = "stopped" | "full" | "near" | "open";

export const CONDITION_TEXT: Record<Condition, string> = { full: "font-[600] text-danger", near: "font-[560] text-warn", open: "text-fg-2", stopped: "text-fg-3" };

const ZERO: Usage = { confirmed: 0n, provisional: 0n, held: 0n, uncertain: 0n, committed: 0n };

/** `spent_nano` includes provisional entries; invariant R9 forbids showing them as confirmed. */
export function usageOf(c: CounterRow): Usage {
  const spent = nanoOrZero(c.spent_nano);
  const provisional = nanoOrZero(c.provisional_nano);
  const held = nanoOrZero(c.held_nano);
  const uncertain = nanoOrZero(c.uncertain_nano);
  return { confirmed: spent - provisional, provisional, held, uncertain, committed: spent + held + uncertain };
}

export function buildBudgetTree(nodes: BudgetNodeRow[], counters: CounterRow[], policies: AuditRow[], archives: AuditRow[], now: number) {
  const policy = new Map(policies.filter((p) => p.resource === "Policy").map((p) => [p.target, { threshold: Number(p.configuration.threshold), version: p.version }]));
  // A node is archived while the version the archive produced is still its current version.
  const archivedAt = new Set(archives.filter((r) => r.resource === "archive").map((r) => r.target));
  const known = new Set(nodes.map((n) => n.node_id));
  const kids = new Map<string | null, BudgetNodeRow[]>();
  for (const n of nodes) {
    // A subtree-scoped operator cannot see the ancestors of their own root.
    const parent = n.parent_id && known.has(n.parent_id) ? n.parent_id : null;
    kids.set(parent, [...(kids.get(parent) ?? []), n]);
  }
  const byLimit = (a: BudgetNodeRow, b: BudgetNodeRow) => {
    const d = nanoOrZero(b.limit_nano) - nanoOrZero(a.limit_nano);
    return d === 0n ? a.name.localeCompare(b.name) : d > 0n ? 1 : -1;
  };
  const statuses = new Map<string, NodeStatus>();
  const ordered: NodeStatus[] = [];
  const visit = (n: BudgetNodeRow, depth: number) => {
    const children = [...(kids.get(n.node_id) ?? [])].sort(byLimit);
    const limit = nanoOrZero(n.limit_nano);
    const open = openCounters(n, counters, now);
    const scopes = open
      .map((c): ScopeUsage => {
        const u = usageOf(c);
        return { ...u, key: c.scope_key, label: scopeLabel(c.scope_key), share: shareTenths(u.committed, limit) };
      })
      .sort((a, b) => (b.committed > a.committed ? 1 : b.committed < a.committed ? -1 : a.label.localeCompare(b.label)));
    const { confirmed, provisional, held, uncertain, committed } = scopes[0] ?? ZERO;
    const status: NodeStatus = {
      node: n, depth, children: children.map((k) => k.node_id), counters: open, scopes,
      perScope: Object.values(n.selector).includes("*") || open.length > 1,
      confirmed, provisional, held, uncertain, committed, limit,
      available: limit - committed,
      share: shareTenths(committed, limit),
      threshold: policy.get(n.node_id)?.threshold ?? null,
      thresholdVersion: policy.get(n.node_id)?.version ?? 0,
      archived: n.suspended && archivedAt.has(`${n.node_id}/${n.version}`),
      windowEnd: open[0]?.window_end ?? null,
    };
    statuses.set(n.node_id, status);
    ordered.push(status);
    for (const k of children) visit(k, depth + 1);
  };
  const roots = [...(kids.get(null) ?? [])].sort(byLimit);
  for (const root of roots) visit(root, 0);
  return { statuses, ordered, roots: roots.map((r) => r.node_id) };
}

export function useBudgetModel() {
  const nodesQ = useBudgetNodes();
  const counters = useRecords("counters", { limit: COUNTER_PAGE });
  const policies = useRecords("settings", { q: "Policy", limit: 500 });
  const archives = useRecords("settings", { q: '"resource": "archive"', limit: 500 });
  return useMemo(() => ({
    ...buildBudgetTree(nodesQ.nodes, (counters.data?.items ?? []) as CounterRow[], (policies.data?.items ?? []) as AuditRow[], (archives.data?.items ?? []) as AuditRow[], Date.now()),
    // With more counters than one page, some usage is missing and the page must say so.
    truncated: counters.data?.more ?? false,
    loading: nodesQ.isPending || counters.isPending,
    error: nodesQ.error ?? counters.error,
    refetch: () => { void nodesQ.refetch(); void counters.refetch(); },
  }), [nodesQ, counters, policies.data, archives.data]);
}

export function conditionOf(s: NodeStatus): Condition {
  if (s.node.suspended) return "stopped";
  if (s.available <= 0n) return "full";
  return s.share !== null && s.share >= BigInt((s.threshold ?? DEFAULT_NEAR_PERCENT) * 10) ? "near" : "open";
}

export function lineage(s: NodeStatus, statuses: Map<string, NodeStatus>): NodeStatus[] {
  const chain: NodeStatus[] = [];
  for (let at: NodeStatus | undefined = s; at; at = at.node.parent_id ? statuses.get(at.node.parent_id) : undefined) chain.push(at);
  return chain;
}

/**
 * The visible budget in the ancestor chain that refuses a request first. Per-scope ancestors are
 * skipped because which of their scopes applies depends on the request.
 */
export function bindingBudget(s: NodeStatus, statuses: Map<string, NodeStatus>): NodeStatus {
  const chain = lineage(s, statuses).filter((a) => a === s || !a.perScope);
  return chain.find((a) => a.node.suspended) ?? chain.reduce((min, a) => (a.available < min.available ? a : min));
}

function scopeLabel(key: string): string {
  try {
    const values = Object.values(JSON.parse(key) as Record<string, string>);
    if (values.length) return values.join(", ");
  } catch {
    // Not a JSON scope: fall through to the shared formatter.
  }
  return safeScope(key);
}

export function scopeDimension(s: NodeStatus): string {
  return Object.entries(s.node.selector).find(([, v]) => v === "*")?.[0] ?? "scope";
}
