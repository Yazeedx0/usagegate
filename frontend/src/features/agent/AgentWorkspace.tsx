import { Maximize2, MessageSquarePlus, Trash2, FlaskConical, FilePlus2 } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router";
import { useApi } from "@/api/context";
import { period, useSpending } from "@/api/queries";
import type { Report } from "@/api/types";
import { Money } from "@/design/data";
import { Modal } from "@/design/overlay";
import { Button, IconButton, Segmented } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatTenthsPercent, formatUsd, nanoOrZero } from "@/lib/money";
import { DAY, fmtFull, relative, type TimeRange } from "@/lib/time";
import { useUi } from "@/state/ui";
import { SpendChart } from "../shared/SpendChart";
import { useSpendSeries } from "../shared/series";
import { ProposalBuilder } from "./Approval";
import { Composer, Suggestions, TurnView } from "./Conversation";
import { useAgentStore, type TurnState } from "./store";
import { resolveAgentPeriod, useInvestigation } from "./useInvestigation";

export function AgentWorkspace() {
  const api = useApi();
  const threads = useAgentStore((s) => s.threads);
  const activeId = useAgentStore((s) => s.activeId);
  const setActive = useAgentStore((s) => s.setActive);
  const newThread = useAgentStore((s) => s.newThread);
  const deleteThread = useAgentStore((s) => s.deleteThread);
  const selectedTurnId = useAgentStore((s) => s.selectedTurn);
  const selectTurn = useAgentStore((s) => s.selectTurn);
  const [proposalOpen, setProposalOpen] = useState(false);
  const thread = threads.find((t) => t.id === activeId) ?? null;
  const { ask, stop, retry } = useInvestigation(thread?.id ?? null);
  const last = thread?.turns[thread.turns.length - 1];
  const busy = last?.status === "streaming";
  const selected = thread?.turns.find((t) => t.id === selectedTurnId) ?? last ?? null;
  const scroller = useRef<HTMLDivElement>(null);
  const setAgentOpen = useUi((s) => s.setAgentOpen);

  useEffect(() => setAgentOpen(false), [setAgentOpen]);
  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [thread?.turns.length, last?.steps.length, last?.status]);

  const submit = (q: string) => {
    const { range, agentContext } = useUi.getState();
    const id = ask(q, resolveAgentPeriod(q, range, agentContext), agentContext.filter((c) => c.kind !== "range").map((c) => c.label));
    if (!thread) setActive(id);
  };

  return (
    <div className="flex h-[calc(100dvh-3rem)] min-h-0">
      <aside className="hidden w-56 shrink-0 flex-col border-e border-line bg-bg-0 xl:flex" aria-label="Investigations">
        <div className="flex items-center justify-between px-3 py-3">
          <span className="eyebrow">Investigations</span>
          <IconButton label="New investigation" size="xs" onClick={() => newThread()}><MessageSquarePlus className="size-3.5" /></IconButton>
        </div>
        <ul className="min-h-0 flex-1 overflow-y-auto px-2">
          {threads.length === 0 ? <li className="px-2 py-2 text-xs text-fg-3">No investigations in this session yet.</li> : null}
          {threads.map((t) => (
            <li key={t.id} className="group flex items-center">
              <button type="button" onClick={() => setActive(t.id)} className={cn("min-w-0 flex-1 rounded-md px-2 py-1.5 text-start", t.id === activeId ? "bg-bg-3 text-fg-1" : "text-fg-2 hover:bg-bg-2")}>
                <span className="block truncate text-[13px]" dir="auto">{t.title}</span>
                <span className="block text-[10.5px] text-fg-4">{t.turns.length} question{t.turns.length === 1 ? "" : "s"} · {relative(t.updatedAt)}</span>
              </button>
              <IconButton label="Delete investigation" size="xs" className="opacity-0 group-hover:opacity-100" onClick={() => deleteThread(t.id)}><Trash2 className="size-3" /></IconButton>
            </li>
          ))}
        </ul>
        <p className="border-t border-line px-3 py-2 text-[10.5px] text-fg-3">Held in memory for this browser session only.</p>
      </aside>

      <section className="flex min-w-0 flex-1 flex-col border-e border-line lg:max-w-[560px]" aria-label="Conversation">
        <div className="flex min-h-11 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-1.5">
          <h1 className="min-w-0 truncate text-sm font-[600]" dir="auto">{thread?.title ?? "New investigation"}</h1>
          <div className="flex items-center gap-1.5">
            {api.mode === "demo" ? <Badge tone="provisional" icon={<FlaskConical />}>Simulated agent</Badge> : null}
            <Button size="xs" variant="outline" icon={<FilePlus2 className="size-3.5" />} onClick={() => setProposalOpen(true)}>Prepare proposal</Button>
            <Button size="xs" variant="ghost" icon={<MessageSquarePlus className="size-3.5" />} onClick={() => newThread()}>New</Button>
          </div>
        </div>
        <div ref={scroller} className="min-h-0 flex-1 space-y-7 overflow-y-auto px-4 py-5">
          {!thread || thread.turns.length === 0 ? (
            <div>
              <h2 className="text-lg font-[620] tracking-[-0.02em]">What would you like to investigate?</h2>
              <p className="mt-1 max-w-md text-[13px] text-fg-3">The agent plans a bounded set of read-only tool calls against your financial data, then explains what they show. It can suggest budget changes; only you can approve them.</p>
              <div className="mt-5"><Suggestions onPick={submit} lang="all" /></div>
            </div>
          ) : (
            thread.turns.map((t) => (
              <TurnView key={t.id} turn={t} onStop={() => stop(t)} onRetry={() => retry(t)} onSelect={() => selectTurn(t.id)} selected={selected?.id === t.id} expandResults={false} />
            ))
          )}
        </div>
        <Composer onSubmit={submit} busy={busy} onStop={() => last && stop(last)} autoFocus />
      </section>
      {proposalOpen ? (
        <Modal open onOpenChange={(o) => !o && setProposalOpen(false)} title="Prepare a management proposal" description="Structured actions use the same server proposal and approval endpoints as agent suggestions. Nothing changes until you approve." width="max-w-xl">
          <ProposalBuilder target={null} kind="budget_change" />
        </Modal>
      ) : null}

      <section className="hidden min-w-0 flex-1 flex-col bg-bg-0 lg:flex" aria-label="Evidence">
        {selected ? <EvidencePane turn={selected} /> : (
          <EmptyState className="m-auto" title="Evidence appears here">Charts, tables and links behind each answer. Select an answer to inspect its evidence.</EmptyState>
        )}
      </section>
    </div>
  );
}

