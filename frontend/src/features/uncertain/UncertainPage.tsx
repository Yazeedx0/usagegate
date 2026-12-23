import type { ColumnDef } from "@tanstack/react-table";
import { ShieldAlert } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { useQuery } from "@tanstack/react-query";
import { useFinancialMutation, useRecords } from "@/api/queries";
import type { AuditRow, RequestRow, UncertainRow, UnpricedRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { DataTable, Pager } from "@/design/DataTable";
import { IdChip, KeyValue, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Segmented, Skeleton } from "@/design/primitives";
import { StateBadge } from "@/design/status";
import { ErrorState } from "@/design/states";
import { nanoOrZero, sum } from "@/lib/money";
import { fmtDateTime, relative } from "@/lib/time";
import { compileSearch } from "../requests/RequestsPage";
import { ReasonDialog } from "../shared/ReasonDialog";

type Tab = "uncertain" | "provisional" | "unpriced";
const LIMIT = 50;

export function UncertainPage() {
  const [params, setParams] = useSearchParams();
  const tab = (["uncertain", "provisional", "unpriced"].includes(params.get("tab") ?? "") ? params.get("tab") : "uncertain") as Tab;
  const offset = Number(params.get("offset") ?? 0) || 0;
  const uncertain = useRecords("uncertain", { limit: LIMIT, offset }, { enabled: tab === "uncertain" });
  const provisional = useRecords("requests", { q: compileSearch("state", "PROVISIONAL"), limit: LIMIT, offset }, { enabled: tab === "provisional" });
  const unpriced = useRecords("unpriced", { limit: LIMIT, offset }, { enabled: tab === "unpriced" });
  const [writeOff, setWriteOff] = useState<UncertainRow | null>(null);
  const { isAdmin } = useSession();
  const active = tab === "uncertain" ? uncertain : tab === "provisional" ? provisional : unpriced;
  const rows = tab === "unpriced" ? [] : ((active.data?.items ?? []) as (UncertainRow | RequestRow)[]);
  const pageExposure = sum(rows.map((r) => nanoOrZero(r.uncertain_nano) + nanoOrZero(r.provisional_nano)));

  const columns = useMemo<ColumnDef<UncertainRow | RequestRow, unknown>[]>(
    () => [
      { id: "created", header: "Created", accessorFn: (r) => r.created_at, size: 140, cell: ({ row }) => <span className="num text-fg-2">{fmtDateTime(row.original.created_at)}</span> },
      { id: "state", header: "State", accessorFn: (r) => r.state, size: 140, cell: ({ row }) => <StateBadge state={row.original.state} /> },
      { id: "model", header: "Provider · model", accessorFn: (r) => r.model_requested, size: 220, cell: ({ row }) => <span className="font-mono text-xs">{row.original.provider} · {row.original.model_requested}</span> },
      { id: "since", header: "Uncertain since", accessorFn: (r) => r.uncertain_at ?? "", size: 120, cell: ({ row }) => (row.original.uncertain_at ? <span className="text-fg-2">{relative(row.original.uncertain_at)}</span> : <span className="text-fg-4">—</span>) },
      { id: "uncertain", header: "Uncertain", accessorFn: (r) => nanoOrZero(r.uncertain_nano), size: 100, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.uncertain_nano)} className="text-uncertain" /> },
      { id: "provisional", header: "Provisional", accessorFn: (r) => nanoOrZero(r.provisional_nano), size: 100, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.provisional_nano)} className="text-provisional" /> },
      { id: "charged", header: "Confirmed", accessorFn: (r) => nanoOrZero(r.charged_nano), size: 100, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.charged_nano)} /> },
      { id: "id", header: "Reservation", accessorFn: (r) => r.reservation_id, size: 160, cell: ({ row }) => <IdChip id={row.original.reservation_id} /> },
      {
        id: "actions", header: "", size: 170, enableSorting: false,
        cell: ({ row }) => (
          <span className="flex justify-end gap-1" onClick={(e) => e.stopPropagation()}>
            <Button asChild size="xs" variant="ghost"><Link to={`/requests?id=${row.original.reservation_id}`}>Evidence</Link></Button>
            {isAdmin && (nanoOrZero(row.original.uncertain_nano) > 0n || nanoOrZero(row.original.provisional_nano) > 0n) ? <Button size="xs" variant="outline" onClick={() => setWriteOff(row.original as UncertainRow)}>Write off…</Button> : null}
          </span>
        ),
      },
    ],
    [isAdmin],
  );

  return (
    <Page wide>
      <PageHeader title="Uncertain charges" description="Attempts that may have been billed but have no usage evidence. They stay counted against budgets until evidence arrives or an operator resolves them; the passage of time alone proves nothing." />
      <div className="mb-4 grid grid-cols-1 gap-3 md:grid-cols-3">
        {[
          ["Uncertain", "Dispatched, no usage reported. Held against budgets at the reserved bound.", "text-uncertain"],
          ["Provisional", "Charged by policy after the resolution delay. Reversible if evidence disproves it.", "text-provisional"],
          ["Unpriced", "Usage reported but no matching price. Flagged, never priced at zero.", "text-unpriced"],
        ].map(([t, d, c]) => (
          <div key={t} className="rounded-lg border border-line bg-bg-1 px-4 py-3">
            <div className={`text-sm font-[600] ${c}`}>{t}</div>
            <p className="mt-0.5 text-xs text-fg-3">{d}</p>
          </div>
        ))}
      </div>
      <Panel bodyClassName="flex flex-col">
        <div className="flex flex-wrap items-center gap-3 border-b border-line px-3 py-2.5">
          <Segmented label="Category" value={tab} onChange={(t) => setParams({ tab: t })} options={[{ value: "uncertain", label: "Uncertain" }, { value: "provisional", label: "Provisional" }, { value: "unpriced", label: "Unpriced" }]} />
          <span className="ms-auto text-xs text-fg-3">Exposure on this page: <Money nano={pageExposure} className="font-[560] text-fg-1" /></span>
        </div>
        {active.isError ? <ErrorState error={active.error} retry={() => void active.refetch()} /> : tab === "unpriced" ? (
          <UnpricedTable rows={(unpriced.data?.items ?? []) as UnpricedRow[]} loading={unpriced.isPending} />
        ) : (
          <DataTable
            label="Uncertain charges"
            data={rows}
            columns={columns}
            loading={active.isPending}
            rowId={(r) => r.reservation_id}
            dense
            empty={tab === "uncertain" ? "No unresolved uncertain charges." : tab === "provisional" ? "No provisional charges." : "No unpriced requests."}
            mobileRow={(r) => (
              <div className="flex justify-between gap-2">
                <div className="min-w-0"><div className="truncate font-mono text-xs">{r.model_requested}</div><div className="text-[11px] text-fg-3">{fmtDateTime(r.created_at)}</div></div>
                <div className="text-end"><Money nano={nanoOrZero(r.uncertain_nano) + nanoOrZero(r.provisional_nano)} /><div><StateBadge state={r.state} /></div></div>
              </div>
            )}
          />
        )}
        <Pager offset={offset} limit={LIMIT} count={active.data?.items.length ?? 0} more={active.data?.more ?? false} loading={active.isFetching} onChange={(o) => setParams((p) => { const n = new URLSearchParams(p); if (o) n.set("offset", String(o)); else n.delete("offset"); return n; })} />
      </Panel>
      {writeOff ? <WriteOffDialog row={writeOff} onClose={() => setWriteOff(null)} /> : null}
    </Page>
  );
}

