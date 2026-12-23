import { useCallback, useId, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { formatUsd, type Nano } from "@/lib/money";
import { DAYS, dayLabel, type Day } from "./fixture";

export const usd = (value: Nano, digits = 2) => formatUsd(value, { digits });

/** Chart geometry only. Money is never shown from these numbers, so a float scale is fine here. */
export const micro = (value: Nano): number => Number(value / 1_000_000n);

export function useCursor(length: number, initial: number) {
  const [index, setIndex] = useState(initial);
  const clamp = useCallback((i: number) => Math.max(0, Math.min(length - 1, i)), [length]);
  const onKeyDown = (e: KeyboardEvent) => {
    const step = e.key === "ArrowRight" || e.key === "ArrowUp" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowDown" ? -1 : 0;
    if (step) {
      e.preventDefault();
      setIndex((i) => clamp(i + step));
    } else if (e.key === "Home") setIndex(0);
    else if (e.key === "End") setIndex(length - 1);
  };
  return { index, set: (i: number) => setIndex(clamp(i)), onKeyDown };
}

/** A keyboard-reachable day scrubber: pointer, arrow keys, Home and End all move one shared cursor. */
export function Scrub({
  label,
  cursor,
  children,
  className,
}: {
  label: string;
  cursor: ReturnType<typeof useCursor>;
  children: ReactNode;
  className?: string;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const id = useId();
  const move = (e: PointerEvent) => {
    const box = ref.current?.getBoundingClientRect();
    if (!box || box.width === 0) return;
    cursor.set(Math.round(((e.clientX - box.left) / box.width) * (DAYS.length - 1)));
  };
  const day = DAYS[cursor.index]!;
  return (
    <div
      ref={ref}
      dir="ltr"
      role="slider"
      tabIndex={0}
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={DAYS.length - 1}
      aria-valuenow={cursor.index}
      aria-valuetext={`${dayLabel(day.at)}, ${usd(day.confirmed)} confirmed`}
      aria-describedby={id}
      onKeyDown={cursor.onKeyDown}
      onPointerMove={(e) => e.pointerType === "mouse" && move(e)}
      onPointerDown={move}
      className={cn("relative touch-pan-y select-none outline-offset-2", className)}
    >
      {children}
      <span id={id} className="sr-only">Use the arrow keys to move between days.</span>
    </div>
  );
}

/** Path for a series scaled to a 0..100 box. */
export function pathOf(values: number[], max: number, area = false): string {
  const n = values.length - 1;
  const pts = values.map((v, i) => `${((i / n) * 100).toFixed(3)},${(100 - (v / max) * 96).toFixed(3)}`);
  return area ? `M0,100 L${pts.join(" L")} L100,100 Z` : `M${pts.join(" L")}`;
}

export function dayFraction(index: number): string {
  return `${(index / (DAYS.length - 1)) * 100}%`;
}

export function dayCaption(day: Day): string {
  return `${dayLabel(day.at)} · ${usd(day.confirmed)}`;
}

export function Swatch({ className }: { className: string }) {
  return <span aria-hidden className={cn("inline-block size-2.5 shrink-0 rounded-[2px]", className)} />;
}
