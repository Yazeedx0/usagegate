import { describe, expect, it } from "vitest";
import type { BudgetNodeRow, CounterRow } from "@/api/types";
import { openCounters } from "./budget";
import { bindingBudget, buildBudgetTree, conditionOf } from "./budgetModel";

const NOW = Date.parse("2026-12-22T12:00:00Z");
const usd = (n: number) => (BigInt(n) * 1_000_000_000n).toString();

const node = (id: string, over: Partial<BudgetNodeRow> = {}): BudgetNodeRow => ({
  node_id: id, parent_id: null, name: id, version: 1, selector: {}, strict: false, suspended: false, window_kind: "month", window_tz: "UTC",
  window_anchor: null, window_seconds: null, limit_nano: usd(100), escrow: "off", escrow_grant_nano: null, escrow_idle_seconds: null,
  escrow_exact_threshold_nano: null, valid_from: "2026-01-01T00:00:00Z", valid_to: null, ...over,
});
const counter = (id: string, over: Partial<CounterRow> = {}): CounterRow => ({
  node_id: id, scope_key: "", window_id: "month:2026-12", window_start: "2026-12-01T00:00:00Z", window_end: "2027-01-01T00:00:00Z",
  limit_nano: usd(100), held_nano: "0", spent_nano: "0", uncertain_nano: "0", provisional_nano: "0", escrow_nano: "0", escrow_on: false,
  suspended: false, config_version: 1, ...over,
});
const tree = (nodes: BudgetNodeRow[], counters: CounterRow[]) => buildBudgetTree(nodes, counters, [], [], NOW);

describe("budget model", () => {
  it("ignores counters from closed windows", () => {
    const old = counter("a", { window_id: "month:2026-11", window_start: "2026-11-01T00:00:00Z", window_end: "2026-12-01T00:00:00Z", spent_nano: usd(90) });
    const a = tree([node("a")], [old, counter("a", { spent_nano: usd(10) })]).statuses.get("a")!;
    expect(a.committed).toBe(10_000_000_000n);
    expect(a.perScope).toBe(false);
  });

  it("ignores counters from an earlier window revision", () => {
    const rows = [counter("a"), counter("a", { window_id: "month:2026-12:r1" })];
    expect(openCounters(node("a", { window_revision: 1 }), rows, NOW).map((c) => c.window_id)).toEqual(["month:2026-12:r1"]);
    expect(openCounters(node("a"), rows, NOW).map((c) => c.window_id)).toEqual(["month:2026-12"]);
  });

  it("separates provisional from confirmed and keeps the parts disjoint", () => {
    const a = tree([node("a")], [counter("a", { spent_nano: usd(30), provisional_nano: usd(5), held_nano: usd(3), uncertain_nano: usd(2) })]).statuses.get("a")!;
    expect(a.confirmed).toBe(25_000_000_000n);
    expect(a.confirmed + a.provisional + a.held + a.uncertain).toBe(a.committed);
    expect(a.available).toBe(65_000_000_000n);
  });

  it("reports the fullest scope of a per-scope budget", () => {
    const a = tree([node("a", { selector: { customer: "*" } })], [
      counter("a", { scope_key: '{"customer":"x"}', spent_nano: usd(20) }),
      counter("a", { scope_key: '{"customer":"y"}', spent_nano: usd(70) }),
    ]).statuses.get("a")!;
    expect(a.perScope).toBe(true);
    expect(a.scopes.map((s) => s.label)).toEqual(["y", "x"]);
    expect(a.committed).toBe(70_000_000_000n);
  });

  it("finds the ancestor that blocks first, and suspension before capacity", () => {
    const nodes = [node("root"), node("child", { parent_id: "root" })];
    const counters = [counter("root", { spent_nano: usd(95) }), counter("child", { spent_nano: usd(10) })];
    const t = tree(nodes, counters);
    expect(bindingBudget(t.statuses.get("child")!, t.statuses).node.node_id).toBe("root");
    const s = tree([node("root"), node("child", { parent_id: "root", suspended: true })], counters);
    expect(bindingBudget(s.statuses.get("child")!, s.statuses).node.node_id).toBe("child");
  });

  it("treats a node whose parent is not visible as a root", () => {
    expect(tree([node("c", { parent_id: "hidden" })], []).roots).toEqual(["c"]);
  });

  it("marks a budget full, near its threshold, or stopped", () => {
    const at = (spent: number, over: Partial<BudgetNodeRow> = {}) => conditionOf(tree([node("a", over)], [counter("a", { spent_nano: usd(spent) })]).statuses.get("a")!);
    expect([at(10), at(80), at(100), at(10, { suspended: true })]).toEqual(["open", "near", "full", "stopped"]);
  });
});
