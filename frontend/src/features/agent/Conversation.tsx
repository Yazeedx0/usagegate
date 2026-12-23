import { ArrowUp, Check, ChevronDown, CircleStop, Loader2, RotateCcw, Sparkles, X, FlaskConical, ShieldCheck, CalendarRange } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { useApi } from "@/api/context";
import { useCapabilities } from "@/api/queries";
import { Button, IconButton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { useUi } from "@/state/ui";
import { ProposalBuilder } from "./Approval";
import { SUGGESTIONS, T, TOOL_ACTIVITY, detectLang } from "./i18n";
import { StepResult, narrate } from "./results";
import type { TurnState } from "./store";
import { resolveAgentPeriod } from "./useInvestigation";

export function TurnView({ turn, onStop, onRetry, onSelect, selected, expandResults = true }: { turn: TurnState; onStop: () => void; onRetry: () => void; onSelect?: () => void; selected?: boolean; expandResults?: boolean }) {
  const api = useApi();
  const rtl = turn.lang === "ar";
  const t = T[turn.lang];
  const narrative = narrate(turn);
  const suggestion = turn.steps.find((s) => (s.tool === "budget_change" || s.tool === "threshold") && s.status === "done");
  const suggestionTarget = (suggestion?.data as { target?: string | null } | undefined)?.target ?? turn.period.node ?? null;
  const [showProposal, setShowProposal] = useState(false);
  return (
    <article className={cn("group/turn", onSelect && "cursor-default")} aria-label={`Question: ${turn.question}`}>
      <div className="flex justify-end">
        <div dir={rtl ? "rtl" : "ltr"} className="max-w-[88%] rounded-lg rounded-ee-sm bg-bg-3 px-3 py-2 text-[13.5px] leading-[1.55] text-fg-1">
          {turn.question}
        </div>
      </div>
      <div className="mt-1 flex flex-wrap justify-end gap-1 text-[10.5px] text-fg-4">
        <span className="inline-flex items-center gap-1"><CalendarRange className="size-3" />{turn.periodLabel}</span>
        {turn.contextLabels.map((c) => <span key={c}>· {c}</span>)}
      </div>

      <div
        className={cn("mt-3 rounded-lg border bg-bg-1 transition-colors", selected ? "border-accent-line" : "border-line", onSelect && "hover:border-line-strong")}
        onClick={onSelect}
        dir={rtl ? "rtl" : "ltr"}
      >
        <div className="flex items-center justify-between gap-2 px-3 pt-2.5">
          <span className="flex items-center gap-1.5 text-xs font-[560] text-fg-2">
            <Sparkles className="size-3.5 text-accent" />
            {rtl ? "محلل التكاليف" : "FinOps analyst"}
            {api.mode === "demo" ? <Badge tone="provisional" icon={<FlaskConical />} title="Simulated planner in the demo build. Figures still come from the demo query engine.">demo</Badge> : null}
          </span>
          {turn.status === "streaming" ? (
            <Button size="xs" variant="ghost" icon={<CircleStop className="size-3.5" />} onClick={(e) => { e.stopPropagation(); onStop(); }}>{t.stop}</Button>
          ) : turn.status === "failed" || turn.status === "cancelled" ? (
            <Button size="xs" variant="ghost" icon={<RotateCcw className="size-3.5" />} onClick={(e) => { e.stopPropagation(); onRetry(); }}>{t.retry}</Button>
          ) : null}
        </div>

        <ol className="space-y-1 px-3 pt-2" aria-label="Investigation steps" aria-live="polite">
          <AnimatePresence initial={false}>
            {turn.steps.map((s, i) => (
              <motion.li key={`${s.tool}-${i}`} initial={{ opacity: 0, y: 3 }} animate={{ opacity: 1, y: 0 }} className="flex items-center gap-2 text-xs">
                {s.status === "running" ? <Loader2 className="size-3.5 animate-spin text-accent" /> : <Check className="size-3.5 text-ok" />}
                <span className={s.status === "running" ? "text-fg-1" : "text-fg-3"}>{TOOL_ACTIVITY[s.tool]?.[turn.lang] ?? s.tool}</span>
              </motion.li>
            ))}
          </AnimatePresence>
          {turn.status === "streaming" && turn.steps.length === 0 ? (
            <li className="flex items-center gap-2 text-xs text-fg-2"><Loader2 className="size-3.5 animate-spin text-accent" />{rtl ? "عم نخطط للتحليل…" : "Planning the investigation…"}</li>
          ) : null}
        </ol>

        {narrative.length ? (
          <div className="space-y-2 px-3 pb-1 pt-3 text-[13.5px] leading-[1.65] text-fg-1">
            {narrative.map((n, i) => <p key={i}>{n}</p>)}
          </div>
        ) : null}

        {turn.status === "failed" ? <p className="px-3 pt-2 text-[13px] text-danger" role="alert">{t.failed} {turn.error}</p> : null}
        {turn.status === "cancelled" ? <p className="px-3 pt-2 text-xs text-fg-3">{t.cancelled}</p> : null}

        {expandResults ? (
          <div className="space-y-2 px-3 pb-3 pt-2">
            {turn.steps.filter((s) => s.status === "done" && s.data !== undefined && s.tool !== "budget_change" && s.tool !== "threshold").map((s, i) => (
              <EvidenceBlock key={`${s.tool}-${i}`} title={TOOL_ACTIVITY[s.tool]?.[turn.lang] ?? s.tool} defaultOpen={i < 2}>
                <StepResult step={s} turn={turn} />
              </EvidenceBlock>
            ))}
          </div>
        ) : <div className="h-2" />}

        {suggestion ? (
          <div className="border-t border-line px-3 py-3" onClick={(e) => e.stopPropagation()}>
            {showProposal ? (
              <ProposalBuilder target={suggestionTarget} kind={suggestion.tool === "threshold" ? "threshold" : "budget_change"} />
            ) : (
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs text-fg-2">{rtl ? "الأدوات بتقترح مراجعة الميزانية. أي تغيير بيحتاج موافقتك." : "The investigation suggests reviewing this budget. Any change requires your explicit approval."}</p>
                <Button size="sm" variant="outline" onClick={() => setShowProposal(true)}>{t.prepare}</Button>
              </div>
            )}
          </div>
        ) : null}

        {turn.status === "complete" ? (
          <div className="flex items-start gap-1.5 border-t border-line px-3 py-2 text-[10.5px] text-fg-4">
            <ShieldCheck className="mt-px size-3 shrink-0" />
            <span>{t.causality} {rtl ? "كل الأرقام من أدوات الخادم." : "Every figure comes from a server tool result."}</span>
          </div>
        ) : null}
      </div>
    </article>
  );
}

function EvidenceBlock({ title, children, defaultOpen }: { title: string; children: React.ReactNode; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(Boolean(defaultOpen));
  return (
    <div className="rounded-md border border-line/80 bg-bg-2/60">
      <button type="button" onClick={(e) => { e.stopPropagation(); setOpen((o) => !o); }} aria-expanded={open} className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-start text-xs text-fg-2 hover:text-fg-1">
        {title}
        <ChevronDown className={cn("size-3.5 transition-transform", open && "rotate-180")} />
      </button>
      {open ? <div className="border-t border-line/80 px-2.5 py-2" onClick={(e) => e.stopPropagation()}>{children}</div> : null}
    </div>
  );
}

export function Composer({ onSubmit, busy, onStop, autoFocus, compact }: { onSubmit: (q: string) => void; busy: boolean; onStop: () => void; autoFocus?: boolean; compact?: boolean }) {
  const [text, setText] = useState("");
  const ref = useRef<HTMLTextAreaElement>(null);
  const range = useUi((s) => s.range);
  const context = useUi((s) => s.agentContext);
  const remove = useUi((s) => s.removeAgentContext);
  const draft = useUi((s) => s.agentDraft);
  const consume = useUi((s) => s.consumeDraft);
  const caps = useCapabilities();
  const lang = detectLang(text);
  const resolved = resolveAgentPeriod(text, range, context);

  useEffect(() => {
    if (draft !== null) {
      const d = consume();
      if (d) setText(d);
      ref.current?.focus();
    }
  }, [draft, consume]);
  useEffect(() => {
    if (autoFocus) ref.current?.focus();
  }, [autoFocus]);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(160, el.scrollHeight)}px`;
  }, [text]);

  const send = () => {
    const q = text.trim();
    if (!q || busy || q.length > 600) return;
    onSubmit(q);
    setText("");
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    } else if (e.key === "Escape" && busy) {
      onStop();
    }
  };
  const plannerMissing = caps.data && !caps.data.metered_model;
  return (
    <div className="border-t border-line bg-bg-1 p-3">
      {plannerMissing ? (
        <p className="mb-2 rounded-md border border-warn/30 bg-warn-soft px-2.5 py-1.5 text-[11px] text-warn">
          No metered planner model is configured for this organization, so investigations will fail. An operator must register one (see docs/AI_AGENT.md).
        </p>
      ) : null}
      <div className="mb-2 flex flex-wrap items-center gap-1">
        <span className="inline-flex h-6 items-center gap-1 rounded-md border border-line bg-bg-2 px-1.5 text-[11px] text-fg-2" title="The period sent with your question">
          <CalendarRange className="size-3 text-fg-3" />{resolved.label}
        </span>
        {context.filter((c) => c.kind !== "range").map((c) => (
          <span key={c.id} className="inline-flex h-6 items-center gap-1 rounded-md border border-accent-line/50 bg-accent-soft/50 ps-1.5 pe-0.5 text-[11px] text-fg-1">
            {c.label}
            <button type="button" aria-label={`Remove context ${c.label}`} className="rounded p-0.5 text-fg-3 hover:text-fg-1" onClick={() => remove(c.id)}><X className="size-3" /></button>
          </span>
        ))}
      </div>
      <div className="relative rounded-lg border border-line-strong bg-inset focus-within:border-accent-line focus-within:ring-2 focus-within:ring-accent/15">
        <label htmlFor="agent-input" className="sr-only">Question for the FinOps agent</label>
        <textarea
          id="agent-input"
          ref={ref}
          value={text}
          dir={lang === "ar" ? "rtl" : "ltr"}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKey}
          rows={compact ? 1 : 2}
          maxLength={600}
          placeholder={T[lang].placeholder}
          className="block max-h-40 w-full resize-none bg-transparent px-3 py-2.5 pe-12 text-[13.5px] leading-[1.5] text-fg-1 placeholder:text-fg-4 outline-none"
        />
        <div className="absolute bottom-1.5 end-1.5">
          {busy ? (
            <IconButton label="Stop generating" variant="secondary" onClick={onStop}><CircleStop className="size-4" /></IconButton>
          ) : (
            <IconButton label="Send question" variant="primary" disabled={!text.trim()} onClick={send}><ArrowUp className="size-4" /></IconButton>
          )}
        </div>
      </div>
      <p className="mt-1.5 text-[10.5px] text-fg-4">Sends only your question and the period/filters shown above. Never screen contents or credentials.</p>
    </div>
  );
}

export function Suggestions({ onPick, lang }: { onPick: (q: string) => void; lang?: "en" | "ar" | "all" }) {
  const list = SUGGESTIONS.filter((s) => !lang || lang === "all" || s.lang === lang);
  return (
    <div className="flex flex-wrap gap-1.5">
      {list.map((s) => (
        <button
          key={s.text}
          type="button"
          dir={s.lang === "ar" ? "rtl" : "ltr"}
          onClick={() => onPick(s.text)}
          className="rounded-md border border-line bg-bg-1 px-2.5 py-1.5 text-start text-[12.5px] text-fg-2 transition-colors hover:border-accent-line hover:text-fg-1"
        >
          {s.text}
        </button>
      ))}
    </div>
  );
}
