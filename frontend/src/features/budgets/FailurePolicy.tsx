import { useT } from "@/i18n";
import { ShieldAlert, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { useFinancialMutation } from "@/api/queries";
import type { BudgetNodeRow, FailurePolicy } from "@/api/types";
import { KeyValue, Money } from "@/design/data";
import { Field, Input } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { formatUsd, parseUsdInput, toUsdInput } from "@/lib/money";
import { ReasonDialog } from "../shared/ReasonDialog";
import type { NodeStatus } from "../shared/budgetModel";
import { effectivePolicy, eligibility, EXPOSURE_TEXT, LEASE_LIMITS, leaseFits, leaseProblem, POLICY_LABEL, POLICY_SUMMARY, policyOf } from "./failureRules";

const TONE: Record<FailurePolicy, "ok" | "info" | "danger"> = { fail_closed: "ok", client_lease: "info", fail_open: "danger" };

export function PolicyBadge({ policy }: { policy: FailurePolicy }) {
  return <Badge tone={TONE[policy]}>{POLICY_LABEL[policy]}</Badge>;
}

/** Shown on the budget detail: the node's own policy, the policy that actually applies, and what it can cost. */
export function FailurePolicySummary({ s, chain }: { s: NodeStatus; chain: NodeStatus[] }) {
  const t = useT();
  const own = policyOf(s.node);
  const eff = effectivePolicy(chain.map((c) => c.node));
  const inherited = eff.decidedBy.node_id !== s.node.node_id;
  return (
    <div className="space-y-3" data-testid="failure-policy">
      <div className="flex flex-wrap items-center gap-2">
        <PolicyBadge policy={own.policy} />
        {own.policy === "fail_open" ? <Badge tone="danger" icon={<TriangleAlert className="size-3" />}>{t("no exposure bound")}</Badge> : null}
        <span className="text-xs text-fg-3">{t(POLICY_SUMMARY[own.policy])}</span>
      </div>
      {own.policy === "client_lease" ? (
        <KeyValue cols={2} items={[
          [t("Lease amount"), own.leaseAmount !== null ? <Money nano={own.leaseAmount} /> : "—"],
          [t("Lifetime"), own.leaseTtl !== null ? `${own.leaseTtl} s` : "—"],
          [t("Headroom share"), own.leaseMaxPercent !== null ? `${own.leaseMaxPercent}%` : "—"],
        ]} />
      ) : null}
      {eff.policy !== own.policy || inherited ? (
        <p className="rounded-md border border-info/30 bg-info-soft px-3 py-2 text-xs text-info" role="note">
          Calls charged here follow <b className="font-[600]">{POLICY_LABEL[eff.policy].toLowerCase()}</b>
          {eff.becauseStrict ? ` because ${eff.decidedBy.name} is strict` : inherited ? ` because ${eff.decidedBy.name} is the strictest budget on the chain` : ""}. The strictest policy always wins.
        </p>
      ) : null}
      <p className={cn("rounded-md border px-3 py-2 text-xs", own.policy === "fail_open" ? "border-danger/40 bg-danger-soft text-danger" : "border-line bg-bg-2 text-fg-2")}>
        <b className="font-[600]">{t("Exposure")}:</b> {t(EXPOSURE_TEXT[own.policy])}
      </p>
    </div>
  );
}

const OPTIONS: FailurePolicy[] = ["fail_closed", "client_lease", "fail_open"];

export function EditFailurePolicy({ s, chain, onClose }: { s: NodeStatus; chain: NodeStatus[]; onClose: () => void }) {
  const t = useT();
  const api = useApi();
  const own = policyOf(s.node);
  const [policy, setPolicy] = useState<FailurePolicy>(own.policy);
  const [amount, setAmount] = useState(own.leaseAmount !== null ? toUsdInput(own.leaseAmount) : "");
  const [ttl, setTtl] = useState(String(own.leaseTtl ?? 3600));
  const [percent, setPercent] = useState(String(own.leaseMaxPercent ?? LEASE_LIMITS.percentDefault));
  const [ack, setAck] = useState(false);
  const ancestors = chain.slice(1).map((c) => c.node as BudgetNodeRow);
  const ok = eligibility(policy, s.node, ancestors);
  const amountNano = parseUsdInput(amount);
  const problem = policy === "client_lease" ? leaseProblem({ amount: amountNano, ttl: Number(ttl), percent: Number(percent) }) : null;
  // Headroom of the tightest budget on the chain: a lease can only be granted from capacity that exists.
  const headroom = chain.reduce<bigint | null>((min, c) => (min === null || c.available < min ? c.available : min), null) ?? 0n;
  const exceeds = policy === "client_lease" && amountNano !== null && problem === null && !leaseFits(amountNano, headroom, Number(percent));
  const changed = policy !== own.policy || (policy === "client_lease" && (amountNano !== own.leaseAmount || Number(ttl) !== own.leaseTtl || Number(percent) !== own.leaseMaxPercent));
  const m = useFinancialMutation(
    (v: { reason: string }) => api.setFailurePolicy(s.node.node_id, {
      version: s.node.version,
      reason: v.reason,
      policy,
      acknowledge_unbounded_exposure: policy === "fail_open" ? ack : false,
      lease: policy === "client_lease" ? { amount_nano: amountNano ?? 0n, ttl_seconds: Number(ttl), max_percent: Number(percent) } : null,
    }),
    ["budgets", "audit", "settings"],
  );
  const eff = effectivePolicy(chain.map((c, i) => (i === 0 ? { ...c.node, failure_policy: policy } : c.node)));
  return (
    <ReasonDialog
      title={`${t("Failure policy")} · ${s.node.name}`}
      description="What calls may do while UsageGate cannot admit them. Check the exposure before you change it."
      confirmLabel={t(policy === "fail_open" ? "Allow unenforced spending" : "Save policy")}
      danger={policy === "fail_open"}
      disabled={!changed || !ok.ok || problem !== null || (policy === "fail_open" && !ack)}
      onConfirm={(reason) => m.mutateAsync({ reason }).then(() => toast.success(t("Failure policy saved"), { description: "Clients learn it at their next lease renewal, within the lease lifetime." }))}
      onClose={onClose}
    >
      <fieldset className="space-y-2">
        <legend className="eyebrow mb-1">{t("Policy")}</legend>
        {OPTIONS.map((o) => {
          const el = eligibility(o, s.node, ancestors);
          return (
            <label key={o} className={cn("flex items-start gap-2 rounded-md border px-3 py-2 text-xs", policy === o ? "border-accent bg-accent-soft/40" : "border-line", !el.ok && "opacity-60")}>
              <input type="radio" name="failure-policy" className="mt-0.5 accent-[var(--accent)]" checked={policy === o} disabled={!el.ok} onChange={() => setPolicy(o)} />
              <span>
                <span className="font-[560] text-fg-1">{t(POLICY_LABEL[o])}</span>
                <span className="block text-fg-3">{t(POLICY_SUMMARY[o])}</span>
                {!el.ok ? <span className="mt-0.5 block text-warn">{el.reason}</span> : null}
              </span>
            </label>
          );
        })}
      </fieldset>

      {policy === "client_lease" ? (
        <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
          <Field label={t("Lease amount (USD)")} htmlFor="fp-amount" hint="Reserved from this budget at grant time"><Input id="fp-amount" inputMode="decimal" leading={<span className="text-fg-3">$</span>} value={amount} onChange={(e) => setAmount(e.target.value)} /></Field>
          <Field label={t("Lifetime (seconds)")} htmlFor="fp-ttl" hint="30 to 86400"><Input id="fp-ttl" inputMode="numeric" value={ttl} onChange={(e) => setTtl(e.target.value)} /></Field>
          <Field label={t("Headroom share (%)")} htmlFor="fp-pct" hint="Leases together stay below this share"><Input id="fp-pct" inputMode="numeric" value={percent} onChange={(e) => setPercent(e.target.value)} /></Field>
          {problem && amount ? <p role="alert" className="text-xs text-danger sm:col-span-3">{problem}</p> : null}
          {exceeds ? <p className="rounded border border-warn/30 bg-warn-soft px-2 py-1 text-xs text-warn sm:col-span-3">One lease of {formatUsd(amountNano!)} is more than {percent}% of the {formatUsd(headroom)} left on the tightest budget in this chain. The server refuses grants that do not fit, and those calls use direct admission.</p> : null}
        </div>
      ) : null}

      <section className="mt-3 rounded-md border border-line bg-bg-2 p-3 text-xs" aria-label={t("Exposure preview")}>
        <div className="eyebrow mb-1.5">{t("Preview")}</div>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
          <dt className="text-fg-3">Applies to calls</dt><dd>{eff.policy === policy ? `following ${POLICY_LABEL[policy].toLowerCase()}` : <>following <b>{POLICY_LABEL[eff.policy].toLowerCase()}</b>, set by {eff.decidedBy.name}</>}</dd>
          <dt className="text-fg-3">Added spend in an outage</dt><dd className={cn(policy === "fail_open" && "font-[600] text-danger")}>{policy === "client_lease" && amountNano !== null && problem === null ? <>at most <Money nano={amountNano} /> per lease, already counted against the limit</> : policy === "fail_open" ? "no finite bound" : "none"}</dd>
          <dt className="text-fg-3">Reaches clients</dt><dd>at the next lease renewal, within the lease lifetime; until then clients keep what was reserved</dd>
        </dl>
        <p className="mt-2 text-fg-2">{t(EXPOSURE_TEXT[policy])}</p>
        {s.node.strict ? <p className="mt-2 text-fg-3">This budget is strict. Strict budgets allow fail closed and client lease only.</p> : null}
      </section>

      {policy === "fail_open" ? (
        <label className="mt-3 flex items-start gap-2 rounded-md border border-danger/40 bg-danger-soft px-3 py-2 text-xs text-danger">
          <input type="checkbox" className="mt-0.5 accent-[var(--danger)]" checked={ack} onChange={(e) => setAck(e.target.checked)} />
          <span><ShieldAlert className="me-1 inline size-3.5" /><b className="font-[600]">{t("I understand that fail open has no finite exposure bound.")}</b> Calls will be sent without admission and recorded as unenforced. The client must also opt in with fail_open=True.</span>
        </label>
      ) : null}
    </ReasonDialog>
  );
}

export interface PlanFailureDraft {
  policy: FailurePolicy;
  amount: string;
  ttl: string;
  percent: string;
  ack: boolean;
}

export function planFailureDraft(rule: { policy: FailurePolicy; lease?: { amount_nano: string | number; ttl_seconds: number; max_percent?: number } | null } | null | undefined): PlanFailureDraft {
  return {
    policy: rule?.policy ?? "fail_closed",
    amount: rule?.lease ? toUsdInput(BigInt(rule.lease.amount_nano)) : "",
    ttl: String(rule?.lease?.ttl_seconds ?? 3600),
    percent: String(rule?.lease?.max_percent ?? LEASE_LIMITS.percentDefault),
    ack: rule?.policy === "fail_open",
  };
}

/** Returns a message when the draft cannot be sent, else the request fragment. */
export function planFailureInput(d: PlanFailureDraft, strict: boolean): { problem: string | null; rule: { policy: FailurePolicy; acknowledge_unbounded_exposure: boolean; lease: { amount_nano: bigint; ttl_seconds: number; max_percent: number } | null } } {
  const amount = parseUsdInput(d.amount);
  const lease = d.policy === "client_lease" ? { amount_nano: amount ?? 0n, ttl_seconds: Number(d.ttl), max_percent: Number(d.percent) } : null;
  let problem: string | null = null;
  if (d.policy === "client_lease") problem = leaseProblem({ amount, ttl: Number(d.ttl), percent: Number(d.percent) });
  if (d.policy === "fail_open" && !d.ack) problem = "Acknowledge the unbounded exposure to use fail open.";
  if (d.policy === "fail_open" && strict) problem = "A strict plan never fails open.";
  return { problem, rule: { policy: d.policy, acknowledge_unbounded_exposure: d.policy === "fail_open" && d.ack, lease } };
}

/** The policy the budgets of a plan get when a customer is first seen. */
export function PlanFailureFields({ draft, onChange, strict }: { draft: PlanFailureDraft; onChange: (d: PlanFailureDraft) => void; strict: boolean }) {
  const set = (patch: Partial<PlanFailureDraft>) => onChange({ ...draft, ...patch });
  return (
    <fieldset className="space-y-2 rounded-md border border-line p-3 sm:col-span-2">
      <legend className="eyebrow px-1">Failure policy for customer budgets</legend>
      <div role="radiogroup" aria-label="Failure policy" className="flex flex-wrap gap-3 text-xs">
        {OPTIONS.map((o) => (
          <label key={o} className={cn("flex items-center gap-1.5", o === "fail_open" && strict && "opacity-50")}>
            <input type="radio" name="plan-failure" className="accent-[var(--accent)]" checked={draft.policy === o} disabled={o === "fail_open" && strict} onChange={() => set({ policy: o })} />
            {POLICY_LABEL[o]}
          </label>
        ))}
      </div>
      <p className="text-[11px] text-fg-3">{POLICY_SUMMARY[draft.policy]} A budget above the customer that is stricter still wins, and the customer budget then fails closed.</p>
      {draft.policy === "client_lease" ? (
        <div className="grid grid-cols-3 gap-2">
          <Field label="Lease (USD)" htmlFor="pf-amount"><Input id="pf-amount" inputMode="decimal" value={draft.amount} onChange={(e) => set({ amount: e.target.value })} /></Field>
          <Field label="Lifetime (s)" htmlFor="pf-ttl"><Input id="pf-ttl" inputMode="numeric" value={draft.ttl} onChange={(e) => set({ ttl: e.target.value })} /></Field>
          <Field label="Share (%)" htmlFor="pf-pct"><Input id="pf-pct" inputMode="numeric" value={draft.percent} onChange={(e) => set({ percent: e.target.value })} /></Field>
        </div>
      ) : null}
      {draft.policy === "fail_open" ? (
        <label className="flex items-start gap-2 rounded-md border border-danger/40 bg-danger-soft px-3 py-2 text-xs text-danger">
          <input type="checkbox" className="mt-0.5 accent-[var(--danger)]" checked={draft.ack} onChange={(e) => set({ ack: e.target.checked })} />
          <span><b className="font-[600]">{EXPOSURE_TEXT.fail_open}</b> I acknowledge this for every customer on the plan.</span>
        </label>
      ) : null}
    </fieldset>
  );
}
