import { WithoutDetailNote } from "../shared/WithoutDetailNote";
import { PositionStatement } from "./PositionStatement";
import { AlertTriangle, ArrowRight, Ban, CircleHelp, Clock, FileWarning, Receipt, ScanSearch, Sparkles, TrendingUp, X } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router";
import { period, useOverview, useRecords, useSpending } from "@/api/queries";
import type { AuditRow, HealthRow, Report } from "@/api/types";
import { useChartTheme, assignColors } from "@/charts/theme";
import { Money, Delta, Meter, Swatch, FIN_LABEL, type FinancialKind } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Tip } from "@/design/overlay";
import { Button, Segmented, Skeleton, Divider } from "@/design/primitives";
import { Badge, HealthBadge } from "@/design/status";
import { ErrorState, EmptyState } from "@/design/states";
import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatUsd, nano, nanoOrZero, shareTenths, formatTenthsPercent } from "@/lib/money";
import { DAY, bucketStep, defaultGranularity, fmtBucket, fmtFull, rangeLabel, relative, type Granularity } from "@/lib/time";
import { useUi } from "@/state/ui";
import { FilterBar, filtersToPeriod, useFilters } from "../shared/filters";
import { useBudgetStatus } from "../shared/budget";
import { CONDITION_TEXT, conditionOf, useBudgetModel } from "../shared/budgetModel";
import { BREAKDOWNS, findAnomalies, useSpendSeries, type Breakdown } from "../shared/series";
import { Legend, SpendChart, type ChartKind } from "../shared/SpendChart";
import { alertTitle } from "../alerts/describe";
import type { AlertRow } from "@/api/types";

export function OverviewPage() {
  const range = useUi((s) => s.range);
  const askAgent = useUi((s) => s.askAgent);
  const designPreview = useUi((s) => s.designPreview);
  const [filters] = useFilters();
  const p = period(range, { ...filtersToPeriod(filters) });
  const overview = useOverview(p);
  const orgs = useRecords("organizations", { limit: 1 });

  return (
    <Page>
      <PageHeader
        title="Overview"
        description={
          <>
            {orgs.data?.items[0]?.name ?? "Organization"} · {rangeLabel(range)}
            {overview.data ? <> · as of {fmtFull(overview.data.as_of).slice(-12)}</> : null}
          </>
        }
        actions={
          <>
            <FilterBar />
            <Button
              size="sm"
              variant="outline"
              icon={<Sparkles className="size-3.5 text-accent" />}
              onClick={() => askAgent("Summarize spending for this period and explain what changed.", [{ id: "range", kind: "range", label: rangeLabel(range), filter: { start: range.start, end: range.end } }])}
            >
              Explain this period
            </Button>
          </>
        }
      />
      <Hero />
      {designPreview ? <PositionStatement /> : null}
      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-3">
        <BudgetUtilization />
        <WhatChanged />
        <NeedsAttention />
      </div>
      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-[1.25fr_1fr]">
        <TopSpenders />
        <div className="grid grid-cols-1 gap-4">
          <RecentActivity />
          <HealthSummary />
        </div>
      </div>
    </Page>
  );
}

// ---------------------------------------------------------------------------------------------

