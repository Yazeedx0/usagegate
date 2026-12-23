import assert from 'node:assert/strict';
import test from 'node:test';
import { fitLine } from '../src/scripts/fit.ts';
import { dollars, race, type RaceInput } from '../src/scripts/race.ts';

const documented: RaceInput = { limitCents: 1000, calls: 1000, holdCents: 100, spreadMs: 4, costPercent: 40, callMs: 800 };

test('the documented scenario holds 10 of 1,000', () => {
  const result = race(documented);
  assert.equal(result.latchHeld, 10);
  assert.equal(result.latchPeakCents, 1000);
  assert.equal(result.naiveSent, 1000);
  assert.equal(result.calls.filter((c) => c.sdk === 'Python').length, 500);
});

test('settlement replaces each hold with the real cost and returns the rest', () => {
  const result = race(documented);
  assert.equal(result.latchSpentCents, 10 * 40);
  assert.equal(result.latchReturnedCents, 10 * 60);
  assert.equal(result.latchSpentCents + result.latchReturnedCents, result.latchHeld * documented.holdCents);
});

test('held plus settled money never passes the limit, for any input and seed', () => {
  for (let seed = 1; seed <= 400; seed += 1) {
    const input: RaceInput = {
      limitCents: 100 + (seed * 137) % 9900,
      calls: 10 + (seed * 31) % 990,
      holdCents: 25 * (1 + (seed % 20)),
      spreadMs: 10 ** (seed % 5),
      costPercent: 1 + (seed * 7) % 100,
      callMs: 50 + (seed * 13) % 3000,
    };
    const result = race(input, seed);
    assert.ok(result.latchPeakCents <= input.limitCents, `seed ${seed}`);
    for (const call of result.calls) assert.ok(call.committedAfter <= input.limitCents, `seed ${seed}`);
    assert.ok(result.latchSpentCents <= result.latchHeld * input.holdCents);
    assert.ok(result.latchSpentCents <= input.limitCents);
    assert.ok(result.naiveSent >= result.latchHeld || input.spreadMs > input.callMs);
    // Everything arrives before anything settles, so exactly the budget's worth of holds fits.
    if (input.spreadMs + 1 < input.callMs) assert.equal(result.latchHeld, Math.min(input.calls, Math.floor(input.limitCents / input.holdCents)));
  }
});

test('calls in flight never share a place, and a place frees only when its call settles', () => {
  const input: RaceInput = { ...documented, spreadMs: 2000, callMs: 300 };
  const result = race(input, 3);
  const capacity = Math.floor(input.limitCents / input.holdCents);
  const admitted = result.calls.filter((c) => c.latchHeld);
  for (const call of admitted) {
    assert.ok(call.slot >= 0 && call.slot < capacity);
    const overlapping = admitted.filter((o) => o !== call && o.slot === call.slot && o.latchAt < call.settleAt && call.latchAt < o.settleAt);
    assert.equal(overlapping.length, 0);
  }
  // Settlement frees capacity, so a long run admits more than the burst did.
  assert.ok(result.latchHeld > capacity);
});

test('with every call settled at its full hold, settling returns nothing', () => {
  const result = race({ ...documented, costPercent: 100 });
  assert.equal(result.latchReturnedCents, 0);
  assert.equal(result.latchSpentCents, 1000);
});

test('the naive check overspends less as calls spread out', () => {
  const at = (spreadMs: number): number => race({ ...documented, spreadMs }).naiveSent;
  assert.ok(at(4) > at(100) && at(100) > at(1000) && at(1000) >= at(10000));
});

test('letters end at the latch and squeeze toward it', () => {
  const fit = fitLine('SPEND', 4.2);
  assert.ok(fit.widths[0]! > fit.widths[4]!);
  assert.equal(fit.scale, 1);
  assert.ok(fitLine('SPEND', 1).scale < 1);
  assert.ok(fitLine('HERE', 9).tracking > 0);
});

test('money formatting', () => {
  assert.equal(dollars(100000), '$1,000');
  assert.equal(dollars(25), '$0.25');
});
