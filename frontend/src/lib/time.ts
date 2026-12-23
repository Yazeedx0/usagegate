export const DAY = 86_400_000;
export const HOUR = 3_600_000;

export type RangePreset = "today" | "yesterday" | "24h" | "7d" | "30d" | "mtd" | "90d" | "custom";

export interface TimeRange {
  preset: RangePreset;
  /** ISO instants; `end` is exclusive. */
  start: string;
  end: string;
}

export const PRESETS: { value: Exclude<RangePreset, "custom">; label: string; short: string }[] = [
  { value: "today", label: "Today", short: "Today" },
  { value: "yesterday", label: "Yesterday", short: "Yest." },
  { value: "24h", label: "Last 24 hours", short: "24h" },
  { value: "7d", label: "Last 7 days", short: "7d" },
  { value: "30d", label: "Last 30 days", short: "30d" },
  { value: "mtd", label: "Month to date", short: "MTD" },
  { value: "90d", label: "Last 90 days", short: "90d" },
];

function startOfUtcDay(ms: number): number {
  return Math.floor(ms / DAY) * DAY;
}

/** Resolve a preset against `now`. Day-aligned presets use UTC midnight (the server's default zone). */
export function resolvePreset(preset: Exclude<RangePreset, "custom">, now = Date.now()): TimeRange {
  const today = startOfUtcDay(now);
  const tomorrow = today + DAY;
  const iso = (ms: number) => new Date(ms).toISOString();
  switch (preset) {
    case "today": return { preset, start: iso(today), end: iso(tomorrow) };
    case "yesterday": return { preset, start: iso(today - DAY), end: iso(today) };
    case "24h": return { preset, start: iso(Math.floor(now / HOUR) * HOUR - 23 * HOUR), end: iso(Math.floor(now / HOUR) * HOUR + HOUR) };
    case "7d": return { preset, start: iso(today - 6 * DAY), end: iso(tomorrow) };
    case "30d": return { preset, start: iso(today - 29 * DAY), end: iso(tomorrow) };
    case "90d": return { preset, start: iso(today - 89 * DAY), end: iso(tomorrow) };
    case "mtd": {
      const d = new Date(now);
      return { preset, start: iso(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1)), end: iso(tomorrow) };
    }
  }
}

export function refresh(range: TimeRange): TimeRange {
  return range.preset === "custom" ? range : resolvePreset(range.preset);
}

export function rangeLabel(range: TimeRange): string {
  if (range.preset !== "custom") return PRESETS.find((p) => p.value === range.preset)!.label;
  return `${fmtDate(range.start)} – ${fmtDate(new Date(Date.parse(range.end) - 1).toISOString())}`;
}

export function rangeDays(range: TimeRange): number {
  return Math.max(1, Math.round((Date.parse(range.end) - Date.parse(range.start)) / DAY));
}

export type Granularity = "hour" | "day" | "week" | "month";
export function defaultGranularity(range: TimeRange): Granularity {
  const days = rangeDays(range);
  if (days <= 2) return "hour";
  if (days <= 92) return "day";
  return "week";
}

/** Previous period of equal length (the server's overview uses the same definition). */
export function previousRange(range: TimeRange): TimeRange {
  const s = Date.parse(range.start);
  const e = Date.parse(range.end);
  return { preset: "custom", start: new Date(2 * s - e).toISOString(), end: range.start };
}

const dateYearFmt = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const dateFmt = new Intl.DateTimeFormat("en", { month: "short", day: "numeric", timeZone: "UTC" });
const dateTimeFmt = new Intl.DateTimeFormat("en", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC" });
const fullFmt = new Intl.DateTimeFormat("en", { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23", timeZone: "UTC" });

/** Short UTC date; the year is added when it differs from the current one so no date reads as past. */
export function fmtDate(iso: string | number): string {
  const t = typeof iso === "number" ? iso : Date.parse(iso);
  return new Date(t).getUTCFullYear() === new Date().getUTCFullYear() ? dateFmt.format(t) : dateYearFmt.format(t);
}
export function fmtDateTime(iso: string | number | null | undefined): string {
  if (iso === null || iso === undefined) return "—";
  return dateTimeFmt.format(typeof iso === "number" ? iso : Date.parse(iso));
}
export function fmtFull(iso: string | null | undefined): string {
  if (!iso) return "—";
  return `${fullFmt.format(Date.parse(iso))} UTC`;
}

export function relative(iso: string | number | null | undefined, now = Date.now()): string {
  if (iso === null || iso === undefined) return "never";
  const ms = typeof iso === "number" ? iso : Date.parse(iso);
  const diff = ms - now;
  const abs = Math.abs(diff);
  const rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto", style: "short" });
  if (abs < 45_000) return diff < 0 ? "just now" : "in seconds";
  if (abs < HOUR) return rtf.format(Math.round(diff / 60_000), "minute");
  if (abs < DAY) return rtf.format(Math.round(diff / HOUR), "hour");
  if (abs < 30 * DAY) return rtf.format(Math.round(diff / DAY), "day");
  return fmtDate(ms);
}

/**
 * Parse the server's date_trunc labels ("2026-12-21 00:00:00+00", "2026-12-21 13:00:00") into ms.
 * Labels without an offset are wall-clock times in the requested timezone (UTC here).
 */
export function parseBucket(label: string | null): number | null {
  if (!label) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?([+-]\d{2})?(?::?(\d{2}))?$/.exec(label);
  if (!m) return null;
  const [, y, mo, d, h, mi, s, oh, om] = m;
  const utc = Date.UTC(+y!, +mo! - 1, +d!, +h!, +mi!, +s!);
  if (!oh) return utc;
  const sign = oh.startsWith("-") ? -1 : 1;
  const offset = sign * (Math.abs(+oh) * 60 + (om ? +om : 0)) * 60_000;
  return utc - offset;
}

export function bucketStep(g: Granularity): number {
  return g === "hour" ? HOUR : g === "day" ? DAY : g === "week" ? 7 * DAY : 30 * DAY;
}

export function fmtBucket(ms: number, g: Granularity): string {
  if (g === "hour") return dateTimeFmt.format(ms);
  if (g === "month") return new Intl.DateTimeFormat("en", { month: "short", year: "numeric", timeZone: "UTC" }).format(ms);
  return dateFmt.format(ms);
}
