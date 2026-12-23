import { useQuery } from "@tanstack/react-query";
import { zodResolver } from "@hookform/resolvers/zod";
import { Archive, ChevronRight, CirclePause, CirclePlay, GitBranch, List, Pencil, Plus, Sparkles } from "lucide-react";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { useSearchParams } from "react-router";
import { toast } from "sonner";
import { z } from "zod";
import { useApi } from "@/api/context";
import { describeError, isApiError } from "@/api/errors";
import { useFinancialMutation, useOrg, useRecords } from "@/api/queries";
import type { AuditRow, BudgetWindowKind, FailurePolicy } from "@/api/types";
import { useSession } from "@/auth/session";
import { FIN_LABEL, IdChip, KeyValue, Meter, Money, Swatch, type FinancialKind } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Segmented, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { formatTenthsPercent, formatUsd, nano, nanoOrZero, parseUsdInput, shareTenths, toUsdInput } from "@/lib/money";
import { fmtDate, fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { ReasonDialog } from "../shared/ReasonDialog";
import { bindingBudget, CONDITION_TEXT, conditionOf, lineage, scopeDimension, useBudgetModel, type NodeStatus } from "../shared/budgetModel";
import { EditFailurePolicy, FailurePolicySummary, PolicyBadge } from "./FailurePolicy";
import { POLICY_LABEL, policyOf } from "./failureRules";

export function BudgetsPage() {
  const model = useBudgetModel();
  const [params, setParams] = useSearchParams();
  const [view, setView] = useState<"tree" | "table">("tree");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [creating, setCreating] = useState<string | null | false>(false);
  const { isAdmin } = useSession();
  const selectedId = params.get("node") ?? model.ordered[0]?.node.node_id ?? null;
  const selected = selectedId ? model.statuses.get(selectedId) : undefined;
  const select = (id: string) => setParams((p) => { const n = new URLSearchParams(p); n.set("node", id); return n; }, { replace: true });

  const hidden = new Set<string>();
  for (const s of model.ordered) if (collapsed.has(s.node.node_id)) {
    const stack = [...s.children];
    while (stack.length) { const c = stack.pop()!; hidden.add(c); stack.push(...(model.statuses.get(c)?.children ?? [])); }
  }
  const rows = view === "tree" ? model.ordered.filter((s) => !hidden.has(s.node.node_id)) : [...model.ordered].sort((a, b) => Number((b.share ?? 0n) - (a.share ?? 0n)));

  return (
    <Page wide>
      <PageHeader
        title="Budgets"
        description="Limits checked before each request is sent. A child budget can never spend past its parent."
        actions={
          <>
            <Segmented label="View" value={view} onChange={setView} options={[{ value: "tree", label: <span className="flex items-center gap-1"><GitBranch className="size-3.5" />Tree</span> }, { value: "table", label: <span className="flex items-center gap-1"><List className="size-3.5" />By utilization</span> }]} />
            {isAdmin ? <Button size="sm" variant="primary" icon={<Plus className="size-3.5" />} onClick={() => setCreating(selectedId)}>New budget</Button> : null}
          </>
        }
      />
      <div className="grid grid-cols-1 gap-4 items-start xl:grid-cols-[minmax(0,1fr)_400px]">
        <Panel bodyClassName="overflow-x-auto">
          {model.truncated ? <p role="status" className="border-b border-line bg-warn-soft px-4 py-2 text-xs text-warn">There are more budget counters than this page loads, so some usage below is incomplete.</p> : null}
          {model.error ? <ErrorState error={model.error} retry={model.refetch} /> : model.loading ? (
            <div className="space-y-2 p-4">{[0, 1, 2, 3, 4, 5].map((i) => <Skeleton key={i} className="h-10" />)}</div>
          ) : rows.length === 0 ? (
            <EmptyState title="No budgets yet" action={isAdmin ? <Button size="sm" variant="primary" onClick={() => setCreating(null)}>Create the root budget</Button> : null}>
              Requests are admitted against budgets. Without one, nothing is enforced.
            </EmptyState>
          ) : (
            <table className="w-full text-[13px]" role={view === "tree" ? "treegrid" : "grid"} aria-label="Budgets">
              <thead>
                <tr className="border-b border-line text-xs text-fg-3">
                  <th className="px-4 py-2 text-start font-[550]">Budget</th>
                  <th className="hidden w-[24%] px-3 sm:table-cell py-2 text-start font-[550]">Current window</th>
                  <th className="px-3 py-2 text-end font-[550]">Committed</th>
                  <th className="hidden px-3 py-2 text-end font-[550] sm:table-cell">Limit</th>
                  <th className="px-4 py-2 text-end font-[550]">Used</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((s) => {
                  const active = s.node.node_id === selectedId;
                  const perScope = s.perScope;
                  return (
                    <tr
                      key={s.node.node_id}
                      aria-level={view === "tree" ? s.depth + 1 : undefined}
                      aria-selected={active}
                      tabIndex={0}
                      onClick={() => select(s.node.node_id)}
                      onKeyDown={(e) => { if (e.key === "Enter") select(s.node.node_id); }}
                      className={cn("cursor-pointer border-b border-line/70 outline-none hover:bg-bg-2 focus-visible:bg-bg-2", active && "bg-accent-soft/40 hover:bg-accent-soft/50")}
                    >
                      <td className="px-4 py-2.5">
                        <div className="flex items-start gap-1.5" style={{ paddingLeft: view === "tree" ? s.depth * 18 : 0 }}>
                          {view === "tree" && s.children.length ? (
                            <button type="button" aria-label={collapsed.has(s.node.node_id) ? "Expand" : "Collapse"} onClick={(e) => { e.stopPropagation(); setCollapsed((c) => { const n = new Set(c); if (n.has(s.node.node_id)) n.delete(s.node.node_id); else n.add(s.node.node_id); return n; }); }} className="rounded p-0.5 text-fg-3 hover:bg-bg-3">
                              <ChevronRight className={cn("size-3.5 transition-transform", !collapsed.has(s.node.node_id) && "rotate-90")} />
                            </button>
                          ) : <span className="w-[18px] shrink-0" />}
                          <span className="flex min-w-0 flex-wrap items-center gap-1.5">
                          <span className="min-w-0 font-[520] text-fg-1">{s.node.name}</span>
                          {s.node.strict ? <Badge>strict</Badge> : null}
                          {policyOf(s.node).policy !== "fail_closed" ? <PolicyBadge policy={policyOf(s.node).policy} /> : null}
                          {s.archived ? <Badge>archived</Badge> : s.node.suspended ? <Badge tone="warn">suspended</Badge> : null}
                          {perScope ? <Badge tone="info" title="The limit applies to each scope separately">per {scopeDimension(s)} · {s.scopes.length}</Badge> : null}
                          </span>
                        </div>
                      </td>
                      <td className="hidden px-3 py-2.5 sm:table-cell">
                        <Meter limit={s.limit} spent={s.confirmed + s.provisional} held={s.held} uncertain={s.uncertain} provisional={s.provisional} threshold={s.threshold} />
                        <div className="mt-0.5 text-[10.5px] text-fg-4">{s.node.window_kind}{s.windowEnd ? ` · resets ${fmtDate(s.windowEnd)}` : ""}</div>
                      </td>
                      <td className="px-3 py-2.5 text-end"><Money nano={s.committed} /></td>
                      <td className="hidden px-3 py-2.5 text-end sm:table-cell"><Money nano={s.limit} digits={0} className="text-fg-2" /></td>
                      <td className={cn("num px-4 py-2.5 text-end", CONDITION_TEXT[conditionOf(s)])}>{formatTenthsPercent(s.share, false)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          <div className="flex flex-wrap gap-x-4 gap-y-1 border-t border-line px-4 py-2 text-[11px] text-fg-3">
            {(["confirmed", "provisional", "held", "uncertain"] as FinancialKind[]).map((k) => <span key={k} className="flex items-center gap-1.5"><Swatch kind={k} />{FIN_LABEL[k]}</span>)}
            <span className="flex items-center gap-1.5"><span className="h-2.5 w-px bg-fg-2" />Alert threshold</span>
          </div>
        </Panel>
        {selected ? <BudgetDetail s={selected} chain={lineage(selected, model.statuses)} binding={bindingBudget(selected, model.statuses)} parent={selected.node.parent_id ? model.statuses.get(selected.node.parent_id) : undefined} onCreateChild={() => setCreating(selected.node.node_id)} /> : null}
      </div>
      {creating !== false ? <CreateBudget parent={creating ? model.statuses.get(creating) : undefined} onClose={() => setCreating(false)} onCreated={select} /> : null}
    </Page>
  );
}

function BudgetDetail({ s, chain, binding, parent, onCreateChild }: { s: NodeStatus; chain: NodeStatus[]; binding: NodeStatus; parent?: NodeStatus; onCreateChild: () => void }) {
  const { isAdmin } = useSession();
  const askAgent = useUi((st) => st.askAgent);
  const api = useApi();
  const org = useOrg();
  const [editing, setEditing] = useState<"limit" | "suspend" | "threshold" | "rename" | "window" | "archive" | "failure" | null>(null);
  const history = useRecords("audit", { q: s.node.node_id, limit: 25 });
  const versions = useQuery({ queryKey: [org, "budget-history", s.node.node_id], queryFn: () => api.budgetHistory(s.node.node_id), retry: false });
  const n = s.node;
  const perScope = s.perScope;
  return (
    <div className="space-y-4">
      <Panel
        title={<span className="flex items-center gap-2">{n.name}{s.archived ? <Badge>archived</Badge> : n.suspended ? <Badge tone="warn">suspended</Badge> : null}</span>}
        description={<>v{n.version} · since {fmtDate(n.valid_from)}</>}
        actions={<Button size="xs" variant="ghost" icon={<Sparkles className="size-3 text-accent" />} onClick={() => askAgent(`How much budget is left for ${n.name}, and when will it run out?`, [{ id: `node-${n.node_id}`, kind: "node", label: n.name, filter: { node: n.node_id } }])}>Ask</Button>}
      >
        <div className="space-y-4 p-4">
          <div className="grid grid-cols-2 gap-3">
            <div><div className="text-xs text-fg-3">{perScope ? "Fullest scope" : "Committed"}</div><Money nano={s.committed} digits={2} className="text-xl font-[560]" /></div>
            <div><div className="text-xs text-fg-3">Remaining{perScope ? " (fullest scope)" : ""}</div><Money nano={s.available} digits={2} className={cn("text-xl font-[560]", s.available < 0n && "text-danger")} /></div>
          </div>
          <Meter limit={s.limit} spent={s.confirmed + s.provisional} held={s.held} uncertain={s.uncertain} provisional={s.provisional} threshold={s.threshold} />
          {binding !== s ? (
            <p className="rounded-md border border-warn/30 bg-warn-soft px-3 py-2 text-xs text-warn">
              {binding.node.suspended ? `${binding.node.name} is suspended, so new requests here are denied.` : binding.available <= 0n ? `${binding.node.name} has reached its limit, so new requests here are denied.` : `${binding.node.name} runs out first: it has only ${formatUsd(binding.available)} left.`}
            </p>
          ) : null}
          <ul className="grid grid-cols-2 gap-x-6 gap-y-1.5 text-xs">
            {([["confirmed", s.confirmed], ["held", s.held], ["uncertain", s.uncertain], ["provisional", s.provisional]] as [FinancialKind, bigint][]).map(([k, v]) => (
              <li key={k} className="flex items-center justify-between"><span className="flex items-center gap-1.5 text-fg-3"><Swatch kind={k} />{FIN_LABEL[k]}</span><Money nano={v} /></li>
            ))}
          </ul>
          <KeyValue cols={2} items={[
            ["Limit", <Money nano={s.limit} />],
            ["Window", `${n.window_kind} (${n.window_tz})`],
            ["Enforcement", n.strict ? "Strict: verified upper bound required" : "Standard"],
            ["Alert threshold", s.threshold !== null ? `${s.threshold}%` : <span className="text-fg-3">not set</span>],
            ["Selector", Object.keys(n.selector).length ? Object.entries(n.selector).map(([k, v]) => `${k}=${v}`).join(", ") : <span className="text-fg-3">all requests</span>],
            ["Escrow", n.escrow === "on" ? <>on · grant <Money nano={nano(n.escrow_grant_nano)} /></> : "off"],
            ["Parent", parent ? parent.node.name : <span className="text-fg-3">root</span>],
            ["Node", <IdChip id={n.node_id} />],
          ]} />
          {isAdmin ? (
            <div className="flex flex-wrap gap-1.5 border-t border-line pt-3">
              <Button size="sm" variant="secondary" icon={<Pencil className="size-3.5" />} onClick={() => setEditing("limit")}>Edit limit</Button>
              <Button size="sm" variant="secondary" icon={n.suspended ? <CirclePlay className="size-3.5" /> : <CirclePause className="size-3.5" />} onClick={() => setEditing("suspend")}>{n.suspended ? "Resume" : "Suspend"}</Button>
              <Button size="sm" variant="secondary" onClick={() => setEditing("threshold")}>Alert threshold</Button>
              <Button size="sm" variant="secondary" onClick={() => setEditing("failure")}>Failure policy</Button>
              <Button size="sm" variant="ghost" icon={<Plus className="size-3.5" />} onClick={onCreateChild}>Child budget</Button>
              <Button size="sm" variant="ghost" onClick={() => setEditing("rename")}>Rename</Button>
              <Button size="sm" variant="ghost" onClick={() => setEditing("window")}>Change window</Button>
              {!s.archived ? <Button size="sm" variant="ghost" icon={<Archive className="size-3.5" />} onClick={() => setEditing("archive")}>Archive</Button> : null}
            </div>
          ) : <p className="border-t border-line pt-3 text-xs text-fg-3">Read-only: administrator role required to change budgets.</p>}
        </div>
      </Panel>

      <Panel title="Failure policy" description="What calls may do while admission is unavailable">
        <div className="p-4"><FailurePolicySummary s={s} chain={chain} /></div>
      </Panel>

      {perScope ? (
        <Panel title="Scopes" description="The limit applies to each scope independently">
          <ul className="max-h-72 divide-y divide-line/70 overflow-y-auto">
            {s.scopes.map((scope) => (
              <li key={scope.key} className="px-4 py-2">
                <div className="mb-1 flex justify-between gap-3 text-xs"><span className="truncate text-fg-1">{scope.label}</span><span className="num text-fg-2">{formatTenthsPercent(scope.share, false)}</span></div>
                <Meter limit={s.limit} spent={scope.confirmed + scope.provisional} held={scope.held} uncertain={scope.uncertain} provisional={scope.provisional} threshold={s.threshold} />
              </li>
            ))}
          </ul>
        </Panel>
      ) : null}

      <Panel title="Configuration history" description="Versioned node configuration and audited operator changes">
        {versions.data?.versions?.length ? (
          <div className="border-b border-line px-4 py-2.5">
            <div className="eyebrow mb-1.5">Versions</div>
            <ul className="space-y-1 text-xs">
              {versions.data.versions.slice(0, 8).map((v) => (
                <li key={v.version} className="flex flex-wrap items-center justify-between gap-2">
                  <span className="flex items-center gap-2">
                    <Badge tone={v.valid_to ? "neutral" : "accent"}>v{v.version}</Badge>
                    <span className="text-fg-2">{v.window_kind}{v.window_revision > 0 ? ` · rev ${v.window_revision}` : ""}</span>
                    {v.suspended ? <Badge tone="warn">suspended</Badge> : null}
                    {v.valid_to ? null : <span className="text-[10.5px] text-fg-4">current</span>}
                  </span>
                  <span className="flex items-center gap-2 text-fg-3"><Money nano={nanoOrZero(v.limit_nano)} digits={0} /><span className="text-[10.5px]">{fmtDate(v.valid_from)}</span></span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {history.isPending ? <Skeleton className="m-4 h-16" /> : ((history.data?.items ?? []) as AuditRow[]).filter((a) => isNodeHistory(a, n.node_id)).length === 0 ? (
          <EmptyState compact title="No recorded changes" />
        ) : (
          <ol className="divide-y divide-line/70">
            {((history.data?.items ?? []) as AuditRow[]).filter((a) => isNodeHistory(a, n.node_id)).map((a) => (
              <li key={`${a.resource}-${a.version}-${a.changed_at}`} className="px-4 py-2 text-xs">
                <div className="flex justify-between gap-2"><span className="text-fg-1">{describeChange(a)}</span><span className="text-fg-3" title={fmtFull(a.changed_at)}>{relative(a.changed_at)}</span></div>
                <div className="text-fg-3">{a.actor}{a.reason ? ` · “${a.reason}”` : ""}</div>
              </li>
            ))}
          </ol>
        )}
      </Panel>
      {editing === "limit" || editing === "suspend" ? <EditBudget s={s} parent={parent} mode={editing} onClose={() => setEditing(null)} /> : null}
      {editing === "threshold" ? <EditThreshold s={s} onClose={() => setEditing(null)} /> : null}
      {editing === "failure" ? <EditFailurePolicy s={s} chain={chain} onClose={() => setEditing(null)} /> : null}
      {editing === "rename" ? <RenameBudget s={s} onClose={() => setEditing(null)} /> : null}
      {editing === "window" ? <ChangeWindow s={s} onClose={() => setEditing(null)} /> : null}
      {editing === "archive" ? <ArchiveBudget s={s} onClose={() => setEditing(null)} /> : null}
    </div>
  );
}

function RenameBudget({ s, onClose }: { s: NodeStatus; onClose: () => void }) {
  const api = useApi();
  const [name, setName] = useState(s.node.name);
  const m = useFinancialMutation((v: { reason: string }) => api.renameBudget(s.node.node_id, { version: s.node.version, reason: v.reason, name: name.trim() }), ["budgets", "audit"]);
  const valid = name.trim().length >= 1 && name.trim().length <= 256 && name.trim() !== s.node.name;
  return (
    <ReasonDialog title={`Rename ${s.node.name}`} description="Names are labels only; enforcement, history and the node id are unchanged." confirmLabel="Rename" disabled={!valid} onConfirm={(reason) => m.mutateAsync({ reason }).then(() => toast.success("Budget renamed"))} onClose={onClose}>
      <Field label="Name" htmlFor="rn-name"><Input id="rn-name" value={name} onChange={(e) => setName(e.target.value)} maxLength={256} /></Field>
    </ReasonDialog>
  );
}

function ChangeWindow({ s, onClose }: { s: NodeStatus; onClose: () => void }) {
  const api = useApi();
  const [window, setWindow] = useState<BudgetWindowKind>((["day", "week", "month", "lifetime", "fixed"] as const).find((w) => w === s.node.window_kind) ?? "month");
  const [timezone, setTimezone] = useState(s.node.window_tz || "UTC");
  const [days, setDays] = useState("30");
  const [anchor, setAnchor] = useState(new Date().toISOString().slice(0, 10));
  const fixed = window === "fixed";
  const seconds = fixed ? Number(days) * 86_400 : null;
  const valid = timezone.trim().length > 0 && (!fixed || (Number.isInteger(Number(days)) && Number(days) > 0 && /^\d{4}-\d\d-\d\d$/.test(anchor)));
  const m = useFinancialMutation(
    (v: { reason: string }) => api.setBudgetWindow(s.node.node_id, { version: s.node.version, reason: v.reason, window, timezone: timezone.trim(), seconds, anchor: fixed ? `${anchor}T00:00:00Z` : null }),
    ["budgets", "counters", "audit"],
  );
  return (
    <ReasonDialog title={`Change window · ${s.node.name}`} description="New admissions use the new window under a fresh revision namespace. Existing counters, holds and escrow leases remain intact as historical commitments." confirmLabel="Change window" disabled={!valid} onConfirm={(reason) => m.mutateAsync({ reason }).then(() => toast.success("Window changed", { description: "Previous commitments keep their original window." }))} onClose={onClose}>
      {s.counters.length > 0 ? <p className="mb-3 rounded-md border border-info/30 bg-info-soft px-3 py-2 text-xs text-info">This budget already has counted usage. Historical obligations stay attached to the previous window; the new window starts a separate revisioned counter and the old leases are preserved until they settle or are reclaimed.</p> : null}
      <div className="grid grid-cols-2 gap-3">
        <Field label="Window" htmlFor="cw-w">
          <select id="cw-w" className="h-8 w-full rounded-md border border-line bg-inset px-2 text-sm" value={window} onChange={(e) => setWindow(e.target.value as BudgetWindowKind)}>
            {(["day", "week", "month", "lifetime", "fixed"] as const).map((w) => <option key={w} value={w}>{w}</option>)}
          </select>
        </Field>
        <Field label="Time zone (IANA)" htmlFor="cw-tz" hint="Validated by the server"><Input id="cw-tz" value={timezone} onChange={(e) => setTimezone(e.target.value)} /></Field>
        {fixed ? (
          <>
            <Field label="Length (days)" htmlFor="cw-d"><Input id="cw-d" inputMode="numeric" value={days} onChange={(e) => setDays(e.target.value)} /></Field>
            <Field label="Starts (UTC date)" htmlFor="cw-a"><Input id="cw-a" type="date" value={anchor} onChange={(e) => setAnchor(e.target.value)} /></Field>
          </>
        ) : null}
      </div>
    </ReasonDialog>
  );
}

function ArchiveBudget({ s, onClose }: { s: NodeStatus; onClose: () => void }) {
  const api = useApi();
  const m = useFinancialMutation((v: { reason: string }) => api.archiveBudget(s.node.node_id, { version: s.node.version, reason: v.reason }), ["budgets", "counters", "audit", "settings"]);
  return (
    <ReasonDialog
      title={`Archive ${s.node.name}`}
      description="Archiving suspends the budget: requests in its scope are denied from now on. Its history, ledger entries and counters are kept. Resume it later to reactivate."
      confirmLabel="Archive budget"
      danger
      confirmText={s.node.name}
      onConfirm={(reason) => m.mutateAsync({ reason }).then(() => toast.success("Budget archived"))}
      onClose={onClose}
    />
  );
}

/** Archive records are targeted at "<node>/<version>"; every other budget change at the node id. */
function isNodeHistory(a: AuditRow, node: string): boolean {
  return a.target === node || (a.resource === "archive" && a.target.startsWith(`${node}/`));
}

function describeChange(a: AuditRow): string {
  const c = a.configuration;
  const p = a.previous ?? {};
  if (a.resource === "Policy") return `Alert threshold ${p.threshold !== undefined ? `${String(p.threshold)}% → ` : ""}${String(c.threshold)}%`;
  if (a.resource === "budget") {
    const parts: string[] = [];
    if (c.limit_nano !== undefined && String(c.limit_nano) !== String(p.limit_nano ?? "")) parts.push(`Limit ${p.limit_nano !== undefined ? `${formatUsd(nano(String(p.limit_nano)))} → ` : ""}${formatUsd(nano(String(c.limit_nano)))}`);
    if (c.suspended !== undefined && p.suspended !== undefined && c.suspended !== p.suspended) parts.push(c.suspended ? "Suspended" : "Resumed");
    if (!a.previous && c.suspended === true) parts.push("Created suspended");
    if (c.name !== undefined && p.name !== undefined && c.name !== p.name) parts.push(`Renamed ${String(p.name)} → ${String(c.name)}`);
    if (typeof c.policy === "string") parts.push(`Failure policy ${typeof p.failure_policy === "string" ? `${POLICY_LABEL[p.failure_policy as FailurePolicy] ?? String(p.failure_policy)} → ` : ""}${POLICY_LABEL[c.policy as FailurePolicy] ?? c.policy}${c.policy === "fail_open" ? " (unbounded exposure acknowledged)" : ""}`);
    if (c.window !== undefined) parts.push(`Window ${p.window !== undefined ? `${String(p.window)} → ` : ""}${String(c.window)}`);
    return parts.join(" · ") || "Configuration changed";
  }
  if (a.resource === "archive") return "Archived (suspended; history kept)";
  if (a.resource === "approval") return "Approved agent proposal";
  if (a.resource === "proposal") return "Agent proposal prepared";
  return `${a.resource} changed`;
}

const reasonSchema = z.string().trim().min(3, "Give a reason of at least 3 characters").max(400);

function EditBudget({ s, parent, mode, onClose }: { s: NodeStatus; parent?: NodeStatus; mode: "limit" | "suspend"; onClose: () => void }) {
  const api = useApi();
  const schema = z.object({ limit: z.string().refine((v) => parseUsdInput(v) !== null && parseUsdInput(v)! >= 0n, "Enter a non-negative USD amount"), reason: reasonSchema });
  const form = useForm<z.infer<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { limit: toUsdInput(s.limit), reason: "" } });
  const [confirming, setConfirming] = useState(false);
  const limitText = form.watch("limit");
  const next = parseUsdInput(limitText) ?? s.limit;
  const suspended = mode === "suspend" ? !s.node.suspended : s.node.suspended;
  const mutation = useFinancialMutation(
    (v: { limit: bigint; reason: string }) =>
      api.updateBudget(s.node.node_id, {
        version: s.node.version,
        reason: v.reason,
        limit_nano: v.limit,
        suspended,
        escrow: s.node.escrow === "on" && s.node.escrow_grant_nano ? { grant_nano: nanoOrZero(s.node.escrow_grant_nano), exact_threshold_nano: nanoOrZero(s.node.escrow_exact_threshold_nano), idle_seconds: s.node.escrow_idle_seconds ?? 300 } : null,
      }),
    ["budgets", "counters", "audit", "overview"],
  );
  const submit = form.handleSubmit(async (v) => {
    if (!confirming) { setConfirming(true); return; }
    try {
      const version = await mutation.mutateAsync({ limit: parseUsdInput(v.limit)!, reason: v.reason });
      toast.success(`${s.node.name} updated`, { description: `Server confirmed version ${version}.` });
      onClose();
    } catch (e) {
      setConfirming(false);
      if (isApiError(e) && e.kind === "conflict") form.setError("root", { message: "Someone else changed this budget. Close and reopen to edit the current version." });
      else form.setError("root", { message: describeError(e) });
    }
  });
  const delta = next - s.limit;
  const afterShare = shareTenths(s.committed, next);
  const wouldDeny = next < s.committed;
  const ancestorBinds = parent && next > parent.limit;
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={mode === "suspend" ? `${s.node.suspended ? "Resume" : "Suspend"} ${s.node.name}` : `Edit ${s.node.name} limit`} description="The server applies the change atomically and records it in the audit log." width="max-w-xl">
      <form onSubmit={(e) => void submit(e)} className="space-y-4">
        {mode === "limit" ? (
          <Field label="New limit (USD)" htmlFor="b-limit" error={form.formState.errors.limit?.message} hint={`Current ${formatUsd(s.limit)}`}>
            <Input id="b-limit" inputMode="decimal" leading={<span className="text-fg-3">$</span>} {...form.register("limit")} onChange={(e) => { setConfirming(false); void form.register("limit").onChange(e); }} />
          </Field>
        ) : null}
        <Field label="Reason" htmlFor="b-reason" error={form.formState.errors.reason?.message}>
          <Input id="b-reason" placeholder="Recorded with your identity in the audit log" {...form.register("reason")} />
        </Field>
        <section className="rounded-lg border border-line bg-bg-2 p-3" aria-label="Financial impact preview">
          <div className="eyebrow mb-2">Impact preview</div>
          <dl className="grid grid-cols-[1fr_auto_auto] gap-x-4 gap-y-1 text-xs">
            <dt />
            <dd className="text-end text-fg-3">Current</dd>
            <dd className="text-end text-fg-3">After</dd>
            <dt className="text-fg-2">Limit</dt><dd className="text-end"><Money nano={s.limit} /></dd><dd className="text-end font-[600]"><Money nano={next} /></dd>
            <dt className="text-fg-2">Committed (confirmed + held + uncertain)</dt><dd className="text-end"><Money nano={s.committed} /></dd><dd className="text-end"><Money nano={s.committed} /></dd>
            <dt className="text-fg-2">Remaining</dt><dd className="text-end"><Money nano={s.limit - s.committed} /></dd><dd className={cn("text-end font-[600]", next - s.committed < 0n && "text-danger")}><Money nano={next - s.committed} /></dd>
            <dt className="text-fg-2">Utilization</dt><dd className="num text-end">{formatTenthsPercent(s.share, false)}</dd><dd className="num text-end">{formatTenthsPercent(afterShare, false)}</dd>
            <dt className="text-fg-2">Admissions</dt><dd className="text-end">{s.node.suspended ? "suspended" : "active"}</dd><dd className="text-end">{suspended ? "suspended" : "active"}</dd>
          </dl>
          {delta !== 0n ? <p className="mt-2 text-xs text-fg-2">Change of <span className={cn("num", delta > 0n ? "text-warn" : "text-ok")}>{formatUsd(delta, { signed: true })}</span> per {s.node.window_kind} window{s.counters.length > 1 ? `, applied to each of ${s.counters.length} scopes` : ""}.</p> : null}
          {wouldDeny ? <p className="mt-2 rounded border border-danger/30 bg-danger-soft px-2 py-1 text-xs text-danger">The new limit is below what is already committed. New admissions are denied until the window resets. Existing holds are not revoked.</p> : null}
          {ancestorBinds ? <p className="mt-2 rounded border border-warn/30 bg-warn-soft px-2 py-1 text-xs text-warn">Above the parent's limit ({formatUsd(parent.limit)}). The parent still binds: admission checks every ancestor.</p> : null}
          {mode === "suspend" && !s.node.suspended ? <p className="mt-2 rounded border border-warn/30 bg-warn-soft px-2 py-1 text-xs text-warn">Suspending denies every new request charged to this budget and its descendants.</p> : null}
        </section>
        {form.formState.errors.root ? <p role="alert" className="text-xs text-danger">{form.formState.errors.root.message}</p> : null}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="ghost" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant={confirming ? (wouldDeny || (mode === "suspend" && !s.node.suspended) ? "danger" : "primary") : "secondary"} loading={mutation.isPending}>
            {confirming ? "Confirm and apply" : "Review change"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function EditThreshold({ s, onClose }: { s: NodeStatus; onClose: () => void }) {
  const api = useApi();
  const schema = z.object({ threshold: z.coerce.number().int().min(1).max(100), reason: reasonSchema });
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { threshold: s.threshold ?? 80, reason: "" } });
  const mutation = useFinancialMutation((v: z.output<typeof schema>) => api.setPolicy(s.node.node_id, { version: s.thresholdVersion, reason: v.reason, threshold: v.threshold, failure: "fail_closed" }), ["settings", "audit", "alerts"]);
  const submit = form.handleSubmit(async (v) => {
    try {
      await mutation.mutateAsync(v);
      toast.success("Alert threshold saved");
      onClose();
    } catch (e) {
      form.setError("root", { message: isApiError(e) && e.kind === "conflict" ? "The policy changed since you opened it. Reopen to edit the current version." : describeError(e) });
    }
  });
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Alert threshold · ${s.node.name}`} description="Raise an alert when committed spend reaches this share of the limit. The failure policy is set separately.">
      <form onSubmit={(e) => void submit(e)} className="space-y-4">
        <Field label="Threshold (%)" htmlFor="t-th" error={form.formState.errors.threshold?.message}><Input id="t-th" type="number" min={1} max={100} {...form.register("threshold")} /></Field>
        <Field label="Reason" htmlFor="t-r" error={form.formState.errors.reason?.message}><Input id="t-r" {...form.register("reason")} /></Field>
        {form.formState.errors.root ? <p role="alert" className="text-xs text-danger">{form.formState.errors.root.message}</p> : null}
        <div className="flex justify-end gap-2"><Button type="button" variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" loading={mutation.isPending}>Save threshold</Button></div>
      </form>
    </Modal>
  );
}

function CreateBudget({ parent, onClose, onCreated }: { parent?: NodeStatus; onClose: () => void; onCreated: (id: string) => void }) {
  const api = useApi();
  const schema = z.object({
    name: z.string().trim().min(1).max(120),
    limit: z.string().refine((v) => parseUsdInput(v) !== null && parseUsdInput(v)! > 0n, "Enter a positive USD amount"),
    window: z.enum(["day", "week", "month", "lifetime"]),
    selectorKey: z.enum(["", "project", "customer", "feature", "agent"]),
    selectorValue: z.string().trim().max(120),
    strict: z.boolean(),
    reason: reasonSchema,
  }).refine((v) => !v.selectorKey || v.selectorValue, { path: ["selectorValue"], message: "Enter the tag value to match" });
  const form = useForm<z.infer<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { name: "", limit: "", window: "month", selectorKey: "", selectorValue: "", strict: false, reason: "" } });
  const mutation = useFinancialMutation((v: z.infer<typeof schema>) => {
    const id = crypto.randomUUID();
    return api.createBudget(id, {
      version: 0, reason: v.reason, name: v.name, parent: parent?.node.node_id ?? null,
      selector: v.selectorKey ? { [v.selectorKey]: v.selectorValue } : {}, window: v.window, timezone: "UTC",
      limit_nano: parseUsdInput(v.limit)!, strict: v.strict,
    }).then(() => id);
  }, ["budgets", "counters", "audit"]);
  const limit = parseUsdInput(form.watch("limit")) ?? 0n;
  const submit = form.handleSubmit(async (v) => {
    try {
      const id = await mutation.mutateAsync(v);
      toast.success(`Budget “${v.name}” created`);
      onCreated(id);
      onClose();
    } catch (e) {
      form.setError("root", { message: describeError(e) });
    }
  });
  const e = form.formState.errors;
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={parent ? `New budget under ${parent.node.name}` : "New root budget"} description="Requests matching the selector are charged to this budget and every ancestor." width="max-w-xl">
      <form onSubmit={(ev) => void submit(ev)} className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Name" htmlFor="c-name" error={e.name?.message} className="sm:col-span-2"><Input id="c-name" {...form.register("name")} /></Field>
        <Field label="Limit per window (USD)" htmlFor="c-limit" error={e.limit?.message}><Input id="c-limit" inputMode="decimal" leading={<span className="text-fg-3">$</span>} {...form.register("limit")} /></Field>
        <Field label="Window" htmlFor="c-win"><select id="c-win" className="h-8 rounded-md border border-line bg-inset px-2 text-sm" {...form.register("window")}><option value="day">Daily</option><option value="week">Weekly</option><option value="month">Monthly</option><option value="lifetime">Lifetime</option></select></Field>
        <Field label="Match requests tagged" htmlFor="c-sk"><select id="c-sk" className="h-8 rounded-md border border-line bg-inset px-2 text-sm" {...form.register("selectorKey")}><option value="">All requests under the parent</option><option value="project">project =</option><option value="customer">customer =</option><option value="feature">feature =</option><option value="agent">agent =</option></select></Field>
        <Field label="Tag value" htmlFor="c-sv" error={e.selectorValue?.message}><Input id="c-sv" disabled={!form.watch("selectorKey")} {...form.register("selectorValue")} /></Field>
        <label className="flex items-start gap-2 text-xs text-fg-2 sm:col-span-2"><input type="checkbox" className="mt-0.5 accent-[var(--accent)]" {...form.register("strict")} /><span><b className="font-[560] text-fg-1">Strict</b>: admit only requests with a verified upper bound on every billable dimension. Unbounded requests are denied.</span></label>
        <Field label="Reason" htmlFor="c-r" error={e.reason?.message} className="sm:col-span-2"><Input id="c-r" {...form.register("reason")} /></Field>
        {parent && limit > parent.limit ? <p className="rounded border border-warn/30 bg-warn-soft px-2 py-1 text-xs text-warn sm:col-span-2">This limit exceeds the parent's ({formatUsd(parent.limit)}). The parent remains the binding constraint.</p> : null}
        {e.root ? <p role="alert" className="text-xs text-danger sm:col-span-2">{e.root.message}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button type="button" variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" loading={mutation.isPending}>Create budget</Button></div>
      </form>
    </Modal>
  );
}
