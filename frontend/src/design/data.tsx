import { Check, Copy, ArrowDownRight, ArrowUpRight, Minus } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import { cn } from "@/lib/cn";
import { formatTenthsPercent, formatUsd, formatUsdExact, type FormatOptions, type Nano } from "@/lib/money";
import { Tip } from "./overlay";

/**
 * A monetary amount. Always formatted from the exact BigInt; the tooltip shows all nine decimals.
 * `null` renders as an explicit unknown dash, never as $0.00.
 */
export function Money({ nano, className, exact = true, flash = false, ...opts }: { nano: Nano | null | undefined; className?: string; exact?: boolean; flash?: boolean } & FormatOptions) {
  const text = formatUsd(nano, opts);
  const previous = useRef(text);
  const [pulse, setPulse] = useState(0);
  useEffect(() => {
    if (flash && previous.current !== text) setPulse((p) => p + 1);
    previous.current = text;
  }, [text, flash]);
  const body = (
    <span
      key={pulse}
      className={cn("num whitespace-nowrap", pulse > 0 && "rounded-sm [animation:flash_900ms_ease-out]", className)}
      aria-label={nano === null || nano === undefined ? "Unknown amount" : undefined}
    >
      {text}
    </span>
  );
  if (!exact || nano === null || nano === undefined) return body;
  return <Tip content={<span className="num">{formatUsdExact(nano)} USD</span>}>{body}</Tip>;
}

/** Relative change. Spending increases are not "good" or "bad" by themselves: shown neutral-warm. */
export function Delta({ tenths, className, label }: { tenths: bigint | null; className?: string; label?: string }) {
  if (tenths === null) {
    return <span className={cn("inline-flex items-center gap-0.5 text-xs text-fg-3", className)} title="No baseline to compare">—</span>;
  }
  const up = tenths > 0n;
  const flat = tenths === 0n;
  const Icon = flat ? Minus : up ? ArrowUpRight : ArrowDownRight;
  const tone = flat ? "text-fg-3" : up ? "text-warn" : "text-ok";
  return (
    <span className={cn("num inline-flex items-center gap-0.5 text-xs font-[560]", tone, className)} aria-label={`${label ?? "Change"} ${formatTenthsPercent(tenths)}`}>
      <Icon className="size-3.5" aria-hidden />
      {formatTenthsPercent(tenths, false).replace("−", "")}
    </span>
  );
}

export type FinancialKind = "confirmed" | "held" | "uncertain" | "provisional" | "unpriced" | "remaining" | "overdraft";

export const FIN_LABEL: Record<FinancialKind, string> = {
  confirmed: "Confirmed",
  held: "Active holds",
  uncertain: "Uncertain",
  provisional: "Provisional",
  unpriced: "Unpriced",
  remaining: "Available",
  overdraft: "Over limit",
};

export const FIN_SWATCH: Record<FinancialKind, string> = {
  confirmed: "bg-confirmed",
  held: "bg-held",
  uncertain: "bg-uncertain",
  provisional: "bg-provisional",
  unpriced: "hatch",
  remaining: "bg-bg-3 border border-line-strong",
  overdraft: "bg-danger",
};

export function Swatch({ kind, className }: { kind: FinancialKind; className?: string }) {
  return <span aria-hidden className={cn("inline-block size-2 shrink-0 rounded-[2px]", FIN_SWATCH[kind], className)} />;
}

/**
 * Budget utilization meter. Segments are separate financial states (never summed into one color),
 * separated by 2px gaps. A latch tick marks an alert threshold when provided.
 */
