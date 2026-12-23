import { describe, expect, it } from "vitest";
import { changeTenthsPercent, formatTenthsPercent, formatUsd } from "@/lib/money";
import { createDemoApi } from "./api";
import { DAY_MS } from "./world";

// The demo world is anchored to the real clock, so "yesterday" must be too.
const day = (offset: number) => {
  const start = Math.floor(Date.now() / DAY_MS) * DAY_MS + offset * DAY_MS;
  return { start: new Date(start).toISOString(), end: new Date(start + DAY_MS).toISOString() };
};

describe("demo scenario", () => {
  const api = createDemoApi();

  it("yesterday is +47.0% over the day before", async () => {
    await api.me();
    const o = await api.overview({ ...day(-1), group: "day" });
    const change = changeTenthsPercent(BigInt(o.current.confirmed_nano), BigInt(o.previous.confirmed_nano));
    expect(formatTenthsPercent(change)).toBe("+47.0%");
  });

  it("grouped totals reconcile with overview totals", async () => {
    const period = { start: new Date(Date.now() - 30 * DAY_MS).toISOString(), end: new Date().toISOString() };
    const o = await api.overview({ ...period, group: "day" });
    for (const group of ["project", "model", "provider", "customer", "day"] as const) {
      const r = await api.spending({ ...period, group, limit: 500 });
      const total = r.points.reduce((s, p) => s + BigInt(p.confirmed_nano ?? "0"), 0n);
      expect(total, group).toBe(BigInt(o.current.confirmed_nano));
    }
    const retry = await api.spending({ ...period, group: "retry" });
    expect(retry.points.reduce((s, p) => s + BigInt(p.confirmed_nano ?? "0"), 0n)).toBe(BigInt(o.current.confirmed_nano));
  });

  it("budget counters match spending in the window", async () => {
    const budgets = await api.records("budgets");
    const counters = await api.records("counters");
    const root = budgets.items.find((b) => b.parent_id === null)!;
    const rootCounter = counters.items.find((c) => c.node_id === root.node_id)!;
    const monthStart = new Date(Date.UTC(new Date().getUTCFullYear(), new Date().getUTCMonth(), 1)).toISOString();
    const o = await api.overview({ start: monthStart, end: new Date(Date.now() + DAY_MS).toISOString(), group: "day" });
    expect(rootCounter.spent_nano).toBe(o.current.confirmed_nano);
    console.info("root", formatUsd(BigInt(rootCounter.spent_nano)), "of", formatUsd(BigInt(root.limit_nano)));
    for (const b of budgets.items) {
      const c = counters.items.filter((x) => x.node_id === b.node_id).reduce((s, x) => s + BigInt(x.spent_nano), 0n);
      console.info(b.name, formatUsd(c), "/", formatUsd(BigInt(b.limit_nano)));
    }
  });

  it("request detail is consistent with its row", async () => {
    const page = await api.records("requests", { limit: 50 });
    const settled = page.items.find((r) => r.state === "SETTLED_EXACT")!;
    const d = await api.requestDetail(settled.reservation_id);
    expect(d.request.charged_nano).toBe(settled.charged_nano);
    const debit = d.postings.filter((p) => BigInt(p.amount_nano) > 0n).reduce((s, p) => s + BigInt(p.amount_nano), 0n);
    const credit = d.postings.filter((p) => BigInt(p.amount_nano) < 0n).reduce((s, p) => s + BigInt(p.amount_nano), 0n);
    expect(debit + credit).toBe(0n);
    expect(debit).toBe(BigInt(settled.charged_nano));
  });

  it("approving a proposal changes the budget and writes audit history", async () => {
    const budgets = await api.records("budgets");
    const tutor = budgets.items.find((b) => b.name === "AI Tutor")!;
    const p = await api.propose({ node: tutor.node_id, operation: "increase", percent: 50, reason: "Grading launch" });
    expect(BigInt(p.after.limit_nano!)).toBe((BigInt(tutor.limit_nano) * 150n) / 100n);
    const decided = await api.decide(p.id, "approve");
    expect(decided.state).toBe("approved");
    await expect(api.decide(p.id, "approve")).rejects.toMatchObject({ kind: "conflict" });
    const after = (await api.records("budgets")).items.find((b) => b.node_id === tutor.node_id)!;
    expect(after.limit_nano).toBe(p.after.limit_nano);
    const audit = await api.records("audit", { q: "approval" });
    expect(audit.items.length).toBeGreaterThan(0);
  });

  it("customer plan transitions preserve materialized budgets and bulk import stays lazy", async () => {
    const plans = (await api.records("plans", { limit: 50 })).items;
    const starter = plans.find((p) => p.name === "Starter")!;
    const pro = plans.find((p) => p.name === "Pro")!;
    const customers = (await api.records("customers", { limit: 100 })).items;
    const target = customers.find((c) => c.external_id !== "brightpath")!;
    const before = await api.customerDetail(target.external_id);
    const version = await api.saveCustomer(target.external_id, { version: target.version, reason: "Upgrade", plan: pro.plan_id, timezone: "UTC", overrides: { day: 10_000_000_000n }, suspended: false });
    expect(version).toBe(target.version + 1);
    const after = await api.customerDetail(target.external_id);
    expect(after.customer.plan_id).toBe(pro.plan_id);
    expect(after.nodes.length).toBeGreaterThan(0);
    expect(before.nodes[0]?.counters?.[0]?.spent_nano).toBe(after.nodes[0]?.counters?.[0]?.spent_nano);
    const bulk = await api.bulkCustomers({ version: 0, reason: "Bulk", plan: starter.plan_id, timezone: "UTC", external_ids: ["new-a", "new-b", "new-a"] });
    expect(bulk).toEqual({ created: 2, updated: 0, total: 2 });
    const updatedPlans = (await api.records("plans", { limit: 50 })).items;
    expect(updatedPlans.length).toBeGreaterThanOrEqual(plans.length);
  });

  it("notification diagnostics and redrive are coherent", async () => {
    const alerts = (await api.records("alerts", { limit: 20 })).items;
    const failed = alerts.find((a) => !a.delivered_at)!;
    const diag = await api.notificationDiagnostics();
    expect(diag.totals.failed_attempts).toBeGreaterThan(0);
    const result = await api.redriveAlert(failed.alert_id, { channel: "webhook", reason: "Operator retry" });
    expect(result.redrive_id).toBeTruthy();
    const next = await api.notificationDiagnostics();
    expect(next.totals.pending_redrives).toBe(diag.totals.pending_redrives + 1);
  });

  it("E2 estimates are recorded without changing confirmed charge", async () => {
    const requests = (await api.records("requests", { limit: 100 })).items;
    const row = requests.find((r) => r.state === "UNCERTAIN" || r.state === "PARTIAL") ?? requests[0]!;
    const before = row.charged_nano;
    const id = await api.recordEstimate(row.reservation_id, { version: 0, reason: "Estimate", amount_nano: 5_000_000_000n, source: "sdk-estimate", usage: {} });
    expect(id).toBeTruthy();
    const after = (await api.records("requests", { limit: 100 })).items.find((r) => r.reservation_id === row.reservation_id)!;
    expect(after.charged_nano).toBe(before);
  });
});
