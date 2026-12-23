import { describe, expect, it } from "vitest";
import type { BudgetNodeRow } from "@/api/types";
import { effectivePolicy, eligibility, leaseFits, leaseProblem, policyOf } from "./failureRules";

const node = (over: Partial<BudgetNodeRow> = {}): BudgetNodeRow => ({
  node_id: "n", parent_id: null, name: "n", version: 1, selector: {}, strict: false, suspended: false,
  window_kind: "month", window_tz: "UTC", window_anchor: null, window_seconds: null, limit_nano: "1000",
  escrow: "off", escrow_grant_nano: null, escrow_idle_seconds: null, escrow_exact_threshold_nano: null,
  valid_from: "2026-01-01T00:00:00Z", valid_to: null, ...over,
});

describe("failure policy", () => {
  it("treats rows from older servers as fail_closed", () => {
    expect(policyOf(node()).policy).toBe("fail_closed");
  });

  it("keeps lease amounts above 2^53 exact", () => {
    const p = policyOf(node({ failure_policy: "client_lease", client_lease_amount_nano: "9007199254740993", client_lease_ttl_seconds: 60, client_lease_max_percent: 50 }));
    expect(p.leaseAmount).toBe(9007199254740993n);
  });

  it("applies the strictest policy on the chain", () => {
    const leaf = node({ node_id: "leaf", failure_policy: "fail_open", fail_open_acknowledged: true });
    const root = node({ node_id: "root", failure_policy: "client_lease" });
    expect(effectivePolicy([leaf, root]).policy).toBe("client_lease");
    expect(effectivePolicy([leaf, root]).decidedBy.node_id).toBe("root");
    const closed = node({ node_id: "mid", failure_policy: "fail_closed" });
    expect(effectivePolicy([leaf, closed, root]).policy).toBe("fail_closed");
  });

  it("a strict budget is always fail_closed in effect", () => {
    const strict = node({ strict: true, failure_policy: "client_lease" });
    expect(effectivePolicy([strict]).policy).toBe("fail_closed");
    expect(effectivePolicy([strict]).becauseStrict).toBe(true);
  });

  it("rejects fail_open on strict budgets and below strict or fail_closed ancestors", () => {
    const parentClosed = node({ name: "Parent" });
    expect(eligibility("fail_open", node(), [parentClosed]).ok).toBe(false);
    expect(eligibility("fail_open", node({ strict: true }), []).ok).toBe(false);
    const parentLease = node({ failure_policy: "client_lease" });
    expect(eligibility("fail_open", node(), [parentLease]).ok).toBe(true);
    expect(eligibility("client_lease", node({ strict: true }), [parentClosed]).ok).toBe(true);
  });

  it("validates lease terms against the server's bounds", () => {
    expect(leaseProblem({ amount: 5n, ttl: 30, percent: 50 })).toBeNull();
    expect(leaseProblem({ amount: 0n, ttl: 30, percent: 50 })).not.toBeNull();
    expect(leaseProblem({ amount: 5n, ttl: 29, percent: 50 })).not.toBeNull();
    expect(leaseProblem({ amount: 5n, ttl: 86_401, percent: 50 })).not.toBeNull();
    expect(leaseProblem({ amount: 5n, ttl: 60, percent: 101 })).not.toBeNull();
    expect(leaseProblem({ amount: 10n ** 18n + 1n, ttl: 60, percent: 50 })).not.toBeNull();
  });

  it("checks the headroom share without rounding", () => {
    expect(leaseFits(50n, 100n, 50)).toBe(true);
    expect(leaseFits(51n, 100n, 50)).toBe(false);
    expect(leaseFits(1n, 0n, 50)).toBe(false);
  });
});
