import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Check, CheckCircle2, Clock, ShieldAlert, X, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router";
import { useApi } from "@/api/context";
import { ApiError, describeError, isApiError } from "@/api/errors";
import { keys, useOrg } from "@/api/queries";
import type { ProposalDecision, ProposalOperation } from "@/api/types";
import { useSession } from "@/auth/session";
import { Money } from "@/design/data";
import { Button, Field, Input } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatTenthsPercent, formatUsd, nano, parseUsdInput, toUsdInput } from "@/lib/money";
import { fmtFull } from "@/lib/time";
import { useBudgetNodes } from "../shared/filters";

/**
 * The agent may only *suggest* a change. Turning a suggestion into a proposal, and approving it,
 * are explicit user actions against the server's proposal endpoints. The server computes the
 * before/after values; this UI renders them and never executes anything itself.
 */
export function ProposalBuilder({ target, kind, onCreated }: { target: string | null; kind: "budget_change" | "threshold"; onCreated?: (id: string) => void }) {
  const api = useApi();
  const { isAdmin } = useSession();
  const { nodes } = useBudgetNodes();
  const [node, setNode] = useState(target ?? "");
  const [operation, setOperation] = useState<ProposalOperation>(kind === "threshold" ? "threshold" : "increase");
  const [percent, setPercent] = useState(kind === "threshold" ? 80 : 20);
  const [exactLimit, setExactLimit] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [proposalId, setProposalId] = useState<string | null>(null);

  useEffect(() => {
    if (!node && nodes.length) setNode(target ?? nodes.find((n) => n.parent_id === null)?.node_id ?? nodes[0]!.node_id);
  }, [nodes, node, target]);

  if (proposalId) return <ApprovalCard id={proposalId} />;
  if (!isAdmin) return <p className="text-xs text-fg-3">Only administrators can prepare budget proposals.</p>;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const exact = operation === "set_limit" ? parseUsdInput(exactLimit) : null;
      if (operation === "set_limit" && exact === null) throw new Error("Enter a valid non-negative USD limit");
      const p = await api.propose({ node, operation, percent: operation === "pause" || operation === "resume" || operation === "set_limit" ? 1 : percent, reason: reason.trim(), ...(exact !== null ? { limit_nano: exact } : {}) });
      setProposalId(p.id);
      onCreated?.(p.id);
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  };
  const needsPercent = operation === "increase" || operation === "reduce" || operation === "threshold";
  const selectedNode = nodes.find((n) => n.node_id === node);
  return (
    <div className="rounded-md border border-line bg-bg-2 p-3">
      <div className="mb-2.5 text-xs font-[560] text-fg-1">Prepare a proposal for review</div>
      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <Field label="Budget" htmlFor="pp-node">
          <select id="pp-node" value={node} onChange={(e) => setNode(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm text-fg-1">
            {nodes.map((n) => <option key={n.node_id} value={n.node_id}>{n.name}</option>)}
          </select>
        </Field>
        <Field label="Change" htmlFor="pp-op">
          <select id="pp-op" value={operation} onChange={(e) => setOperation(e.target.value as ProposalOperation)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm text-fg-1">
            <option value="increase">Increase limit by %</option>
            <option value="reduce">Reduce limit by %</option>
            <option value="set_limit">Set exact limit (USD)</option>
            <option value="pause">Suspend admissions</option>
            <option value="resume">Resume admissions</option>
            <option value="threshold">Set alert threshold %</option>
          </select>
        </Field>
        {needsPercent ? (
          <Field label={operation === "threshold" ? "Threshold (%)" : "Percent"} htmlFor="pp-pct" hint="1–100">
            <Input id="pp-pct" type="number" min={1} max={100} value={percent} onChange={(e) => setPercent(Math.max(1, Math.min(100, Number(e.target.value) || 1)))} />
          </Field>
        ) : null}
        {operation === "set_limit" ? (
          <Field label="New exact limit (USD)" htmlFor="pp-limit" hint={selectedNode ? `Current ${formatUsd(nano(selectedNode.limit_nano), { digits: 2 })} (${toUsdInput(nano(selectedNode.limit_nano) ?? 0n)})` : undefined}>
            <Input id="pp-limit" inputMode="decimal" leading={<span className="text-fg-3">$</span>} value={exactLimit} onChange={(e) => setExactLimit(e.target.value)} placeholder="e.g. 1500.00" />
          </Field>
        ) : null}
        <Field label="Reason (recorded in the audit log)" htmlFor="pp-reason" className={needsPercent ? "" : "sm:col-span-2"}>
          <Input id="pp-reason" value={reason} maxLength={400} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Grading launch for acme-edu" />
        </Field>
      </div>
      {error ? <p role="alert" className="mt-2 text-xs text-danger">{error}</p> : null}
      <div className="mt-3 flex items-center justify-between gap-2">
        <p className="text-[11px] text-fg-3">The server computes the exact new values. Nothing changes until you approve.</p>
        <Button size="sm" variant="primary" loading={busy} disabled={!node || !reason.trim()} onClick={() => void submit()}>Preview change</Button>
      </div>
    </div>
  );
}

export function ApprovalCard({ id }: { id: string }) {
  const api = useApi();
  const org = useOrg();
  const client = useQueryClient();
  const { byId } = useBudgetNodes();
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [failure, setFailure] = useState<ApiError | Error | null>(null);
  const q = useQuery({ queryKey: keys.proposal(org, id), queryFn: () => api.proposal(id), refetchInterval: (query) => (query.state.data?.state === "pending" ? 15_000 : false) });
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  if (q.isPending) return <div className="h-40 animate-pulse rounded-lg border border-line bg-bg-2" />;
  if (q.isError) return <p className="text-xs text-danger">{describeError(q.error)}</p>;
  const { state, proposal } = q.data as ProposalDecision;
  const remainingMs = Date.parse(proposal.expires) - now;
  const effectiveState = state === "pending" && remainingMs <= 0 ? "expired" : state;
  const node = byId.get(proposal.node);
  const isThreshold = proposal.after.threshold !== undefined;
  const before = nano(proposal.before.limit_nano as string | undefined);
  const after = nano(proposal.after.limit_nano as string | undefined);
  const diff = before !== null && after !== null ? after - before : null;

  const decide = async (decision: "approve" | "reject") => {
    setBusy(decision);
    setFailure(null);
    try {
      const result = await api.decide(id, decision);
      client.setQueryData(keys.proposal(org, id), result);
      void client.invalidateQueries({ predicate: (k) => k.queryKey[0] === org && k.queryKey[1] === "records" && ["budgets", "counters", "audit", "settings"].includes(String(k.queryKey[2])) });
    } catch (e) {
      setFailure(e as Error);
      // Duplicate approval, expiry or a stale version: re-read the authoritative state.
      void q.refetch();
    } finally {
      setBusy(null);
    }
  };

  const tone = effectiveState === "approved" ? "ok" : effectiveState === "rejected" ? "neutral" : effectiveState === "expired" ? "warn" : "accent";
  return (
    <div className={cn("overflow-hidden rounded-lg border bg-bg-1", effectiveState === "pending" ? "border-accent-line" : "border-line")} role="group" aria-label="Proposed budget change">
      <div className="flex items-center justify-between gap-2 border-b border-line bg-bg-2 px-3 py-2">
        <div className="min-w-0">
          <div className="eyebrow !text-[10px]">Proposed action</div>
          <div className="truncate text-sm font-[600] text-fg-1">
            {isThreshold ? `Set alert threshold on ${proposal.name}` : proposal.after.suspended && !proposal.before.suspended ? `Suspend ${proposal.name}` : !proposal.after.suspended && proposal.before.suspended ? `Resume ${proposal.name}` : `${diff !== null && diff >= 0n ? "Increase" : "Reduce"} ${proposal.name} budget`}
          </div>
        </div>
        <Badge tone={tone} icon={effectiveState === "approved" ? <CheckCircle2 /> : effectiveState === "rejected" ? <XCircle /> : <Clock />}>
          {effectiveState === "pending" ? `Expires in ${Math.max(0, Math.floor(remainingMs / 60000))}:${String(Math.max(0, Math.floor((remainingMs % 60000) / 1000))).padStart(2, "0")}` : effectiveState}
        </Badge>
      </div>
      <dl className="grid grid-cols-[1fr_auto] gap-x-4 gap-y-1.5 px-3 py-2.5 text-xs">
        <dt className="text-fg-3">Organization</dt><dd className="text-end font-mono text-fg-2">{org.slice(0, 8)}…</dd>
        <dt className="text-fg-3">Resource</dt><dd className="text-end text-fg-1">{proposal.name} <span className="text-fg-4">v{proposal.version}{node ? ` · ${node.window_kind}` : ""}</span></dd>
        {isThreshold ? (
          <>
            <dt className="text-fg-3">Current threshold</dt><dd className="num text-end text-fg-1">{proposal.before.threshold !== undefined ? `${proposal.before.threshold}%` : "none"}</dd>
            <dt className="text-fg-3">Proposed threshold</dt><dd className="num text-end font-[600] text-fg-1">{proposal.after.threshold}%</dd>
          </>
        ) : (
          <>
            <dt className="text-fg-3">Current limit</dt><dd className="text-end"><Money nano={before} /></dd>
            <dt className="text-fg-3">Proposed limit</dt><dd className="text-end font-[600]"><Money nano={after} /></dd>
            {diff !== null && diff !== 0n ? (<><dt className="text-fg-3">Difference</dt><dd className={cn("num text-end", diff > 0n ? "text-warn" : "text-ok")}>{formatUsd(diff, { signed: true })} ({formatTenthsPercent(changeTenthsPercent(after, before))})</dd></>) : null}
            {proposal.before.suspended !== proposal.after.suspended ? (<><dt className="text-fg-3">Admissions</dt><dd className="text-end text-fg-1">{proposal.before.suspended ? "suspended" : "active"} → {proposal.after.suspended ? "suspended" : "active"}</dd></>) : null}
          </>
        )}
        <dt className="text-fg-3">Effective</dt><dd className="text-end text-fg-1">Next admission after approval</dd>
        <dt className="text-fg-3">Reason</dt><dd className="truncate text-end text-fg-2" title={proposal.after.reason}>{proposal.after.reason}</dd>
      </dl>
      {!isThreshold && diff !== null && diff < 0n ? (
        <div className="mx-3 mb-2 flex gap-2 rounded-md border border-warn/30 bg-warn-soft px-2.5 py-1.5 text-[11px] text-warn">
          <AlertTriangle className="mt-px size-3.5 shrink-0" />Reducing a limit below current spend plus commitments denies new admissions immediately. Holds already granted are not revoked.
        </div>
      ) : null}
      {failure ? (
        <div role="alert" className="mx-3 mb-2 flex gap-2 rounded-md border border-danger/30 bg-danger-soft px-2.5 py-1.5 text-[11px] text-danger">
          <ShieldAlert className="mt-px size-3.5 shrink-0" />
          {isApiError(failure) && failure.kind === "conflict" ? `${failure.message}. The proposal was not applied; prepare a new one from current values.` : isApiError(failure) && failure.kind === "forbidden" ? "Your permissions no longer allow this change." : describeError(failure)}
        </div>
      ) : null}
      <div className="flex items-center justify-between gap-2 border-t border-line px-3 py-2">
        {effectiveState === "pending" ? (
          <>
            <span className="text-[10.5px] text-fg-4">Expires {fmtFull(proposal.expires).slice(-12)}</span>
            <div className="flex gap-1.5">
              <Button size="sm" variant="ghost" icon={<X className="size-3.5" />} loading={busy === "reject"} disabled={!!busy} onClick={() => void decide("reject")}>Reject</Button>
              <Button size="sm" variant="primary" icon={<Check className="size-3.5" />} loading={busy === "approve"} disabled={!!busy} onClick={() => void decide("approve")}>Approve change</Button>
            </div>
          </>
        ) : effectiveState === "approved" ? (
          <span className="flex w-full items-center justify-between text-xs">
            <span className="text-ok">Applied by the server and recorded in the audit log.</span>
            <span className="flex gap-3"><Link to="/budgets" className="text-accent hover:underline">View budget</Link><Link to={`/audit?q=${id}`} className="text-accent hover:underline">Audit record</Link></span>
          </span>
        ) : (
          <span className="text-xs text-fg-3">{effectiveState === "expired" ? "This proposal expired without changes. Prepare a new one to continue." : "Rejected. No changes were made."}</span>
        )}
      </div>
    </div>
  );
}
