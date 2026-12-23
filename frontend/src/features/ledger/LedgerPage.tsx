import { ChevronRight, Search } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router";
import { period, useOverview, useRecords } from "@/api/queries";
import type { HoldRow, JournalRow, PostingRow } from "@/api/types";
import { Pager } from "@/design/DataTable";
import { FIN_LABEL, IdChip, Money, Swatch, type FinancialKind } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Tip } from "@/design/overlay";
import { Button, Input, Segmented, Skeleton } from "@/design/primitives";
import { EvidenceBadge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { nano, nanoOrZero, sum } from "@/lib/money";
import { fmtDateTime, fmtFull, rangeLabel } from "@/lib/time";
import { useUi } from "@/state/ui";
import { JournalCard } from "../requests/RequestDetail";

const LIMIT = 50;
const EVIDENCE = [
  { value: "", label: "All" },
  { value: "E1", label: "E1 request" },
  { value: "E3", label: "E3 aggregate" },
  { value: "provisional_policy", label: "Provisional" },
  { value: "operator", label: "Operator" },
] as const;

export function LedgerPage() {
  const range = useUi((s) => s.range);
  const [params, setParams] = useSearchParams();
  const [draft, setDraft] = useState(params.get("q") ?? "");
  const evidence = params.get("evidence") ?? "";
  const text = params.get("q") ?? "";
  const offset = Number(params.get("offset") ?? 0) || 0;
  const q = evidence ? `"evidence_class": "${evidence}"` : text;
  const journals = useRecords("ledger", { q, limit: LIMIT, offset });
  const overview = useOverview(period(range));
  const holds = useRecords("holds", { limit: 500 });
  const [open, setOpen] = useState<string | null>(null);
  const set = (k: string, v: string) => setParams((p) => { const n = new URLSearchParams(p); if (v) n.set(k, v); else n.delete(k); n.delete("offset"); if (k === "evidence") n.delete("q"); if (k === "q") n.delete("evidence"); return n; }, { replace: true });

  const cur = overview.data?.current;
  const held = sum(((holds.data?.items ?? []) as HoldRow[]).map((h) => nanoOrZero(h.hold_nano)));
  const position: { kind: FinancialKind; label: string; value: bigint | null; help: string; to?: string; count?: string }[] = [
    { kind: "confirmed", label: FIN_LABEL.confirmed, value: nano(cur?.confirmed_nano), help: "Posted from provider-reported usage (E1). Final unless corrected by a reconciliation adjustment." },
    { kind: "held", label: "Active holds", value: holds.data ? held : null, help: "Capacity reserved for in-flight requests. Not spend: released or converted at settlement.", count: holds.data ? `${holds.data.items.length}${holds.data.more ? "+" : ""} holds` : undefined },
    { kind: "uncertain", label: FIN_LABEL.uncertain, value: nano(cur?.uncertain_nano), help: "Potentially billable attempts with no usage evidence. Never released on timeout.", to: "/uncertain" },
    { kind: "provisional", label: FIN_LABEL.provisional, value: nano(cur?.provisional_nano), help: "Uncertain exposure charged by policy after the resolution delay. Identifiable and reversible.", to: "/uncertain?tab=provisional" },
    { kind: "unpriced", label: "Unpriced requests", value: null, help: "Usage that matched no active price. Counted, never treated as zero cost.", to: "/uncertain?tab=unpriced", count: cur ? `${cur.unpriced} requests` : undefined },
  ];

  const items = (journals.data?.items ?? []) as JournalRow[];
  return (
    <Page wide>
      <PageHeader title="Financial ledger" description="Append-only, double-entry journals. Each journal balances to zero; corrections are new journals that reference the original." />
      <Panel title="Financial position" description={rangeLabel(range)} className="mb-4">
        <div className="grid grid-cols-2 gap-px bg-line md:grid-cols-5">
          {position.map((p) => (
            <div key={p.label} className="bg-bg-1 px-4 py-3">
              <Tip content={p.help}><div className="flex w-fit cursor-help items-center gap-1.5 text-xs text-fg-3"><Swatch kind={p.kind} />{p.label}</div></Tip>
              {overview.isPending ? <Skeleton className="mt-1.5 h-6 w-20" /> : p.value !== null ? <Money nano={p.value} digits={2} className="mt-0.5 block text-lg font-[560]" /> : <div className="num mt-0.5 text-lg font-[560]">{p.count ?? "—"}</div>}
              <div className="flex items-center justify-between text-[11px] text-fg-4">{p.value !== null && p.count ? <span>{p.count}</span> : <span />}{p.to ? <Link to={p.to} className="text-fg-3 hover:text-fg-1">Review</Link> : null}</div>
            </div>
          ))}
        </div>
        <p className="border-t border-line px-4 py-2 text-[11px] text-fg-4">Aggregate provider adjustments (E3) are posted to an organization-level account and never allocated to individual requests or customers.</p>
      </Panel>
      <Panel bodyClassName="flex flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2.5">
          <Segmented label="Evidence class" value={evidence} onChange={(v) => set("evidence", v)} options={EVIDENCE.map((e) => ({ value: e.value, label: e.label }))} />
          <form role="search" className="ms-auto flex gap-2" onSubmit={(e) => { e.preventDefault(); set("q", draft.trim()); }}>
            <Input aria-label="Search journals" className="w-64" leading={<Search className="size-3.5" />} value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Journal, reservation or reason" />
            <Button size="sm" type="submit">Search</Button>
          </form>
        </div>
        {journals.isError ? <ErrorState error={journals.error} retry={() => void journals.refetch()} /> : journals.isPending ? (
          <div className="space-y-2 p-4">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-9" />)}</div>
        ) : items.length === 0 ? <EmptyState title="No journals" >{q ? "No journals match this filter." : "Nothing has been posted yet."}</EmptyState> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-[13px]">
              <thead><tr className="border-b border-line text-xs text-fg-3"><th className="w-8" /><th className="px-3 py-2 text-start font-[550]">Posted (UTC)</th><th className="px-3 py-2 text-start font-[550]">Evidence</th><th className="px-3 py-2 text-start font-[550]">Reason</th><th className="px-3 py-2 text-start font-[550]">Source</th><th className="px-3 py-2 text-start font-[550]">Request</th><th className="px-3 py-2 text-start font-[550]">Journal</th></tr></thead>
              <tbody>
                {items.map((j) => (
                  <JournalRowView key={j.journal_id} j={j} open={open === j.journal_id} toggle={() => setOpen(open === j.journal_id ? null : j.journal_id)} />
                ))}
              </tbody>
            </table>
          </div>
        )}
        <Pager offset={offset} limit={LIMIT} count={items.length} more={journals.data?.more ?? false} loading={journals.isFetching} onChange={(o) => setParams((p) => { const n = new URLSearchParams(p); if (o) n.set("offset", String(o)); else n.delete("offset"); return n; })} />
      </Panel>
    </Page>
  );
}

