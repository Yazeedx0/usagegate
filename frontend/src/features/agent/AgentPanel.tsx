import { History, Maximize2, Plus, X } from "lucide-react";
import { useEffect, useRef } from "react";
import { useNavigate } from "react-router";
import { IconButton } from "@/design/primitives";
import { Menu, MenuContent, MenuItem, MenuLabel, MenuTrigger } from "@/design/overlay";
import { relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { Composer, Suggestions, TurnView } from "./Conversation";
import { useAgentStore } from "./store";
import { resolveAgentPeriod, useInvestigation } from "./useInvestigation";

/** Contextual side panel available on every page. Shares threads with the full workspace. */
export function AgentPanel() {
  const setOpen = useUi((s) => s.setAgentOpen);
  const navigate = useNavigate();
  const threads = useAgentStore((s) => s.threads);
  const activeId = useAgentStore((s) => s.activeId);
  const setActive = useAgentStore((s) => s.setActive);
  const newThread = useAgentStore((s) => s.newThread);
  const thread = threads.find((t) => t.id === activeId) ?? null;
  const { ask, stop, retry } = useInvestigation(thread?.id ?? null);
  const scroller = useRef<HTMLDivElement>(null);
  const last = thread?.turns[thread.turns.length - 1];
  const busy = last?.status === "streaming";

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [thread?.turns.length, last?.steps.length, last?.status]);

  const submit = (q: string) => {
    const { range, agentContext } = useUi.getState();
    const resolved = resolveAgentPeriod(q, range, agentContext);
    const id = ask(q, resolved, agentContext.filter((c) => c.kind !== "range").map((c) => c.label));
    if (!thread) setActive(id);
  };

  return (
    <div className="flex h-full w-full flex-col bg-bg-1">
      <div className="flex h-12 shrink-0 items-center gap-1 border-b border-line px-3">
        <span className="min-w-0 flex-1 truncate text-sm font-[600]">{thread?.title ?? "FinOps agent"}</span>
        <Menu>
          <MenuTrigger asChild><IconButton label="Conversation history" disabled={!threads.length}><History className="size-4" /></IconButton></MenuTrigger>
          <MenuContent className="w-72">
            <MenuLabel>This session</MenuLabel>
            {threads.map((t) => (
              <MenuItem key={t.id} onSelect={() => setActive(t.id)} shortcut={relative(t.updatedAt)}>{t.title}</MenuItem>
            ))}
          </MenuContent>
        </Menu>
        <IconButton label="New conversation" onClick={() => newThread()}><Plus className="size-4" /></IconButton>
        <IconButton label="Open full workspace" onClick={() => { setOpen(false); navigate("/agent"); }}><Maximize2 className="size-4" /></IconButton>
        <IconButton label="Close agent panel" onClick={() => setOpen(false)}><X className="size-4" /></IconButton>
      </div>
      <div ref={scroller} className="min-h-0 flex-1 space-y-6 overflow-y-auto px-3 py-4">
        {!thread || thread.turns.length === 0 ? (
          <div className="px-1">
            <h2 className="text-[15px] font-[600]">Investigate spending</h2>
            <p className="mt-1 text-[13px] text-fg-3">Answers are built only from server tool results: spend, budgets, models, customers, retries. English or Arabic.</p>
            <div className="mt-4"><Suggestions onPick={submit} lang="all" /></div>
          </div>
        ) : (
          thread.turns.map((t) => <TurnView key={t.id} turn={t} onStop={() => stop(t)} onRetry={() => retry(t)} />)
        )}
      </div>
      <Composer onSubmit={submit} busy={busy} onStop={() => last && stop(last)} autoFocus compact />
    </div>
  );
}