function WriteOffDialog({ row, onClose }: { row: UncertainRow; onClose: () => void }) {
  const api = useApi();
  const [reason, setReason] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const expectedU = nanoOrZero(row.uncertain_nano);
  const expectedP = nanoOrZero(row.provisional_nano);
  const m = useFinancialMutation(
    () => api.writeOff(row.reservation_id, { version: 0, reason: reason.trim(), expected_uncertain: expectedU, expected_provisional: expectedP, confirm_reservation: confirm.trim() }),
    ["uncertain", "requests", "ledger", "entries", "counters", "overview", "audit"],
  );
  const ok = reason.trim().length >= 3 && confirm.trim() === row.reservation_id;
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Write off uncertain exposure" description="An operator resolution, posted as an auditable ledger journal. It does not claim the provider did not bill." width="max-w-lg">
      <div className="space-y-4">
        <div className="rounded-lg border border-line bg-bg-2 p-3 text-xs">
          <div className="flex justify-between"><span className="text-fg-3">Reservation</span><span className="font-mono">{row.reservation_id}</span></div>
          <div className="mt-1 flex justify-between"><span className="text-fg-3">Uncertain to clear</span><Money nano={expectedU} className="text-uncertain" /></div>
          <div className="mt-1 flex justify-between"><span className="text-fg-3">Provisional to reverse</span><Money nano={expectedP} className="text-provisional" /></div>
        </div>
        <p className="flex gap-2 rounded-md border border-warn/30 bg-warn-soft px-3 py-2 text-xs text-warn"><ShieldAlert className="mt-px size-3.5 shrink-0" />The server rejects the write-off if these amounts changed since you opened this dialog. If later evidence shows a charge, it is posted as a correction.</p>
        <Field label="Reason" htmlFor="wo-r"><Input id="wo-r" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Provider confirmed no charge (ticket #4821)" /></Field>
        <Field label="Type the reservation ID to confirm" htmlFor="wo-c"><Input id="wo-c" className="font-mono" value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="off" spellCheck={false} /></Field>
        {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>Cancel</Button>
          <Button variant="danger" disabled={!ok} loading={m.isPending} onClick={() => { setError(null); m.mutate(undefined, { onSuccess: () => { toast.success("Write-off posted", { description: "Recorded in the ledger and audit log." }); onClose(); }, onError: (e) => setError(describeError(e)) }); }}>Post write-off</Button>
        </div>
      </div>
    </Modal>
  );
}

/**
 * Two-phase price recovery. The server re-prices the recorded usage with the active catalog and
 * returns the exact amount; applying sends that amount back so a catalog change in between is a 409,
 * never a silently different charge.
 */
function RecoverDialog({ row, event, onClose }: { row: UnpricedRow; event: string; onClose: () => void }) {
  const api = useApi();
  const history = useRecords("settings", { q: event, limit: 10 });
  const version = ((history.data?.items ?? []) as AuditRow[]).find((r) => r.resource === "recovery" && r.target === event)?.version ?? 0;
  const preview = useQuery({
    queryKey: ["recover-preview", row.reservation_id, event],
    queryFn: () => api.recoverPrice(row.reservation_id, { version, reason: "preview", event: event, expected_nano: null }),
    retry: false,
    staleTime: 0,
  });
  const apply = useFinancialMutation(
    (v: { reason: string; expected: bigint }) => api.recoverPrice(row.reservation_id, { version, reason: v.reason, event: event, expected_nano: v.expected }),
    ["unpriced", "requests", "ledger", "entries", "counters", "audit", "settings", "overview", "spending"],
  );
  return (
    <ReasonDialog
      title="Re-price unpriced usage"
      description="Prices the recorded usage with the currently active catalog and posts the charge. Nothing is estimated: if the catalog still has no price, nothing changes."
      confirmLabel="Post charge"
      disabled={!preview.isSuccess || history.isPending}
      onConfirm={(reason) => apply.mutateAsync({ reason, expected: preview.data! }).then(() => toast.success("Usage priced and posted"))}
      onClose={onClose}
    >
      <KeyValue cols={2} items={[
        ["Model", <span className="font-mono">{row.provider} · {row.usage?.model ?? "unknown"}</span>],
        ["Attempt", <span className="font-mono">{row.reservation_id.slice(0, 8)}… #{row.attempt_no}</span>],
        ["Charge to post", preview.isPending ? <Skeleton className="h-4 w-20" /> : preview.isSuccess ? <Money nano={preview.data} digits={6} /> : <span className="text-fg-3">—</span>],
      ]} />
      {preview.isError ? <ErrorState compact error={preview.error} /> : null}
    </ReasonDialog>
  );
}

function UnpricedTable({ rows, loading }: { rows: UnpricedRow[]; loading: boolean }) {
  const { isAdmin } = useSession();
  const [recovering, setRecovering] = useState<UnpricedRow | null>(null);
  const columns = useMemo<ColumnDef<UnpricedRow, unknown>[]>(
    () => [
      { id: "provider", header: "Provider · model", accessorFn: (r) => r.usage?.model ?? r.provider, size: 220, cell: ({ row }) => <span className="font-mono text-xs">{row.original.provider} · {row.original.usage?.model ?? "unknown model"}</span> },
      { id: "code", header: "Reason", accessorFn: (r) => r.unpriced_code, size: 180, cell: ({ row }) => <span className="font-mono text-xs text-unpriced">{row.original.unpriced_code}</span> },
      { id: "usage", header: "Reported usage", accessorFn: (r) => Object.keys(r.usage?.confirmed ?? {}).join(","), size: 260, cell: ({ row }) => <span className="truncate text-xs text-fg-2">{row.original.usage ? Object.entries(row.original.usage.confirmed).map(([k, v]) => `${k} ${v.toLocaleString("en-US")}`).join(" · ") : "none"}</span> },
      { id: "attempt", header: "Attempt", accessorFn: (r) => r.attempt_no, size: 70 },
      { id: "id", header: "Reservation", accessorFn: (r) => r.reservation_id, size: 140, cell: ({ row }) => <Link to={`/requests?id=${row.original.reservation_id}`} className="font-mono text-xs text-accent hover:underline">{row.original.reservation_id.slice(0, 8)}…</Link> },
      ...(isAdmin
        ? [{ id: "recover", header: "", size: 100, enableSorting: false, cell: ({ row }: { row: { original: UnpricedRow } }) => (row.original.outcome_event_id ? <Button size="xs" variant="ghost" onClick={() => setRecovering(row.original)}>Re-price</Button> : <span className="text-[11px] text-fg-4" title="No recorded outcome event to re-price">—</span>) } as ColumnDef<UnpricedRow, unknown>]
        : []),
    ],
    [isAdmin],
  );
  return (
    <>
      <p className="border-b border-line px-3 py-2 text-[11px] text-fg-3">Add or approve a price for these models in <Link to="/pricing" className="text-accent hover:underline">Pricing</Link>. Until then the usage is held in suspense and is not counted as zero cost.</p>
      <DataTable label="Unpriced attempts" data={rows} columns={columns} loading={loading} rowId={(r) => `${r.reservation_id}:${r.attempt_no}`} dense empty="No unpriced usage." />
      {recovering?.outcome_event_id ? <RecoverDialog row={recovering} event={recovering.outcome_event_id} onClose={() => setRecovering(null)} /> : null}
    </>
  );
}
