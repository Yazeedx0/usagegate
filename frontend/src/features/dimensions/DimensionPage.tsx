import { ArrowUpRight, Search, Sparkles } from "lucide-react";
import { useMemo, useState } from "react";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { useFinancialMutation } from "@/api/queries";
import { Modal } from "@/design/overlay";
import { toast } from "sonner";
import { Field } from "@/design/primitives";
import { parseUsdInput } from "@/lib/money";
import { Link, useSearchParams } from "react-router";
import { period, useRecords, useSpending } from "@/api/queries";
import type { CounterRow, Report } from "@/api/types";
import { assignColors, useChartTheme } from "@/charts/theme";
import { Delta, Meter, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Button, Input, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatTenthsPercent, nanoOrZero, shareTenths } from "@/lib/money";
import { defaultGranularity, previousRange, rangeLabel } from "@/lib/time";
import { useUi } from "@/state/ui";
import { openCounters, safeScope } from "../shared/budget";
import { useBudgetNodes, useFilters } from "../shared/filters";
import { SpendChart } from "../shared/SpendChart";
import { CustomerRegistry } from "../customers/CustomerRegistry";
import { useSpendSeries } from "../shared/series";

export function CustomersPage() {
  const [params] = useSearchParams();
  if (params.get("view") === "registry") return <CustomerRegistry />;
  return <DimensionPage tag="customer" title="Customers" description="Spend attributed through the customer tag. Untagged requests appear as unattributed: never assigned to a customer by estimate." />;
}
export function ProjectsPage() {
  return <ProjectSpend />;
}

function ProjectSpend() {
  const [creating, setCreating] = useState(false);
  const [filters] = useFilters();
  void filters;
  return (
    <>
      <DimensionPage tag="project" title="Projects" description="Spend attributed through the project tag, with the budgets that enforce each project." onNew={() => setCreating(true)} />
      {creating ? <CreateProject onClose={() => setCreating(false)} /> : null}
    </>
  );
}

