import { useState } from "react";
import { cn } from "@/lib/cn";
import { formatTenthsPercent, changeTenthsPercent } from "@/lib/money";
import { ALERTS, ANOMALY_DAY, BUDGETS, DAYS, MODELS, POSITION, SPIKE_MODELS, allocate, dayLabel, sumOf } from "./fixture";
import { Scrub, micro, usd, useCursor } from "./shared";

const HELP = ["status        position and the last 30 days", "movers        spend by model on the selected day", "budgets       limit, confirmed and held per budget", "alerts        what needs attention", "help          this list"];

/** A text console: everything is a line, every number lines up, and the keyboard does the work. */
export function Terminal() {
  const cursor = useCursor(DAYS.length, ANOMALY_DAY);
  const [view, setView] = useState("status");
  const [typed, setTyped] = useState("");
  const max = Math.max(...DAYS.map((d) => micro(d.confirmed)));
  const day = DAYS[cursor.index]!;
  const change = changeTenthsPercent(POSITION.confirmed, POSITION.previousConfirmed);
  const committed = POSITION.confirmed + POSITION.provisional + POSITION.uncertain + POSITION.held;

  const run = (cmd: string) => {
    const name = cmd.trim().toLowerCase();
    setView(["status", "movers", "budgets", "alerts", "help"].includes(name) ? name : "unknown:" + name);
    setTyped("");
  };

  const rows: [string, string, string][] = [
    ["confirmed", usd(POSITION.confirmed), "bg-confirmed"],
    ["provisional", usd(POSITION.provisional), "bg-provisional"],
    ["uncertain", usd(POSITION.uncertain), "bg-uncertain"],
    ["held", usd(POSITION.held), "bg-held"],
    ["available", usd(POSITION.limit - committed), "bg-fg-1"],
  ];

  return (
    <div className="@container rounded-lg border border-line bg-inset p-4 font-mono text-[12px] leading-5 text-fg-2 @md:p-6 @md:text-[13px] @md:leading-6" data-direction="terminal">
      <p className="text-fg-3">
        <span className="text-accent">$</span> usagegate status --org sample-org --since 30d
      </p>
      <div className="mt-3 grid gap-x-10 @2xl:grid-cols-2">
        <dl>
          {rows.map(([k, v, tone]) => (
            <div key={k} className="flex items-baseline gap-2">
              <dt className="flex shrink-0 items-center gap-2"><span aria-hidden className={cn("inline-block size-2", tone)} />{k}</dt>
              <span aria-hidden className="min-w-4 flex-1 translate-y-[-3px] border-b border-dotted border-line-strong" />
              <dd className="num font-[560] text-fg-1">{v}</dd>
            </div>
          ))}
          <div className="flex items-baseline gap-2">
            <dt className="flex shrink-0 items-center gap-2"><span aria-hidden className="hatch inline-block size-2" />unpriced</dt>
            <span aria-hidden className="min-w-4 flex-1 translate-y-[-3px] border-b border-dotted border-line-strong" />
            <dd className="num text-fg-1">{POSITION.unpricedRequests} requests, amount unknown</dd>
          </div>
        </dl>
        <p className="mt-3 text-fg-3 @2xl:mt-0">
          limit <span className="num text-fg-1">{usd(POSITION.limit)}</span> / month<br />
          vs previous period <span className="num text-fg-1">{formatTenthsPercent(change)}</span><br />
          committed <span className="num text-fg-1">{usd(committed)}</span>
        </p>
      </div>

      <p className="mt-5 text-fg-3"># confirmed spend per day. Left and right arrows move the cursor.</p>
      <Scrub label="Day cursor" cursor={cursor} className="mt-1 rounded-sm">
        <div className="flex h-16 items-end gap-px @md:h-24 @md:gap-[3px]" aria-hidden>
          {DAYS.map((d) => (
            <span key={d.index} className="flex h-full flex-1 items-end">
              <span
                className={cn("block w-full", d.index === cursor.index ? "bg-accent" : d.index === ANOMALY_DAY ? "bg-anomaly" : "bg-fg-3")}
                style={{ height: `${Math.max(4, Math.round((micro(d.confirmed) / max) * 100))}%` }}
              />
            </span>
          ))}
        </div>
      </Scrub>
      <p aria-live="polite" className="mt-1">
        &gt; <span className="text-fg-1">{dayLabel(day.at)}</span> <span className="num text-fg-1">{usd(day.confirmed)}</span> confirmed
        {day.provisional > 0n ? <> + <span className="num text-provisional">{usd(day.provisional)}</span> provisional</> : null}
        {day.index === ANOMALY_DAY ? <span className="text-anomaly"> ! above the usual weekday</span> : null}
        {day.index === DAYS.length - 1 ? <span className="text-fg-3"> (day in progress)</span> : null}
      </p>

      <form className="mt-5 flex items-center gap-2 border-t border-line pt-3" onSubmit={(e) => { e.preventDefault(); run(typed || "status"); }}>
        <label htmlFor="terminal-cmd" className="text-accent">$</label>
        <input id="terminal-cmd" value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="status, movers, budgets, alerts, help" spellCheck={false} autoComplete="off" className="min-w-0 flex-1 bg-transparent text-fg-1 outline-none placeholder:text-fg-4" />
        <button type="submit" className="rounded-sm border border-line px-2 text-fg-3 hover:text-fg-1">run</button>
      </form>
      <div className="mt-3 min-h-24" aria-live="polite">
        {view === "movers" ? (
          <>
            <p className="text-fg-3"># {dayLabel(day.at)} by model</p>
            {allocate(day.confirmed, day.index === ANOMALY_DAY ? SPIKE_MODELS : MODELS).map(({ slice, amount }) => (
              <p key={slice.key} className="flex justify-between gap-3"><span>{slice.label}</span><span className="num text-fg-1">{usd(amount)}</span></p>
            ))}
          </>
        ) : view === "budgets" ? (
          BUDGETS.map((b) => (
            <p key={b.name} className="flex justify-between gap-3"><span>{b.name}{b.strict ? " [strict]" : ""}</span><span className="num text-fg-1">{usd(b.confirmed + b.held)} of {usd(b.limit, 0)}</span></p>
          ))
        ) : view === "alerts" ? (
          ALERTS.map((a) => <p key={a.text}><span className={a.tone === "danger" ? "text-danger" : a.tone === "warn" ? "text-warn" : "text-info"}>{a.tone.toUpperCase()}</span> {a.text}</p>)
        ) : view === "help" ? (
          HELP.map((h) => <p key={h}>{h}</p>)
        ) : view.startsWith("unknown:") ? (
          <p className="text-warn">unknown command "{view.slice(8)}". Type help.</p>
        ) : (
          <p className="text-fg-3"># {sumOf(DAYS.map((d) => d.confirmed)) === POSITION.confirmed ? "30 days, totals reconcile with the daily rows" : ""}</p>
        )}
      </div>
    </div>
  );
}
