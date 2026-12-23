import { number } from './numbers.ts';

/**
 * Two ways to spend one budget, simulated over the same arrivals. Money is integer cents.
 * Times are illustrative milliseconds, not measurements of UsageGate.
 *
 * Reserving works in two steps. A call first holds an upper bound on its cost, atomically: the
 * check and the hold happen under one lock, so no two calls can claim the same money. When the
 * call finishes it settles: the hold is replaced by what the call really cost, and the unused part
 * goes back to the budget. The model keeps the real cost at or below the hold. In the product a
 * call that costs more is still recorded in full, and the difference is flagged.
 */
export interface RaceInput {
  limitCents: number;
  calls: number;
  holdCents: number;
  /** Calls arrive at random moments inside this window. */
  spreadMs: number;
  /** What a call really costs, as a percentage of its hold (1 to 100). */
  costPercent: number;
  /** How long a call takes from the moment it is let through until it settles. */
  callMs: number;
}

export interface Call {
  index: number;
  sdk: 'Python' | 'TypeScript';
  arrival: number;
  /** Check, then write: what the call read, and whether it was sent. */
  naiveSaw: number;
  naiveSent: boolean;
  /** Reserve, then send: what the call found once it held the row lock. */
  latchAt: number;
  latchSaw: number;
  latchHeld: boolean;
  /** When the call settles, and the cents it really cost. Only meaningful when latchHeld. */
  settleAt: number;
  actualCents: number;
  /** Held plus settled cents right after this call's decision. */
  committedAfter: number;
  /** Which of the limit's hold-sized places the call used while in flight. -1 when refused. */
  slot: number;
}

export interface RaceResult {
  calls: Call[];
  naiveSent: number;
  naiveCents: number;
  /** Calls let through. */
  latchHeld: number;
  /** The most money held or spent at any one moment. Never above the limit. */
  latchPeakCents: number;
  /** What the admitted calls really cost, after every one has settled. */
  latchSpentCents: number;
  /** Holds given back at settlement: admitted calls times the hold, minus what they cost. */
  latchReturnedCents: number;
  /** When the last call has arrived and been decided. Settlements may run past this. */
  arrivalsEnd: number;
  endMs: number;
}

/** A naive caller records its spend this long after reading the balance. */
export const WRITE_GAP_MS = 8;
/** One reservation transaction holds the budget row this long. */
export const LOCK_MS = 0.1;

function random(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function race(input: RaceInput, seed = 10): RaceResult {
  const next = random(seed);
  const arrivals = Array.from({ length: input.calls }, () => next() * input.spreadMs).sort((a, b) => a - b);

  // Half the callers are Python, half TypeScript, in shuffled order.
  const sdks = arrivals.map((_, i): Call['sdk'] => (i % 2 === 0 ? 'Python' : 'TypeScript'));
  for (let i = sdks.length - 1; i > 0; i -= 1) {
    const j = Math.floor(next() * (i + 1));
    [sdks[i], sdks[j]] = [sdks[j]!, sdks[i]!];
  }

  const capacity = Math.floor(input.limitCents / input.holdCents);
  const actualCents = Math.ceil((input.holdCents * input.costPercent) / 100);
  const writes: number[] = [];
  let landed = 0;
  let recorded = 0;
  let lockFree = 0;
  // Reserve-then-send state. Settlements finish in the order calls were let through, because every
  // call takes the same time, so a queue is enough.
  let held = 0;
  let spent = 0;
  let peak = 0;
  const inFlight: Call[] = [];
  let settled = 0;
  const taken = new Array<boolean>(capacity).fill(false);
  const calls: Call[] = [];
  for (const [index, arrival] of arrivals.entries()) {
    while (landed < writes.length && writes[landed]! <= arrival) {
      landed += 1;
      recorded += input.holdCents;
    }
    const naiveSaw = input.limitCents - recorded;
    const naiveSent = naiveSaw >= input.holdCents;
    if (naiveSent) writes.push(arrival + WRITE_GAP_MS);

    const latchAt = Math.max(arrival, lockFree);
    lockFree = latchAt + LOCK_MS;
    while (settled < inFlight.length && inFlight[settled]!.settleAt <= latchAt) {
      const done = inFlight[settled]!;
      settled += 1;
      held -= input.holdCents;
      spent += done.actualCents;
      taken[done.slot] = false;
    }
    const latchSaw = input.limitCents - held - spent;
    const latchHeld = latchSaw >= input.holdCents;
    let slot = -1;
    if (latchHeld) {
      held += input.holdCents;
      slot = taken.indexOf(false);
      taken[slot] = true;
    }
    peak = Math.max(peak, held + spent);
    const call: Call = {
      index, sdk: sdks[index]!, arrival, naiveSaw, naiveSent, latchAt, latchSaw, latchHeld,
      settleAt: latchAt + input.callMs, actualCents, committedAfter: held + spent, slot,
    };
    calls.push(call);
    if (latchHeld) inFlight.push(call);
  }

  const admitted = inFlight.length;
  const lastSettle = admitted ? inFlight[admitted - 1]!.settleAt : 0;
  return {
    calls,
    naiveSent: writes.length,
    naiveCents: writes.length * input.holdCents,
    latchHeld: admitted,
    latchPeakCents: peak,
    latchSpentCents: admitted * actualCents,
    latchReturnedCents: admitted * (input.holdCents - actualCents),
    arrivalsEnd: Math.max(lockFree, input.spreadMs),
    endMs: Math.max(lockFree, input.spreadMs, lastSettle),
  };
}

export const dollars = (cents: number, tag = 'en'): string => `$${number(cents / 100, tag, cents % 100 === 0 ? 0 : 2)}`;
