import { describe, expect, it } from "vitest";
import { AR } from "./ar";
import { translate } from "./index";

// Vite inlines every source file as text so the check needs no Node file APIs.
const files = import.meta.glob<string>(["../**/*.ts", "../**/*.tsx", "!../**/*.test.*", "!../demo/**", "!../test/**"], { query: "?raw", import: "default", eager: true });

describe("Arabic interface text", () => {
  it("translates by English wording and falls back to English", () => {
    expect(translate("ar", "Budgets")).toBe("الميزانيات");
    expect(translate("en", "Budgets")).toBe("Budgets");
    expect(translate("ar", "A string nobody translated")).toBe("A string nobody translated");
  });

  it("fills placeholders", () => {
    expect(translate("en", "{n} leases", { n: 3 })).toBe("3 leases");
  });

  it("keeps every placeholder of the English text", () => {
    for (const [en, ar] of Object.entries(AR)) {
      const holders = (s: string) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort().join(",");
      expect(holders(ar), en).toBe(holders(en));
      expect(ar.trim().length, en).toBeGreaterThan(0);
    }
  });

  it("has an entry for every literal passed to t()", () => {
    const missing = new Set<string>();
    for (const [file, source] of Object.entries(files)) {
      for (const m of source.matchAll(/\bt\(\s*"((?:[^"\\]|\\.)+)"/g)) {
        const text = m[1]!.replace(/\\"/g, '"');
        if (!(text in AR)) missing.add(`${file}: ${text}`);
      }
    }
    expect([...missing]).toEqual([]);
  });

  it("navigation labels are all translated", async () => {
    const { NAV } = await import("@/app/nav");
    for (const group of NAV) {
      expect(AR[group.label], group.label).toBeDefined();
      for (const item of group.items) expect(AR[item.label], item.label).toBeDefined();
    }
  });
});