function CreateProject({ onClose }: { onClose: () => void }) {
  const api = useApi();
  const { nodes } = useBudgetNodes();
  const [name, setName] = useState("");
  const [limit, setLimit] = useState("");
  const [parent, setParent] = useState(nodes.find((n) => n.parent_id === null)?.node_id ?? "");
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const parsed = parseUsdInput(limit);
  const valid = name.trim().length > 0 && parsed !== null && parsed > 0n && reason.trim().length >= 3;
  const m = useFinancialMutation(() => api.createProject(crypto.randomUUID(), { version: 0, reason: reason.trim(), name: name.trim(), limit_nano: parsed!, parent: parent || null }), ["budgets", "counters", "audit"]);
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="New project budget" description="Creates a project-scoped monthly budget. Requests tagged with the generated project identifier are enforced against this node and its ancestors." width="max-w-lg">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Project name" htmlFor="np-name" className="sm:col-span-2"><Input id="np-name" value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <Field label="Monthly limit (USD)" htmlFor="np-limit"><Input id="np-limit" inputMode="decimal" leading={<span className="text-fg-3">$</span>} value={limit} onChange={(e) => setLimit(e.target.value)} /></Field>
        <Field label="Parent budget" htmlFor="np-parent"><select id="np-parent" value={parent} onChange={(e) => setParent(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm"><option value="">Top level</option>{nodes.map((n) => <option key={n.node_id} value={n.node_id}>{n.name}</option>)}</select></Field>
        <Field label="Reason (audit log)" htmlFor="np-reason" className="sm:col-span-2"><Input id="np-reason" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        {error ? <p role="alert" className="text-xs text-danger sm:col-span-2">{error}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!valid} loading={m.isPending} onClick={() => { setError(null); m.mutate(undefined, { onSuccess: () => { toast.success("Project budget created"); onClose(); }, onError: (e) => setError(describeError(e)) }); }}>Create project</Button></div>
      </div>
    </Modal>
  );
}

interface Row { label: string | null; cur: bigint; prev: bigint; provisional: bigint }

function DimensionPage({ tag, title, description, onNew }: { tag: "customer" | "project"; title: string; description: string; onNew?: () => void }) {
  const range = useUi((s) => s.range);
  const [params, setParams] = useSearchParams();
  const [filter, setFilter] = useState("");
  const cur = useSpending(period(range, { group: tag, limit: 500 }));
  const prev = useSpending(period(previousRange(range), { group: tag, limit: 500 }));
  const rows = useMemo(() => merge(cur.data, prev.data), [cur.data, prev.data]);
  const total = rows.reduce((s, r) => s + r.cur, 0n);
  const selected = params.get("name") ?? rows[0]?.label ?? null;
  const shown = rows.filter((r) => !filter || (r.label ?? "unattributed").toLowerCase().includes(filter.toLowerCase()));
  return (
    <Page wide>
      <PageHeader
        title={title}
        description={<>{description} · {rangeLabel(range)}</>}
        actions={
          tag === "customer" ? (
            <Button asChild size="sm" variant="outline"><Link to="?view=registry">Manage customers &amp; plans</Link></Button>
          ) : onNew ? (
            <Button size="sm" variant="outline" onClick={onNew}>New project</Button>
          ) : null
        }
      />
      <div className="grid grid-cols-1 gap-4 items-start xl:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <Panel
          title={`${rows.length} ${tag === "customer" ? "customers" : "projects"}`}
          description="Confirmed spend versus the previous period"
          actions={<Input aria-label={`Filter ${title.toLowerCase()}`} className="h-7 w-44" leading={<Search className="size-3.5" />} value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter" />}
        >
          {cur.isError ? <ErrorState error={cur.error} retry={() => void cur.refetch()} /> : cur.isPending ? (
            <div className="space-y-2 p-4">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-8" />)}</div>
          ) : shown.length === 0 ? <EmptyState compact title="Nothing to show">No {tag} tags in this range.</EmptyState> : (
            <div className="max-h-[640px] overflow-auto" tabIndex={0} role="region" aria-label="Spend by dimension">
              <table className="w-full text-[13px]">
                <thead className="sticky top-0 z-10 bg-bg-1"><tr className="border-b border-line text-xs text-fg-3"><th className="px-4 py-2 text-start font-[550]">{tag === "customer" ? "Customer" : "Project"}</th><th className="px-3 py-2 text-end font-[550]">Confirmed</th><th className="px-3 py-2 text-end font-[550]">Change</th><th className="px-4 py-2 text-end font-[550]">Share</th></tr></thead>
                <tbody>
                  {shown.map((r) => {
                    const active = r.label === selected;
                    return (
                      <tr key={r.label ?? "null"} tabIndex={0} aria-selected={active} onClick={() => setParams({ name: r.label ?? "" }, { replace: true })} onKeyDown={(e) => e.key === "Enter" && setParams({ name: r.label ?? "" }, { replace: true })} className={cn("cursor-pointer border-b border-line/60 outline-none hover:bg-bg-2 focus-visible:bg-bg-2", active && "bg-accent-soft/40")}>
                        <td className="px-4 py-2">{r.label ?? <span className="italic text-fg-3">unattributed</span>}</td>
                        <td className="px-3 py-2 text-end"><Money nano={r.cur} /></td>
                        <td className="px-3 py-2 text-end">{r.prev === 0n ? (r.cur > 0n ? <Badge tone="info">new</Badge> : null) : <Delta tenths={changeTenthsPercent(r.cur, r.prev)} />}</td>
                        <td className="px-4 py-2">
                          <div className="flex items-center justify-end gap-2">
                            <span className="hidden h-1.5 w-16 overflow-hidden rounded-full bg-bg-3 sm:block"><span className="block h-full bg-confirmed" style={{ width: `${Number(shareTenths(r.cur, total) ?? 0n) / 10}%` }} /></span>
                            <span className="num w-12 text-end text-xs text-fg-3">{formatTenthsPercent(shareTenths(r.cur, total), false)}</span>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
        {selected !== null ? <Detail tag={tag} name={selected} row={rows.find((r) => r.label === selected)} total={total} /> : <Panel><EmptyState title="Select a row" /></Panel>}
      </div>
    </Page>
  );
}

function merge(cur?: Report, prev?: Report): Row[] {
  const m = new Map<string | null, Row>();
  for (const p of cur?.points ?? []) m.set(p.label, { label: p.label, cur: nanoOrZero(p.confirmed_nano), prev: 0n, provisional: nanoOrZero(p.provisional_nano) });
  for (const p of prev?.points ?? []) { const r = m.get(p.label) ?? { label: p.label, cur: 0n, prev: 0n, provisional: 0n }; r.prev = nanoOrZero(p.confirmed_nano); m.set(p.label, r); }
  return [...m.values()].sort((a, b) => (b.cur > a.cur ? 1 : b.cur < a.cur ? -1 : 0));
}

function Detail({ tag, name, row, total }: { tag: "customer" | "project"; name: string; row?: Row; total: bigint }) {
  const range = useUi((s) => s.range);
  const askAgent = useUi((s) => s.askAgent);
  const theme = useChartTheme();
  const filters = { tag, value: name } as const;
  const g = defaultGranularity(range);
  const series = useSpendSeries(range, g, "none", filters, true);
  const models = useSpending(period(range, { tag, value: name, group: "model", limit: 50 }));
  const second = useSpending(period(range, { tag, value: name, group: tag === "project" ? "customer" : "project", limit: 50 }));
  const retry = useSpending(period(range, { tag, value: name, group: "retry", limit: 5 }));
  const { nodes } = useBudgetNodes();
  const counters = useRecords("counters", { limit: 500 });
  const budgets = tag === "project"
    ? nodes.filter((n) => n.selector.project === name || n.name === name)
    : [];
  const open = nodes.flatMap((n) => openCounters(n, (counters.data?.items ?? []) as CounterRow[], Date.now()));
  const scoped = open.filter((c) => c.scope_key && safeScope(c.scope_key) === `${tag}=${name}`);
  const modelRows = [...(models.data?.points ?? [])].sort((a, b) => (nanoOrZero(b.confirmed_nano) > nanoOrZero(a.confirmed_nano) ? 1 : -1));
  const colors = assignColors(theme, modelRows.map((m) => m.label ?? "(unattributed)"));
  const mt = modelRows.reduce((s, m) => s + nanoOrZero(m.confirmed_nano), 0n);
  const retryNano = nanoOrZero(retry.data?.points.find((p) => p.label === "retry")?.confirmed_nano);
  const attemptsNano = (retry.data?.points ?? []).reduce((s, p) => s + nanoOrZero(p.confirmed_nano), 0n);
  const reqLink = `/requests?${tag}=${encodeURIComponent(name)}`;
  return (
    <div className="space-y-4">
      <Panel
        title={name}
        description={`${tag === "customer" ? "Customer" : "Project"} · ${formatTenthsPercent(shareTenths(row?.cur ?? 0n, total), false)} of organization spend`}
        actions={
          <>
            <Button asChild size="xs" variant="ghost"><Link to={reqLink}>Requests <ArrowUpRight className="size-3" /></Link></Button>
            <Button size="xs" variant="outline" icon={<Sparkles className="size-3 text-accent" />} onClick={() => askAgent(`Why did ${name}'s spending change, and which models drive it?`, [{ id: `${tag}-${name}`, kind: tag, label: `${tag}: ${name}`, filter: { tag, value: name } }])}>Investigate</Button>
          </>
        }
      >
        <div className="grid grid-cols-2 gap-px bg-line sm:grid-cols-4">
          {[
            ["Confirmed", <Money nano={row?.cur ?? 0n} digits={2} className="text-lg font-[560]" />],
            ["Previous period", <Money nano={row?.prev ?? 0n} digits={2} className="text-lg text-fg-2" />],
            ["Change", <Delta tenths={changeTenthsPercent(row?.cur ?? 0n, row?.prev ?? null)} className="text-lg" />],
            ["Retry share", retry.isPending ? <Skeleton className="h-6 w-12" /> : <span className="num text-lg">{formatTenthsPercent(shareTenths(retryNano, attemptsNano), false)}</span>],
          ].map(([l, v], i) => <div key={i} className="bg-bg-1 px-4 py-3"><div className="text-xs text-fg-3">{l}</div><div className="mt-0.5">{v}</div></div>)}
        </div>
        <div className="border-t border-line px-2 pt-2">
          {series.error ? <ErrorState error={series.error} compact /> : series.loading && !series.total.length ? <Skeleton className="m-2 h-[200px]" /> : <SpendChart data={series} granularity={g} height={200} showZoom={false} />}
        </div>
      </Panel>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Panel title="Models">
          {models.isPending ? <Skeleton className="m-4 h-24" /> : (
            <ul className="divide-y divide-line/60">
              {modelRows.slice(0, 8).map((m) => {
                const label = m.label ?? "(unattributed)";
                return (
                  <li key={label} className="flex items-center gap-2 px-4 py-1.5 text-xs">
                    <span className="size-2 rounded-[2px]" style={{ background: colors.get(label) }} />
                    <span className="min-w-0 flex-1 truncate font-mono">{label}</span>
                    <Money nano={nanoOrZero(m.confirmed_nano)} />
                    <span className="num w-11 text-end text-fg-3">{formatTenthsPercent(shareTenths(nanoOrZero(m.confirmed_nano), mt), false)}</span>
                  </li>
                );
              })}
            </ul>
          )}
        </Panel>
        <Panel title={tag === "project" ? "Customers in this project" : "Projects used"}>
          {second.isPending ? <Skeleton className="m-4 h-24" /> : (
            <ul className="divide-y divide-line/60">
              {[...(second.data?.points ?? [])].sort((a, b) => (nanoOrZero(b.confirmed_nano) > nanoOrZero(a.confirmed_nano) ? 1 : -1)).slice(0, 8).map((p) => (
                <li key={p.label ?? "null"} className="flex items-center justify-between px-4 py-1.5 text-xs">
                  {p.label ? <Link to={`/${tag === "project" ? "customers" : "projects"}?name=${encodeURIComponent(p.label)}`} className="truncate hover:underline">{p.label}</Link> : <span className="italic text-fg-3">unattributed</span>}
                  <Money nano={nanoOrZero(p.confirmed_nano)} />
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>
      {budgets.length || scoped.length ? (
        <Panel title="Enforcing budgets" actions={<Button asChild size="xs" variant="ghost"><Link to="/budgets">Budgets</Link></Button>}>
          <ul className="divide-y divide-line/60">
            {budgets.map((b) => {
              const c = open.find((row) => row.node_id === b.node_id && !row.scope_key);
              return (
                <li key={b.node_id} className="px-4 py-2.5">
                  <div className="mb-1 flex justify-between text-xs"><Link to={`/budgets?node=${b.node_id}`} className="font-[520] hover:underline">{b.name}</Link><Money nano={nanoOrZero(b.limit_nano)} digits={0} className="text-fg-3" /></div>
                  {c ? <Meter limit={nanoOrZero(c.limit_nano)} spent={nanoOrZero(c.spent_nano)} held={nanoOrZero(c.held_nano)} uncertain={nanoOrZero(c.uncertain_nano)} provisional={nanoOrZero(c.provisional_nano)} /> : <p className="text-[11px] text-fg-3">No counter in the current window yet.</p>}
                </li>
              );
            })}
            {scoped.map((c) => (
              <li key={c.node_id + c.scope_key} className="px-4 py-2.5">
                <div className="mb-1 flex justify-between text-xs"><Link to={`/budgets?node=${c.node_id}`} className="font-[520] hover:underline">{nodes.find((n) => n.node_id === c.node_id)?.name ?? "Budget"} <span className="text-fg-3">· per-{tag} scope</span></Link><Money nano={nanoOrZero(c.limit_nano)} digits={0} className="text-fg-3" /></div>
                <Meter limit={nanoOrZero(c.limit_nano)} spent={nanoOrZero(c.spent_nano)} held={nanoOrZero(c.held_nano)} uncertain={nanoOrZero(c.uncertain_nano)} provisional={nanoOrZero(c.provisional_nano)} />
              </li>
            ))}
          </ul>
        </Panel>
      ) : null}
    </div>
  );
}
