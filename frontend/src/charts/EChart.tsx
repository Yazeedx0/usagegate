import { useEffect, useRef } from "react";
import { cn } from "@/lib/cn";
import { echarts, type ChartOption } from "./echarts";

type Handler = (params: unknown) => void;

export interface EChartProps {
  option: ChartOption;
  height?: number | string;
  className?: string;
  ariaLabel: string;
  onEvents?: Record<string, Handler>;
  /** Replace instead of merge (needed when series count changes). */
  notMerge?: boolean;
  onReady?: (chart: echarts.ECharts) => void;
}

const reducedMotion = () => typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

export function EChart({ option, height = 280, className, ariaLabel, onEvents, notMerge = true, onReady }: EChartProps) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const handlers = useRef(onEvents);
  handlers.current = onEvents;

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const chart = echarts.init(el, undefined, { renderer: "svg" });
    chartRef.current = chart;
    const ro = new ResizeObserver(() => chart.resize({ animation: { duration: 0 } }));
    ro.observe(el);
    onReady?.(chart);
    return () => {
      ro.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
    // onReady intentionally excluded: it is a one-time hook.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setOption({ animation: !reducedMotion(), animationDuration: 420, animationEasing: "cubicOut", ...option } as ChartOption, { notMerge, lazyUpdate: true });
  }, [option, notMerge]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !onEvents) return;
    const names = Object.keys(onEvents);
    for (const name of names) chart.on(name, (p: unknown) => handlers.current?.[name]?.(p));
    return () => {
      for (const name of names) chart.off(name);
    };
    // Re-bind only when the set of event names changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [Object.keys(onEvents ?? {}).join(",")]);

  return <div ref={ref} role="img" aria-label={ariaLabel} className={cn("w-full", className)} style={{ height }} />;
}