function EvidencePane({ turn }: { turn: TurnState }) {
  const start = Date.parse(turn.period.start);
  const end = Date.parse(turn.period.end);
  const span = end - start;
  const contextRange: TimeRange = { preset: "custom", start: new Date(start - Math.max(span, 13 * DAY)).toISOString(), end: turn.period.end };
  const g = span <= 2 * DAY && span < DAY * 2 ? (span <= DAY ? "day" : "hour") : "day";
  const filters = { node: turn.period.node ?? undefined, provider: turn.period.provider ?? undefined, model: turn.period.model ?? undefined };
  const series = useSpendSeries(contextRange, g, "none", filters, false);
  const highlight = series.buckets.findIndex((b) => b >= start);
  const [expanded, setExpanded] = useState<string | null>(null);
  const t = turn;
  const artifacts = [
    { id: "trend", title: "Spending trend", subtitle: `Daily confirmed spend, ${fmtFull(t.period.start).slice(0, 12)} highlighted`, body: (h: number) => series.error ? <ErrorState error={series.error} compact /> : <SpendChart data={series} granularity={g} height={h} selected={highlight >= 0 ? highlight : null} showZoom={false} /> },
    { id: "contributors", title: "Contributors to the change", subtitle: "This period versus the previous period of equal length", body: () => <Contributors turn={turn} /> },
  ];
  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-4">
      <div className="mb-3 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="eyebrow">Evidence</div>
          <h2 className="mt-0.5 truncate text-[15px] font-[600]" dir="auto">{turn.question}</h2>
          <p className="text-xs text-fg-3">{turn.periodLabel} · {fmtFull(turn.period.start)} → {fmtFull(turn.period.end)}</p>
        </div>
        <Button asChild size="sm" variant="outline"><Link to={`/requests?from=${turn.period.start}&to=${turn.period.end}`}>Underlying requests</Link></Button>
      </div>
      <div className="grid gap-3">
        {artifacts.map((a) => (
          <div key={a.id} className="rounded-lg border border-line bg-bg-1">
            <div className="flex items-center justify-between border-b border-line px-3 py-2">
              <div><div className="text-[13px] font-[600]">{a.title}</div><div className="text-[11px] text-fg-3">{a.subtitle}</div></div>
              <IconButton label={`Expand ${a.title}`} size="xs" onClick={() => setExpanded(a.id)}><Maximize2 className="size-3.5" /></IconButton>
            </div>
            <div className="p-3">{a.body(220)}</div>
          </div>
        ))}
        <p className="text-[10.5px] text-fg-4">The trend and contributor comparisons are computed by the console from /v1/analytics/spending for the same period and filters as the agent's tools.</p>
      </div>
      {artifacts.map((a) => (
        <Modal key={a.id} open={expanded === a.id} onOpenChange={(o) => setExpanded(o ? a.id : null)} title={a.title} description={a.subtitle} width="max-w-5xl">
          {a.body(460)}
        </Modal>
      ))}
    </div>
  );
}

