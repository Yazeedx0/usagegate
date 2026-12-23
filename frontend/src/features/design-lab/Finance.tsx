import { Fragment, useState } from "react";
import { cn } from "@/lib/cn";
import { ALERTS, BUDGETS, POSITION } from "./fixture";
import { Swatch, usd } from "./shared";

interface Line { key: string; label: string; basis: string; value: bigint; swatch: string; text: string; rule: string }

const LINES: Line[] = [
  { key: "confirmed", label: "Confirmed spend", basis: "Provider-reported usage, priced and settled.", value: POSITION.confirmed, swatch: "bg-confirmed", text: "text-confirmed", rule: "Cannot fall unless a signed adjustment is posted." },
  { key: "provisional", label: "Provisional charges", basis: "Counted because no evidence arrived in time.", value: POSITION.provisional, swatch: "bg-provisional", text: "text-provisional", rule: "Stays visible and reversible. Time alone does not prove a charge." },
  { key: "uncertain", label: "Uncertain charges", basis: "Attempts that may have been billed.", value: POSITION.uncertain, swatch: "bg-uncertain", text: "text-uncertain", rule: "Never released on timeout. Resolved by evidence only." },
  { key: "held", label: "Active holds", basis: "Upper bounds reserved for in-flight requests.", value: POSITION.held, swatch: "bg-held", text: "text-held", rule: "Returns to available capacity when a request settles for less." },
];

/** A statement of position: the budget as an equation, so every dollar has exactly one place. */
export function Finance() {
  const [open, setOpen] = useState<string | null>("held");
  const committed = LINES.reduce((s, l) => s + l.value, 0n);
  const available = POSITION.limit - committed;
  const permille = (v: bigint) => Number((v * 1000n) / POSITION.limit) / 10;

  return (
    <div className="@container rounded-lg border border-line bg-bg-1" data-direction="finance">
      <header className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1 border-b border-line px-5 py-4 @md:px-8">
        <div>
          <p className="eyebrow">Statement of position</p>
          <h3 className="text-lg font-[600] text-fg-1">Sample Org · monthly budget</h3>
        </div>
        <p className="text-xs text-fg-3">Period ends Dec 31, 2026 · amounts in USD</p>
      </header>

      <div className="px-5 py-4 @md:px-8 @md:py-6">
        <div className="flex h-5 w-full overflow-hidden rounded-[2px] border border-line-strong" role="img" aria-label={`Limit ${usd(POSITION.limit, 0)}: ${LINES.map((l) => `${l.label} ${usd(l.value)}`).join(", ")}, available ${usd(available)}`}>
          {LINES.map((l) => <span key={l.key} className={cn(l.swatch, open === l.key && "brightness-110 ring-2 ring-inset ring-fg-1")} style={{ width: `${permille(l.value)}%` }} />)}
          <span className="flex-1 bg-bg-2" />
        </div>

        <table className="mt-5 w-full text-sm">
          <caption className="sr-only">Budget position, limit less commitments equals available</caption>
          <thead className="text-2xs text-fg-3">
            <tr className="border-b border-line"><th scope="col" className="py-2 text-start font-[550]">Line</th><th scope="col" className="hidden py-2 text-start font-[550] @lg:table-cell">Basis</th><th scope="col" className="py-2 text-end font-[550]">Amount</th></tr>
          </thead>
          <tbody>
            <tr className="border-b border-line">
              <th scope="row" className="py-2.5 text-start font-[600] text-fg-1">Budget limit</th>
              <td className="hidden text-fg-3 @lg:table-cell">Set by the owner. Versioned.</td>
              <td className="num py-2.5 text-end font-[600] text-fg-1">{usd(POSITION.limit)}</td>
            </tr>
            {LINES.map((l) => (
              <Fragment key={l.key}>
                <tr className="cursor-pointer border-b border-line/70 hover:bg-bg-2" onClick={() => setOpen(open === l.key ? null : l.key)}>
                  <th scope="row" className="py-2.5 text-start font-[500]">
                    <button type="button" aria-expanded={open === l.key} onClick={(e) => { e.stopPropagation(); setOpen(open === l.key ? null : l.key); }} className="flex items-center gap-2 rounded-sm text-start text-fg-1">
                      <Swatch className={l.swatch} />
                      <span>Less: {l.label.toLowerCase()}</span>
                    </button>
                  </th>
                  <td className="hidden text-fg-3 @lg:table-cell">{l.basis}</td>
                  <td className={cn("num py-2.5 text-end", l.text)}>({usd(l.value)})</td>
                </tr>
                {open === l.key ? (
                  <tr className="border-b border-line/70 bg-bg-2">
                    <td colSpan={3} className="px-4 py-2.5 text-xs text-fg-2"><b className="font-[600] text-fg-1">Rule.</b> {l.rule}</td>
                  </tr>
                ) : null}
              </Fragment>
            ))}
          </tbody>
          <tfoot>
            <tr className="border-t-2 border-fg-1">
              <th scope="row" className="py-3 text-start text-base font-[650] text-fg-1">Available</th>
              <td className="hidden text-fg-3 @lg:table-cell">Limit less all four lines</td>
              <td className="num py-3 text-end text-xl font-[650] text-fg-1">{usd(available)}</td>
            </tr>
          </tfoot>
        </table>
        <p className="mt-1 text-xs text-fg-3">Unpriced: {POSITION.unpricedRequests} requests have no price on file. Their amount is unknown, so they are counted here, not valued at zero.</p>
      </div>

      <div className="grid gap-px border-t border-line bg-line @2xl:grid-cols-2">
        <section className="bg-bg-1 px-5 py-4 @md:px-8" aria-label="Budgets">
          <p className="eyebrow">By budget · confirmed plus held against limit</p>
          <ul className="mt-3 space-y-3">
            {BUDGETS.map((b) => {
              const used = Number(((b.confirmed + b.held) * 1000n) / b.limit) / 10;
              return (
                <li key={b.name}>
                  <div className="flex items-baseline justify-between gap-3 text-sm"><span className="text-fg-1">{b.name}{b.strict ? <span className="ms-2 rounded-xs border border-line-strong px-1 text-2xs text-fg-2">strict</span> : null}</span><span className="num text-fg-2">{usd(b.confirmed + b.held)} / {usd(b.limit, 0)}</span></div>
                  <div className="mt-1 h-1.5 bg-inset"><div className={cn("h-full", used >= 95 ? "bg-danger" : "bg-fg-2")} style={{ width: `${Math.min(100, used)}%` }} /></div>
                </li>
              );
            })}
          </ul>
        </section>
        <section className="bg-bg-1 px-5 py-4 @md:px-8" aria-label="Notes">
          <p className="eyebrow">Notes to the statement</p>
          <ol className="mt-3 list-decimal space-y-2 ps-4 text-sm text-fg-2">{ALERTS.map((a) => <li key={a.text}>{a.text}</li>)}</ol>
        </section>
      </div>
    </div>
  );
}
