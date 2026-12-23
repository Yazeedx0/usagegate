import { ChevronRight, Download, Link2, Sparkles, Table2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { period, useOverview, useSpending } from "@/api/queries";
import type { Group, Report } from "@/api/types";
import { EChart } from "@/charts/EChart";
import { assignColors, axisCommon, escapeHtml, tooltipBase, tooltipHtml, useChartTheme } from "@/charts/theme";
import { Money, copyText } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Button, Segmented, Skeleton } from "@/design/primitives";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { formatTenthsPercent, formatUsd, nanoOrZero, shareTenths, toChartValue } from "@/lib/money";
import { DAY, defaultGranularity, parseBucket, rangeLabel, type Granularity } from "@/lib/time";
import { useUi } from "@/state/ui";
import { FilterBar, filtersToPeriod, useFilters, type Filters } from "../shared/filters";
import { Legend, SpendChart, type ChartKind } from "../shared/SpendChart";
import { useSpendSeries, type Breakdown } from "../shared/series";

type Dim = Exclude<Group, "hour" | "day" | "week" | "month">;
const DIMS: { value: Dim; label: string }[] = [
  { value: "project", label: "Project" },
  { value: "customer", label: "Customer" },
  { value: "model", label: "Model" },
  { value: "provider", label: "Provider" },
  { value: "feature", label: "Feature" },
  { value: "agent", label: "Agent" },
  { value: "credential", label: "API key" },
  { value: "endpoint", label: "Request type" },
  { value: "dimension", label: "Usage dimension" },
  { value: "retry", label: "First attempt vs retry" },
];
/** Drill path: each click filters by the clicked value and moves one level deeper. */
const NEXT: Partial<Record<Dim, Dim>> = { project: "customer", customer: "model", provider: "model", feature: "model", agent: "model", credential: "model" };
type View = "ranking" | "treemap" | "trend" | "heatmap";

