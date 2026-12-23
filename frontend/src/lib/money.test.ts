import { describe, expect, it } from "vitest";
import { parseJson, stringifyJson } from "./json";
import {
  changeTenthsPercent,
  divHalfEven,
  formatTenthsPercent,
  formatUsd,
  nano,
  parseUsdInput,
  shareTenths,
  toUsdInput,
} from "./money";

describe("nano parsing", () => {
  it("keeps integers above 2^53 exact", () => {
    expect(nano("1000000000000000000")).toBe(10n ** 18n);
    expect(nano("9007199254740993")).toBe(9007199254740993n);
  });
  it("distinguishes unknown from zero", () => {
    expect(nano(null)).toBeNull();
    expect(nano(undefined)).toBeNull();
    expect(nano("0")).toBe(0n);
  });
  it("rounds decimal aggregates half-even to whole nano", () => {
    expect(nano("239843478.26086957")).toBe(239843478n);
    expect(nano("10.5")).toBe(10n);
    expect(nano("11.5")).toBe(12n);
    expect(nano("10.50001")).toBe(11n);
  });
  it("refuses unsafe JS numbers", () => {
    expect(() => nano(2 ** 60)).toThrow(RangeError);
  });
});

describe("formatUsd", () => {
  it("formats adaptively", () => {
    expect(formatUsd(1_234_567_891_234n)).toBe("$1,234.57");
    expect(formatUsd(30_000_000n)).toBe("$0.0300");
    expect(formatUsd(1_234n)).toBe("$0.000001");
    expect(formatUsd(0n)).toBe("$0.00");
    expect(formatUsd(null)).toBe("—");
  });
  it("rounds half-even at the display boundary", () => {
    expect(formatUsd(5_000_000n, { digits: 2 })).toBe("$0.00"); // 0.005 → 0.00 (even)
    expect(formatUsd(15_000_000n, { digits: 2 })).toBe("$0.02"); // 0.015 → 0.02 (even)
    expect(formatUsd(25_000_000n, { digits: 2 })).toBe("$0.02");
  });
  it("signs deltas with a true minus", () => {
    expect(formatUsd(-500_000_000_000n, { signed: true })).toBe("−$500.00");
    expect(formatUsd(500_000_000_000n, { signed: true })).toBe("+$500.00");
  });
  it("compacts large values", () => {
    expect(formatUsd(12_400n * 10n ** 9n, { compact: true })).toBe("$12.4K");
    expect(formatUsd(3_100_000n * 10n ** 9n, { compact: true })).toBe("$3.10M");
    expect(formatUsd(999n * 10n ** 9n, { compact: true })).toBe("$999.00");
  });
  it("exact 9-digit representation", () => {
    expect(formatUsd(10n ** 18n + 1n, { digits: 9 })).toBe("$1,000,000,000.000000001");
  });
});

describe("ratios", () => {
  it("computes change in tenths of a percent", () => {
    expect(changeTenthsPercent(147n, 100n)).toBe(470n);
    expect(formatTenthsPercent(470n)).toBe("+47.0%");
    expect(formatTenthsPercent(-125n)).toBe("−12.5%");
    expect(changeTenthsPercent(5n, 0n)).toBeNull();
  });
  it("divides half-even with signs", () => {
    expect(divHalfEven(5n, 2n)).toBe(2n);
    expect(divHalfEven(7n, 2n)).toBe(4n);
    expect(divHalfEven(-7n, 2n)).toBe(-4n);
  });
  it("computes utilization share", () => {
    expect(shareTenths(650n, 1000n)).toBe(650n);
    expect(shareTenths(1n, 0n)).toBeNull();
  });
});

describe("input parsing", () => {
  it("parses user USD without floats", () => {
    expect(parseUsdInput("1,500.25")).toBe(1_500_250_000_000n);
    expect(parseUsdInput("0.000000001")).toBe(1n);
    expect(parseUsdInput("1.0000000001")).toBeNull();
    expect(parseUsdInput("abc")).toBeNull();
    expect(toUsdInput(1_500_250_000_000n)).toBe("1500.25");
    expect(toUsdInput(1n)).toBe("0.000000001");
  });
});

describe("bigint-safe JSON", () => {
  it("re-quotes unsafe integers but leaves strings and safe numbers", () => {
    const parsed = parseJson<{ a: string; b: number; c: string; d: number[] }>(
      '{"a":12345678901234567890,"b":42,"c":"12345678901234567890","d":[1.5,-9007199254740993]}',
    );
    expect(parsed.a).toBe("12345678901234567890");
    expect(parsed.b).toBe(42);
    expect(parsed.c).toBe("12345678901234567890");
    expect(parsed.d).toEqual([1.5, "-9007199254740993"]);
  });
  it("handles escaped quotes inside strings", () => {
    expect(parseJson<{ s: string; n: string }>('{"s":"x\\"12345678901234567890","n":12345678901234567890}')).toEqual({
      s: 'x"12345678901234567890',
      n: "12345678901234567890",
    });
  });
  it("writes bigint as bare integer literals", () => {
    expect(stringifyJson({ limit_nano: 10n ** 18n, reason: "x" })).toBe(
      '{"limit_nano":1000000000000000000,"reason":"x"}',
    );
  });
});
