import { Tx } from "@/i18n";
import { AlertTriangle, Ban, CheckCircle2, CircleDashed, CircleDot, Clock, HelpCircle, Info, Lock, OctagonAlert, RotateCcw, XCircle } from "lucide-react";
import type { ReactNode } from "react";
import type { ReservationState } from "@/api/types";
import { cn } from "@/lib/cn";

export type Tone = "neutral" | "ok" | "warn" | "danger" | "info" | "accent" | "uncertain" | "held" | "provisional";

const tones: Record<Tone, string> = {
  neutral: "bg-bg-3 text-fg-2 border-line",
  ok: "bg-ok-soft text-ok border-ok/25",
  warn: "bg-warn-soft text-warn border-warn/25",
  danger: "bg-danger-soft text-danger border-danger/25",
  info: "bg-info-soft text-info border-info/25",
  accent: "bg-accent-soft text-accent border-accent-line/50",
  uncertain: "bg-uncertain/10 text-uncertain border-uncertain/30",
  held: "bg-held/10 text-held border-held/30",
  provisional: "bg-provisional/10 text-provisional border-provisional/30",
};

export function Badge({ tone = "neutral", icon, children, className, title }: { tone?: Tone; icon?: ReactNode; children: ReactNode; className?: string; title?: string }) {
  return (
    <span title={title} className={cn("inline-flex h-5 shrink-0 items-center gap-1 rounded-[5px] border px-1.5 text-[11px] font-[560] leading-none [&_svg]:size-3", tones[tone], className)}>
      {icon}
      <Tx>{children}</Tx>
    </span>
  );
}

const STATE_META: Record<ReservationState, { label: string; tone: Tone; icon: ReactNode; help: string }> = {
  HELD: { label: "Held", tone: "held", icon: <Lock />, help: "Capacity reserved; the request is in flight." },
  DENIED: { label: "Denied", tone: "danger", icon: <Ban />, help: "Admission refused before dispatch. Nothing was sent to the provider." },
  SETTLED_EXACT: { label: "Settled", tone: "ok", icon: <CheckCircle2 />, help: "All attempts settled with provider-reported usage (E1)." },
  PARTIAL: { label: "Partial", tone: "uncertain", icon: <CircleDashed />, help: "Some usage is known but not fully priced or reported." },
  RELEASED: { label: "Released", tone: "neutral", icon: <RotateCcw />, help: "Reserved capacity returned; proven non-billable." },
  UNCERTAIN: { label: "Uncertain", tone: "uncertain", icon: <HelpCircle />, help: "Potentially billable; outcome unknown. Held as exposure, not spend." },
  PROVISIONAL: { label: "Provisional", tone: "provisional", icon: <Clock />, help: "Charged provisionally by policy after the resolution period. Reversible." },
  SETTLED_RESOLVED: { label: "Resolved", tone: "info", icon: <CircleDot />, help: "Uncertain or provisional amount resolved by evidence or operator write-off." },
};

export function StateBadge({ state }: { state: ReservationState | string }) {
  const meta = STATE_META[state as ReservationState] ?? { label: state, tone: "neutral" as Tone, icon: <Info />, help: "" };
  return <Badge tone={meta.tone} icon={meta.icon} title={meta.help}>{meta.label}</Badge>;
}

export function stateHelp(state: string): string {
  return STATE_META[state as ReservationState]?.help ?? "";
}

export type Health = "ok" | "warn" | "danger" | "unknown";
export function HealthBadge({ health, children }: { health: Health; children?: ReactNode }) {
  const map: Record<Health, { tone: Tone; icon: ReactNode; label: string }> = {
    ok: { tone: "ok", icon: <CheckCircle2 />, label: "Healthy" },
    warn: { tone: "warn", icon: <AlertTriangle />, label: "Degraded" },
    danger: { tone: "danger", icon: <OctagonAlert />, label: "Failing" },
    unknown: { tone: "neutral", icon: <HelpCircle />, label: "Not reported" },
  };
  const m = map[health];
  return <Badge tone={m.tone} icon={m.icon}>{children ?? m.label}</Badge>;
}

export function EvidenceBadge({ evidence }: { evidence: string }) {
  const map: Record<string, { tone: Tone; label: string; help: string }> = {
    E1: { tone: "ok", label: "E1 · provider usage", help: "Request-level usage reported by the provider." },
    E3: { tone: "info", label: "E3 · aggregate billing", help: "Aggregate provider billing evidence. Never allocated to requests or customers." },
    provisional_policy: { tone: "provisional", label: "Provisional policy", help: "Posted by the resolution policy; reversible." },
    operator: { tone: "neutral", label: "Operator", help: "Explicit operator action with recorded reason." },
  };
  const m = map[evidence] ?? { tone: "neutral" as Tone, label: evidence, help: "" };
  return <Badge tone={m.tone} title={m.help}>{m.label}</Badge>;
}

export function Dot({ tone }: { tone: "ok" | "warn" | "danger" | "neutral" | "accent" }) {
  const c = { ok: "bg-ok", warn: "bg-warn", danger: "bg-danger", neutral: "bg-fg-4", accent: "bg-accent" }[tone];
  return <span aria-hidden className={cn("inline-block size-1.5 shrink-0 rounded-full", c)} />;
}

export { XCircle };