export function AnalyticsPage() {
  const [params, setParams] = useSearchParams();
  const range = useUi((s) => s.range);
  const setRange = useUi((s) => s.setRange);
  const askAgent = useUi((s) => s.askAgent);
  const [filters, setFilters] = useFilters();
  const api = useApi();
  const group = (DIMS.find((d) => d.value === params.get("group"))?.value ?? "project") as Dim;
  const view = (["ranking", "treemap", "trend", "heatmap"].includes(params.get("view") ?? "") ? params.get("view") : "ranking") as View;
  const metric = params.get("metric") === "units" ? "units" : "confirmed";
  const [showTable, setShowTable] = useState(false);
  const setParam = (k: string, v: string | null) => setParams((p) => { const n = new URLSearchParams(p); if (v) n.set(k, v); else n.delete(k); return n; }, { replace: true });

  // Deep links carry an explicit interval; adopt it as the global range once.
  useEffect(() => {
    const from = params.get("from");
    const to = params.get("to");
    if (from && to && !Number.isNaN(Date.parse(from)) && !Number.isNaN(Date.parse(to))) {
      setRange({ preset: "custom", start: new Date(from).toISOString(), end: new Date(to).toISOString() });
      setParams((p) => { const n = new URLSearchParams(p); n.delete("from"); n.delete("to"); return n; }, { replace: true });
    }
  }, [params, setParams, setRange]);

  const base = filtersToPeriod(filters);
  const report = useSpending(period(range, { ...base, group, limit: 500 }));
  const overview = useOverview(period(range, base));
  const total = nanoOrZero(overview.data?.current.confirmed_nano);

  const drill = (label: string | null) => {
    if (!label) return;
    const patch: Partial<Filters> = {};
    if (group === "model") patch.model = label;
    else if (group === "provider") patch.provider = label;
    else if (group === "project" || group === "customer" || group === "feature" || group === "agent") { patch.tag = group; patch.value = label; }
    else return;
    setFilters(patch);
    const next = NEXT[group];
    if (next) setParam("group", next);
    else toast.message(`Filtered by ${label}`, { description: "Open Requests to see individual calls." });
  };

  const path: { label: string; clear: () => void }[] = [{ label: "Organization", clear: () => setFilters(null) }];
  if (filters.provider) path.push({ label: `provider: ${filters.provider}`, clear: () => setFilters({ model: undefined }) });
  if (filters.tag && filters.value) path.push({ label: `${filters.tag}: ${filters.value}`, clear: () => setFilters({ model: undefined, provider: undefined }) });
  if (filters.model) path.push({ label: `model: ${filters.model}`, clear: () => {} });

  const exportCsv = async () => {
    try {
      const blob = await api.exportCsv(period(range, { ...base, group, limit: 500 }));
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `usagegate-${group}-${range.start.slice(0, 10)}_${range.end.slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      toast.error("Export failed", { description: describeError(e) });
    }
  };

  return (
    <Page wide>
      <PageHeader
        title="Analytics"
        description={<>Confirmed spend by any dimension · {rangeLabel(range)}. Amounts are exact; percentages use half-even rounding.</>}
        actions={
          <>
            <Button size="sm" variant="ghost" icon={<Link2 className="size-3.5" />} onClick={() => copyText(`${location.origin}${location.pathname}?${new URLSearchParams({ ...Object.fromEntries(params), from: range.start, to: range.end })}`, "Link copied")}>Copy link</Button>
            <Button size="sm" variant="outline" icon={<Download className="size-3.5" />} onClick={() => void exportCsv()}>Export CSV</Button>
          </>
        }
      />
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <nav aria-label="Drill-down path" className="flex flex-wrap items-center gap-1 text-xs">
          {path.map((p, i) => (
            <span key={p.label} className="flex items-center gap-1">
              {i > 0 ? <ChevronRight className="size-3 text-fg-4" /> : null}
              <button type="button" onClick={p.clear} disabled={i === path.length - 1} className={cn("rounded px-1.5 py-0.5", i === path.length - 1 ? "font-[560] text-fg-1" : "text-fg-3 hover:bg-bg-3 hover:text-fg-1")}>{p.label}</button>
            </span>
          ))}
        </nav>
        <span className="mx-1 h-4 w-px bg-line" />
        <FilterBar />
      </div>
      <Panel bodyClassName="flex flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2.5">
          <label className="flex items-center gap-1.5 text-xs text-fg-3">Group by
            <select value={group} onChange={(e) => setParam("group", e.target.value)} className="h-7 rounded-md border border-line bg-inset px-2 text-xs text-fg-1">
              {DIMS.map((d) => <option key={d.value} value={d.value}>{d.label}</option>)}
            </select>
          </label>
          <Segmented label="Visualization" value={view} onChange={(v) => setParam("view", v)} options={[{ value: "ranking", label: "Ranking" }, { value: "treemap", label: "Treemap" }, { value: "trend", label: "Trend" }, { value: "heatmap", label: "Heatmap" }]} />
          {group === "dimension" ? <Segmented size="xs" label="Metric" value={metric} onChange={(v) => setParam("metric", v === "confirmed" ? null : v)} options={[{ value: "confirmed", label: "Cost" }, { value: "units", label: "Units" }]} /> : null}
          <span className="ms-auto flex items-center gap-1.5">
            <Button size="xs" variant={showTable ? "secondary" : "ghost"} icon={<Table2 className="size-3.5" />} onClick={() => setShowTable((t) => !t)} aria-pressed={showTable}>Table</Button>
            <Button size="xs" variant="ghost" icon={<Sparkles className="size-3 text-accent" />} onClick={() => askAgent(`Which ${DIMS.find((d) => d.value === group)?.label.toLowerCase()} costs us the most, and how did it change?`, filters.tag && filters.value ? [{ id: `tag-${filters.value}`, kind: filters.tag === "customer" ? "customer" : "project", label: `${filters.tag}: ${filters.value}`, filter: { tag: filters.tag, value: filters.value } }] : [])}>Ask agent</Button>
          </span>
        </div>
        {report.isError ? <ErrorState error={report.error} retry={() => void report.refetch()} /> : view === "trend" ? (
          <TrendView group={group} filters={filters} />
        ) : view === "heatmap" ? (
          <HeatmapView filters={filters} />
        ) : report.isPending ? (
          <Skeleton className="m-4 h-[360px]" />
        ) : !report.data?.points.length ? (
          <EmptyState title="No spend in this range" >Change the time range or clear filters.</EmptyState>
        ) : view === "treemap" ? (
          <Treemap report={report.data} onPick={drill} metric={metric} />
        ) : (
          <Ranking report={report.data} total={total} onPick={drill} metric={metric} drillable={group in NEXT || group === "model"} />
        )}
        {(view === "ranking" || view === "treemap") && metric === "confirmed" && report.data?.points.length ? (
          <section aria-label="Spend over time" className="border-t border-line pt-3">
            <h2 className="px-4 text-xs font-[560] text-fg-2">Spend over time</h2>
            <TrendView group={group} filters={filters} />
          </section>
        ) : null}
        {report.data?.coverage ? <p className="border-t border-line px-4 py-2 text-[11px] text-fg-4">{report.data.coverage}</p> : null}
        {showTable && report.data ? <ResultTable report={report.data} total={total} group={group} /> : null}
      </Panel>
    </Page>
  );
}

function sorted(report: Report, metric: "confirmed" | "units") {
  const v = (p: Report["points"][number]) => (metric === "units" ? BigInt(p.units ?? "0") : nanoOrZero(p.confirmed_nano));
  return [...report.points].map((p) => ({ label: p.label ?? "(unattributed)", raw: p.label, value: v(p), provisional: nanoOrZero(p.provisional_nano) })).sort((a, b) => (b.value > a.value ? 1 : b.value < a.value ? -1 : 0));
}

function Ranking({ report, total, onPick, metric, drillable }: { report: Report; total: bigint; onPick: (l: string | null) => void; metric: "confirmed" | "units"; drillable: boolean }) {
  const theme = useChartTheme();
  const rows = sorted(report, metric);
  const colors = assignColors(theme, rows.map((r) => r.label));
  const top = rows[0]?.value || 1n;
  const denom = metric === "units" ? rows.reduce((s, r) => s + r.value, 0n) : total;
  return (
    <ol className="max-h-[560px] divide-y divide-line/60 overflow-y-auto">
      {rows.map((r, i) => (
        <li key={r.label}>
          <button type="button" disabled={!drillable || r.raw === null} onClick={() => onPick(r.raw)} className="grid w-full grid-cols-[2rem_minmax(8rem,16rem)_1fr_auto_auto] items-center gap-3 px-4 py-2 text-start text-[13px] enabled:hover:bg-bg-2 disabled:cursor-default">
            <span className="num text-xs text-fg-4">{i + 1}</span>
            <span className="flex min-w-0 items-center gap-2"><span className="size-2 shrink-0 rounded-[2px]" style={{ background: colors.get(r.label) }} /><span className={cn("truncate", r.raw === null && "italic text-fg-3")}>{r.label}</span></span>
            <span className="h-2 overflow-hidden rounded-[3px] bg-bg-3"><span className="block h-full rounded-[3px]" style={{ width: `${Math.max(0.5, Number((r.value * 1000n) / top) / 10)}%`, background: colors.get(r.label) }} /></span>
            <span className="w-28 text-end">{metric === "units" ? <span className="num">{r.value.toLocaleString("en-US")}</span> : <Money nano={r.value} />}</span>
            <span className="num w-14 text-end text-xs text-fg-3">{formatTenthsPercent(shareTenths(r.value, denom), false)}</span>
          </button>
        </li>
      ))}
    </ol>
  );
}

function Treemap({ report, onPick, metric }: { report: Report; onPick: (l: string | null) => void; metric: "confirmed" | "units" }) {
  const theme = useChartTheme();
  const rows = sorted(report, metric).filter((r) => r.value > 0n);
  const colors = assignColors(theme, rows.map((r) => r.label));
  const sum = rows.reduce((s, r) => s + r.value, 0n);
  const option = {
    tooltip: { ...tooltipBase(theme), formatter: (p: { name: string; dataIndex: number }) => {
      const r = rows[p.dataIndex];
      return r ? tooltipHtml(r.label, [{ label: metric === "units" ? "Units" : "Confirmed", value: metric === "units" ? r.value.toLocaleString("en-US") : formatUsd(r.value), strong: true }, { label: "Share", value: formatTenthsPercent(shareTenths(r.value, sum), false) }]) : "";
    } },
    series: [{
      type: "treemap", roam: false, nodeClick: false, breadcrumb: { show: false }, width: "100%", height: "100%", top: 0, left: 0, right: 0, bottom: 0,
      itemStyle: { borderColor: theme.surface, borderWidth: 2, gapWidth: 2, borderRadius: 4 },
      label: { show: true, color: theme.label, fontFamily: theme.font, fontSize: 12, formatter: (p: { dataIndex: number }) => { const r = rows[p.dataIndex]; return r ? `${escapeHtml(r.label)}\n${metric === "units" ? r.value.toLocaleString("en-US") : formatUsd(r.value, { compact: true })}` : ""; } },
      data: rows.map((r) => ({ name: r.label, value: metric === "units" ? Number(r.value) : toChartValue(r.value), itemStyle: { color: colors.get(r.label) } })),
    }],
  };
  return (
    <div className="p-3">
      <EChart ariaLabel="Treemap of spend share" option={option} height={420} onEvents={{ click: (e) => onPick(rows[(e as { dataIndex: number }).dataIndex]?.raw ?? null) }} />
      <div className="px-1 pt-2"><Legend items={rows.slice(0, 8).map((r) => ({ key: r.label, color: colors.get(r.label)! }))} /></div>
    </div>
  );
}

function TrendView({ group, filters }: { group: Dim; filters: Filters }) {
  const range = useUi((s) => s.range);
  const [kind, setKind] = useState<ChartKind>("area");
  const supported = (["provider", "model", "project", "customer", "feature", "agent"] as const).includes(group as never);
  const breakdown: Breakdown = supported ? (group as Breakdown) : "none";
  const g: Granularity = defaultGranularity(range);
  const series = useSpendSeries(range, g, breakdown, filters, false);
  const theme = useChartTheme();
  const colors = assignColors(theme, series.series.map((s) => s.key));
  return (
    <div className="px-3 pt-2">
      <div className="flex flex-wrap items-center justify-between gap-2 px-1 pb-1">
        <p className="text-[11px] text-fg-3">{supported ? "Top 6 by spend, the rest grouped as Other. Each series is a separate filtered query; no values are estimated." : "This dimension has no per-value time filter; showing the total."}</p>
        <Segmented size="xs" label="Chart type" value={kind} onChange={setKind} options={[{ value: "area", label: "Stacked" }, { value: "line", label: "Lines" }, { value: "bar", label: "Bars" }]} />
      </div>
      {series.error ? <ErrorState error={series.error} retry={series.refetch} /> : series.loading && !series.total.length ? <Skeleton className="h-[360px]" /> : <SpendChart data={series} granularity={g} kind={kind} height={360} />}
      <div className="px-2 pb-3"><Legend items={series.series.map((s) => ({ key: s.key, color: colors.get(s.key)!, value: formatUsd(s.values.reduce((a, b) => a + b, 0n), { compact: true }) }))} /></div>
    </div>
  );
}

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function HeatmapView({ filters }: { filters: Filters }) {
  const range = useUi((s) => s.range);
  const theme = useChartTheme();
  const span = Date.parse(range.end) - Date.parse(range.start);
  // Hourly buckets: capped at 500 rows per query; 14 days = 336 hours.
  const start = span > 14 * DAY ? new Date(Date.parse(range.end) - 14 * DAY).toISOString() : range.start;
  const q = useSpending(period({ start, end: range.end }, { ...filtersToPeriod(filters), group: "hour", limit: 500 }));
  const cells = useMemo(() => {
    const grid = new Map<string, bigint>();
    for (const p of q.data?.points ?? []) {
      if (!p.label) continue;
      const t = parseBucket(p.label);
      if (t === null) continue;
      const d = new Date(t);
      const key = `${(d.getUTCDay() + 6) % 7}:${d.getUTCHours()}`;
      grid.set(key, (grid.get(key) ?? 0n) + nanoOrZero(p.confirmed_nano));
    }
    return grid;
  }, [q.data]);
  if (q.isPending) return <Skeleton className="m-4 h-[300px]" />;
  if (q.isError) return <ErrorState error={q.error} />;
  const values = [...cells.values()];
  const max = values.reduce((m, v) => (v > m ? v : m), 0n);
  const option = {
    tooltip: { ...tooltipBase(theme), formatter: (p: { value: [number, number, number] }) => {
      const v = cells.get(`${p.value[1]}:${p.value[0]}`) ?? 0n;
      return tooltipHtml(`${WEEKDAYS[p.value[1]]} ${String(p.value[0]).padStart(2, "0")}:00 UTC`, [{ label: "Confirmed", value: formatUsd(v), strong: true }]);
    } },
    grid: { left: 44, right: 12, top: 8, bottom: 56 },
    xAxis: { ...axisCommon(theme), type: "category", data: Array.from({ length: 24 }, (_, h) => String(h).padStart(2, "0")), splitArea: { show: false } },
    yAxis: { ...axisCommon(theme), type: "category", data: WEEKDAYS, inverse: true },
    visualMap: { min: 0, max: Math.max(1, toChartValue(max) ?? 1), calculable: false, orient: "horizontal", left: "center", bottom: 4, itemWidth: 10, itemHeight: 140, textStyle: { color: theme.text3, fontSize: 10 }, inRange: { color: [theme.surface2, theme.confirmed] }, formatter: (v: number) => `$${Math.round(v)}` },
    series: [{ type: "heatmap", itemStyle: { borderColor: theme.surface, borderWidth: 2, borderRadius: 3 }, data: Array.from({ length: 7 * 24 }, (_, i) => { const d = Math.floor(i / 24); const h = i % 24; return [h, d, toChartValue(cells.get(`${d}:${h}`) ?? 0n) ?? 0]; }) }],
  };
  return (
    <div className="p-3">
      <p className="px-1 pb-2 text-[11px] text-fg-3">Confirmed spend by weekday and hour (UTC){span > 14 * DAY ? ", last 14 days of the range" : ""}. Color intensity is sequential; hover for exact amounts.</p>
      <EChart ariaLabel="Heatmap of spend by weekday and hour" option={option} height={300} />
    </div>
  );
}

function ResultTable({ report, total, group }: { report: Report; total: bigint; group: Dim }) {
  return (
    <div className="max-h-96 overflow-auto border-t border-line">
      <table className="w-full text-xs">
        <caption className="sr-only">Spend by {group}</caption>
        <thead className="sticky top-0 bg-bg-1"><tr className="text-fg-3"><th className="px-4 py-1.5 text-start font-[550]">{group}</th><th className="px-3 py-1.5 text-end font-[550]">Confirmed</th><th className="px-3 py-1.5 text-end font-[550]">Provisional</th><th className="px-3 py-1.5 text-end font-[550]">Units</th><th className="px-4 py-1.5 text-end font-[550]">Share</th></tr></thead>
        <tbody>
          {report.points.map((p) => (
            <tr key={p.label ?? "null"} className="border-t border-line/60">
              <td className="px-4 py-1.5">{p.label ?? <span className="italic text-fg-3">unattributed</span>}</td>
              <td className="px-3 py-1.5 text-end"><Money nano={nanoOrZero(p.confirmed_nano)} /></td>
              <td className="px-3 py-1.5 text-end"><Money nano={nanoOrZero(p.provisional_nano)} className="text-fg-3" /></td>
              <td className="num px-3 py-1.5 text-end text-fg-3">{p.units ? BigInt(p.units).toLocaleString("en-US") : "—"}</td>
              <td className="num px-4 py-1.5 text-end text-fg-3">{formatTenthsPercent(shareTenths(nanoOrZero(p.confirmed_nano), total), false)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
