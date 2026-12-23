import { Archive } from "lucide-react";
import type { Totals } from "@/api/types";
import { Money } from "@/design/data";
import { nanoOrZero } from "@/lib/money";

/**
 * ADR-0024: when an operator chose to drop archived request detail, the sums above cannot include
 * those requests. They are reported beside the sums, never inside them and never as zero.
 */
export function WithoutDetailNote({ totals }: { totals: Totals | undefined }) {
  const count = totals?.requests_without_detail ?? 0;
  if (!count) return null;
  return (
    <p role="note" data-testid="without-detail" className="mt-2 flex items-start gap-1.5 rounded-md border border-warn/30 bg-warn-soft px-2.5 py-1.5 text-xs text-warn">
      <Archive className="mt-0.5 size-3.5 shrink-0" />
      <span>
        {count.toLocaleString("en-US")} {count === 1 ? "request" : "requests"} in this period ({<Money nano={nanoOrZero(totals?.nano_without_detail)} className="text-warn" />}) {count === 1 ? "has" : "have"} no detail any more: the archive was pruned by retention. {count === 1 ? "It is" : "They are"} <b className="font-[600]">not included</b> in the figures here. Their totals stay in the ledger.
      </span>
    </p>
  );
}
