import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ColumnDef, SortingState } from "@tanstack/react-table";
import { Bookmark, BookmarkPlus, Download, Search, Trash2, X } from "lucide-react";
import { useMemo, useState } from "react";
import { useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { keys, useOrg, useRequestSearch, useViews } from "@/api/queries";
import type { RequestQuery, RequestRow, ReservationState } from "@/api/types";
import { ColumnPicker, CursorPager, DataTable } from "@/design/DataTable";
import { IdChip, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from "@/design/overlay";
import { Button, Input } from "@/design/primitives";
import { Badge, StateBadge } from "@/design/status";
import { ErrorState } from "@/design/states";
import { nanoOrZero } from "@/lib/money";
import { fmtDateTime, fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { RequestSheet } from "./RequestDetail";

const STATES = ["HELD", "DENIED", "SETTLED_EXACT", "PARTIAL", "RELEASED", "UNCERTAIN", "PROVISIONAL", "SETTLED_RESOLVED"] as const;
type Field = "text" | "state" | "provider" | "model" | "project" | "customer" | "agent" | "day" | "hour";
const FIELDS: { value: Field; label: string; placeholder: string }[] = [
  { value: "text", label: "Any field", placeholder: "Search IDs, models, tags…" },
  { value: "state", label: "State", placeholder: "" },
  { value: "provider", label: "Provider", placeholder: "openai" },
  { value: "model", label: "Model", placeholder: "gpt-4.1-mini" },
  { value: "project", label: "Project tag", placeholder: "AI Tutor" },
  { value: "customer", label: "Customer tag", placeholder: "acme-edu" },
  { value: "agent", label: "Agent tag", placeholder: "tutor-v2" },
  { value: "day", label: "Created on (UTC day)", placeholder: "2026-12-20" },
  { value: "hour", label: "Created in (UTC hour)", placeholder: "2026-12-20T14" },
];
const SORTS = { created: "created_at", charged: "charged_nano", bound: "bound_nano", provider: "provider", model: "model_requested", state: "state" } as const;
type SortColumn = keyof typeof SORTS;
const LIMIT = 50;

/** A held request has no outcome yet, so its zero counter is not a confirmed $0.00. */
function Charged({ row, className }: { row: RequestRow; className?: string }) {
  if (row.state === "HELD" && nanoOrZero(row.charged_nano) === 0n) return <span className="text-xs text-fg-3">pending</span>;
  return <Money nano={nanoOrZero(row.charged_nano)} className={className} />;
}

/** Legacy helper retained for external saved links and regression tests. */
export function compileSearch(field: Field, value: string): string {
  const v = value.trim();
  if (!v) return "";
  const esc = JSON.stringify(v).slice(1, -1);
  switch (field) {
    case "text": return v;
    case "state": return `"state": "${esc}"`;
    case "provider": return `"provider": "${esc}"`;
    case "model": return `"model_requested": "${esc}"`;
    case "project": return `"project": "${esc}"`;
    case "customer": return `"customer": "${esc}"`;
    case "agent": return `"agent": "${esc}"`;
    case "day":
    case "hour": return `"created_at": "${esc}`;
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function fromUrl(params: URLSearchParams): { field: Field; value: string } {
  const state = params.get("state");
  if (state) return { field: "state", value: state };
  for (const f of ["provider", "model", "project", "customer", "agent", "day", "hour"] as const) {
    const value = params.get(f);
    if (value) return { field: f, value };
  }
  return { field: "text", value: params.get("q") ?? "" };
}

export function buildQuery(params: URLSearchParams): RequestQuery {
  const sortParam = params.get("sort") as (typeof SORTS)[SortColumn] | null;
  const sort = sortParam && Object.values(SORTS).includes(sortParam) ? sortParam : "created_at";
  const query: RequestQuery = {
    limit: LIMIT,
    order: params.get("order") === "asc" ? "asc" : "desc",
  };
  if (params.has("offset")) query.offset = Number(params.get("offset")) || 0;
  if (params.has("sort")) query.sort = sort;
  if (params.has("cursor")) query.cursor = params.get("cursor")!;
  if (params.get("q")) query.q = params.get("q")!;
  if (params.has("state")) query.state = params.getAll("state") as ReservationState[];
  for (const key of ["provider", "model", "project", "customer", "agent", "feature", "credential"] as const) {
    const value = params.get(key);
    if (value) query[key] = value;
  }
  if (params.get("from")) query.from = params.get("from")!;
  if (params.get("to")) query.to = params.get("to")!;
  const day = params.get("day");
  const hour = params.get("hour");
  if (day || hour) {
    const start = Date.parse(day ? `${day}T00:00:00Z` : `${hour}:00:00Z`);
    if (Number.isFinite(start)) {
      query.from = new Date(start).toISOString();
      query.to = new Date(start + (day ? 86_400_000 : 3_600_000)).toISOString();
    }
  }
  return query;
}

export function RequestsPage() {
  const [params, setParams] = useSearchParams();
  const initial = fromUrl(params);
  const [field, setField] = useState<Field>(initial.field);
  const [draft, setDraft] = useState(initial.value);
  const [cursorHistory, setCursorHistory] = useState<string[]>([]);
  const [exporting, setExporting] = useState(false);
  const api = useApi();
  const org = useOrg();
  const queryClient = useQueryClient();
  const id = params.get("id");
  const searchQuery = buildQuery(params);
  // The explorer lists live requests only (ADR-0024); an archived request is still found by its id.
  const archivedLookup = UUID.test(params.get("q") ?? "") ? params.get("q")! : null;
  const rows = useRequestSearch(searchQuery);
  const visibility = useUi((s) => s.requestColumns);
  const setVisibility = useUi((s) => s.setRequestColumns);
  const savedViews = useViews("requests");
  const invalidateViews = () => queryClient.invalidateQueries({ queryKey: keys.views(org, "requests") });
  const saveView = useMutation({
    mutationFn: ({ id: viewId, name }: { id: string; name: string }) => {
      const query = Object.fromEntries([...params].filter(([key]) => !["id", "cursor", "offset"].includes(key)));
      return api.saveView(viewId, { name, page: "requests", query, version: 0 });
    },
    onSuccess: () => { void invalidateViews(); toast.success("View saved to this organization"); },
    onError: (error) => toast.error(error.message),
  });
  const deleteView = useMutation({
    mutationFn: ({ id: viewId, version }: { id: string; version: number }) => api.deleteView(viewId, version),
    onSuccess: () => { void invalidateViews(); toast.success("View deleted"); },
    onError: (error) => toast.error(error.message),
  });

  const resetCursor = () => setCursorHistory([]);
  const apply = (nextField: Field, nextValue: string) => {
    resetCursor();
    setParams((previous) => {
      const next = new URLSearchParams(previous);
      for (const key of ["cursor", "offset", "day", "hour"]) next.delete(key);
      const key = nextField === "text" ? "q" : nextField;
      if (nextValue.trim()) next.set(key, nextValue.trim());
      else next.delete(key);
      return next;
    });
  };
  const open = (rid: string | null) => setParams((previous) => {
    const next = new URLSearchParams(previous);
    if (rid) next.set("id", rid); else next.delete("id");
    return next;
  });
  const removeFilter = (key: string) => {
    resetCursor();
    setParams((previous) => {
      const next = new URLSearchParams(previous);
      next.delete(key); if (key === "from") next.delete("to"); next.delete("cursor"); next.delete("offset");
      return next;
    });
  };

  const columns = useMemo<ColumnDef<RequestRow, unknown>[]>(() => [
    { id: "created", header: "Created (UTC)", accessorFn: (r) => r.created_at, size: 150, cell: ({ row }) => <time dateTime={row.original.created_at} title={`${fmtFull(row.original.created_at)} · ${relative(row.original.created_at)}`} className="num text-fg-2">{fmtDateTime(row.original.created_at)}</time> },
    { id: "state", header: "State", accessorFn: (r) => r.state, size: 140, cell: ({ row }) => <StateBadge state={row.original.state} /> },
    { id: "provider", header: "Provider", accessorFn: (r) => r.provider, size: 90 },
    { id: "model", header: "Model", accessorFn: (r) => r.model_requested, size: 170, cell: ({ row }) => <span className="font-mono text-[12px]">{row.original.model_requested}</span> },
    { id: "project", header: "Project", accessorFn: (r) => r.tags.project ?? "", size: 120, enableSorting: false, cell: ({ getValue }) => (getValue() as string) || <span className="text-fg-4">—</span> },
    { id: "customer", header: "Customer", accessorFn: (r) => r.tags.customer ?? "", size: 120, enableSorting: false, cell: ({ getValue }) => (getValue() as string) || <span className="text-fg-4">—</span> },
    { id: "bound", header: "Bound", accessorFn: (r) => nanoOrZero(r.bound_nano), size: 96, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.bound_nano)} className="text-fg-3" /> },
    { id: "charged", header: "Charged", accessorFn: (r) => nanoOrZero(r.charged_nano), size: 100, meta: { align: "right" }, cell: ({ row }) => <Charged row={row.original} className="font-[520]" /> },
    { id: "uncertain", header: "Uncertain", accessorFn: (r) => nanoOrZero(r.uncertain_nano), size: 96, enableSorting: false, meta: { align: "right" }, cell: ({ row }) => (nanoOrZero(row.original.uncertain_nano) ? <Money nano={nanoOrZero(row.original.uncertain_nano)} className="text-uncertain" /> : <span className="text-fg-4">—</span>) },
    { id: "provisional", header: "Provisional", accessorFn: (r) => nanoOrZero(r.provisional_nano), size: 96, enableSorting: false, meta: { align: "right" }, cell: ({ row }) => (nanoOrZero(row.original.provisional_nano) ? <Money nano={nanoOrZero(row.original.provisional_nano)} className="text-provisional" /> : <span className="text-fg-4">—</span>) },
    { id: "flags", header: "Flags", accessorFn: (r) => r.flags.join(","), size: 120, enableSorting: false, cell: ({ row }) => <span className="flex gap-1">{row.original.flags.map((f) => <Badge key={f}>{f}</Badge>)}{row.original.overdraft_nano !== "0" ? <Badge tone="warn">overrun</Badge> : null}</span> },
    { id: "durability", header: "Durability", accessorFn: (r) => r.durability_mode ?? "", size: 90, enableSorting: false },
    { id: "id", header: "Reservation", accessorFn: (r) => r.reservation_id, size: 160, enableSorting: false, cell: ({ row }) => <IdChip id={row.original.reservation_id} /> },
  ], []);
  const items = rows.data?.items ?? [];
  const sorting: SortingState = [{ id: Object.entries(SORTS).find(([, value]) => value === searchQuery.sort)?.[0] ?? "created", desc: searchQuery.order !== "asc" }];
  const filterChips = [...params.keys()].filter((key, index, all) => all.indexOf(key) === index && !["id", "cursor", "offset", "sort", "order", "from", "to"].includes(key));
  const timeRange = params.get("from") && params.get("to") ? { from: params.get("from")!, to: params.get("to")! } : null;

  const changeSorting = (next: SortingState) => {
    const selected = next[0];
    resetCursor();
    setParams((previous) => {
      const updated = new URLSearchParams(previous);
      updated.delete("cursor"); updated.delete("offset");
      const backendSort = selected?.id && selected.id in SORTS ? SORTS[selected.id as SortColumn] : "created_at";
      updated.set("sort", backendSort);
      updated.set("order", selected?.desc === false ? "asc" : "desc");
      return updated;
    });
  };
  const exportRows = async () => {
    if (exporting) return;
    setExporting(true);
    try {
      const blob = await api.exportRequests({ ...searchQuery, cursor: undefined });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url; anchor.download = "usagegate-requests.csv"; anchor.click();
      URL.revokeObjectURL(url);
      toast.success("Filtered request export downloaded");
    } catch (error) { toast.error((error as Error).message); }
    finally { setExporting(false); }
  };

  return (
    <Page wide>
      <PageHeader title="Requests" description="Every admission decision. Metadata only: prompts and completions are never stored." actions={
        <>
          <Button size="sm" variant="outline" loading={exporting} icon={<Download className="size-3.5" />} onClick={() => void exportRows()}>Export CSV</Button>
          <Menu>
            <MenuTrigger asChild><Button size="sm" variant="outline" icon={<Bookmark className="size-3.5" />}>Views</Button></MenuTrigger>
            <MenuContent className="w-72">
              <MenuLabel>Saved views · organization server</MenuLabel>
              {savedViews.isPending ? <div className="px-2 py-1.5 text-xs text-fg-3">Loading views…</div> : null}
              {savedViews.isError ? <div className="px-2 py-1.5 text-xs text-danger">{savedViews.error.message}</div> : null}
              {savedViews.data?.length === 0 ? <div className="px-2 py-1.5 text-xs text-fg-3">No saved views yet.</div> : null}
              {savedViews.data?.map((view) => (
                <MenuItem key={view.view_id} onSelect={() => { resetCursor(); setParams(new URLSearchParams(view.query)); }} shortcut={<button type="button" aria-label={`Delete view ${view.name}`} disabled={deleteView.isPending} onClick={(event) => { event.stopPropagation(); deleteView.mutate({ id: view.view_id, version: view.version }); }}><Trash2 className="size-3" /></button>}>{view.name}</MenuItem>
              ))}
              <MenuSeparator />
              <MenuItem icon={<BookmarkPlus />} disabled={saveView.isPending} onSelect={() => { const name = window.prompt("Name this view", "Request investigation"); if (name?.trim()) saveView.mutate({ id: crypto.randomUUID(), name: name.trim() }); }}>Save current filters…</MenuItem>
            </MenuContent>
          </Menu>
          <ColumnPicker columns={columns} visibility={visibility} onChange={setVisibility} />
        </>
      } />
      <Panel bodyClassName="flex min-w-0 flex-col">
        <form className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2.5" onSubmit={(event) => { event.preventDefault(); apply(field, draft); }} role="search">
          <label className="sr-only" htmlFor="req-field">Search field</label>
          <select id="req-field" value={field} onChange={(event) => { const next = event.target.value as Field; setField(next); if (next === "state") { setDraft("DENIED"); apply(next, "DENIED"); } }} className="h-8 rounded-md border border-line bg-inset px-2 text-sm text-fg-1">
            {FIELDS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
          </select>
          {field === "state" ? (
            <select aria-label="State filter" value={draft} onChange={(event) => { setDraft(event.target.value); apply("state", event.target.value); }} className="h-8 rounded-md border border-line bg-inset px-2 text-sm text-fg-1">{STATES.map((state) => <option key={state} value={state}>{state}</option>)}</select>
          ) : <Input aria-label="Search value" className="w-72 max-w-full" leading={<Search className="size-3.5" />} value={draft} onChange={(event) => setDraft(event.target.value)} placeholder={FIELDS.find((item) => item.value === field)?.placeholder} />}
          {field !== "state" ? <Button size="sm" type="submit">Add filter</Button> : null}
          {filterChips.length || timeRange ? <Button size="sm" type="button" variant="ghost" icon={<X className="size-3.5" />} onClick={() => { setDraft(""); setField("text"); resetCursor(); setParams((previous) => { const next = new URLSearchParams(); if (previous.get("id")) next.set("id", previous.get("id")!); return next; }); }}>Clear all</Button> : null}
          <span className="ms-auto text-[11px] text-fg-4">Server filters & sorting · <kbd className="font-mono">j</kbd>/<kbd className="font-mono">k</kbd> to move</span>
        </form>
        {filterChips.length || timeRange ? <div className="flex flex-wrap items-center gap-1.5 border-b border-line bg-bg-2 px-3 py-2" aria-label="Active filters">
          {filterChips.map((key) => <button key={key} type="button" onClick={() => removeFilter(key)} className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-bg-1 px-2 text-[11px] text-fg-2 hover:border-line-strong hover:text-fg-1" aria-label={`Remove ${key} criterion`}><span className="text-fg-3">{key}</span><span className="max-w-40 truncate font-[550]">{params.get(key)}</span><X className="size-3" /></button>)}
          {timeRange ? <button type="button" onClick={() => removeFilter("from")} className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-bg-1 px-2 text-[11px] text-fg-2"><span>UTC range</span><span className="num">{timeRange.from.slice(0, 10)} → {timeRange.to.slice(0, 10)}</span><X className="size-3" /></button> : null}
        </div> : null}
        {rows.isError ? <ErrorState error={rows.error} retry={() => void rows.refetch()} /> : <DataTable
          label="Requests" data={items} columns={columns} loading={rows.isPending} rowId={(row) => row.reservation_id} activeId={id} onRowClick={(row) => open(row.reservation_id)}
          columnVisibility={visibility} onColumnVisibilityChange={setVisibility} dense sorting={sorting} onSortingChange={changeSorting} manualSorting
          empty={archivedLookup ? <span>No live request matches. Retention may have archived it. <Button size="xs" variant="outline" onClick={() => open(archivedLookup)}>Open request {archivedLookup.slice(0, 8)} by id</Button></span> : filterChips.length || timeRange ? "No requests match these filters." : "No requests recorded yet."}
          mobileRow={(row) => <div className="flex items-start justify-between gap-3"><div className="min-w-0"><div className="truncate font-mono text-[12.5px]">{row.model_requested}</div><div className="text-[11px] text-fg-3">{fmtDateTime(row.created_at)} · {row.provider}{row.tags.project ? ` · ${row.tags.project}` : ""}</div></div><div className="text-end"><Charged row={row} className="text-sm" /><div className="mt-0.5"><StateBadge state={row.state} /></div></div></div>}
        />}
        <CursorPager offset={cursorHistory.length * LIMIT} count={items.length} nextCursor={rows.data?.next_cursor} loading={rows.isFetching} canPrevious={cursorHistory.length > 0} onPrevious={() => {
          const history = [...cursorHistory]; const target = history.pop() ?? ""; setCursorHistory(history);
          setParams((previous) => { const next = new URLSearchParams(previous); if (target) next.set("cursor", target); else next.delete("cursor"); return next; });
        }} onNext={() => {
          const cursor = rows.data?.next_cursor; if (!cursor) return;
          setCursorHistory((history) => [...history, params.get("cursor") ?? ""]);
          setParams((previous) => { const next = new URLSearchParams(previous); next.set("cursor", cursor); return next; });
        }} />
      </Panel>
      <RequestSheet id={id} onClose={() => open(null)} />
    </Page>
  );
}
