import { create } from "zustand";
import { persist } from "zustand/middleware";
import { resolvePreset, type TimeRange } from "@/lib/time";

export type ThemePref = "system" | "dark" | "light";
export type LanguagePref = "en" | "ar";

/** Context the user explicitly attached for the agent. Only these fields are ever sent. */
export interface AgentContextItem {
  id: string;
  kind: "range" | "node" | "provider" | "model" | "project" | "customer" | "request" | "interval" | "alert";
  label: string;
  /** Period filters this item contributes (subset of the API Period). */
  filter?: { node?: string; provider?: string; model?: string; tag?: string; value?: string; start?: string; end?: string };
}

interface UiState {
  theme: ThemePref;
  language: LanguagePref;
  sidebarCollapsed: boolean;
  density: "compact" | "comfortable";
  /** Opt-in preview of the Finance design direction across the console. Off unless the user turns it on. */
  designPreview: boolean;
  range: TimeRange;
  agentOpen: boolean;
  agentContext: AgentContextItem[];
  agentDraft: string | null;
  requestColumns: Record<string, boolean>;
  rememberedOrgs: { id: string; name: string }[];
  paletteOpen: boolean;
  shortcutsOpen: boolean;
  notificationsSeenAt: string | null;
  setTheme: (t: ThemePref) => void;
  setLanguage: (language: LanguagePref) => void;
  toggleSidebar: () => void;
  setDensity: (d: "compact" | "comfortable") => void;
  setDesignPreview: (on: boolean) => void;
  setRange: (r: TimeRange) => void;
  setAgentOpen: (open: boolean) => void;
  addAgentContext: (item: AgentContextItem) => void;
  removeAgentContext: (id: string) => void;
  clearAgentContext: () => void;
  askAgent: (question: string | null, context?: AgentContextItem[]) => void;
  consumeDraft: () => string | null;
  setRequestColumns: (c: Record<string, boolean>) => void;
  rememberOrg: (org: { id: string; name: string }) => void;
  forgetOrg: (id: string) => void;
  setPaletteOpen: (o: boolean) => void;
  setShortcutsOpen: (o: boolean) => void;
  markNotificationsSeen: () => void;
}

export const useUi = create<UiState>()(
  persist(
    (set, get) => ({
      theme: "system",
      language: "en",
      sidebarCollapsed: false,
      density: "compact",
      designPreview: false,
      range: resolvePreset("30d"),
      agentOpen: false,
      agentContext: [],
      agentDraft: null,
      requestColumns: {},
      rememberedOrgs: [],
      paletteOpen: false,
      shortcutsOpen: false,
      notificationsSeenAt: null,
      setTheme: (theme) => set({ theme }),
      setLanguage: (language) => set({ language }),
      toggleSidebar: () => set((s) => ({ sidebarCollapsed: !s.sidebarCollapsed })),
      setDensity: (density) => set({ density }),
      setDesignPreview: (designPreview) => set({ designPreview }),
      setRange: (range) => set({ range }),
      setAgentOpen: (agentOpen) => set({ agentOpen }),
      addAgentContext: (item) => set((s) => ({ agentContext: [...s.agentContext.filter((c) => c.kind !== item.kind), item] })),
      removeAgentContext: (id) => set((s) => ({ agentContext: s.agentContext.filter((c) => c.id !== id) })),
      clearAgentContext: () => set({ agentContext: [] }),
      askAgent: (question, context) =>
        set((s) => ({
          agentOpen: true,
          agentDraft: question,
          agentContext: context ? [...s.agentContext.filter((c) => !context.some((n) => n.kind === c.kind)), ...context] : s.agentContext,
        })),
      consumeDraft: () => {
        const d = get().agentDraft;
        if (d !== null) set({ agentDraft: null });
        return d;
      },
      setRequestColumns: (requestColumns) => set({ requestColumns }),
      rememberOrg: (org) => set((s) => ({ rememberedOrgs: [org, ...s.rememberedOrgs.filter((o) => o.id !== org.id)].slice(0, 6) })),
      forgetOrg: (id) => set((s) => ({ rememberedOrgs: s.rememberedOrgs.filter((o) => o.id !== id) })),
      setPaletteOpen: (paletteOpen) => set({ paletteOpen }),
      setShortcutsOpen: (shortcutsOpen) => set({ shortcutsOpen }),
      markNotificationsSeen: () => set({ notificationsSeenAt: new Date().toISOString() }),
    }),
    {
      name: "ug.ui",
      version: 1,
      // Preferences only. No credentials, CSRF tokens, financial data or conversation content.
      partialize: (s) => ({
        theme: s.theme,
        language: s.language,
        sidebarCollapsed: s.sidebarCollapsed,
        density: s.density,
        designPreview: s.designPreview,
        range: s.range,
        requestColumns: s.requestColumns,
        rememberedOrgs: s.rememberedOrgs,
        notificationsSeenAt: s.notificationsSeenAt,
      }),
      onRehydrateStorage: () => (state) => {
        if (state && state.range.preset !== "custom") state.range = resolvePreset(state.range.preset);
      },
    },
  ),
);

export function applyTheme(pref: ThemePref) {
  const resolved = pref === "system" ? (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark") : pref;
  document.documentElement.dataset.theme = resolved;
  return resolved;
}
