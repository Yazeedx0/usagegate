// Monetary values are integer nano-USD (1 USD = 1e9 nano). They arrive as decimal strings and
// stay BigInt end to end. Rounding happens only here, at the display boundary, half-even.
// The single sanctioned lossy conversion is `toChartValue`, used for chart geometry only;
// every number a person reads (labels, tooltips, tables) is formatted from the BigInt.

export type Nano = bigint;

export const NANO_PER_USD = 1_000_000_000n;
const INTEGER = /^-?\d+$/;
const DECIMAL = /^(-?)(\d+)(?:\.(\d+))?$/;

/** Parse an exact integer nano amount. Returns null for null/undefined/empty (unknown, not zero). */
export function nano(value: string | number | bigint | null | undefined): Nano | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "bigint") return value;
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new RangeError(`Unsafe monetary number ${value}; expected a decimal string`);
    }
    return BigInt(value);
  }
  const text = value.trim();
  if (INTEGER.test(text)) return BigInt(text);
  // Some server aggregates (e.g. averages) are numeric decimals; round half-even to whole nano.
  return roundDecimal(text, 0);
}

/** Like `nano` but treats unknown as an error. Use only where the server guarantees presence. */
export function nanoOrZero(value: string | number | bigint | null | undefined): Nano {
  return nano(value) ?? 0n;
}

/** Round a non-negative-or-negative decimal string to `places` fractional digits, half-even. */
function roundDecimal(text: string, places: number): bigint {
  const m = DECIMAL.exec(text);
  if (!m) throw new SyntaxError(`Not a decimal amount: ${text}`);
  const [, sign, whole, frac = ""] = m;
  const kept = frac.slice(0, places).padEnd(places, "0");
  const rest = frac.slice(places);
  let q = BigInt((whole ?? "0") + kept);
  q = roundRemainder(q, rest);
  return sign === "-" ? -q : q;
}

function roundRemainder(q: bigint, rest: string): bigint {
  if (!rest || /^0*$/.test(rest)) return q;
  const first = rest.charCodeAt(0) - 48;
  const tailNonZero = /[1-9]/.test(rest.slice(1));
  if (first > 5 || (first === 5 && tailNonZero)) return q + 1n;
  if (first === 5 && !tailNonZero) return q % 2n === 0n ? q : q + 1n;
  return q;
}

/** Integer division of a/b rounded half-even (b > 0 or b < 0, b != 0). */
export function divHalfEven(a: bigint, b: bigint): bigint {
  if (b === 0n) throw new RangeError("Division by zero");
  const negative = a < 0n !== b < 0n;
  const x = a < 0n ? -a : a;
  const y = b < 0n ? -b : b;
  let q = x / y;
  const r = x % y;
  const twice = r * 2n;
  if (twice > y || (twice === y && q % 2n === 1n)) q += 1n;
  return negative ? -q : q;
}

export interface FormatOptions {
  /** Fixed fractional digits. Default: adaptive (2 for ≥ $1, 4 for ≥ $0.01, else 6). */
  digits?: number;
  /** Always show sign (+/−) – for deltas. */
  signed?: boolean;
  /** Compact notation ($12.4K, $3.10M) for axis labels and dense summaries. */
  compact?: boolean;
  /** Omit the currency symbol. */
  bare?: boolean;
}

const MINUS = "−";

