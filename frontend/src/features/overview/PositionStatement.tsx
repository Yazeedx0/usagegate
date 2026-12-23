import { period, useOverview } from "@/api/queries";
import { FIN_LABEL, Money, Swatch, type FinancialKind } from "@/design/data";
import { Panel } from "@/design/layout";
import { Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { useUi } from "@/state/ui";
import { useBudgetStatus } from "../shared/budget";
import { filtersToPeriod, useFilters } from "../shared/filters";

/**
 * Design preview only (Finance direction). The budget written as an equation, from the same
 * counters the rest of the console uses: limit, minus four separate commitments, equals available.
 */
export function PositionStatement() {
  const range = useUi((s) => s.range);
  const [filters] = useFilters();
  const overview = useOverview(period(range, filtersToPeriod(filters)));
  const budget = useBudgetStatus(filters.node);
  const loading = budget.loading || overview.isPending;
  // `spent` is the server counter and already contains provisional entries.
  const lines: { kind: FinancialKind; value: bigint; note: string }[] = [
    { kind: "confirmed", value: budget.spent - budget.provisional, note: "Provider-reported usage, priced and settled." },
    { kind: "provisional", value: budget.provisional, note: "Counted without evidence. Reversible and auditable." },
    { kind: "uncertain", value: budget.uncertain, note: "May have been billed. Never released on timeout." },
    { kind: "held", value: budget.held, note: "Upper bounds reserved for requests in flight." },
  ];
  const unpriced = overview.data?.current.unpriced ?? 0;

  return (
    <Panel
      title="Position statement"
      description={budget.node ? `${budget.node.name} · current window` : "No budget configured"}
      actions={<Badge tone="accent">Design preview</Badge>}
      className="mt-4"
    >
      <div data-testid="position-statement" className="px-5 pb-4">
        {loading ? <Skeleton className="h-40" /> : !budget.node ? <p className="text-sm text-fg-3">Create a budget to see its position.</p> : (
          <table className="w-full text-sm">
            <caption className="sr-only">Budget limit less commitments equals available capacity</caption>
            <tbody>
              <tr className="border-b border-line">
                <th scope="row" className="py-2 text-start font-[600] text-fg-1">Budget limit</th>
                <td className="hidden text-fg-3 md:table-cell">Set by the owner and versioned.</td>
                <td className="py-2 text-end font-[600]"><Money nano={budget.limit} digits={2} className="text-fg-1" /></td>
              </tr>
              {lines.map((l) => (
                <tr key={l.kind} className="border-b border-line/70">
                  <th scope="row" className="py-2 text-start font-[500] text-fg-1"><span className="flex items-center gap-2"><Swatch kind={l.kind} />Less: {FIN_LABEL[l.kind].toLowerCase()}</span></th>
                  <td className="hidden text-fg-3 md:table-cell">{l.note}</td>
                  <td className="py-2 text-end">(<Money nano={l.value} digits={2} className="text-fg-1" />)</td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr className="border-t-2 border-fg-1">
                <th scope="row" className="py-2.5 text-start text-base font-[650] text-fg-1">Available</th>
                <td className="hidden text-fg-3 md:table-cell">Limit less the four lines above.</td>
                <td className="py-2.5 text-end text-lg font-[650]"><Money nano={budget.remaining} digits={2} className={cn(budget.remaining < 0n ? "text-danger" : "text-fg-1")} /></td>
              </tr>
            </tfoot>
          </table>
        )}
        {unpriced > 0 ? <p className="mt-2 text-xs text-fg-3">{unpriced.toLocaleString("en-US")} requests have no price on file. Their amount is unknown, so none of them is counted as zero or inside a line above.</p> : null}
      </div>
    </Panel>
  );
}
