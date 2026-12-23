import { useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { useApi } from "@/api/context";
import { describeError, isApiError } from "@/api/errors";
import { period as makePeriod } from "@/api/queries";
import type { PeriodInput } from "@/api/types";
import { rangeLabel, resolvePreset, type TimeRange } from "@/lib/time";
import type { AgentContextItem } from "@/state/ui";
import { detectLang } from "./i18n";
import { useAgentStore, type TurnState } from "./store";

const controllers = new Map<string, AbortController>();

/**
 * The period is explicit and visible. A question that names a relative day ("yesterday",
 * "مبارح") selects that day; otherwise the attached context or the global range is used.
 */
export function resolveAgentPeriod(question: string, range: TimeRange, context: AgentContextItem[]): { period: PeriodInput; label: string } {
  const q = question.toLowerCase();
  const interval = context.find((c) => c.filter?.start && c.filter?.end);
  let r: TimeRange = range;
  let label = rangeLabel(range);
  if (interval?.filter?.start && interval.filter.end) {
    r = { preset: "custom", start: interval.filter.start, end: interval.filter.end };
    label = interval.label;
  } else if (/yesterday|مبارح|امبارح|أمس/.test(q)) {
    r = resolvePreset("yesterday");
    label = "Yesterday";
  } else if (/today|اليوم/.test(q)) {
    r = resolvePreset("today");
    label = "Today";
  } else if (/last week|past week|this week|7 days|أسبوع|اسبوع/.test(q)) {
    r = resolvePreset("7d");
    label = "Last 7 days";
  } else if (/this month|month|الشهر|شهر/.test(q)) {
    r = resolvePreset("mtd");
    label = "Month to date";
  }
  const filters: Partial<PeriodInput> = {};
  for (const c of context) {
    if (!c.filter) continue;
    if (c.filter.node) filters.node = c.filter.node;
    if (c.filter.provider) filters.provider = c.filter.provider;
    if (c.filter.model) filters.model = c.filter.model;
    if (c.filter.tag && c.filter.value) {
      filters.tag = c.filter.tag;
      filters.value = c.filter.value;
    }
  }
  return { period: makePeriod(r, { ...filters, group: "day" }), label };
}

export function useInvestigation(threadId: string | null) {
  const api = useApi();
  const client = useQueryClient();
  const upsert = useAgentStore((s) => s.upsertTurn);
  const patch = useAgentStore((s) => s.patchTurn);

  const run = useCallback(
    async (thread: string, turn: TurnState) => {
      const controller = new AbortController();
      controllers.set(turn.id, controller);
      upsert(thread, turn);
      try {
        for await (const ev of api.ask(thread, turn.question, turn.period, controller.signal)) {
          switch (ev.event) {
            case "started":
              patch(thread, turn.id, (t) => ({ ...t, serverTurn: ev.data.turn }));
              break;
            case "tool":
              patch(thread, turn.id, (t) => ({ ...t, steps: [...t.steps, { tool: ev.data.tool, percent: ev.data.percent, status: "running" }] }));
              break;
            case "result":
              patch(thread, turn.id, (t) => {
                const steps = [...t.steps];
                const idx = steps.map((s) => s.tool).lastIndexOf(ev.data.tool);
                if (idx >= 0) steps[idx] = { ...steps[idx]!, status: "done", data: ev.data.data };
                else steps.push({ tool: ev.data.tool, percent: 100, status: "done", data: ev.data.data });
                return { ...t, steps };
              });
              break;
            case "complete":
              patch(thread, turn.id, (t) => ({ ...t, status: "complete", summary: ev.data }));
              break;
            case "failed":
              patch(thread, turn.id, (t) => ({ ...t, status: "failed", error: ev.data.detail }));
              break;
            case "cancelled":
              patch(thread, turn.id, (t) => ({ ...t, status: "cancelled" }));
              break;
          }
        }
        patch(thread, turn.id, (t) => (t.status === "streaming" ? { ...t, status: "failed", error: "The stream ended before the investigation completed." } : t));
      } catch (error) {
        const aborted = controller.signal.aborted || (isApiError(error) && error.kind === "aborted");
        patch(thread, turn.id, (t) => ({
          ...t,
          status: aborted ? "cancelled" : "failed",
          error: aborted ? undefined : isApiError(error) && error.status === 503 ? `${error.message}. The agent needs a metered planner model configured by an operator.` : describeError(error),
          steps: t.steps.map((s) => (s.status === "running" ? { ...s, status: "done" } : s)),
        }));
      } finally {
        controllers.delete(turn.id);
        void client.invalidateQueries({ queryKey: ["agent-history", thread] });
      }
    },
    [api, client, upsert, patch],
  );

  const ask = useCallback(
    (question: string, resolved: { period: PeriodInput; label: string }, contextLabels: string[]) => {
      const thread = threadId ?? useAgentStore.getState().newThread();
      const turn: TurnState = {
        id: crypto.randomUUID(),
        question,
        lang: detectLang(question),
        period: resolved.period,
        periodLabel: resolved.label,
        contextLabels,
        status: "streaming",
        steps: [],
        startedAt: Date.now(),
      };
      void run(thread, turn);
      return thread;
    },
    [threadId, run],
  );

  const stop = useCallback(
    (turn: TurnState) => {
      controllers.get(turn.id)?.abort();
      if (turn.serverTurn) void api.cancelTurn(turn.serverTurn).catch(() => undefined);
    },
    [api],
  );

  const retry = useCallback(
    (turn: TurnState) => {
      if (!threadId) return;
      void run(threadId, { ...turn, id: crypto.randomUUID(), status: "streaming", steps: [], summary: undefined, error: undefined, startedAt: Date.now() });
    },
    [threadId, run],
  );

  return { ask, stop, retry };
}
