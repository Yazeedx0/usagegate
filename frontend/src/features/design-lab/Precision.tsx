import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatTenthsPercent } from "@/lib/money";
import { ANOMALY_DAY, DAYS, PROJECTS, POSITION, SPIKE_PROJECTS, allocate, dayLabel, weekday } from "./fixture";
import { Scrub, Swatch, dayFraction, micro, pathOf, usd, useCursor } from "./shared";

/** Instrument-panel layout: one large figure, hairline grid, and every day readable at a glance. */
export function Precision() {
  const cursor = useCursor(DAYS.length, ANOMALY_DAY);
  const values = DAYS.map((d) => micro(d.confirmed));
  const max = Math.max(...values);
  const day = DAYS[cursor.index]!;
  const change = changeTenthsPercent(POSITION.confirmed, POSITION.previousConfirmed);
  const committed = POSITION.confirmed + POSITION.provisional + POSITION.uncertain + POSITION.held;
  const parts = [
    { key: "confirmed", label: "Confirmed", value: POSITION.confirmed, bar: "bg-confirmed" },
    { key: "provisional", label: "Provisional", value: POSITION.provisional, bar: "bg-provisional" },
    { key: "uncertain", label: "Uncertain", value: POSITION.uncertain, bar: "bg-uncertain" },
    { key: "held", label: "Held", value: POSITION.held, bar: "bg-held" },
  ];
  // Whole thousandths of the limit, so the bar widths are exact integers.
  const permille = (v: bigint) => Number((v * 1000n) / POSITION.limit);

  return (
    <div className="@container overflow-hidden rounded-lg border border-line bg-bg-1" data-direction="precision">
      <div className="grid gap-px bg-line @3xl:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
        <section className="bg-bg-1 p-5 @md:p-8" aria-label="Confirmed spend">
          <p className="eyebrow">Confirmed spend · 30 days</p>
          <p className="num mt-3 text-[44px] font-[300] leading-none tracking-[-0.04em] text-fg-1 @md:text-[64px]">{usd(POSITION.confirmed)}</p>
          <p className="mt-3 text-sm text-fg-3"><span className="num text-fg-1">{formatTenthsPercent(change)}</span> against {usd(POSITION.previousConfirmed)} in the previous 30 days.</p>
          <div className="mt-8" aria-label="Share of limit">
            <div className="flex h-2 w-full overflow-hidden rounded-[1px] bg-inset">
              {parts.map((p) => <span key={p.key} className={p.bar} style={{ width: `${permille(p.value) / 10}%` }} />)}
            </div>
            <p className="mt-2 flex justify-between text-xs text-fg-3"><span>{usd(committed)} committed</span><span>limit {usd(POSITION.limit, 0)}</span></p>
          </div>
        </section>

        <section className="bg-bg-1 p-5 @md:p-8" aria-label="Daily spend">
          <div className="flex items-baseline justify-between gap-3">
            <p className="eyebrow">Per day</p>
            <p aria-live="polite" className="num text-sm text-fg-1">{weekday(day.at)} {dayLabel(day.at)} · {usd(day.confirmed)}{day.index === DAYS.length - 1 ? " (in progress)" : ""}</p>
          </div>
          <Scrub label="Day" cursor={cursor} className="mt-4 h-40 rounded-sm @md:h-52">
            {[0, 25, 50, 75].map((g) => <span key={g} aria-hidden className="absolute inset-x-0 border-t border-line" style={{ top: `${g}%` }} />)}
            <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="absolute inset-0 size-full" aria-hidden>
              <path d={pathOf(values, max)} fill="none" stroke="var(--fg-1)" strokeWidth="1.25" vectorEffect="non-scaling-stroke" />
            </svg>
            <span aria-hidden className="absolute inset-y-0 w-px bg-accent" style={{ left: dayFraction(cursor.index) }} />
            <span aria-hidden className="absolute size-2 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent ring-2 ring-bg-1" style={{ left: dayFraction(cursor.index), top: `${100 - (values[cursor.index]! / max) * 96}%` }} />
            <span aria-hidden className="absolute -top-0.5 size-1.5 -translate-x-1/2 rounded-full bg-anomaly" style={{ left: dayFraction(ANOMALY_DAY), top: `${100 - (values[ANOMALY_DAY]! / max) * 96 - 5}%` }} />
          </Scrub>
          <p className="mt-2 flex justify-between text-2xs text-fg-4"><span>{dayLabel(DAYS[0]!.at)}</span><span>{dayLabel(DAYS[DAYS.length - 1]!.at)}</span></p>
        </section>
      </div>

      <div className="grid grid-cols-2 gap-px bg-line @3xl:grid-cols-4">
        {parts.map((p) => (
          <div key={p.key} className="bg-bg-1 p-4 @md:p-5">
            <p className="flex items-center gap-1.5 text-xs text-fg-3"><Swatch className={p.bar} />{p.label}</p>
            <p className="num mt-1.5 text-xl font-[400] tracking-[-0.02em] text-fg-1">{usd(p.value)}</p>
          </div>
        ))}
      </div>

      <div className="border-t border-line p-5 @md:p-8">
        <p className="eyebrow">{dayLabel(day.at)} by project</p>
        <ul className="mt-3 grid gap-x-8 gap-y-3 @2xl:grid-cols-2">
          {allocate(day.confirmed, day.index === ANOMALY_DAY ? SPIKE_PROJECTS : PROJECTS).map(({ slice, amount }) => (
            <li key={slice.key}>
              <div className="flex items-baseline justify-between gap-3 text-sm"><span className="text-fg-2">{slice.label}</span><span className="num text-fg-1">{usd(amount)}</span></div>
              <div className="mt-1 h-px bg-line"><div className={cn("h-px bg-fg-1")} style={{ width: `${(Number(amount / 1_000_000n) / micro(day.confirmed)) * 100}%` }} /></div>
            </li>
          ))}
        </ul>
        <p className="mt-6 text-xs text-fg-3">{POSITION.unpricedRequests} requests have no price on file. They are held as unpriced and are not part of any figure above.</p>
      </div>
    </div>
  );
}