export function Meter({
  limit,
  spent,
  held = 0n,
  uncertain = 0n,
  provisional = 0n,
  threshold,
  className,
  height = "h-1.5",
}: {
  limit: Nano;
  spent: Nano;
  held?: Nano;
  uncertain?: Nano;
  provisional?: Nano;
  threshold?: number | null;
  className?: string;
  height?: string;
}) {
  const parts: { kind: FinancialKind; value: Nano }[] = [
    // `spent` is the server counter, which already includes provisional entries.
    { kind: "confirmed", value: spent - provisional },
    { kind: "provisional", value: provisional },
    { kind: "held", value: held },
    { kind: "uncertain", value: uncertain },
  ].filter((p): p is { kind: FinancialKind; value: Nano } => p.value > 0n);
  const used = parts.reduce((s, p) => s + p.value, 0n);
  const denominator = limit > used ? limit : used;
  const pct = (v: Nano) => (denominator === 0n ? 0 : Number((v * 10000n) / denominator) / 100);
  const over = used > limit;
  return (
    <div className={cn("relative w-full", className)}>
      <div className={cn("flex w-full gap-[2px] overflow-hidden rounded-full bg-bg-3", height)} role="img" aria-label={`${limit === 0n ? "No limit" : `${pct(used).toFixed(1)}% of limit used`}${over ? ", over limit" : ""}`}>
        {parts.map((p) => (
          <div key={p.kind} className={cn("h-full first:rounded-s-full", FIN_SWATCH[p.kind])} style={{ width: `${pct(p.value)}%` }} />
        ))}
      </div>
      {over && limit > 0n ? <div className="absolute inset-y-[-3px] w-[2px] rounded bg-danger" style={{ left: `${pct(limit)}%` }} title="Limit" /> : null}
      {threshold ? <div className="absolute inset-y-[-3px] w-px bg-fg-3/70" style={{ left: `${Math.min(100, threshold)}%` }} title={`Alert threshold ${threshold}%`} /> : null}
    </div>
  );
}

export function Stat({ label, value, sub, className, info }: { label: ReactNode; value: ReactNode; sub?: ReactNode; className?: string; info?: ReactNode }) {
  return (
    <div className={cn("min-w-0", className)}>
      <div className="flex items-center gap-1.5 text-xs text-fg-3">
        {label}
        {info ? <Tip content={info}><span className="cursor-help text-fg-4">ⓘ</span></Tip> : null}
      </div>
      <div className="mt-1 truncate text-xl font-[560] tracking-[-0.02em] text-fg-1">{value}</div>
      {sub ? <div className="mt-0.5 flex items-center gap-1.5 text-xs text-fg-3">{sub}</div> : null}
    </div>
  );
}

export function copyText(text: string, what = "Copied") {
  void navigator.clipboard?.writeText(text).then(
    () => toast.success(what, { description: <span className="num text-xs">{text.length > 42 ? `${text.slice(0, 40)}…` : text}</span>, duration: 1800 }),
    () => toast.error("Clipboard unavailable"),
  );
}

/** Monospace identifier, shortened in the middle, copyable. */
export function IdChip({ id, short = true, className, label }: { id: string | null | undefined; short?: boolean; className?: string; label?: string }) {
  const [done, setDone] = useState(false);
  if (!id) return <span className="text-fg-4">—</span>;
  const shown = short && id.length > 14 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id;
  return (
    <span className={cn("group inline-flex max-w-full items-center gap-1", className)}>
      <span className="truncate font-mono text-xs text-fg-2" title={id}>{shown}</span>
      <button
        type="button"
        aria-label={`Copy ${label ?? "identifier"}`}
        onClick={(e) => {
          e.stopPropagation();
          copyText(id, `${label ?? "Identifier"} copied`);
          setDone(true);
          setTimeout(() => setDone(false), 1200);
        }}
        className="rounded p-0.5 text-fg-4 opacity-0 transition-opacity hover:text-fg-1 focus-visible:opacity-100 group-hover:opacity-100"
      >
        {done ? <Check className="size-3 text-ok" /> : <Copy className="size-3" />}
      </button>
    </span>
  );
}

export function KeyValue({ items, className, cols = 2 }: { items: [ReactNode, ReactNode][]; className?: string; cols?: 1 | 2 | 3 }) {
  return (
    <dl className={cn("grid gap-x-6 gap-y-2.5", cols === 1 ? "grid-cols-1" : cols === 2 ? "grid-cols-1 sm:grid-cols-2" : "grid-cols-1 sm:grid-cols-3", className)}>
      {items.map(([k, v], i) => (
        <div key={i} className="flex min-w-0 items-baseline justify-between gap-3 border-b border-line/60 pb-2 sm:block sm:border-0 sm:pb-0">
          <dt className="text-xs text-fg-3">{k}</dt>
          <dd className="min-w-0 truncate text-sm text-fg-1 sm:mt-0.5">{v}</dd>
        </div>
      ))}
    </dl>
  );
}
