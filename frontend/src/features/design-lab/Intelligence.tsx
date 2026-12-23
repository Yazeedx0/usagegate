import { useState } from "react";
import { cn } from "@/lib/cn";
import { divHalfEven } from "@/lib/money";
import { ANOMALY_DAY, DAYS, MODELS, POSITION, SPIKE_MODELS, SPIKE_PROJECTS, allocate, dayLabel, sumOf } from "./fixture";
import { Scrub, dayFraction, micro, pathOf, usd, useCursor } from "./shared";

const QUESTIONS = ["Why did spend rise?", "What may be denied next?", "What is unpriced?"] as const;
type Question = (typeof QUESTIONS)[number];

/** Whole and tenths, from integers: 2.2x. */
const times = (a: bigint, b: bigint) => {
  const tenths = divHalfEven(a * 10n, b);
  return `${tenths / 10n}.${tenths % 10n}×`;
};

/** Narrative first: the page opens with the answer, and the chart is the evidence for it. */
export function Intelligence() {
  const cursor = useCursor(DAYS.length, ANOMALY_DAY);
  const [asked, setAsked] = useState<Question | null>(null);
  const values = DAYS.map((d) => micro(d.confirmed));
  const max = Math.max(...values);
  const spike = DAYS[ANOMALY_DAY]!;
  // The usual level is the mean of the 14 days before the spike. Integer division keeps it exact to the nano.
  const usual = sumOf(DAYS.slice(ANOMALY_DAY - 14, ANOMALY_DAY).map((d) => d.confirmed)) / 14n;
  const day = DAYS[cursor.index]!;
  const drivers = allocate(day.confirmed, day.index === ANOMALY_DAY ? SPIKE_MODELS : MODELS);
  const usualDrivers = allocate(usual, MODELS);
  const projects = allocate(spike.confirmed, SPIKE_PROJECTS);
  const topProject = projects.reduce((a, b) => (b.amount > a.amount ? b : a));
  const topModel = allocate(spike.confirmed, SPIKE_MODELS).reduce((a, b) => (b.amount > a.amount ? b : a));

  const answers: Record<Question, string> = {
    "Why did spend rise?": `${dayLabel(spike.at)} cost ${usd(spike.confirmed)}, ${times(spike.confirmed, usual)} the usual ${usd(usual)}. ${topModel.slice.label} made up ${usd(topModel.amount)} of it, and ${topProject.slice.label} was the largest project at ${usd(topProject.amount)}.`,
    "What may be denied next?": `Research Agent has a strict limit and has used 99.8% of it. The next request that does not fit is denied before dispatch. Nothing else is within 10% of its limit.`,
    "What is unpriced?": `${POSITION.unpricedRequests} requests used a model with no price on file. They are held as unpriced and not valued at zero. Add a price rule and they can be priced from the stored usage.`,
  };

  return (
    <div className="@container rounded-lg border border-line bg-bg-1 p-5 @md:p-8" data-direction="intelligence">
      <p className="eyebrow">What changed</p>
      <h3 className="mt-2 max-w-[32ch] text-[22px] font-[560] leading-[1.25] tracking-[-0.02em] text-fg-1 @md:text-[30px]">
        {dayLabel(spike.at)} was <span className="num text-anomaly">{times(spike.confirmed, usual)}</span> a usual day, driven by <span className="text-fg-1 underline decoration-accent decoration-2 underline-offset-4">{topProject.slice.label}</span> on {topModel.slice.label}.
      </h3>
      <p className="mt-2 text-sm text-fg-3">Over these 30 days you have used <span className="num text-fg-1">{usd(POSITION.confirmed)}</span> of <span className="num text-fg-1">{usd(POSITION.limit, 0)}</span>.</p>

      <Scrub label="Day" cursor={cursor} className="mt-6 h-36 rounded-sm @md:h-48">
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="absolute inset-0 size-full" aria-hidden>
          <path d={pathOf(values, max, true)} fill="var(--accent-soft)" />
          <path d={pathOf(values, max)} fill="none" stroke="var(--accent)" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
        </svg>
        <span aria-hidden className="absolute inset-y-0 w-px bg-line-strong" style={{ left: dayFraction(cursor.index) }} />
        <span aria-hidden className="absolute -translate-x-1/2 rounded-full border-2 border-anomaly bg-bg-1 p-1.5" style={{ left: dayFraction(ANOMALY_DAY), top: `${100 - (values[ANOMALY_DAY]! / max) * 96}%`, transform: "translate(-50%, -50%)" }} />
      </Scrub>
      <p aria-live="polite" className="mt-2 text-sm text-fg-3">Selected: <span className="text-fg-1">{dayLabel(day.at)}</span> · <span className="num text-fg-1">{usd(day.confirmed)}</span>{day.index === DAYS.length - 1 ? " (day in progress)" : ""}</p>

      <div className="mt-6 grid gap-8 @2xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <section aria-label="Drivers">
          <p className="eyebrow">Drivers on {dayLabel(day.at)}</p>
          <ul className="mt-3 space-y-3">
            {drivers.map(({ slice, amount }, i) => {
              const base = usualDrivers[i]!.amount;
              const up = amount > base;
              return (
                <li key={slice.key}>
                  <div className="flex items-baseline justify-between gap-3 text-sm"><span className="text-fg-1">{slice.label}</span><span className="num text-fg-1">{usd(amount)}</span></div>
                  <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-inset"><div className={cn("h-full rounded-full", up ? "bg-anomaly" : "bg-fg-3")} style={{ width: `${(micro(amount) / micro(day.confirmed)) * 100}%` }} /></div>
                  <p className="mt-0.5 text-2xs text-fg-3">usual <span className="num">{usd(base)}</span></p>
                </li>
              );
            })}
          </ul>
        </section>
        <section aria-label="Questions">
          <p className="eyebrow">Ask about this period</p>
          <div className="mt-3 flex flex-wrap gap-2">
            {QUESTIONS.map((q) => (
              <button key={q} type="button" aria-pressed={asked === q} onClick={() => setAsked(asked === q ? null : q)} className={cn("rounded-full border px-3 py-1 text-sm", asked === q ? "border-accent bg-accent-soft text-fg-1" : "border-line-strong text-fg-2 hover:text-fg-1")}>{q}</button>
            ))}
          </div>
          <div aria-live="polite" className="mt-3 min-h-20 rounded-md bg-inset p-3 text-sm text-fg-2">
            {asked ? answers[asked] : "Pick a question. Answers are written from the sample figures on this page."}
          </div>
          <p className="mt-2 text-2xs text-fg-4">Sample answers computed in the browser. No model is called.</p>
        </section>
      </div>
    </div>
  );
}