function JournalRowView({ j, open, toggle }: { j: JournalRow; open: boolean; toggle: () => void }) {
  return (
    <>
      <tr onClick={toggle} className={cn("cursor-pointer border-b border-line/60 hover:bg-bg-2", open && "bg-bg-2")}>
        <td className="ps-3"><button type="button" aria-expanded={open} aria-label="Show journal details" onClick={(e) => { e.stopPropagation(); toggle(); }} className="rounded p-0.5"><ChevronRight className={cn("size-3.5 text-fg-3 transition-transform", open && "rotate-90")} /></button></td>
        <td className="num px-3 py-2 text-fg-2" title={fmtFull(j.posted_at)}>{fmtDateTime(j.posted_at)}</td>
        <td className="px-3 py-2"><EvidenceBadge evidence={j.evidence_class} /></td>
        <td className="max-w-[320px] truncate px-3 py-2 text-fg-1">{j.reason}{j.correction_of ? <span className="ms-1.5 text-xs text-warn">corrects {j.correction_of.slice(0, 8)}</span> : null}</td>
        <td className="px-3 py-2 text-xs text-fg-3">{j.source_kind}</td>
        <td className="px-3 py-2" onClick={(e) => e.stopPropagation()}>{j.reservation_id ? <Link to={`/requests?id=${j.reservation_id}`} className="font-mono text-xs text-accent hover:underline">{j.reservation_id.slice(0, 8)}…</Link> : <span className="text-xs text-fg-4">organization-level</span>}</td>
        <td className="px-3 py-2" onClick={(e) => e.stopPropagation()}><IdChip id={j.journal_id} /></td>
      </tr>
      {open ? (
        <tr className="border-b border-line/60 bg-bg-0">
          <td colSpan={7} className="px-4 py-3"><Postings journal={j} /></td>
        </tr>
      ) : null}
    </>
  );
}

function Postings({ journal }: { journal: JournalRow }) {
  const entries = useRecords("entries", { q: journal.journal_id, limit: 50 });
  if (entries.isPending) return <Skeleton className="h-20" />;
  if (entries.isError) return <ErrorState error={entries.error} compact />;
  const legs = ((entries.data?.items ?? []) as PostingRow[]).filter((p) => p.journal_id === journal.journal_id);
  return <div className="max-w-3xl"><JournalCard journal={journal} postings={legs} /></div>;
}
