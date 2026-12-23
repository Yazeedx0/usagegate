import { create } from "zustand";
import type { AgentSummary, AgentTool, PeriodInput } from "@/api/types";
import type { Lang } from "./i18n";

export interface StepState {
  tool: AgentTool;
  percent: number;
  status: "running" | "done";
  data?: unknown;
}

export interface TurnState {
  id: string;
  serverTurn?: string;
  question: string;
  lang: Lang;
  period: PeriodInput;
  periodLabel: string;
  contextLabels: string[];
  status: "streaming" | "complete" | "failed" | "cancelled";
  steps: StepState[];
  summary?: AgentSummary;
  error?: string;
  startedAt: number;
}

export interface Thread {
  id: string;
  title: string;
  turns: TurnState[];
  updatedAt: number;
}

interface AgentStore {
  threads: Thread[];
  activeId: string | null;
  selectedTurn: string | null;
  newThread: () => string;
  setActive: (id: string) => void;
  selectTurn: (id: string | null) => void;
  upsertTurn: (threadId: string, turn: TurnState) => void;
  patchTurn: (threadId: string, turnId: string, patch: (t: TurnState) => TurnState) => void;
  deleteThread: (id: string) => void;
}

const uuid = () => crypto.randomUUID();

/**
 * Conversations live in memory for this browser session (the server keeps its own history per
 * conversation id). Nothing from a conversation is written to localStorage.
 */
export const useAgentStore = create<AgentStore>((set) => ({
  threads: [],
  activeId: null,
  selectedTurn: null,
  newThread: () => {
    const id = uuid();
    set((s) => ({ threads: [{ id, title: "New investigation", turns: [], updatedAt: Date.now() }, ...s.threads], activeId: id, selectedTurn: null }));
    return id;
  },
  setActive: (id) => set({ activeId: id, selectedTurn: null }),
  selectTurn: (selectedTurn) => set({ selectedTurn }),
  upsertTurn: (threadId, turn) =>
    set((s) => ({
      threads: s.threads.map((t) =>
        t.id === threadId
          ? { ...t, title: t.turns.length ? t.title : turn.question.slice(0, 60), turns: [...t.turns.filter((x) => x.id !== turn.id), turn], updatedAt: Date.now() }
          : t,
      ),
      selectedTurn: turn.id,
    })),
  patchTurn: (threadId, turnId, patch) =>
    set((s) => ({
      threads: s.threads.map((t) => (t.id === threadId ? { ...t, turns: t.turns.map((x) => (x.id === turnId ? patch(x) : x)), updatedAt: Date.now() } : t)),
    })),
  deleteThread: (id) => set((s) => ({ threads: s.threads.filter((t) => t.id !== id), activeId: s.activeId === id ? null : s.activeId })),
}));
