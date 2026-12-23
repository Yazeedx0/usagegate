import { cn } from "@/lib/cn";

/**
 * UsageGate mark: a meter arc (capacity) whose filled segment stops at a gate bar (the limit).
 * Reads as "measured, then held". Works at 16px; uses currentColor for the track so it adapts.
 */
export function LogoMark({ size = 22, className, animated = false }: { size?: number; className?: string; animated?: boolean }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" className={className} aria-hidden="true">
      <path d="M9.2 22.8a9.6 9.6 0 1 1 13.6 0" fill="none" stroke="currentColor" strokeOpacity="0.28" strokeWidth="2.8" strokeLinecap="round" />
      <path
        d="M9.2 22.8a9.6 9.6 0 0 1 9.1-16.2"
        fill="none"
        stroke="var(--accent)"
        strokeWidth="2.8"
        strokeLinecap="round"
        className={animated ? "origin-center [stroke-dasharray:40] [animation:ms-sweep_1.4s_var(--ease-out-quint)_infinite_alternate]" : undefined}
      />
      <path d="M21.4 6.9v7.4" stroke="currentColor" strokeWidth="2.8" strokeLinecap="round" />
    </svg>
  );
}

export function Wordmark({ className }: { className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-2 text-fg-1", className)}>
      <LogoMark />
      <span className="text-[15px] font-[620] tracking-[-0.02em]">
        usage<span className="text-fg-3">gate</span>
      </span>
    </span>
  );
}