function Contributors({ turn }: { turn: TurnState }) {
  const [dim, setDim] = useState<"model" | "project" | "customer" | "provider">("model");
  const start = Date.parse(turn.period.start);
  const end = Date.parse(turn.period.end);
  const prevRange = { start: new Date(2 * start - end).toISOString(), end: turn.period.start };
  const base = { node: turn.period.node, provider: turn.period.provider, model: turn.period.model, tag: turn.period.tag, value: turn.period.value };
  const cur = useSpending(period({ start: turn.period.start, end: turn.period.end }, { ...base, group: dim, limit: 100 }));
  const prev = useSpending(period(prevRange, { ...base, group: dim, limit: 100 }));
  const rows = useMemo(() => diffRows(cur.data, prev.data), [cur.data, prev.data]);
  const totalDiff = rows.reduce((s, r) => s + r.diff, 0n);
  const maxAbs = rows.reduce((m, r) => (abs(r.diff) > m ? abs(r.diff) : m), 1n);
  return (
    <div>
      <div className="mb-2 flex items-center justify-between">
        <Segmented size="xs" label="Dimension" value={dim} onChange={setDim} options={[{ value: "model", label: "Model" }, { value: "project", label: "Project" }, { value: "customer", label: "Customer" }, { value: "provider", label: "Provider" }]} />
        <span className="text-xs text-fg-3">Net change <span className={cn("num", totalDiff > 0n ? "text-warn" : "text-ok")}>{formatUsd(totalDiff, { signed: true })}</span></span>
      </div>
      {cur.error ? <ErrorState error={cur.error} compact /> : (
        <table className="w-full table-fixed text-xs">
          <thead><tr className="text-fg-3"><th className="w-[34%] py-1 text-start font-[500]">{dim}</th><th className="w-[16%] py-1 text-end font-[500]">Previous</th><th className="w-[16%] py-1 text-end font-[500]">This period</th><th className="py-1 ps-3 text-start font-[500]">Change</th></tr></thead>
          <tbody>
            {rows.slice(0, 8).map((r) => (
              <tr key={r.label} className="border-t border-line/70">
                <td className="max-w-0 truncate py-1.5 pe-2 font-mono text-fg-1">{r.label}</td>
                <td className="py-1.5 text-end text-fg-3"><Money nano={r.prev} /></td>
                <td className="py-1.5 text-end"><Money nano={r.cur} /></td>
                <td className="py-1.5 ps-3">
                  <div className="flex items-center gap-2">
                    <div className="relative h-2 flex-1 rounded-sm bg-bg-3">
                      <div className={cn("absolute inset-y-0 rounded-sm", r.diff >= 0n ? "left-1/2 bg-warn/75" : "right-1/2 bg-ok/75")} style={{ width: `${Number((abs(r.diff) * 500n) / maxAbs) / 10}%` }} />
                      <div className="absolute inset-y-[-2px] left-1/2 w-px bg-line-strong" />
                    </div>
                    <span className={cn("num w-20 text-end", r.diff > 0n ? "text-warn" : r.diff < 0n ? "text-ok" : "text-fg-3")}>{formatUsd(r.diff, { signed: true, compact: abs(r.diff) >= 1000n * 10n ** 9n })}</span>
                    <span className="num w-12 text-end text-fg-3">{r.prev === 0n ? "new" : formatTenthsPercent(changeTenthsPercent(r.cur, r.prev))}</span>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

const abs = (v: bigint) => (v < 0n ? -v : v);
function diffRows(cur?: Report, prev?: Report) {
  const map = new Map<string, { cur: bigint; prev: bigint }>();
  for (const p of cur?.points ?? []) map.set(p.label ?? "(unattributed)", { cur: nanoOrZero(p.confirmed_nano), prev: 0n });
  for (const p of prev?.points ?? []) {
    const k = p.label ?? "(unattributed)";
    map.set(k, { cur: map.get(k)?.cur ?? 0n, prev: nanoOrZero(p.confirmed_nano) });
  }
  return [...map.entries()].map(([label, v]) => ({ label, ...v, diff: v.cur - v.prev })).sort((a, b) => (abs(b.diff) > abs(a.diff) ? 1 : -1));
}
