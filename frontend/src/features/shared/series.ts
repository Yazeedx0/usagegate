import { useQueries } from "@tanstack/react-query";
import { useMemo } from "react";
import { useApi } from "@/api/context";
import { keys, period, useOrg, useSpending } from "@/api/queries";
import type { PeriodInput, Report } from "@/api/types";
import { nano } from "@/lib/money";
import { bucketStep, parseBucket, type Granularity, type TimeRange } from "@/lib/time";
import { filtersToPeriod, type Filters } from "./filters";

export type Breakdown = "none" | "provider" | "model" | "project" | "customer" | "feature" | "agent";
export const BREAKDOWNS: { value: Breakdown; label: string }[] = [
  { value: "none", label: "Total" },
  { value: "provider", label: "Provider" },
  { value: "model", label: "Model" },
  { value: "project", label: "Project" },
  { value: "customer", label: "Customer" },
  { value: "feature", label: "Feature" },
  { value: "agent", label: "Agent" },
];

export interface SeriesData {
  buckets: number[];
  total: bigint[];
  provisional: bigint[];
  previous: bigint[] | null;
  series: { key: string; values: bigint[] }[];
  /** Unknown/partial data: never plotted as zero without saying so. */
  coverage: string | null;
  loading: boolean;
  error: unknown;
  refetch: () => void;
}

function expectedBuckets(range: Pick<TimeRange, "start" | "end">, g: Granularity, labels: (number | null)[]): number[] {
  if (g === "hour" || g === "day") {
    const step = bucketStep(g);
    const out: number[] = [];
    for (let t = Math.floor(Date.parse(range.start) / step) * step; t < Date.parse(range.end); t += step) out.push(t);
    return out;
  }
  return [...new Set(labels.filter((x): x is number => x !== null))].sort((a, b) => a - b);
}

function toMap(report: Report | undefined, field: "confirmed_nano" | "provisional_nano" = "confirmed_nano"): Map<number, bigint> {
  const m = new Map<number, bigint>();
  for (const p of report?.points ?? []) {
    const t = parseBucket(p.label);
    if (t === null) continue;
    m.set(t, (m.get(t) ?? 0n) + (nano(p[field] ?? null) ?? 0n));
  }
  return m;
}

const TOP = 6;

/**
 * Time series for the selected breakdown. The server groups by one dimension per query, so a
 * breakdown is assembled from: the top-N categories (grouped query) + one filtered time-series
 * query per category. "Other" = total − Σ(top), computed exactly in BigInt.
 */
export function useSpendSeries(range: TimeRange, granularity: Granularity, breakdown: Breakdown, filters: Filters, compare: boolean): SeriesData {
  const api = useApi();
  const org = useOrg();
  const base = filtersToPeriod(filters);
  const timeQuery = period(range, { ...base, group: granularity, limit: 500 });
  const totalQ = useSpending(timeQuery);
  const prevRange = { start: new Date(2 * Date.parse(range.start) - Date.parse(range.end)).toISOString(), end: range.start };
  const prevQ = useSpending(period(prevRange, { ...base, group: granularity, limit: 500 }), compare);
  const topQ = useSpending(period(range, { ...base, group: breakdown === "none" ? "provider" : breakdown, limit: 200 }), breakdown !== "none");

  const top = useMemo(() => {
    if (breakdown === "none") return [] as string[];
    return [...(topQ.data?.points ?? [])]
      .filter((p) => p.label !== null)
      .sort((a, b) => (BigInt(b.confirmed_nano ?? "0") > BigInt(a.confirmed_nano ?? "0") ? 1 : -1))
      .slice(0, TOP)
      .map((p) => p.label!);
  }, [topQ.data, breakdown]);

  const seriesQueries = useQueries({
    queries: top.map((label) => {
      const extra: Partial<PeriodInput> =
        breakdown === "provider" ? { provider: label } : breakdown === "model" ? { model: label } : { tag: breakdown, value: label };
      const p = period(range, { ...base, ...extra, group: granularity, limit: 500 });
      return { queryKey: keys.spending(org, p), queryFn: ({ signal }: { signal: AbortSignal }) => api.spending(p, signal) };
    }),
  });

  return useMemo<SeriesData>(() => {
    const totalMap = toMap(totalQ.data);
    const provMap = toMap(totalQ.data, "provisional_nano");
    const labels = (totalQ.data?.points ?? []).map((p) => parseBucket(p.label));
    const buckets = expectedBuckets(range, granularity, labels);
    const total = buckets.map((b) => totalMap.get(b) ?? 0n);
    const provisional = buckets.map((b) => provMap.get(b) ?? 0n);
    let previous: bigint[] | null = null;
    if (compare && prevQ.data) {
      const pm = toMap(prevQ.data);
      const prevBuckets = expectedBuckets(prevRange, granularity, (prevQ.data.points ?? []).map((p) => parseBucket(p.label)));
      previous = buckets.map((_, i) => pm.get(prevBuckets[i] ?? -1) ?? 0n);
    }
    const series: { key: string; values: bigint[] }[] = [];
    if (breakdown !== "none" && seriesQueries.every((q) => q.data)) {
      const sumTop = buckets.map(() => 0n);
      top.forEach((label, i) => {
        const m = toMap(seriesQueries[i]!.data);
        const values = buckets.map((b) => m.get(b) ?? 0n);
        values.forEach((v, j) => (sumTop[j]! += v));
        series.push({ key: label, values });
      });
      const other = total.map((t, j) => t - sumTop[j]!);
      if (other.some((v) => v !== 0n)) series.push({ key: "Other", values: other });
    }
    const loading = totalQ.isPending || (breakdown !== "none" && (topQ.isPending || seriesQueries.some((q) => q.isPending)));
    const error = totalQ.error ?? topQ.error ?? seriesQueries.find((q) => q.error)?.error ?? null;
    return {
      buckets,
      total,
      provisional,
      previous,
      series,
      coverage: totalQ.data?.coverage ?? null,
      loading,
      error,
      refetch: () => {
        void totalQ.refetch();
        void topQ.refetch();
      },
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [totalQ.data, prevQ.data, topQ.data, seriesQueries.map((q) => q.dataUpdatedAt).join(","), breakdown, granularity, compare, range.start, range.end, totalQ.isPending, totalQ.error]);
}

/** Statistical outliers on the total series: > mean + 3σ of the prior 14 buckets and ≥ 20% above mean. */
export function findAnomalies(values: bigint[]): number[] {
  const nums = values.map((v) => Number(v));
  const out: number[] = [];
  for (let i = 7; i < nums.length; i++) {
    const window = nums.slice(Math.max(0, i - 14), i);
    const mean = window.reduce((s, x) => s + x, 0) / window.length;
    const sd = Math.sqrt(window.reduce((s, x) => s + (x - mean) ** 2, 0) / window.length);
    if (mean > 0 && nums[i]! > mean + 3 * sd && nums[i]! >= mean * 1.2) out.push(i);
  }
  return out;
}
