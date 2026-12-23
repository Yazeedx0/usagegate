import { useMemo, useRef } from "react";
import { EChart } from "@/charts/EChart";
import type { ChartOption } from "@/charts/echarts";
import { assignColors, axisCommon, tooltipBase, tooltipHtml, useChartTheme } from "@/charts/theme";
import { changeTenthsPercent, formatTenthsPercent, formatUsd, toChartValue } from "@/lib/money";
import { bucketStep, fmtBucket, type Granularity } from "@/lib/time";
import { findAnomalies, type SeriesData } from "./series";

export type ChartKind = "area" | "line" | "bar";

export interface Annotation {
  at: number;
  label: string;
}

/**
 * Primary spend visualization. Geometry uses `toChartValue` (lossy, display-only); every number a
 * person reads in the tooltip is formatted from the exact BigInt series.
 */
export function SpendChart({
  data,
  granularity,
  kind = "area",
  height = 300,
  annotations = [],
  onSelectBucket,
  selected,
  showZoom = true,
}: {
  data: SeriesData;
  granularity: Granularity;
  kind?: ChartKind;
  height?: number;
  annotations?: Annotation[];
  onSelectBucket?: (index: number) => void;
  selected?: number | null;
  showZoom?: boolean;
}) {
  const theme = useChartTheme();
  const selectRef = useRef(onSelectBucket);
  selectRef.current = onSelectBucket;
  const option = useMemo<ChartOption>(() => {
    const x = data.buckets.map((b) => fmtBucket(b, granularity));
    const stacked = data.series.length > 0;
    const colors = assignColors(theme, data.series.map((s) => s.key));
    const anomalies = findAnomalies(data.total);
    const fill = kind === "area";
    const lineType = kind === "bar" ? "bar" : "line";

    const base = stacked
      ? data.series.map((s) => ({
          name: s.key,
          type: lineType,
          stack: "spend",
          data: s.values.map(toChartValue),
          symbol: "none",
          smooth: false,
          lineStyle: { width: kind === "line" ? 2 : 1, color: colors.get(s.key) },
          itemStyle: { color: colors.get(s.key), borderColor: theme.surface, borderWidth: kind === "bar" ? 1 : 0, borderRadius: 0 },
          areaStyle: fill ? { opacity: 0.85, color: colors.get(s.key) } : undefined,
          barMaxWidth: 28,
          emphasis: { focus: "series" },
        }))
      : [
          {
            name: "Confirmed",
            type: lineType,
            data: data.total.map(toChartValue),
            symbol: "circle",
            symbolSize: 6,
            showSymbol: false,
            lineStyle: { width: 2, color: theme.confirmed },
            itemStyle: { color: theme.confirmed, borderRadius: [3, 3, 0, 0] },
            barMaxWidth: 22,
            areaStyle: fill
              ? { color: { type: "linear", x: 0, y: 0, x2: 0, y2: 1, colorStops: [{ offset: 0, color: theme.confirmed + "55" }, { offset: 1, color: theme.confirmed + "05" }] } }
              : undefined,
            markPoint: anomalies.length
              ? {
                  symbol: "circle",
                  symbolSize: 9,
                  itemStyle: { color: theme.warn, borderColor: theme.surface, borderWidth: 2 },
                  label: { show: false },
                  data: anomalies.map((i) => ({ coord: [i, toChartValue(data.total[i]!)], name: "Unusual" })),
                }
              : undefined,
            markLine: annotations.length
              ? {
                  symbol: "none",
                  silent: true,
                  lineStyle: { color: theme.text3, type: [2, 3], width: 1 },
                  label: { color: theme.text3, fontSize: 10, formatter: "{b}", position: "insideEndTop" },
                  data: annotations
                    .map((a) => ({ name: a.label, xAxis: data.buckets.findIndex((b, i) => a.at >= b && a.at < (data.buckets[i + 1] ?? Infinity)) }))
                    .filter((a) => a.xAxis >= 0),
                }
              : undefined,
          },
        ];

    const previous = data.previous
      ? [{
          name: "Previous period",
          type: "line",
          data: data.previous.map(toChartValue),
          symbol: "none",
          lineStyle: { width: 1.5, type: [4, 4], color: theme.text3 },
          itemStyle: { color: theme.text3 },
          z: 1,
        }]
      : [];

    // The newest bucket is usually still filling: mark it so a partial value never reads as a drop.
    const last = data.buckets.length - 1;
    const partial = last >= 0 && data.buckets[last]! + bucketStep(granularity) > Date.now() ? last : -1;
    const inProgress =
      partial >= 0
        ? [{ type: "line", data: [], silent: true, markArea: { silent: true, itemStyle: { color: theme.text3 + "12" }, label: { show: true, position: "insideBottomRight", color: theme.text3, fontSize: 10, formatter: "In progress" }, data: [[{ xAxis: partial }, { xAxis: partial }]] } }]
        : [];

    const selection =
      selected !== null && selected !== undefined
        ? [{ type: "line", data: [], markArea: { silent: true, itemStyle: { color: theme.accent + "14" }, data: [[{ xAxis: selected }, { xAxis: selected }]] } }]
        : [];

    return {
      aria: { enabled: true },
      grid: { left: 8, right: 12, top: 16, bottom: showZoom ? 44 : 8, containLabel: true },
      tooltip: {
        ...tooltipBase(theme),
        trigger: "axis",
        axisPointer: { type: kind === "bar" ? "shadow" : "line", lineStyle: { color: theme.lineStrong }, shadowStyle: { color: theme.line + "66" } },
        formatter: (raw: unknown) => {
          const params = raw as { dataIndex: number }[];
          const i = params[0]?.dataIndex ?? 0;
          const rows = stacked
            ? [...data.series]
                .map((s) => ({ key: s.key, v: s.values[i] ?? 0n }))
                .sort((a, b) => (b.v > a.v ? 1 : b.v < a.v ? -1 : 0))
                .map((s) => ({ color: colors.get(s.key), label: s.key, value: formatUsd(s.v) }))
            : [];
          const total = data.total[i] ?? 0n;
          rows.push({ color: stacked ? undefined : theme.confirmed, label: "Confirmed total", value: formatUsd(total), strong: true } as never);
          const prov = data.provisional[i] ?? 0n;
          if (prov > 0n) rows.push({ color: theme.provisional, label: "Provisional (not in total)", value: formatUsd(prov) } as never);
          let footer: string | undefined;
          if (data.previous) {
            const p = data.previous[i] ?? 0n;
            rows.push({ color: theme.text3, label: "Previous period", value: formatUsd(p), muted: true } as never);
            footer = `Change ${formatTenthsPercent(changeTenthsPercent(total, p))}`;
          }
          if (i === partial) footer = `${footer ? footer + " · " : ""}In progress: partial ${granularity}`;
          if (anomalies.includes(i)) footer = `${footer ? footer + " · " : ""}Unusual vs prior 14 ${granularity}s`;
          return tooltipHtml(fmtBucket(data.buckets[i] ?? 0, granularity), rows, footer ?? (onSelectBucket ? "Click to inspect this interval" : undefined));
        },
      },
      legend: stacked
        ? { show: false }
        : undefined,
      xAxis: { type: "category", data: x, boundaryGap: kind === "bar", ...axisCommon(theme), splitLine: { show: false }, axisLabel: { ...axisCommon(theme).axisLabel, hideOverlap: true } },
      yAxis: {
        type: "value",
        ...axisCommon(theme),
        splitNumber: 4,
        axisLabel: { ...axisCommon(theme).axisLabel, formatter: (v: number) => formatUsd(BigInt(Math.round(v * 1e9)), { compact: true, digits: v < 10 ? 2 : 0 }) },
      },
      dataZoom: showZoom
        ? [
            { type: "inside", zoomOnMouseWheel: "ctrl", moveOnMouseWheel: false },
            {
              type: "slider",
              height: 18,
              bottom: 6,
              borderColor: theme.line,
              backgroundColor: "transparent",
              fillerColor: theme.accent + "1f",
              handleStyle: { color: theme.surface, borderColor: theme.lineStrong },
              moveHandleSize: 0,
              dataBackground: { lineStyle: { color: theme.lineStrong }, areaStyle: { color: theme.line } },
              selectedDataBackground: { lineStyle: { color: theme.accent }, areaStyle: { color: theme.accent + "33" } },
              textStyle: { color: theme.text3, fontSize: 10 },
              labelFormatter: (i: number) => x[i] ?? "",
            },
          ]
        : undefined,
      series: [...base, ...previous, ...inProgress, ...selection],
    } as ChartOption;
  }, [data, theme, kind, granularity, annotations, selected, showZoom, onSelectBucket]);

  return (
    <EChart
      option={option}
      height={height}
      ariaLabel={`Confirmed spending by ${granularity}${data.series.length ? `, broken down into ${data.series.length} series` : ""}`}
      onReady={(chart) => {
        // Clicking anywhere in the plot (not only on a mark) selects the bucket under the pointer.
        chart.getZr().on("click", (ev: { offsetX: number; offsetY: number }) => {
          const point = [ev.offsetX, ev.offsetY];
          if (!chart.containPixel("grid", point)) return;
          const [index] = chart.convertFromPixel({ seriesIndex: 0 }, point) as number[];
          if (typeof index === "number" && index >= 0) selectRef.current?.(Math.round(index));
        });
      }}
    />
  );
}

export function Legend({ items }: { items: { key: string; color: string; value?: string }[] }) {
  return (
    <ul className="flex flex-wrap items-center gap-x-4 gap-y-1.5" aria-label="Legend">
      {items.map((i) => (
        <li key={i.key} className="flex items-center gap-1.5 text-xs text-fg-2">
          <span className="size-2 rounded-[2px]" style={{ background: i.color }} aria-hidden />
          <span className="max-w-[160px] truncate">{i.key}</span>
          {i.value ? <span className="num text-fg-1">{i.value}</span> : null}
        </li>
      ))}
    </ul>
  );
}
