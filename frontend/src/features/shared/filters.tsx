import { Filter, X } from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { period, useRecords, useSpending } from "@/api/queries";
import type { BudgetNodeRow, PeriodInput } from "@/api/types";
import { Popover, PopoverContent, PopoverTrigger } from "@/design/overlay";
import { Button } from "@/design/primitives";
import { cn } from "@/lib/cn";
import { useUi } from "@/state/ui";

/**
 * Filters supported by the API's Period: one budget scope (node), provider, model, and one tag
 * equality (project / customer / feature / agent). Stored in the URL so views are shareable.
 * Only identifiers and labels go in the URL; never amounts or secrets.
 */
export interface Filters {
  node?: string;
  provider?: string;
  model?: string;
  tag?: "project" | "customer" | "feature" | "agent";
  value?: string;
}

export const TAGS = ["project", "customer", "feature", "agent"] as const;

export function useFilters(): [Filters, (patch: Partial<Filters> | null) => void] {
  const [params, setParams] = useSearchParams();
  const filters = useMemo<Filters>(() => {
    const tag = params.get("tag");
    return {
      node: params.get("node") ?? undefined,
      provider: params.get("provider") ?? undefined,
      model: params.get("model") ?? undefined,
      tag: TAGS.includes(tag as Filters["tag"] & string) ? (tag as Filters["tag"]) : undefined,
      value: params.get("value") ?? undefined,
    };
  }, [params]);
  const set = useCallback(
    (patch: Partial<Filters> | null) => {
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          const keys = ["node", "provider", "model", "tag", "value"] as const;
          if (patch === null) keys.forEach((k) => next.delete(k));
          else
            for (const [k, v] of Object.entries(patch)) {
              if (v === undefined || v === "") next.delete(k);
              else next.set(k, v);
            }
          if (!next.get("tag") || !next.get("value")) {
            next.delete("tag");
            next.delete("value");
          }
          return next;
        },
        { replace: true },
      );
    },
    [setParams],
  );
  return [filters, set];
}

export function filtersToPeriod(f: Filters): Partial<PeriodInput> {
  return {
    node: f.node ?? null,
    provider: f.provider ?? null,
    model: f.model ?? null,
    tag: f.tag && f.value ? f.tag : null,
    value: f.tag && f.value ? f.value : null,
  };
}

/** `/v1/records/budgets` exposes versioned rows; active enforcement uses only the open version. */
export function activeBudgetNodes(items: BudgetNodeRow[]): BudgetNodeRow[] {
  return items.filter((n) => n.valid_to === null);
}

export function useBudgetNodes() {
  const q = useRecords("budgets", { limit: 500 });
  const nodes = activeBudgetNodes((q.data?.items ?? []) as BudgetNodeRow[]);
  return { ...q, nodes, byId: new Map(nodes.map((n) => [n.node_id, n])) };
}

function useValues(group: "provider" | "model" | "project" | "customer" | "feature" | "agent", enabled: boolean) {
  const range = useUi((s) => s.range);
  const q = useSpending(period(range, { group, limit: 200 }), enabled);
  return (q.data?.points ?? []).map((p) => p.label).filter((l): l is string => !!l);
}

export function FilterBar({ className, allowNode = true }: { className?: string; allowNode?: boolean }) {
  const [filters, set] = useFilters();
  const { byId } = useBudgetNodes();
  const chips: { key: string; label: string; clear: Partial<Filters> }[] = [];
  if (filters.node) chips.push({ key: "node", label: `Budget: ${byId.get(filters.node)?.name ?? filters.node.slice(0, 8)}`, clear: { node: undefined } });
  if (filters.provider) chips.push({ key: "provider", label: `Provider: ${filters.provider}`, clear: { provider: undefined } });
  if (filters.model) chips.push({ key: "model", label: `Model: ${filters.model}`, clear: { model: undefined } });
  if (filters.tag && filters.value) chips.push({ key: "tag", label: `${filters.tag[0]!.toUpperCase()}${filters.tag.slice(1)}: ${filters.value}`, clear: { tag: undefined, value: undefined } });
  return (
    <div className={cn("flex flex-wrap items-center gap-1.5", className)}>
      <AddFilter allowNode={allowNode} />
      {chips.map((c) => (
        <span key={c.key} className="inline-flex h-7 items-center gap-1 rounded-md border border-accent-line/60 bg-accent-soft/60 ps-2 pe-1 text-xs text-fg-1">
          {c.label}
          <button type="button" aria-label={`Remove ${c.label}`} onClick={() => set(c.clear)} className="rounded p-0.5 text-fg-3 hover:bg-bg-3 hover:text-fg-1"><X className="size-3" /></button>
        </span>
      ))}
      {chips.length > 1 ? <Button size="xs" variant="ghost" onClick={() => set(null)}>Clear all</Button> : null}
    </div>
  );
}

function AddFilter({ allowNode }: { allowNode: boolean }) {
  const [open, setOpen] = useState(false);
  const [dim, setDim] = useState<"node" | "provider" | "model" | (typeof TAGS)[number]>("provider");
  const [filters, set] = useFilters();
  const { nodes } = useBudgetNodes();
  const values = useValues(dim === "node" ? "provider" : dim, open && dim !== "node");
  const options = dim === "node" ? nodes.map((n) => ({ value: n.node_id, label: n.name })) : values.map((v) => ({ value: v, label: v }));
  const apply = (value: string) => {
    if (dim === "node" || dim === "provider" || dim === "model") set({ [dim]: value });
    else set({ tag: dim, value });
    setOpen(false);
  };
  const dims = [...(allowNode ? (["node"] as const) : []), "provider", "model", ...TAGS] as const;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button size="sm" variant="outline" icon={<Filter className="size-3.5" />}>Filter</Button>
      </PopoverTrigger>
      <PopoverContent className="w-[340px] p-0">
        <div className="flex">
          <ul className="w-32 border-e border-line p-1">
            {dims.map((d) => (
              <li key={d}>
                <button type="button" onClick={() => setDim(d)} className={cn("h-7 w-full rounded-md px-2 text-start text-[13px] capitalize", dim === d ? "bg-bg-3 text-fg-1" : "text-fg-2 hover:bg-bg-2")}>
                  {d === "node" ? "Budget scope" : d}
                </button>
              </li>
            ))}
          </ul>
          <ul className="max-h-72 flex-1 overflow-y-auto p-1">
            {options.length === 0 ? <li className="px-2 py-3 text-xs text-fg-3">No values in the selected range.</li> : null}
            {options.map((o) => {
              const active = dim === "node" ? filters.node === o.value : dim === "provider" ? filters.provider === o.value : dim === "model" ? filters.model === o.value : filters.tag === dim && filters.value === o.value;
              return (
                <li key={o.value}>
                  <button type="button" onClick={() => apply(o.value)} className={cn("h-7 w-full truncate rounded-md px-2 text-start text-[13px]", active ? "bg-accent-soft text-fg-1" : "text-fg-2 hover:bg-bg-2 hover:text-fg-1")}>
                    {o.label}
                  </button>
                </li>
              );
            })}
          </ul>
        </div>
        {dim !== "node" && dim !== "provider" && dim !== "model" ? (
          <p className="border-t border-line px-3 py-2 text-[10.5px] text-fg-4">One tag filter at a time (server Period supports a single tag equality).</p>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}
