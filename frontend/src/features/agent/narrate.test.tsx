import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { createDemoApi } from "@/demo/api";
import type { TurnState } from "./store";
import { narrate } from "./results";
import { detectLang } from "./i18n";
import { resolveAgentPeriod } from "./useInvestigation";

async function investigate(question: string): Promise<TurnState> {
  const api = createDemoApi();
  const now = Date.now();
  const range = { preset: "30d", start: new Date(now - 30 * 86_400_000).toISOString(), end: new Date(now).toISOString() } as const;
  const { period, label } = resolveAgentPeriod(question, range as never, []);
  const turn: TurnState = { id: "t", question, lang: detectLang(question), period, periodLabel: label, contextLabels: [], status: "streaming", steps: [], startedAt: now };
  for await (const ev of api.ask("c", question, period, new AbortController().signal)) {
    if (ev.event === "tool") turn.steps.push({ tool: ev.data.tool, percent: ev.data.percent, status: "running" });
    if (ev.event === "result") {
      const step = [...turn.steps].reverse().find((s) => s.tool === ev.data.tool);
      if (step) Object.assign(step, { status: "done", data: ev.data.data });
    }
    if (ev.event === "complete") turn.status = "complete";
  }
  return turn;
}

describe("agent narrative", () => {
  it("states the yesterday spike only from tool results, in English", async () => {
    const turn = await investigate("Why did our AI spending increase yesterday?");
    expect(turn.status).toBe("complete");
    const { container } = render(<div>{narrate(turn)}</div>);
    const text = container.textContent ?? "";
    expect(text).toMatch(/up 47\.0%/);
    expect(text).not.toMatch(/NaN|undefined|Infinity/);
    // Every narrated sentence is backed by a completed tool step.
    expect(turn.steps.every((s) => s.status === "done" && s.data !== undefined)).toBe(true);
  }, 30_000);

  it("answers Arabic questions in Arabic with the same figures", async () => {
    const turn = await investigate("ليش ارتفعت الفاتورة مبارح؟");
    expect(turn.lang).toBe("ar");
    const { container } = render(<div>{narrate(turn)}</div>);
    const text = container.textContent ?? "";
    expect(text).toMatch(/47\.0%/);
    expect(text).toMatch(/[\u0600-\u06FF]/);
  }, 30_000);
});
