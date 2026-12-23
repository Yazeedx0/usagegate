import { describe, expect, it } from "vitest";
import type * as T from "@/api/types";
import { createDemoApi } from "./api";

async function setup() {
  const api = createDemoApi();
  await api.me();
  const budgets = (await api.records("budgets", { limit: 500 })).items as T.BudgetNodeRow[];
  return { api, budgets };
}

describe("demo failure policies", () => {
  it("offers all three policies and client leases", async () => {
    const { api } = await setup();
    const caps = await api.capabilities();
    expect(caps.failure_policies).toEqual(["fail_closed", "client_lease", "fail_open"]);
    expect(caps.client_lease).toBe(true);
  });

  it("every budget row carries the policy columns", async () => {
    const { budgets } = await setup();
    for (const b of budgets) {
      expect(["fail_closed", "client_lease", "fail_open"]).toContain(b.failure_policy);
      expect(b.fail_open_acknowledged).toBe(b.failure_policy === "fail_open");
    }
    expect(budgets.some((b) => b.failure_policy === "client_lease")).toBe(true);
    expect(budgets.some((b) => b.failure_policy === "fail_closed")).toBe(true);
  });

  it("refuses fail_open without the acknowledgement", async () => {
    const { api, budgets } = await setup();
    const root = budgets.find((b) => b.parent_id === null)!;
    await expect(api.setFailurePolicy(root.node_id, { version: root.version, reason: "test", policy: "fail_open" })).rejects.toMatchObject({ status: 422 });
  });

  it("refuses fail_open below a fail_closed ancestor and accepts it below a lease", async () => {
    const { api, budgets } = await setup();
    const leased = budgets.find((b) => b.parent_id !== null && b.failure_policy === "client_lease" && budgets.some((c) => c.parent_id === b.node_id))!;
    expect(leased).toBeDefined();
    const child = budgets.find((b) => b.parent_id === leased.node_id)!;
    // Ancestors are the root (client_lease) and the leased project: both allow it.
    const v = await api.setFailurePolicy(child.node_id, { version: child.version, reason: "ok", policy: "fail_open", acknowledge_unbounded_exposure: true });
    expect(v).toBe(child.version + 1);
    const fresh = async () => ((await api.records("budgets", { limit: 500 })).items as T.BudgetNodeRow[]);
    const after = (await fresh()).find((b) => b.node_id === child.node_id)!;
    expect(after.failure_policy).toBe("fail_open");
    expect(after.fail_open_acknowledged).toBe(true);
    // Now make the parent fail closed: the child can no longer be set to fail_open again.
    await api.setFailurePolicy(leased.node_id, { version: leased.version, reason: "tighten", policy: "fail_closed" });
    await expect(api.setFailurePolicy(child.node_id, { version: after.version, reason: "again", policy: "fail_open", acknowledge_unbounded_exposure: true })).rejects.toMatchObject({ status: 422 });
  });

  it("validates lease terms and keeps amounts above 2^53 exact", async () => {
    const { api, budgets } = await setup();
    const node = budgets.find((b) => b.parent_id !== null && b.failure_policy === "fail_closed")!;
    await expect(api.setFailurePolicy(node.node_id, { version: node.version, reason: "t", policy: "client_lease", lease: { amount_nano: 5n, ttl_seconds: 10 } })).rejects.toMatchObject({ status: 422 });
    await expect(api.setFailurePolicy(node.node_id, { version: node.version, reason: "t", policy: "client_lease", lease: null })).rejects.toMatchObject({ status: 422 });
    const big = 9_007_199_254_740_993n;
    await api.setFailurePolicy(node.node_id, { version: node.version, reason: "t", policy: "client_lease", lease: { amount_nano: big, ttl_seconds: 60, max_percent: 40 } });
    const after = ((await api.records("budgets", { limit: 500 })).items as T.BudgetNodeRow[]).find((b) => b.node_id === node.node_id)!;
    expect(BigInt(after.client_lease_amount_nano!)).toBe(big);
    expect(after.client_lease_max_percent).toBe(40);
  });

  it("rejects a stale version with a conflict", async () => {
    const { api, budgets } = await setup();
    const node = budgets[0]!;
    await expect(api.setFailurePolicy(node.node_id, { version: node.version + 5, reason: "t", policy: "fail_closed" })).rejects.toMatchObject({ kind: "conflict" });
  });

  it("lists client leases whose amounts split into used, held and uncertain parts", async () => {
    const { api } = await setup();
    const leases = (await api.records("client-leases")).items as T.ClientLeaseRow[];
    expect(leases.length).toBeGreaterThan(0);
    for (const l of leases) {
      const parts = BigInt(l.debited_nano) + BigInt(l.outstanding_nano) + BigInt(l.stranded_nano);
      expect(parts <= BigInt(l.amount_nano)).toBe(true);
      if (l.state === "HELD") expect(BigInt(l.debited_nano) + BigInt(l.outstanding_nano)).toBe(BigInt(l.amount_nano));
    }
    expect(leases.some((l) => l.state === "UNCERTAIN" && BigInt(l.stranded_nano) > 0n)).toBe(true);
  });
});