function groupThousands(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function adaptiveDigits(abs: bigint): number {
  if (abs >= NANO_PER_USD) return 2;
  if (abs >= 10_000_000n) return 4; // ≥ $0.01
  if (abs === 0n) return 2;
  return 6;
}

/** Format nano-USD for display. Rounding is half-even at the requested precision. */
export function formatUsd(value: Nano | null | undefined, options: FormatOptions = {}): string {
  if (value === null || value === undefined) return "—";
  const negative = value < 0n;
  const abs = negative ? -value : value;
  let body: string;
  if (options.compact && abs >= 1000n * NANO_PER_USD) {
    const units: [bigint, string][] = [
      [1_000_000_000_000n * NANO_PER_USD, "T"],
      [1_000_000_000n * NANO_PER_USD, "B"],
      [1_000_000n * NANO_PER_USD, "M"],
      [1_000n * NANO_PER_USD, "K"],
    ];
    const [scale, suffix] = units.find(([s]) => abs >= s) ?? units[3]!;
    const hundredths = divHalfEven(abs * 100n, scale);
    const whole = hundredths / 100n;
    const frac = (hundredths % 100n).toString().padStart(2, "0");
    const digits = whole >= 100n ? "" : whole >= 10n ? `.${frac.slice(0, 1)}` : `.${frac}`;
    body = `${groupThousands(whole.toString())}${digits}${suffix}`;
  } else {
    const digits = options.digits ?? adaptiveDigits(abs);
    const scale = 10n ** BigInt(9 - Math.min(9, digits));
    const scaled = divHalfEven(abs, scale);
    const unit = 10n ** BigInt(Math.min(9, digits));
    const whole = scaled / unit;
    const frac = digits > 0 ? `.${(scaled % unit).toString().padStart(digits, "0")}` : "";
    body = `${groupThousands(whole.toString())}${frac}`;
  }
  const currency = options.bare ? "" : "$";
  const sign = negative ? MINUS : options.signed && value > 0n ? "+" : "";
  return `${sign}${currency}${body}`;
}

/** Full-precision representation (9 decimals) for tooltips and audit views. */
export function formatUsdExact(value: Nano | null | undefined): string {
  return formatUsd(value, { digits: 9 });
}

/**
 * Relative change in tenths of a percent, half-even. Null when the baseline is zero or unknown:
 * "infinite growth" is not a number we display.
 */
export function changeTenthsPercent(current: Nano | null, previous: Nano | null): bigint | null {
  if (current === null || previous === null || previous === 0n) return null;
  return divHalfEven((current - previous) * 1000n, previous);
}

export function formatTenthsPercent(tenths: bigint | null, signed = true): string {
  if (tenths === null) return "—";
  const negative = tenths < 0n;
  const abs = negative ? -tenths : tenths;
  const text = `${abs / 10n}.${abs % 10n}%`;
  if (negative) return `${MINUS}${text}`;
  return signed && tenths > 0n ? `+${text}` : text;
}

/** Share of `part` in `whole` in tenths of a percent (utilization). Null if whole is 0/unknown. */
export function shareTenths(part: Nano | null, whole: Nano | null): bigint | null {
  if (part === null || whole === null || whole === 0n) return null;
  return divHalfEven(part * 1000n, whole);
}

/** Chart geometry only. Loses precision above 2^53 nano (~$9M); never display this value. */
export function toChartValue(value: Nano | null): number | null {
  if (value === null) return null;
  return Number(value) / 1e9;
}

export function sum(values: Iterable<Nano | null | undefined>): Nano {
  let total = 0n;
  for (const v of values) total += v ?? 0n;
  return total;
}

/** Parse a user-entered USD amount ("1,500.25") into exact nano. Rejects >9 decimals. */
export function parseUsdInput(text: string): Nano | null {
  const cleaned = text.replace(/[$,\s]/g, "");
  const m = /^(\d+)(?:\.(\d{0,9}))?$/.exec(cleaned);
  if (!m) return null;
  return BigInt(m[1]!) * NANO_PER_USD + BigInt((m[2] ?? "").padEnd(9, "0") || "0");
}

/** Plain decimal USD string for form fields (no grouping, trailing zeros trimmed to cents). */
export function toUsdInput(value: Nano): string {
  const whole = value / NANO_PER_USD;
  const frac = (value % NANO_PER_USD).toString().padStart(9, "0").replace(/0+$/, "");
  return frac.length <= 2 ? `${whole}.${frac.padEnd(2, "0")}` : `${whole}.${frac}`;
}
