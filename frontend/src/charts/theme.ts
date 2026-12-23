import { useEffect, useState } from "react";

export interface ChartTheme {
  dark: boolean;
  text1: string;
  text2: string;
  text3: string;
  line: string;
  lineStrong: string;
  surface: string;
  surface2: string;
  accent: string;
  confirmed: string;
  held: string;
  uncertain: string;
  provisional: string;
  unpriced: string;
  danger: string;
  warn: string;
  ok: string;
  series: string[];
  other: string;
  label: string;
  font: string;
  mono: string;
}

function read(): ChartTheme {
  const css = getComputedStyle(document.documentElement);
  const v = (name: string) => css.getPropertyValue(name).trim();
  return {
    dark: document.documentElement.dataset.theme === "dark",
    text1: v("--fg-1"),
    text2: v("--fg-2"),
    text3: v("--fg-3"),
    line: v("--line"),
    lineStrong: v("--line-strong"),
    surface: v("--bg-1"),
    surface2: v("--bg-2"),
    accent: v("--accent"),
    confirmed: v("--fin-confirmed"),
    held: v("--fin-held"),
    uncertain: v("--fin-uncertain"),
    provisional: v("--fin-provisional"),
    unpriced: v("--fin-unpriced"),
    danger: v("--danger"),
    warn: v("--warn"),
    ok: v("--ok"),
    series: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => v(`--series-${i}`)),
    other: v("--series-other"),
    label: v("--chart-label"),
    font: getComputedStyle(document.body).fontFamily,
    mono: '"Geist Mono Variable", ui-monospace, monospace',
  };
}

/** Theme tokens resolved from CSS; re-read whenever data-theme changes. */
export function useChartTheme(): ChartTheme {
  const [theme, setTheme] = useState<ChartTheme>(() => read());
  useEffect(() => {
    const obs = new MutationObserver(() => setTheme(read()));
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "dir"] });
    return () => obs.disconnect();
  }, []);
  return theme;
}

/** Categorical color follows the entity, never its rank: stable hash into the validated order. */
export function colorFor(theme: ChartTheme, key: string, assigned?: Map<string, string>): string {
  if (assigned?.has(key)) return assigned.get(key)!;
  if (key === "Other" || key === "(unattributed)") return theme.other;
  let h = 0;
  for (let i = 0; i < key.length; i++) h = (Math.imul(h, 31) + key.charCodeAt(i)) >>> 0;
  return theme.series[h % theme.series.length]!;
}

/** Assign palette slots in fixed order to keys sorted by name, so a filter never repaints survivors. */
export function assignColors(theme: ChartTheme, keys: string[]): Map<string, string> {
  const map = new Map<string, string>();
  [...new Set(keys)].filter((k) => k !== "Other" && k !== "(unattributed)").sort().forEach((k, i) => map.set(k, theme.series[i % theme.series.length]!));
  map.set("Other", theme.other);
  map.set("(unattributed)", theme.other);
  return map;
}

export function axisCommon(theme: ChartTheme) {
  return {
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: theme.text3, fontSize: 11, fontFamily: theme.font },
    splitLine: { lineStyle: { color: theme.line, type: [3, 3] as number[] } },
  };
}

export function tooltipBase(theme: ChartTheme) {
  return {
    backgroundColor: theme.surface,
    borderColor: theme.lineStrong,
    borderWidth: 1,
    padding: 0,
    extraCssText: "border-radius:8px;box-shadow:var(--shadow-pop);",
    textStyle: { color: theme.text1, fontFamily: theme.font, fontSize: 12 },
    confine: true,
    transitionDuration: 0.12,
  };
}

export function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

/** Tooltip HTML. Every value string must already be formatted from exact BigInt amounts. */
export function tooltipHtml(title: string, rows: { color?: string; label: string; value: string; muted?: boolean; strong?: boolean }[], footer?: string): string {
  const body = rows
    .map(
      (r) =>
        `<div style="display:flex;align-items:center;gap:8px;min-width:200px;padding:2px 0;${r.muted ? "opacity:.6" : ""}">` +
        (r.color ? `<span style="width:8px;height:8px;border-radius:2px;background:${r.color};flex:none"></span>` : `<span style="width:8px;flex:none"></span>`) +
        `<span style="flex:1;color:var(--fg-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:220px">${escapeHtml(r.label)}</span>` +
        `<span style="font-family:var(--font-mono);font-variant-numeric:tabular-nums;${r.strong ? "font-weight:600;color:var(--fg-1)" : "color:var(--fg-1)"}">${escapeHtml(r.value)}</span></div>`,
    )
    .join("");
  return (
    `<div style="padding:8px 10px">` +
    `<div style="font-size:11px;color:var(--fg-3);margin-bottom:4px">${escapeHtml(title)}</div>${body}` +
    (footer ? `<div style="margin-top:6px;padding-top:6px;border-top:1px solid var(--line);font-size:11px;color:var(--fg-3)">${escapeHtml(footer)}</div>` : "") +
    `</div>`
  );
}
