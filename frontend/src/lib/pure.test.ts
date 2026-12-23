import { describe, expect, it } from "vitest";
import { jsonbText } from "@/demo/api";
import { decimalScaled, perMillion } from "@/features/pricing/catalog";
import { buildQuery, compileSearch } from "@/features/requests/RequestsPage";
import { activeBudgetNodes } from "@/features/shared/filters";
import { findAnomalies } from "@/features/shared/series";

describe("compileSearch", () => {
  it("compiles structured filters to exact jsonb text fragments", () => {
    expect(compileSearch("state", "DENIED")).toBe('"state": "DENIED"');
    expect(compileSearch("model", "gpt-4.1")).toBe('"model_requested": "gpt-4.1"');
    expect(compileSearch("day", "2026-12-20")).toBe('"created_at": "2026-12-20');
    expect(compileSearch("text", "  acme ")).toBe("acme");
    expect(compileSearch("customer", "")).toBe("");
  });
  it("escapes quotes so a value cannot widen the fragment", () => {
    expect(compileSearch("customer", 'a"b')).toBe('"customer": "a\\"b"');
  });
  it("matches the demo's Postgres-style jsonb text", () => {
    const row = { state: "DENIED", created_at: "2026-12-20T10:00:00.120Z", amount: 5n };
    const text = jsonbText(row);
    expect(text).toBe('{"state": "DENIED", "amount": 5, "created_at": "2026-12-20T10:00:00.12+00:00"}');
    expect(text.includes(compileSearch("state", "DENIED"))).toBe(true);
    expect(text.includes(compileSearch("day", "2026-12-20"))).toBe(true);
  });
});

describe("activeBudgetNodes", () => {
  it("excludes closed budget versions returned by the raw records endpoint", () => {
    const base = {
      node_id: "n1", parent_id: null, name: "Root", version: 2, selector: {}, strict: false,
      suspended: false, window_kind: "lifetime", window_tz: "UTC", window_anchor: null,
      window_seconds: null, escrow: "off", escrow_grant_nano: null, escrow_idle_seconds: null,
      escrow_exact_threshold_nano: null,
    };
    const current = { ...base, limit_nano: "20000000000", valid_from: "2026-12-21T00:00:00Z", valid_to: null };
    const closed = { ...base, version: 1, limit_nano: "10000000000", valid_from: "2026-12-20T00:00:00Z", valid_to: "2026-12-21T00:00:00Z" };
    expect(activeBudgetNodes([closed, current])).toEqual([current]);
  });
});

describe("buildQuery", () => {
  it("combines structured filters, repeated states and time bounds in one request", () => {
    const params = new URLSearchParams("state=HELD&state=DENIED&provider=openai&project=AI+Tutor&feature=chat&customer=acme&agent=tutor&credential=abc123&from=2026-12-01T00:00:00Z&to=2026-12-02T00:00:00Z&order=asc&offset=50");
    expect(buildQuery(params)).toEqual({
      limit: 50,
      offset: 50,
      order: "asc",
      from: "2026-12-01T00:00:00Z",
      to: "2026-12-02T00:00:00Z",
      state: ["HELD", "DENIED"],
      provider: "openai",
      project: "AI Tutor",
      feature: "chat",
      customer: "acme",
      agent: "tutor",
      credential: "abc123",
    });
  });
  it("converts UTC day and hour filters to half-open intervals", () => {
    const day = buildQuery(new URLSearchParams("day=2026-12-20&provider=google"));
    expect(day.from).toBe("2026-12-20T00:00:00.000Z");
    expect(day.to).toBe("2026-12-21T00:00:00.000Z");
    expect(day.provider).toBe("google");
    const hour = buildQuery(new URLSearchParams("hour=2026-12-20T14"));
    expect(hour.from).toBe("2026-12-20T14:00:00.000Z");
    expect(hour.to).toBe("2026-12-20T15:00:00.000Z");
  });
});

describe("price display", () => {
  it("parses decimals exactly and refuses silent truncation", () => {
    expect(decimalScaled("0.000002")).toBe(2_000_000n);
    expect(decimalScaled("1.5")).toBe(1_500_000_000_000n);
    expect(decimalScaled("0.0000000000001")).toBeNull();
    expect(decimalScaled("0.1000000000000")).toBe(100_000_000_000n);
    expect(decimalScaled("abc")).toBeNull();
  });
  it("rounds per-million prices half-even only at display", () => {
    expect(perMillion({ usd_per_block: "0.000002", unit_block: 1 })).toBe("$2.00");
    expect(perMillion({ usd_per_block: "0.0025", unit_block: 1000 })).toBe("$2.50");
    // 1/3 per million → 0.333333
    expect(perMillion({ usd_per_block: "0.000001", unit_block: 3 })).toBe("$0.333333");
    // exact tie at the 7th digit rounds to even: 0.0000005 → 0.000000 ; 0.0000015 → 0.000002
    expect(perMillion({ usd_per_block: "0.0000000000005", unit_block: 1 })).toBe("0.0000000000005");
    expect(perMillion({ usd_per_block: "0.000000000001", unit_block: 2 })).toBe("$0.00");
    expect(perMillion({ usd_per_block: "0.000000000003", unit_block: 2 })).toBe("$0.000002");
  });
});

describe("findAnomalies", () => {
  it("flags a clear spike and ignores ordinary noise", () => {
    const base = [100, 104, 98, 101, 99, 103, 97, 100, 102, 98, 101, 99, 100, 103].map(BigInt);
    expect(findAnomalies([...base, 147n])).toEqual([14]);
    expect(findAnomalies([...base, 106n])).toEqual([]);
  });
  it("never flags against an all-zero history", () => {
    expect(findAnomalies([0n, 0n, 0n, 0n, 0n, 0n, 0n, 0n, 5n])).toEqual([]);
  });
});