function Hero() {
  const range = useUi((s) => s.range);
  const askAgent = useUi((s) => s.askAgent);
  const [filters] = useFilters();
  const navigate = useNavigate();
  const [breakdown, setBreakdown] = useState<Breakdown>("none");
  const [granularity, setGranularity] = useState<Granularity | null>(null);
  const [kind, setKind] = useState<ChartKind>("area");
  const [compare, setCompare] = useState(true);
  const [selected, setSelected] = useState<number | null>(null);
  const g = granularity ?? defaultGranularity(range);
  const theme = useChartTheme();

  const p = period(range, filtersToPeriod(filters));
  const overview = useOverview(p);
  const series = useSpendSeries(range, g, breakdown, filters, compare && breakdown === "none");
  const audit = useRecords("audit", { q: "budget", limit: 50 });
  const annotations = useMemo(
    () =>
      ((audit.data?.items ?? []) as AuditRow[])
        .filter((a) => (a.resource === "budget" || a.resource === "approval") && a.changed_at >= range.start && a.changed_at < range.end)
        .slice(0, 4)
        .map((a) => ({ at: Date.parse(a.changed_at), label: a.resource === "approval" ? "Approved change" : "Budget change" })),
    [audit.data, range.start, range.end],
  );

  const cur = overview.data?.current;
  const prev = overview.data?.previous;
  const confirmed = nano(cur?.confirmed_nano);
  const change = changeTenthsPercent(confirmed, nano(prev?.confirmed_nano));
  const colors = assignColors(theme, series.series.map((s) => s.key));

  const sel = selected !== null && selected < series.buckets.length ? selected : null;
  const selStart = sel !== null ? series.buckets[sel]! : null;
  const selEnd = sel !== null ? (series.buckets[sel + 1] ?? selStart! + bucketStep(g)) : null;
  const anomalies = findAnomalies(series.total);

  return (
    <Panel bodyClassName="flex flex-col">
      <div className="flex flex-col gap-4 px-5 pb-2 pt-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <div className="flex items-center gap-2 text-xs text-fg-3">
            <Swatch kind="confirmed" />Confirmed spend
            <Tip content="Charges backed by provider-reported usage (E1) and settled. Excludes holds, uncertain and provisional amounts."><CircleHelp className="size-3.5 cursor-help text-fg-4" /></Tip>
          </div>
          <div className="mt-1 flex flex-wrap items-baseline gap-x-3 gap-y-1">
            {overview.isPending ? <Skeleton className="h-10 w-48" /> : <Money nano={confirmed} digits={2} flash className="text-[38px] font-[600] leading-[44px] tracking-[-0.035em] text-fg-1" />}
            {overview.data ? (
              <span className="flex items-center gap-1.5 text-sm text-fg-3">
                <Delta tenths={change} label="Change from previous period" className="text-sm" />
                <span>vs previous period · <Money nano={nano(prev?.confirmed_nano)} digits={2} className="text-fg-2" /></span>
              </span>
            ) : null}
          </div>
          <WithoutDetailNote totals={cur} />
          {anomalies.length && breakdown === "none" ? (
            <button
              type="button"
              onClick={() => setSelected(anomalies[anomalies.length - 1]!)}
              className="mt-2 inline-flex items-center gap-1.5 rounded-md border border-warn/30 bg-warn-soft px-2 py-1 text-xs text-warn hover:brightness-105"
            >
              <TrendingUp className="size-3.5" />
              Unusual spend on {fmtBucket(series.buckets[anomalies[anomalies.length - 1]!]!, g)}
              {(() => {
                const i = anomalies[anomalies.length - 1]!;
                const d = i > 0 ? changeTenthsPercent(series.total[i]!, series.total[i - 1]!) : null;
                return d !== null ? <span className="num">({formatTenthsPercent(d)} vs prior {g})</span> : null;
              })()}
            </button>
          ) : null}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-1.5 text-xs text-fg-3">
            Breakdown
            <select
              value={breakdown}
              onChange={(e) => setBreakdown(e.target.value as Breakdown)}
              className="h-7 rounded-md border border-line bg-inset px-2 text-xs text-fg-1 outline-none hover:border-line-strong"
            >
              {BREAKDOWNS.map((b) => <option key={b.value} value={b.value}>{b.label}</option>)}
            </select>
          </label>
          <Segmented label="Granularity" value={g} onChange={(v) => { setGranularity(v); setSelected(null); }} options={[{ value: "hour", label: "Hour" }, { value: "day", label: "Day" }, { value: "week", label: "Week" }]} />
          <Segmented label="Chart type" value={kind} onChange={setKind} options={[{ value: "area", label: "Area" }, { value: "line", label: "Line" }, { value: "bar", label: "Bar" }]} />
          <label className={cn("flex items-center gap-1.5 text-xs", breakdown === "none" ? "text-fg-2" : "text-fg-4")} title={breakdown === "none" ? undefined : "Comparison is shown for the total only"}>
            <input type="checkbox" className="accent-[var(--accent)]" checked={compare} disabled={breakdown !== "none"} onChange={(e) => setCompare(e.target.checked)} />
            Compare previous
          </label>
        </div>
      </div>

      {sel !== null && selStart !== null && selEnd !== null ? (
        <div className="mx-5 mb-1 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-md border border-accent-line/50 bg-accent-soft/40 px-3 py-2 text-xs">
          <span className="font-[560] text-fg-1">{fmtBucket(selStart, g)}</span>
          <span className="text-fg-2">Confirmed <Money nano={series.total[sel] ?? 0n} className="text-fg-1" /></span>
          {sel > 0 ? <span className="text-fg-2">vs prior {g} <Delta tenths={changeTenthsPercent(series.total[sel] ?? 0n, series.total[sel - 1] ?? 0n)} /></span> : null}
          <span className="ms-auto flex flex-wrap gap-1.5">
            <Button size="xs" variant="outline" icon={<ScanSearch className="size-3" />} onClick={() => navigate(`/requests?from=${new Date(selStart).toISOString()}&to=${new Date(selEnd).toISOString()}`)}>Requests</Button>
            <Button size="xs" variant="outline" onClick={() => navigate(`/analytics?from=${new Date(selStart).toISOString()}&to=${new Date(selEnd).toISOString()}&group=project`)}>Break down</Button>
            <Button
              size="xs"
              variant="primary"
              icon={<Sparkles className="size-3" />}
              onClick={() =>
                askAgent(`Why did spending change on ${fmtBucket(selStart, g)}?`, [
                  { id: "interval", kind: "interval", label: fmtBucket(selStart, g), filter: { start: new Date(selStart).toISOString(), end: new Date(selEnd).toISOString() } },
                ])
              }
            >
              Ask agent
            </Button>
            <button type="button" aria-label="Clear selection" className="rounded p-1 text-fg-3 hover:bg-bg-3" onClick={() => setSelected(null)}><X className="size-3.5" /></button>
          </span>
        </div>
      ) : null}

      <div className="px-3">
        {series.error ? (
          <ErrorState error={series.error} retry={series.refetch} />
        ) : series.loading && !series.total.length ? (
          <Skeleton className="mx-2 mb-4 h-[300px]" />
        ) : (
          <SpendChart data={series} granularity={g} kind={kind} height={300} annotations={annotations} selected={sel} onSelectBucket={setSelected} />
        )}
      </div>
      <div className="flex min-h-8 flex-wrap items-center justify-between gap-2 px-5 pb-3 text-[11px] text-fg-4">
        {series.series.length ? (
          <Legend items={series.series.map((s) => ({ key: s.key, color: colors.get(s.key)!, value: formatUsd(s.values.reduce((a, b) => a + b, 0n), { compact: true }) }))} />
        ) : (
          <span className="flex items-center gap-3">
            <span className="flex items-center gap-1.5"><span className="h-0.5 w-3 rounded bg-confirmed" />Confirmed</span>
            {compare ? <span className="flex items-center gap-1.5"><span className="w-3 border-t border-dashed border-fg-3" />Previous period</span> : null}
            {anomalies.length ? <span className="flex items-center gap-1.5"><span className="size-2 rounded-full bg-warn" />Unusual (&gt; 3σ)</span> : null}
          </span>
        )}
        <span>{series.coverage ? `Basis: ${series.coverage}` : null} Drag the slider to zoom · click to inspect.</span>
      </div>
      <Divider />
      <KpiStrip />
    </Panel>
  );
}

