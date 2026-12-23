import { NANO_PER_USD, type Nano } from "@/lib/money";

/**
 * One fixed data set shared by every design direction, so the directions are compared on the same
 * facts. It is invented sample data: nothing here comes from a server, and nothing is random or
 * clock-based, so every capture of the lab shows the same numbers.
 */

const usd = (dollars: number, cents = 0): Nano => BigInt(dollars) * NANO_PER_USD + BigInt(cents) * (NANO_PER_USD / 100n);

export const SAMPLE_ORG = "Sample Org";
export const FIRST_DAY = Date.UTC(2026, 10, 23);
export const DAY_MS = 86_400_000;

/** Whole dollars per day for 30 days. Weekends dip. Day 28 is the spike this fixture is built around. */
const DAILY_DOLLARS = [
  74, 74, 77, 73, 80, 73, 70, 83, 78, 81, 80, 82, 75, 75, 82, 85, 83, 84, 82, 72, 74, 82, 80, 81, 79, 79, 73, 58, 131, 44,
];
/** Cents added on top so totals are not round. */
const DAILY_CENTS = [12, 87, 31, 4, 66, 93, 18, 52, 9, 74, 40, 28, 61, 7, 95, 33, 20, 48, 81, 15, 56, 3, 69, 90, 24, 37, 8, 71, 46, 62];

export interface Day {
  index: number;
  at: number;
  confirmed: Nano;
  /** Spend in the same day that is already counted but is not confirmed. */
  provisional: Nano;
}

export const DAYS: Day[] = DAILY_DOLLARS.map((d, index) => ({
  index,
  at: FIRST_DAY + index * DAY_MS,
  confirmed: usd(d, DAILY_CENTS[index]!),
  // Only the most recent days can still be provisional.
  provisional: index >= 27 ? usd(index === 29 ? 31 : 6, 40) : 0n,
}));

export const ANOMALY_DAY = 28;

export interface Slice { key: string; label: string; permille: number }

/** Shares in thousandths. Each list sums to exactly 1000, so allocation never loses a nano. */
export const MODELS: Slice[] = [
  { key: "sonnet", label: "claude-sonnet-4.5", permille: 410 },
  { key: "gpt", label: "gpt-4.1", permille: 290 },
  { key: "gemini", label: "gemini-2.5-pro", permille: 180 },
  { key: "mini", label: "gpt-4.1-mini", permille: 120 },
];
export const PROJECTS: Slice[] = [
  { key: "tutor", label: "AI Tutor", permille: 470 },
  { key: "copilot", label: "Support Copilot", permille: 300 },
  { key: "research", label: "Research Agent", permille: 160 },
  { key: "search", label: "Doc Search", permille: 70 },
];
/** On the spike day the mix shifts to one model and one project. */
export const SPIKE_MODELS: Slice[] = [
  { key: "sonnet", label: "claude-sonnet-4.5", permille: 640 },
  { key: "gpt", label: "gpt-4.1", permille: 190 },
  { key: "gemini", label: "gemini-2.5-pro", permille: 110 },
  { key: "mini", label: "gpt-4.1-mini", permille: 60 },
];
export const SPIKE_PROJECTS: Slice[] = [
  { key: "tutor", label: "AI Tutor", permille: 690 },
  { key: "copilot", label: "Support Copilot", permille: 170 },
  { key: "research", label: "Research Agent", permille: 100 },
  { key: "search", label: "Doc Search", permille: 40 },
];

/** Splits an amount by permille shares. The last slice takes the remainder, so the parts always add up. */
export function allocate(total: Nano, slices: Slice[]): { slice: Slice; amount: Nano }[] {
  let left = total;
  return slices.map((slice, i) => {
    const amount = i === slices.length - 1 ? left : (total * BigInt(slice.permille)) / 1000n;
    left -= amount;
    return { slice, amount };
  });
}

export const sumOf = (values: Nano[]): Nano => values.reduce((a, b) => a + b, 0n);

export const POSITION = {
  limit: usd(3000),
  confirmed: sumOf(DAYS.map((d) => d.confirmed)),
  provisional: sumOf(DAYS.map((d) => d.provisional)),
  uncertain: usd(18, 65),
  held: usd(212, 40),
  /** Requests with no price on file. Their amount is unknown, so it is a count, not a figure. */
  unpricedRequests: 37,
  previousConfirmed: usd(2128, 13),
};

export interface BudgetLine { name: string; limit: Nano; confirmed: Nano; held: Nano; strict?: boolean }
export const BUDGETS: BudgetLine[] = [
  { name: "AI Tutor", limit: usd(1400), confirmed: usd(1085, 20), held: usd(64, 10) },
  { name: "Support Copilot", limit: usd(320), confirmed: usd(205, 23), held: usd(11, 90) },
  { name: "Research Agent", limit: usd(360), confirmed: usd(359, 28), held: usd(0), strict: true },
  { name: "Doc Search", limit: usd(40), confirmed: usd(8, 11), held: usd(0, 40) },
];

export interface Alert { tone: "danger" | "warn" | "info"; text: string }
export const ALERTS: Alert[] = [
  { tone: "danger", text: "Research Agent reached 99.8% of its strict limit. New requests are denied at the limit." },
  { tone: "warn", text: "$18.65 is uncertain and waiting for provider evidence." },
  { tone: "info", text: "37 requests have no price on file and are held as unpriced, not as zero." },
];

export const ROUTE_FACTS = {
  requests: 37_115,
  denied: 97,
  accepted: 36_930,
};

export const dayLabel = (at: number): string => new Date(at).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
export const weekday = (at: number): string => new Date(at).toLocaleDateString("en-US", { weekday: "short", timeZone: "UTC" });
