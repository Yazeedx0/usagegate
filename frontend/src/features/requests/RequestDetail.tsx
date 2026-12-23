import { Archive, ArrowRight, Check, Sparkles, X } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router";
import { useApi } from "@/api/context";
import { useFinancialMutation, useRequestDetail, useRecords } from "@/api/queries";
import type { AttemptRow, JournalRow, PostingRow, RequestDetail as Detail, TransitionRow } from "@/api/types";
import { IdChip, KeyValue, Money } from "@/design/data";
import { Sheet } from "@/design/overlay";
import { Button, Field, Input, Skeleton } from "@/design/primitives";
import { Badge, EvidenceBadge, StateBadge } from "@/design/status";
import { ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { formatUsd, nano, nanoOrZero, parseUsdInput, sum } from "@/lib/money";
import { fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { useBudgetNodes } from "../shared/filters";
import { ReasonDialog } from "../shared/ReasonDialog";
import { useSession } from "@/auth/session";
import { toast } from "sonner";
import { safeScope } from "../shared/budget";

export function RequestSheet({ id, onClose }: { id: string | null; onClose: () => void }) {
  const q = useRequestDetail(id);
  const askAgent = useUi((s) => s.askAgent);
  const r = q.data?.request;
  return (
    <Sheet
      open={Boolean(id)}
      onOpenChange={(o) => !o && onClose()}
      title={r ? <span className="flex items-center gap-2">{r.model_requested}<StateBadge state={r.state} /></span> : "Request"}
      subtitle={id ? <IdChip id={id} short={false} /> : null}
      actions={
        r ? (
          <Button size="sm" variant="outline" icon={<Sparkles className="size-3.5 text-accent" />} onClick={() => askAgent(`Explain the cost of request ${r.reservation_id.slice(0, 8)} (${r.model_requested}, ${r.state}).`, [{ id: `req-${r.reservation_id}`, kind: "request", label: `Request ${r.reservation_id.slice(0, 8)}`, filter: { provider: r.provider, model: r.model_requested, start: r.created_at, end: new Date(Date.parse(r.created_at) + 3_600_000).toISOString() } }])}>
            Ask agent
          </Button>
        ) : null
      }
    >
      {q.isPending ? (
        <div className="space-y-3 p-5">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-16" />)}</div>
      ) : q.isError ? (
        <ErrorState error={q.error} retry={() => void q.refetch()} />
      ) : q.data ? (
        <DetailBody d={q.data} />
      ) : null}
    </Sheet>
  );
}

function DetailBody({ d }: { d: Detail }) {
  const r = d.request;
  const { byId } = useBudgetNodes();
  const { isAdmin } = useSession();
  const estimatesQ = useRecords("estimates", { q: r.reservation_id, limit: 20 });
  const estimates = (estimatesQ.data?.items ?? []).filter((e) => e.reservation_id === r.reservation_id);
  const [recording, setRecording] = useState(false);
  const charged = nanoOrZero(r.charged_nano);
  const bound = nanoOrZero(r.bound_nano);
  return (
    <div className="space-y-6 p-5">
      {d.archived_at ? (
        <p role="note" data-testid="archived-banner" className="flex items-start gap-2 rounded-md border border-info/30 bg-info-soft px-3 py-2 text-xs text-info">
          <Archive className="mt-0.5 size-3.5 shrink-0" />
          <span>Archived {fmtFull(d.archived_at)}. Retention moved this request's detail out of the live tables. Its identity, amounts and ledger entries are unchanged, and new evidence brings it back.</span>
        </p>
      ) : null}
      <section className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border border-line bg-line sm:grid-cols-4">
        {[
          ["Reserved bound", <Money nano={bound} />, r.bound_quality],
          ["Charged", <Money nano={charged} />, charged > bound ? "exceeds bound" : null],
          ["Uncertain", <Money nano={nano(r.uncertain_nano)} />, null],
          ["Provisional", <Money nano={nano(r.provisional_nano)} />, nanoOrZero(r.written_off_nano) > 0n ? `${formatUsd(nano(r.written_off_nano))} written off` : null],
        ].map(([label, v, sub], i) => (
          <div key={i} className="bg-bg-1 px-3 py-2.5">
            <div className="text-[11px] text-fg-3">{label}</div>
            <div className="mt-0.5 text-[15px] font-[560]">{v}</div>
            {sub ? <div className={cn("text-[10.5px]", sub === "exceeds bound" ? "text-warn" : "text-fg-4")}>{sub}</div> : null}
          </div>
        ))}
      </section>
      {nanoOrZero(r.overdraft_nano) > 0n ? (
        <p className="rounded-md border border-warn/30 bg-warn-soft px-3 py-2 text-xs text-warn">Actual cost exceeded the reservation by <Money nano={nano(r.overdraft_nano)} />. The overrun was charged to the budget and recorded, not hidden.</p>
      ) : null}
      {r.state === "DENIED" ? (
        <p className="rounded-md border border-danger/30 bg-danger-soft px-3 py-2 text-xs text-danger">
          Denied before dispatch{r.denied_node ? <> by budget <b>{byId.get(r.denied_node)?.name ?? r.denied_node.slice(0, 8)}</b></> : null}{r.denied_reason ? `: ${r.denied_reason}` : ""}. No provider call was made, so nothing is billable.
        </p>
      ) : null}

      <KeyValue
        cols={2}
        items={[
          ["Provider · API", <span className="font-mono">{r.provider} · {r.api}</span>],
          ["Model", <span className="font-mono">{r.model_requested}</span>],
          ["Created", fmtFull(r.created_at)],
          ["Terminal", r.terminal_at ? fmtFull(r.terminal_at) : <span className="text-fg-3">not terminal</span>],
          ["Logical call", <IdChip id={r.logical_call_id} />],
          ["Durability", <span className="font-mono">{r.durability_mode ?? "—"}</span>],
          ["Tags", Object.keys(r.tags).length ? <span className="flex flex-wrap gap-1">{Object.entries(r.tags).map(([k, v]) => <Badge key={k}>{k}={v}</Badge>)}</span> : <span className="text-fg-3">none</span>],
          ["Resolution", r.resolution ?? <span className="text-fg-3">—</span>],
        ]}
      />

      <section>
        <h3 className="eyebrow mb-2">Budgets charged (admission chain)</h3>
        <ol className="flex flex-wrap items-center gap-1.5 text-xs">
          {r.chain.map((c, i) => (
            <li key={`${c.node_id}-${i}`} className="flex items-center gap-1.5">
              {i > 0 ? <ArrowRight className="size-3 text-fg-4" /> : null}
              <Link to={`/budgets?node=${c.node_id}`} className="rounded-md border border-line bg-bg-2 px-2 py-1 hover:border-line-strong">
                {byId.get(c.node_id)?.name ?? c.node_id.slice(0, 8)}
                {c.scope_key ? <span className="ms-1 text-fg-3">{safeScope(c.scope_key)}</span> : null}
              </Link>
            </li>
          ))}
        </ol>
      </section>

      <Timeline transitions={d.reservation_transitions} attempts={d.attempts} journals={d.journal} />
      <Attempts attempts={d.attempts} />
      <section>
        <div className="mb-2 flex items-center justify-between gap-2">
          <h3 className="eyebrow">Client estimate evidence · E2</h3>
          {isAdmin && ["UNCERTAIN", "PARTIAL", "PROVISIONAL", "SETTLED_RESOLVED"].includes(r.state) ? <Button size="xs" variant="ghost" onClick={() => setRecording(true)}>Record estimate</Button> : null}
        </div>
        <p className="mb-2 text-[11px] text-fg-4">Client-side estimates are recorded for investigation only. They are never converted into confirmed provider charges and do not change settlement state.</p>
        {estimatesQ.isPending ? <Skeleton className="h-10" /> : estimates.length === 0 ? <p className="rounded-md border border-dashed border-line px-3 py-2 text-xs text-fg-3">No E2 client estimate recorded for this request.</p> : (
          <div className="overflow-x-auto rounded-md border border-line">
            <table className="w-full text-xs">
              <thead className="bg-bg-2 text-fg-3"><tr><th className="px-2.5 py-1.5 text-start font-[550]">Source</th><th className="px-2.5 py-1.5 text-start font-[550]">Estimate</th><th className="px-2.5 py-1.5 text-start font-[550]">Attempt</th><th className="px-2.5 py-1.5 text-start font-[550]">Recorded by</th><th className="px-2.5 py-1.5 text-start font-[550]">Reason</th></tr></thead>
              <tbody>
                {estimates.map((e) => (
                  <tr key={e.evidence_id} className="border-t border-line/70">
                    <td className="px-2.5 py-1.5"><Badge tone="info">E2</Badge> <span className="font-mono">{e.source}</span></td>
                    <td className="px-2.5 py-1.5"><Money nano={nanoOrZero(e.amount_nano)} /></td>
                    <td className="px-2.5 py-1.5 text-fg-2">{e.attempt_no ?? "—"}</td>
                    <td className="px-2.5 py-1.5 text-fg-2">{e.actor ?? "system"}</td>
                    <td className="px-2.5 py-1.5 text-fg-3">{e.reason ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {recording ? <RecordEstimateDialog rid={r.reservation_id} onClose={() => setRecording(false)} /> : null}
      <Journal journals={d.journal} postings={d.postings} />
      <p className="text-[10.5px] text-fg-4">Prompts and completions are never stored by UsageGate and cannot be shown. Everything above is recorded metadata.</p>
    </div>
  );
}

interface Event { at: string; title: string; detail?: string; tone: "ok" | "warn" | "danger" | "neutral" | "accent" }

function Timeline({ transitions, attempts, journals }: { transitions: TransitionRow[]; attempts: AttemptRow[]; journals: JournalRow[] }) {
  // Built only from recorded rows: transitions, attempt start/finish and ledger postings.
  const events: Event[] = [];
  for (const t of transitions) {
    const tone: Event["tone"] = t.to_state === "DENIED" ? "danger" : t.to_state === "UNCERTAIN" || t.to_state === "PROVISIONAL" ? "warn" : t.to_state.startsWith("SETTLED") ? "ok" : "neutral";
    events.push({ at: t.at, title: `${t.from_state ? `${t.from_state} → ` : ""}${t.to_state}`, detail: `${t.cause_kind}${t.detail && Object.keys(t.detail).length ? ` · ${Object.entries(t.detail).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : String(v)}`).join(", ")}` : ""}`, tone });
  }
  for (const a of attempts) {
    if (a.started_at) events.push({ at: a.started_at, title: `Attempt ${a.attempt_no} dispatched`, detail: `${a.provider}${a.attempt_no > 1 ? " · retry" : ""}`, tone: "accent" });
    if (a.finished_at) events.push({ at: a.finished_at, title: `Attempt ${a.attempt_no} ${a.outcome ?? "finished"}`, detail: [a.http_status ? `HTTP ${a.http_status}` : null, a.error_class, a.usage ? `usage ${a.usage.status}` : "no usage reported"].filter(Boolean).join(" · "), tone: a.error_class ? "warn" : "neutral" });
  }
  for (const j of journals) events.push({ at: j.posted_at, title: `Ledger journal posted (${j.evidence_class})`, detail: j.reason, tone: "neutral" });
  events.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  const dot = { ok: "bg-ok", warn: "bg-warn", danger: "bg-danger", neutral: "bg-fg-4", accent: "bg-accent" };
  return (
    <section>
      <h3 className="eyebrow mb-2">Lifecycle (recorded evidence)</h3>
      {events.length === 0 ? <p className="text-xs text-fg-3">No recorded transitions.</p> : (
        <ol className="relative ms-1.5 border-s border-line ps-4">
          {events.map((e, i) => (
            <li key={i} className="relative pb-3 last:pb-0">
              <span className={cn("absolute -left-[21px] top-1.5 size-2 rounded-full ring-4 ring-bg-1", dot[e.tone])} />
              <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                <span className="text-[13px] font-[520] text-fg-1">{e.title}</span>
                <time className="num text-[11px] text-fg-3" dateTime={e.at} title={fmtFull(e.at)}>{fmtFull(e.at).slice(-12)} · {relative(e.at)}</time>
              </div>
              {e.detail ? <div className="break-words text-xs text-fg-3">{e.detail}</div> : null}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

function Attempts({ attempts }: { attempts: AttemptRow[] }) {
  if (!attempts.length) return null;
  return (
    <section>
      <h3 className="eyebrow mb-2">Provider attempts</h3>
      <div className="space-y-2">
        {attempts.map((a) => (
          <div key={a.attempt_no} className="rounded-lg border border-line">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-bg-2 px-3 py-2 text-xs">
              <span className="flex items-center gap-2">
                <span className="font-[600] text-fg-1">Attempt {a.attempt_no}</span>
                {a.attempt_no > 1 ? <Badge tone="warn">retry</Badge> : null}
                <span className="text-fg-3">{a.outcome ?? "in flight"}{a.http_status ? ` · HTTP ${a.http_status}` : ""}{a.error_class ? ` · ${a.error_class}` : ""}</span>
              </span>
              <span className="flex items-center gap-3">
                {a.unpriced_code ? <Badge tone="warn">unpriced: {a.unpriced_code}</Badge> : null}
                <span className="text-fg-3">charged</span> <Money nano={nano(a.charged_nano)} className="font-[560]" />
              </span>
            </div>
            <div className="grid grid-cols-1 gap-3 p-3 md:grid-cols-2">
              <div>
                <div className="mb-1 text-[11px] text-fg-3">Usage {a.usage ? <>({a.usage.source}, {a.usage.status})</> : null}</div>
                {a.usage ? (
                  <table className="w-full text-xs">
                    <tbody>
                      {Object.entries(a.usage.confirmed).map(([k, v]) => (
                        <tr key={k}><td className="py-0.5 font-mono text-fg-2">{k}</td><td className="num py-0.5 text-end">{v.toLocaleString("en-US")}</td></tr>
                      ))}
                      {Object.entries(a.usage.estimated).map(([k, v]) => (
                        <tr key={`e-${k}`}><td className="py-0.5 font-mono text-fg-3">{k} <span className="text-fg-4">(estimated)</span></td><td className="num py-0.5 text-end text-fg-3">{v.toLocaleString("en-US")}</td></tr>
                      ))}
                      {a.usage.unknown.map((k) => (
                        <tr key={`u-${k}`}><td className="py-0.5 font-mono text-warn">{k}</td><td className="py-0.5 text-end text-warn">unknown</td></tr>
                      ))}
                    </tbody>
                  </table>
                ) : <p className="text-xs text-fg-3">No usage reported by the provider. This is not treated as zero.</p>}
              </div>
              <div>
                <div className="mb-1 text-[11px] text-fg-3">Pricing {a.pricing?.catalogs[0] ? <>· catalog <span className="font-mono">{a.pricing.catalogs[0].version}</span></> : null}</div>
                {a.pricing ? (
                  <table className="w-full text-xs">
                    <tbody>
                      {a.pricing.lines.map((l) => (
                        <tr key={l.rule_id + l.dimension}>
                          <td className="py-0.5 font-mono text-fg-2" title={l.rule_id}>{l.dimension}</td>
                          <td className="num py-0.5 text-end">{formatExact(l.exact)}</td>
                        </tr>
                      ))}
                      <tr className="border-t border-line"><td className="py-1 text-fg-3">Exact total → settled (half-even)</td><td className="num py-1 text-end">{formatExact(a.pricing.exact_total)} → {formatUsd(nano(String(a.pricing.settled_nanos)))}</td></tr>
                    </tbody>
                  </table>
                ) : <p className="text-xs text-fg-3">Not priced.</p>}
              </div>
            </div>
            <div className="flex flex-wrap gap-x-4 border-t border-line px-3 py-1.5 text-[11px] text-fg-3">
              <span>Intent <IdChip id={a.intent_id} /></span>
              {a.started_at ? <span>Started {fmtFull(a.started_at).slice(-12)}</span> : null}
              {a.finished_at ? <span>Finished {fmtFull(a.finished_at).slice(-12)}</span> : null}
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}

/** Exact rationals like "1234567/1000" nano: render as USD with 4 extra digits, no floats. */
export function formatExact(exact: string): string {
  const [n, dd] = exact.split("/");
  try {
    const num = BigInt(n ?? "0");
    const den = BigInt(dd ?? "1");
    const scaled = (num * 10_000n) / den; // nano × 1e4, truncated for display only
    const usdScaled = scaled; // 1 USD = 1e9 nano → 1e13 here
    const neg = usdScaled < 0n;
    const abs = neg ? -usdScaled : usdScaled;
    const whole = abs / 10n ** 13n;
    const frac = (abs % 10n ** 13n).toString().padStart(13, "0").slice(0, 8).replace(/0+$/, "").padEnd(2, "0");
    return `${neg ? "−" : ""}$${whole.toLocaleString("en-US")}.${frac}`;
  } catch {
    return exact;
  }
}

function Journal({ journals, postings }: { journals: JournalRow[]; postings: PostingRow[] }) {
  if (!journals.length) return <section><h3 className="eyebrow mb-2">Ledger</h3><p className="text-xs text-fg-3">No journals posted for this request.</p></section>;
  return (
    <section>
      <h3 className="eyebrow mb-2">Ledger journals</h3>
      <div className="space-y-2">
        {journals.map((j) => (
          <JournalCard key={j.journal_id} journal={j} postings={postings.filter((p) => p.journal_id === j.journal_id)} />
        ))}
      </div>
    </section>
  );
}

export function accountLabel(post: PostingRow): { label: string; kind: string } {
  const known: Record<string, string> = { budget_spend: "Budget spend", provider_payable: "Provider payable", provisional_charge: "Provisional charge", writeoff: "Write-off", uncertain_clearing: "Uncertain clearing", unattributed: "Unattributed adjustment" };
  const kind = post.account_kind ?? Object.keys(known).find((k) => post.account_id.includes(k));
  return { label: kind ? known[kind] ?? kind.replace(/_/g, " ") : `Account ${post.account_id.slice(0, 8)}`, kind: kind ?? "account" };
}

export function JournalCard({ journal: j, postings }: { journal: JournalRow; postings: PostingRow[] }) {
  const debit = sum(postings.filter((p) => nanoOrZero(p.amount_nano) > 0n).map((p) => nanoOrZero(p.amount_nano)));
  const credit = -sum(postings.filter((p) => nanoOrZero(p.amount_nano) < 0n).map((p) => nanoOrZero(p.amount_nano)));
  const balanced = debit === credit;
  return (
    <div className="overflow-hidden rounded-lg border border-line">
      <div className="flex flex-wrap items-center justify-between gap-2 bg-bg-2 px-3 py-1.5 text-xs">
        <span className="flex items-center gap-2"><EvidenceBadge evidence={j.evidence_class} /><span className="text-fg-2">{j.reason}</span>{j.correction_of ? <Badge tone="warn">correction</Badge> : null}</span>
        <span className="flex items-center gap-2 text-fg-3"><IdChip id={j.journal_id} />{fmtFull(j.posted_at).slice(-12)}</span>
      </div>
      <table className="w-full text-xs">
        <thead><tr className="text-fg-3"><th className="px-3 py-1 text-start font-[500]">Leg · account</th><th className="px-3 py-1 text-end font-[500]">Debit</th><th className="px-3 py-1 text-end font-[500]">Credit</th></tr></thead>
        <tbody>
          {postings.sort((a, b) => a.leg - b.leg).map((p) => {
            const v = nanoOrZero(p.amount_nano);
            return (
              <tr key={p.leg} className="border-t border-line/70">
                <td className="px-3 py-1"><span className="text-fg-4">{p.leg}</span> <span className="font-mono text-fg-2" title={`${p.account_kind ?? "account"}${p.account_ref ? ` · ${p.account_ref}` : ""} · ${p.account_id}`}>{accountLabel(p).label}{p.account_ref ? <span className="text-fg-4"> · {p.account_ref}</span> : null}</span>{p.attempt_no ? <span className="text-fg-4"> · attempt {p.attempt_no}</span> : null}</td>
                <td className="px-3 py-1 text-end">{v > 0n ? <Money nano={v} /> : null}</td>
                <td className="px-3 py-1 text-end">{v < 0n ? <Money nano={-v} /> : null}</td>
              </tr>
            );
          })}
          <tr className="border-t border-line bg-bg-2/50 font-[560]">
            <td className="px-3 py-1 text-fg-2"><span className={cn("inline-flex items-center gap-1", balanced ? "text-ok" : "text-danger")}>{balanced ? <Check className="size-3" /> : <X className="size-3" />}{balanced ? "Balanced" : "Unbalanced"}</span></td>
            <td className="px-3 py-1 text-end"><Money nano={debit} /></td>
            <td className="px-3 py-1 text-end"><Money nano={credit} /></td>
          </tr>
        </tbody>
      </table>
    </div>
  );
}


function RecordEstimateDialog({ rid, onClose }: { rid: string; onClose: () => void }) {
  const api = useApi();
  const [amount, setAmount] = useState("");
  const [source, setSource] = useState("sdk-estimate");
  const [error, setError] = useState<string | null>(null);
  const record = useFinancialMutation((v: { reason: string; amount: bigint }) => api.recordEstimate(rid, { version: 0, reason: v.reason, amount_nano: v.amount, source: source.trim(), usage: {} }), ["estimates"]);
  const parsed = parseUsdInput(amount);
  return (
    <ReasonDialog
      title="Record E2 client estimate"
      description="Stores client-side estimate evidence alongside the recorded provider facts. It never becomes a confirmed charge or alters settlement."
      confirmLabel="Record evidence"
      disabled={parsed === null || !source.trim()}
      onConfirm={async (reason) => {
        if (parsed === null) return;
        try {
          await record.mutateAsync({ reason, amount: parsed });
          toast.success("E2 estimate recorded", { description: "Confirmed charges were not changed." });
        } catch (e) {
          setError(e instanceof Error ? e.message : "Could not record estimate");
          throw e;
        }
      }}
      onClose={onClose}
    >
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Estimated cost (USD)" htmlFor="e2-amount"><Input id="e2-amount" inputMode="decimal" leading={<span className="text-fg-3">$</span>} value={amount} onChange={(e) => setAmount(e.target.value)} /></Field>
        <Field label="Source" htmlFor="e2-source"><Input id="e2-source" value={source} onChange={(e) => setSource(e.target.value)} maxLength={100} /></Field>
      </div>
      {error ? <p role="alert" className="mt-2 text-xs text-danger">{error}</p> : null}
    </ReasonDialog>
  );
}
