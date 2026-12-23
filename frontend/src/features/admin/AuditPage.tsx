import { ChevronRight, Search } from "lucide-react";
import { Fragment, useState } from "react";
import { useSearchParams } from "react-router";
import { useRecords } from "@/api/queries";
import type { AuditRow } from "@/api/types";
import { Pager } from "@/design/DataTable";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Button, Input, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { fmtDateTime, fmtFull } from "@/lib/time";

const LIMIT = 50;
const RESOURCES = ["", "budget", "Policy", "Account", "approval", "proposal", "reconciliation", "writeoff", "active", "candidate", "revocation", "credential", "user", "session", "organization"];

export function AuditPage() {
  const [params, setParams] = useSearchParams();
  const [draft, setDraft] = useState(params.get("q") ?? "");
  const resource = params.get("resource") ?? "";
  const text = params.get("q") ?? "";
  const offset = Number(params.get("offset") ?? 0) || 0;
  const q = resource ? `"resource": "${resource}"` : text;
  const audit = useRecords("audit", { q, limit: LIMIT, offset });
  const [open, setOpen] = useState<string | null>(null);
  const items = (audit.data?.items ?? []) as AuditRow[];
  const set = (patch: Record<string, string>) => setParams(() => { const n = new URLSearchParams(); for (const [k, v] of Object.entries(patch)) if (v) n.set(k, v); return n; }, { replace: true });
  return (
    <Page wide>
      <PageHeader title="Audit log" description="Every administrative change with actor, reason, version and the previous configuration. Append-only." />
      <Panel bodyClassName="flex flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2.5">
          <label className="flex items-center gap-1.5 text-xs text-fg-3">Resource
            <select value={resource} onChange={(e) => { setDraft(""); set({ resource: e.target.value }); }} className="h-8 rounded-md border border-line bg-inset px-2 text-sm text-fg-1">
              {RESOURCES.map((r) => <option key={r} value={r}>{r || "All"}</option>)}
            </select>
          </label>
          <form role="search" className="ms-auto flex gap-2" onSubmit={(e) => { e.preventDefault(); set({ q: draft.trim() }); }}>
            <Input aria-label="Search audit log" className="w-72" leading={<Search className="size-3.5" />} value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Actor, target, reason or ID" />
            <Button size="sm" type="submit">Search</Button>
          </form>
        </div>
        {audit.isError ? <ErrorState error={audit.error} retry={() => void audit.refetch()} /> : audit.isPending ? <div className="space-y-2 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-8" />)}</div> : items.length === 0 ? <EmptyState title="No audit entries match" /> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-[13px]">
              <thead><tr className="border-b border-line text-xs text-fg-3"><th className="w-8" /><th className="px-3 py-2 text-start font-[550]">When (UTC)</th><th className="px-3 py-2 text-start font-[550]">Resource</th><th className="px-3 py-2 text-start font-[550]">Target</th><th className="px-3 py-2 text-start font-[550]">Actor</th><th className="px-3 py-2 text-start font-[550]">Reason</th><th className="px-3 py-2 text-end font-[550]">Version</th></tr></thead>
              <tbody>
                {items.map((a) => {
                  const id = `${a.resource}|${a.target}|${a.version}|${a.changed_at}`;
                  const isOpen = open === id;
                  return (
                    <Fragment key={id}>
                      <tr onClick={() => setOpen(isOpen ? null : id)} className={cn("cursor-pointer border-b border-line/60 hover:bg-bg-2", isOpen && "bg-bg-2")}>
                        <td className="ps-3"><button type="button" aria-expanded={isOpen} aria-label="Show change details" onClick={(e) => { e.stopPropagation(); setOpen(isOpen ? null : id); }} className="rounded p-0.5"><ChevronRight className={cn("size-3.5 text-fg-3 transition-transform", isOpen && "rotate-90")} /></button></td>
                        <td className="num px-3 py-2 text-fg-2" title={fmtFull(a.changed_at)}>{fmtDateTime(a.changed_at)}</td>
                        <td className="px-3 py-2"><Badge>{a.resource}</Badge></td>
                        <td className="max-w-[220px] truncate px-3 py-2 font-mono text-xs" title={a.target}>{a.target}</td>
                        <td className="px-3 py-2 text-xs">{a.actor}</td>
                        <td className="max-w-[320px] truncate px-3 py-2 text-fg-2">{a.reason}</td>
                        <td className="num px-3 py-2 text-end">v{a.version}</td>
                      </tr>
                      {isOpen ? (
                        <tr className="border-b border-line/60 bg-bg-0">
                          <td colSpan={7} className="px-4 py-3"><Diff before={a.previous} after={a.configuration} /></td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        <Pager offset={offset} limit={LIMIT} count={items.length} more={audit.data?.more ?? false} loading={audit.isFetching} onChange={(o) => setParams((p) => { const n = new URLSearchParams(p); if (o) n.set("offset", String(o)); else n.delete("offset"); return n; })} />
      </Panel>
    </Page>
  );
}

function Diff({ before, after }: { before: Record<string, unknown> | null; after: Record<string, unknown> }) {
  const keys = [...new Set([...Object.keys(before ?? {}), ...Object.keys(after)])].filter((k) => k !== "snapshot").sort();
  const show = (v: unknown) => (v === undefined ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v));
  return (
    <table className="w-full max-w-4xl text-xs">
      <thead><tr className="text-fg-3"><th className="w-48 py-1 text-start font-[550]">Field</th><th className="py-1 text-start font-[550]">Previous</th><th className="py-1 text-start font-[550]">New</th></tr></thead>
      <tbody>
        {keys.map((k) => {
          const b = show(before?.[k]);
          const a = show(after[k]);
          const changed = b !== a;
          return (
            <tr key={k} className="border-t border-line/60 align-top">
              <td className="py-1 font-mono text-fg-2">{k}</td>
              <td className={cn("max-w-md break-all py-1 pe-3 font-mono", changed ? "text-danger/80 line-through decoration-danger/40" : "text-fg-3")}>{b}</td>
              <td className={cn("max-w-md break-all py-1 font-mono", changed ? "text-fg-1" : "text-fg-3")}>{a}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