function KpiStrip() {
  const range = useUi((s) => s.range);
  const [filters] = useFilters();
  const overview = useOverview(period(range, filtersToPeriod(filters)));
  const budget = useBudgetStatus(filters.node);
  const cur = overview.data?.current;
  const prev = overview.data?.previous;
  const requests = cur?.requests ?? null;
  const deniedShare = cur && cur.requests ? shareTenths(BigInt(cur.denied), BigInt(cur.requests)) : null;

  return (
    <div className="grid grid-cols-2 divide-line md:grid-cols-3 xl:grid-cols-5 xl:divide-x [&>*]:border-line [&>*]:px-5 [&>*]:py-3.5">
      <div className="col-span-2 md:col-span-1">
        <div className="flex items-center justify-between text-xs text-fg-3">
          <span>Budget available</span>
          {budget.node ? <Link to="/budgets" className="truncate text-[11px] text-fg-4 hover:text-fg-2">{budget.node.name}</Link> : null}
        </div>
        {budget.loading ? <Skeleton className="mt-2 h-6 w-28" /> : budget.node ? (
          <>
            <div className="mt-1 flex items-baseline gap-2">
              <Money nano={budget.remaining} digits={2} className={cn("text-xl font-[560] tracking-[-0.02em]", budget.remaining < 0n ? "text-danger" : "text-fg-1")} />
              <span className="text-xs text-fg-3">of <Money nano={budget.limit} digits={0} /></span>
            </div>
            <Meter className="mt-2" limit={budget.limit} spent={budget.spent} held={budget.held} uncertain={budget.uncertain} provisional={budget.provisional} threshold={null} />
            <div className="mt-1.5 text-[11px] text-fg-3">{budget.projection}</div>
          </>
        ) : <div className="mt-1 text-sm text-fg-3">No budget configured</div>}
      </div>
      <div>
        <div className="text-xs text-fg-3">Commitments & exposure</div>
        {overview.isPending ? <Skeleton className="mt-2 h-6 w-24" /> : (
          <ul className="mt-1.5 space-y-1 text-xs">
            {([
              ["held", budget.held],
              ["uncertain", nano(cur?.uncertain_nano)],
              ["provisional", nano(cur?.provisional_nano)],
            ] as [FinancialKind, bigint | null][]).map(([k, v]) => (
              <li key={k} className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-fg-2"><Swatch kind={k} />{FIN_LABEL[k]}</span>
                <Money nano={v} className="text-fg-1" />
              </li>
            ))}
          </ul>
        )}
      </div>
      <div>
        <div className="text-xs text-fg-3">Requests</div>
        {overview.isPending ? <Skeleton className="mt-2 h-6 w-20" /> : (
          <>
            <div className="num mt-1 text-xl font-[560] tracking-[-0.02em]">{requests?.toLocaleString("en-US") ?? "—"}</div>
            <div className="mt-0.5 flex items-center gap-1.5 text-xs text-fg-3">
              <Delta tenths={changeTenthsPercent(BigInt(cur?.requests ?? 0), prev?.requests ? BigInt(prev.requests) : null)} />
              vs previous · {cur?.holds ?? 0} in flight
            </div>
          </>
        )}
      </div>
      <div>
        <div className="text-xs text-fg-3">Denied by budget</div>
        {overview.isPending ? <Skeleton className="mt-2 h-6 w-16" /> : (
          <>
            <div className="mt-1 flex items-baseline gap-2">
              <span className={cn("num text-xl font-[560] tracking-[-0.02em]", (cur?.denied ?? 0) > 0 ? "text-danger" : "text-fg-1")}>{cur?.denied.toLocaleString("en-US") ?? "—"}</span>
              <span className="num text-xs text-fg-3">{formatTenthsPercent(deniedShare, false)} of requests</span>
            </div>
            <Link to="/requests?state=DENIED" className="mt-0.5 inline-flex items-center gap-1 text-xs text-fg-3 hover:text-fg-1">Inspect denials <ArrowRight className="size-3" /></Link>
          </>
        )}
      </div>
      <div>
        <div className="text-xs text-fg-3">Cost per accepted request</div>
        {overview.isPending ? <Skeleton className="mt-2 h-6 w-20" /> : (
          <>
            <Money nano={nano(cur?.cost_per_accepted_nano)} className="mt-1 block text-xl font-[560] tracking-[-0.02em]" />
            <div className="mt-0.5 flex items-center gap-1.5 text-xs text-fg-3">
              <Delta tenths={changeTenthsPercent(nano(cur?.cost_per_accepted_nano), nano(prev?.cost_per_accepted_nano))} /> vs previous
            </div>
          </>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------

function BudgetUtilization() {
  const { ordered, loading, error, refetch } = useBudgetModel();
  const rows = ordered.filter((s) => !s.archived).sort((a, b) => Number((b.share ?? 0n) - (a.share ?? 0n)));
  return (
    <Panel title="Budget utilization" description="Current window · confirmed + holds + uncertain" actions={<Button asChild size="xs" variant="ghost"><Link to="/budgets">Manage</Link></Button>}>
      {error ? <ErrorState error={error} retry={refetch} compact /> : loading ? (
        <div className="space-y-3 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-8" />)}</div>
      ) : rows.length === 0 ? (
        <EmptyState compact title="No budgets yet">Create a budget to enforce limits before requests are dispatched.</EmptyState>
      ) : (
        <ul className="divide-y divide-line/70">
          {rows.slice(0, 6).map((r) => (
            <li key={r.node.node_id} className="px-4 py-2.5">
              <div className="mb-1.5 flex items-center justify-between gap-2 text-[13px]">
                <span className="flex min-w-0 items-center gap-1.5">
                  <span className="truncate text-fg-1">{r.node.name}</span>
                  {r.node.strict ? <Badge tone="neutral" title="Strict: admission requires a verified bound">strict</Badge> : null}
                  {r.node.suspended ? <Badge tone="warn">suspended</Badge> : null}
                </span>
                <span className={cn("num text-xs", CONDITION_TEXT[conditionOf(r)])}>{formatTenthsPercent(r.share, false)}</span>
              </div>
              <Meter limit={r.limit} spent={r.confirmed + r.provisional} held={r.held} uncertain={r.uncertain} provisional={r.provisional} threshold={r.threshold} />
              <div className="mt-1 flex justify-between text-[11px] text-fg-3">
                <span><Money nano={r.committed} /> of <Money nano={r.limit} digits={0} />{r.perScope && r.scopes[0] ? <> · fullest: {r.scopes[0].label}</> : null}</span>
                <span>{r.node.window_kind}</span>
              </div>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}


function deltas(cur: Report | undefined, prev: Report | undefined) {
  const map = new Map<string, { cur: bigint; prev: bigint }>();
  for (const p of cur?.points ?? []) map.set(p.label ?? "(unattributed)", { cur: nanoOrZero(p.confirmed_nano), prev: 0n });
  for (const p of prev?.points ?? []) {
    const k = p.label ?? "(unattributed)";
    const e = map.get(k) ?? { cur: 0n, prev: 0n };
    e.prev = nanoOrZero(p.confirmed_nano);
    map.set(k, e);
  }
  return [...map.entries()].map(([label, v]) => ({ label, ...v, diff: v.cur - v.prev })).sort((a, b) => {
    const x = a.diff < 0n ? -a.diff : a.diff;
    const y = b.diff < 0n ? -b.diff : b.diff;
    return y > x ? 1 : y < x ? -1 : 0;
  });
}

function WhatChanged() {
  const range = useUi((s) => s.range);
  const [filters] = useFilters();
  const [dim, setDim] = useState<"project" | "model" | "customer">("project");
  const base = filtersToPeriod(filters);
  const prevRange = { start: new Date(2 * Date.parse(range.start) - Date.parse(range.end)).toISOString(), end: range.start };
  const cur = useSpending(period(range, { ...base, group: dim, limit: 200 }));
  const prev = useSpending(period(prevRange, { ...base, group: dim, limit: 200 }));
  const rows = deltas(cur.data, prev.data).filter((r) => r.diff !== 0n).slice(0, 6);
  const max = rows.reduce((m, r) => (r.diff < 0n ? (-r.diff > m ? -r.diff : m) : r.diff > m ? r.diff : m), 1n);
  return (
    <Panel title="Largest cost changes" description="Versus previous period" actions={<Segmented size="xs" label="Dimension" value={dim} onChange={setDim} options={[{ value: "project", label: "Project" }, { value: "model", label: "Model" }, { value: "customer", label: "Customer" }]} />}>
      {cur.error ? <ErrorState error={cur.error} compact /> : cur.isPending || prev.isPending ? (
        <div className="space-y-3 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-7" />)}</div>
      ) : rows.length === 0 ? (
        <EmptyState compact title="No changes">Spending is identical to the previous period, or there is no spend yet.</EmptyState>
      ) : (
        <ul className="divide-y divide-line/70">
          {rows.map((r) => {
            const up = r.diff > 0n;
            const width = Number(((up ? r.diff : -r.diff) * 1000n) / max) / 10;
            return (
              <li key={r.label} className="grid grid-cols-[1fr_auto] items-center gap-x-3 px-4 py-2">
                <Link to={`/analytics?group=${dim}&tag=${dim === "model" ? "" : dim}&value=${encodeURIComponent(r.label)}${dim === "model" ? `&model=${encodeURIComponent(r.label)}` : ""}`} className="truncate text-[13px] text-fg-1 hover:underline">{r.label}</Link>
                <span className={cn("num text-end text-xs", up ? "text-warn" : "text-ok")}>{formatUsd(r.diff, { signed: true })}</span>
                <div className="col-span-2 mt-1 flex items-center gap-2">
                  <div className="h-1 flex-1 overflow-hidden rounded-full bg-bg-3">
                    <div className={cn("h-full rounded-full", up ? "bg-warn/70" : "bg-ok/70")} style={{ width: `${Math.max(2, width)}%` }} />
                  </div>
                  <span className="num w-14 text-end text-[11px] text-fg-3">{r.prev === 0n ? "new" : formatTenthsPercent(changeTenthsPercent(r.cur, r.prev))}</span>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Panel>
  );
}

function NeedsAttention() {
  const range = useUi((s) => s.range);
  const askAgent = useUi((s) => s.askAgent);
  const overview = useOverview(period(range));
  const alerts = useRecords("alerts", { limit: 20 });
  const recon = useRecords("audit", { q: "reconciliation", limit: 100 });
  const cur = overview.data?.current;
  const items: { icon: React.ReactNode; tone: "danger" | "warn" | "info"; label: string; title: React.ReactNode; to?: string; action?: () => void }[] = [];
  const critical = ((alerts.data?.items ?? []) as AlertRow[]).filter((a) => alertTitle(a).severity === "critical" && Date.now() - Date.parse(a.created_at) < 3 * DAY);
  for (const a of critical.slice(0, 2)) items.push({ icon: <AlertTriangle />, tone: "danger", label: "Critical", title: alertTitle(a).title, to: `/alerts?id=${a.alert_id}` });
  if (cur && nanoOrZero(cur.uncertain_nano) > 0n) items.push({ icon: <CircleHelp />, tone: "warn", label: "Exposure", title: <>Uncertain exposure of <Money nano={nano(cur.uncertain_nano)} /> awaiting evidence</>, to: "/uncertain" });
  if (cur && cur.denied > 0) items.push({ icon: <Ban />, tone: "warn", label: "Denials", title: <>{cur.denied.toLocaleString("en-US")} requests denied by budget enforcement</>, to: "/requests?state=DENIED" });
  if (cur && cur.unpriced > 0) items.push({ icon: <FileWarning />, tone: "warn", label: "Unpriced", title: <>{cur.unpriced} requests with usage that has no matching price</>, to: "/uncertain?tab=unpriced" });
  if (cur && nanoOrZero(cur.provisional_nano) > 0n) items.push({ icon: <Clock />, tone: "info", label: "Provisional", title: <><Money nano={nano(cur.provisional_nano)} /> charged provisionally (reversible)</>, to: "/uncertain?tab=provisional" });
  const discrepancies = ((recon.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "reconciliation" && r.configuration.outcome && r.configuration.outcome !== "matched" && Date.now() - Date.parse(r.changed_at) < 14 * DAY);
  if (discrepancies.length) items.push({ icon: <Receipt />, tone: "info", label: "Billing", title: <>{discrepancies.length} provider-day{discrepancies.length > 1 ? "s" : ""} differ from internal accounting</>, to: "/reconciliation" });
  const toneCls = { danger: "text-danger bg-danger-soft border-danger/25", warn: "text-warn bg-warn-soft border-warn/25", info: "text-info bg-info-soft border-info/25" };
  return (
    <Panel title="Needs attention" description="From recorded state only" actions={items.length ? <Badge tone={items.some((i) => i.tone === "danger") ? "danger" : "warn"}>{items.length}</Badge> : null}>
      {overview.isPending ? (
        <div className="space-y-3 p-4">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-9" />)}</div>
      ) : items.length === 0 ? (
        <EmptyState compact title="Nothing needs attention">No uncertain exposure, denials, unpriced usage or billing discrepancies in this period.</EmptyState>
      ) : (
        <ul className="divide-y divide-line/70">
          {items.map((it, i) => (
            <li key={i} className="group flex items-start gap-3 px-4 py-2.5">
              <span className={cn("mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md border [&_svg]:size-3.5", toneCls[it.tone])} role="img" aria-label={it.label}>{it.icon}</span>
              <div className="min-w-0 flex-1">
                <div className="text-[13px] leading-5 text-fg-1">{it.title}</div>
                <div className="mt-0.5 flex gap-3 text-xs">
                  {it.to ? <Link to={it.to} className="text-fg-3 hover:text-fg-1">Review</Link> : null}
                  <button type="button" className="text-accent hover:underline" onClick={() => askAgent(`Explain: ${typeof it.title === "string" ? it.title : it.label}`)}>Ask agent</button>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

function TopSpenders() {
  const range = useUi((s) => s.range);
  const [filters] = useFilters();
  const theme = useChartTheme();
  const base = filtersToPeriod(filters);
  const projects = useSpending(period(range, { ...base, group: "project", limit: 100 }));
  const models = useSpending(period(range, { ...base, group: "model", limit: 100 }));
  const overview = useOverview(period(range, base));
  const total = nano(overview.data?.current.confirmed_nano) ?? 0n;
  const sorted = (r?: Report) => [...(r?.points ?? [])].sort((a, b) => (nanoOrZero(b.confirmed_nano) > nanoOrZero(a.confirmed_nano) ? 1 : -1));
  const modelColors = assignColors(theme, (models.data?.points ?? []).map((p) => p.label ?? "(unattributed)"));
  return (
    <Panel title="Where the money goes" description="Share of confirmed spend in the selected range" actions={<Button asChild size="xs" variant="ghost"><Link to="/analytics">Open analytics</Link></Button>}>
      <div className="grid md:grid-cols-2 md:divide-x md:divide-line">
        <div className="min-w-0">
          <div className="eyebrow px-4 pt-3">Top projects</div>
          {projects.isPending ? <div className="space-y-2 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-6" />)}</div> : (
            <table className="mt-1 w-full text-[13px]">
              <tbody>
                {sorted(projects.data).slice(0, 6).map((p) => {
                  const v = nanoOrZero(p.confirmed_nano);
                  const share = shareTenths(v, total);
                  return (
                    <tr key={p.label ?? "null"} className="hover:bg-bg-2">
                      <td className="max-w-0 truncate py-1.5 ps-4 pe-2">
                        <Link to={`/projects?name=${encodeURIComponent(p.label ?? "")}`} className="text-fg-1 hover:underline">{p.label ?? <span className="italic text-fg-3">unattributed</span>}</Link>
                        <div className="mt-1 h-1 overflow-hidden rounded-full bg-bg-3"><div className="h-full rounded-full bg-confirmed" style={{ width: `${Number(share ?? 0n) / 10}%` }} /></div>
                      </td>
                      <td className="w-24 py-1.5 pe-2 text-end"><Money nano={v} /></td>
                      <td className="num w-14 py-1.5 pe-4 text-end text-xs text-fg-3">{formatTenthsPercent(share, false)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
        <div className="min-w-0">
          <div className="eyebrow px-4 pt-3">Most expensive models</div>
          {models.isPending ? <div className="space-y-2 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-6" />)}</div> : (
            <ul className="mt-1 pb-2">
              {sorted(models.data).slice(0, 6).map((p) => {
                const v = nanoOrZero(p.confirmed_nano);
                const share = shareTenths(v, total);
                const label = p.label ?? "(unattributed)";
                return (
                  <li key={label} className="flex items-center gap-2 px-4 py-1.5 text-[13px] hover:bg-bg-2">
                    <span className="size-2 shrink-0 rounded-[2px]" style={{ background: modelColors.get(label) }} />
                    <Link to={`/analytics?group=model&model=${encodeURIComponent(label)}`} className="min-w-0 flex-1 truncate font-mono text-xs text-fg-1 hover:underline">{label}</Link>
                    <Money nano={v} className="text-xs" />
                    <span className="num w-12 text-end text-xs text-fg-3">{formatTenthsPercent(share, false)}</span>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>
    </Panel>
  );
}

function RecentActivity() {
  // Sign-ins are access events, not financial ones; the records API cannot exclude them, so over-fetch and filter.
  const audit = useRecords("audit", { limit: 40 });
  const items = ((audit.data?.items ?? []) as AuditRow[]).filter((a) => a.resource !== "session").slice(0, 8);
  const describe = (a: AuditRow): string => {
    switch (a.resource) {
      case "budget": return a.configuration.limit_nano ? `Budget limit set to ${formatUsd(nano(String(a.configuration.limit_nano)), { digits: 2 })}` : "Budget configuration changed";
      case "approval": return "Agent proposal approved";
      case "proposal": return "Agent proposal prepared";
      case "reconciliation": return `Reconciled ${a.target} · ${String(a.configuration.outcome ?? "").replace("_", " ")}`;
      case "Policy": return `Alert threshold set to ${String(a.configuration.threshold)}%`;
      case "credential": return "API key changed";
      case "session": return "Console sign-in";
      case "active": return "Price catalog activated";
      default: return `${a.resource} updated`;
    }
  };
  return (
    <Panel title="Recent financial activity" actions={<Button asChild size="xs" variant="ghost"><Link to="/audit">Audit log</Link></Button>}>
      {audit.isError ? <ErrorState error={audit.error} compact /> : audit.isPending ? <div className="space-y-2 p-4">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-6" />)}</div> : items.length === 0 ? <EmptyState compact title="No activity yet" /> : (
        <ol className="relative px-4 py-2">
          {items.map((a, i) => (
            <li key={`${a.resource}-${a.target}-${a.version}-${i}`} className="relative flex gap-3 pb-2.5 last:pb-0">
              <span className="relative mt-1.5 flex flex-col items-center">
                <span className="size-1.5 rounded-full bg-fg-4" />
                {i < items.length - 1 ? <span className="absolute top-2.5 h-[calc(100%+2px)] w-px bg-line" /> : null}
              </span>
              <div className="min-w-0 flex-1">
                <div className="truncate text-[13px] text-fg-1">{describe(a)}</div>
                <div className="truncate text-[11px] text-fg-3">{a.actor} · {relative(a.changed_at)}{a.reason ? ` · “${a.reason}”` : ""}</div>
              </div>
            </li>
          ))}
        </ol>
      )}
    </Panel>
  );
}

function HealthSummary() {
  const health = useRecords("health", { limit: 1 }, { refetchInterval: 30_000 });
  const h = health.data?.items[0] as HealthRow | undefined;
  const status = !h ? "unknown" : h.audit_findings > 0 ? "danger" : h.backlog > 1000 || (h.oldest_pending_seconds ?? 0) > 300 ? "warn" : "ok";
  return (
    <Panel title="Operational health" actions={<Button asChild size="xs" variant="ghost"><Link to="/health">Details</Link></Button>}>
      {health.isError ? <ErrorState error={health.error} compact /> : health.isPending ? <Skeleton className="m-4 h-16" /> : !h ? <EmptyState compact title="Status not reported" /> : (
        <div className="grid grid-cols-2 gap-x-4 gap-y-3 p-4 text-xs sm:grid-cols-4">
          <div className="col-span-2 flex items-center gap-2 sm:col-span-4">
            <HealthBadge health={status} />
            <span className="text-fg-3">Durability <span className="font-mono text-fg-1">{h.mode}</span>{h.strict_ok ? " · strict budgets enabled" : " · strict budgets unavailable"}</span>
          </div>
          <Metric label="Event backlog" value={h.backlog.toLocaleString("en-US")} />
          <Metric label="Oldest pending" value={h.oldest_pending_seconds === null ? "none" : `${h.oldest_pending_seconds}s`} />
          <Metric label="Facts posted / min" value={h.facts_posted_last_minute.toLocaleString("en-US")} />
          <Metric label="Audit findings" value={String(h.audit_findings)} tone={h.audit_findings ? "danger" : undefined} />
        </div>
      )}
    </Panel>
  );
}

function Metric({ label, value, tone }: { label: string; value: string; tone?: "danger" }) {
  return (
    <div>
      <div className="text-fg-3">{label}</div>
      <div className={cn("num mt-0.5 text-sm text-fg-1", tone === "danger" && "text-danger")}>{value}</div>
    </div>
  );
}
