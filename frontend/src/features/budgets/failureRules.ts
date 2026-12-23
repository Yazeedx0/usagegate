import type { BudgetNodeRow, FailurePolicy } from "@/api/types";
import { nano } from "@/lib/money";

/** Strictness order from ADR-0013: a call follows the strictest policy on its chain. */
const STRICTNESS: Record<FailurePolicy, number> = { fail_closed: 2, client_lease: 1, fail_open: 0 };

export const POLICY_LABEL: Record<FailurePolicy, string> = {
  fail_closed: "Fail closed",
  client_lease: "Client lease",
  fail_open: "Fail open",
};

export const POLICY_SUMMARY: Record<FailurePolicy, string> = {
  fail_closed: "Calls stop while admission is unavailable. This is the default.",
  client_lease: "A process that already holds a lease keeps spending inside it. Processes without one stop.",
  fail_open: "Calls continue without admission and are recorded as unenforced.",
};

/**
 * What each policy can add to spend, in words. Taken from FAILURE_SEMANTICS section 4. The
 * fail_open sentence must never be softened: no finite bound exists inside UsageGate.
 */
export const EXPOSURE_TEXT: Record<FailurePolicy, string> = {
  fail_closed: "No spend is added during an outage. The cost is availability: affected calls are refused.",
  client_lease: "No spend beyond what was reserved when the lease was granted. A copied spool file can add up to one lease amount per copy.",
  fail_open: "No finite exposure bound exists. Spend without admission grows with the outage length, the number of processes and their spend rate. UsageGate cannot verify any external limit.",
};

export interface PolicyOf {
  policy: FailurePolicy;
  acknowledged: boolean;
  leaseAmount: bigint | null;
  leaseTtl: number | null;
  leaseMaxPercent: number | null;
}

/** Rows from servers that predate ADR-0023 have no policy columns: they are fail_closed. */
export function policyOf(n: BudgetNodeRow): PolicyOf {
  return {
    policy: n.failure_policy ?? "fail_closed",
    acknowledged: n.fail_open_acknowledged ?? false,
    leaseAmount: n.client_lease_amount_nano != null ? nano(n.client_lease_amount_nano) : null,
    leaseTtl: n.client_lease_ttl_seconds ?? null,
    leaseMaxPercent: n.client_lease_max_percent ?? null,
  };
}

export interface Effective {
  policy: FailurePolicy;
  /** The node that decides. Equal to the starting node when it is the strictest itself. */
  decidedBy: BudgetNodeRow;
  /** True when a strict budget forces fail_closed whatever its stored policy says. */
  becauseStrict: boolean;
}

/** `chain` runs from the node up to the root. */
export function effectivePolicy(chain: BudgetNodeRow[]): Effective {
  let best: Effective | null = null;
  for (const n of chain) {
    const stored = policyOf(n).policy;
    const policy: FailurePolicy = n.strict ? "fail_closed" : stored;
    const candidate: Effective = { policy, decidedBy: n, becauseStrict: n.strict && stored !== "fail_closed" };
    if (!best || STRICTNESS[policy] > STRICTNESS[best.policy]) best = candidate;
  }
  return best ?? { policy: "fail_closed", decidedBy: chain[0]!, becauseStrict: false };
}

export interface Eligibility {
  ok: boolean;
  /** Why the policy cannot be chosen. Mirrors ug_set_failure_policy, which stays authoritative. */
  reason: string | null;
}

/** `ancestors` excludes the node itself. */
export function eligibility(policy: FailurePolicy, node: BudgetNodeRow, ancestors: BudgetNodeRow[]): Eligibility {
  if (policy !== "fail_open") return { ok: true, reason: null };
  if (node.strict) return { ok: false, reason: "A strict budget never fails open." };
  const blocker = ancestors.find((a) => a.strict || policyOf(a).policy === "fail_closed");
  if (blocker) {
    return {
      ok: false,
      reason: `Not allowed below ${blocker.name}, which is ${blocker.strict ? "strict" : "fail closed"}. Change that budget first.`,
    };
  }
  return { ok: true, reason: null };
}

export const LEASE_LIMITS = { ttlMin: 30, ttlMax: 86_400, percentMin: 1, percentMax: 100, percentDefault: 50, amountMax: 10n ** 18n } as const;

export interface LeaseDraft {
  amount: bigint | null;
  ttl: number;
  percent: number;
}

export function leaseProblem(d: LeaseDraft): string | null {
  if (d.amount === null || d.amount < 1n) return "Enter a lease amount above zero.";
  if (d.amount > LEASE_LIMITS.amountMax) return "The lease amount is above the supported maximum.";
  if (!Number.isInteger(d.ttl) || d.ttl < LEASE_LIMITS.ttlMin || d.ttl > LEASE_LIMITS.ttlMax) return `Lifetime must be between ${LEASE_LIMITS.ttlMin} and ${LEASE_LIMITS.ttlMax} seconds.`;
  if (!Number.isInteger(d.percent) || d.percent < LEASE_LIMITS.percentMin || d.percent > LEASE_LIMITS.percentMax) return "The headroom share must be between 1 and 100 percent.";
  return null;
}

/** Same rule the server states: one lease amount must not use more than the share of headroom. */
export function leaseFits(amount: bigint, headroom: bigint, percent: number): boolean {
  return headroom > 0n && amount * 100n <= headroom * BigInt(percent);
}
