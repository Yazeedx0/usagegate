import * as fc from 'fast-check';
import { describe, expect, it } from 'vitest';

import {
  INT64_MAX,
  INT64_MIN,
  OPENAI_RETRY,
  UsageRecord,
  formatUsd,
  measureRequest,
  nanoFromUsd,
  parseJsonLossless,
  stringifyJsonLossless,
  toBigIntLossless,
  usageReporter,
} from '../src/index.js';

describe('property-based financial invariants', () => {
  it('lossless JSON round-trips large int64 monetary values exactly', () => {
    fc.assert(
      fc.property(
        fc.bigInt({ min: INT64_MIN, max: INT64_MAX }),
        fc.bigInt({ min: 0n, max: 10n ** 12n }),
        (holdNano, other) => {
          const json = stringifyJsonLossless({ hold_nano: holdNano, other });
          const parsed = parseJsonLossless(json) as Record<string, unknown>;
          expect(toBigIntLossless(parsed['hold_nano'], 'hold_nano')).toBe(holdNano);
          expect(toBigIntLossless(parsed['other'], 'other')).toBe(other);
          const allBig = parseJsonLossless(json, { allIntegersAsBigInt: true }) as Record<
            string,
            unknown
          >;
          expect(allBig['hold_nano']).toBe(holdNano);
          expect(allBig['other']).toBe(other);
        },
      ),
      { numRuns: 100 },
    );
  });

  it('USD decimals become nano-USD, rounded half-even beyond nine decimals', () => {
    fc.assert(
      fc.property(
        fc.bigInt({ min: -(10n ** 18n), max: 10n ** 18n }),
        fc.integer({ min: 0, max: 14 }),
        (digits, places) => {
          const magnitude = (digits < 0n ? -digits : digits).toString().padStart(places + 1, '0');
          const cut = magnitude.length - places;
          const text = `${digits < 0n ? '-' : ''}${magnitude.slice(0, cut)}.${magnitude.slice(cut)}`;
          const exact = digits * 10n ** BigInt(14 - places); // in 10^-14 USD
          fc.pre(exact / 100_000n <= INT64_MAX && exact / 100_000n >= INT64_MIN);
          const { rounded, lossless } = nanoFromUsd(text);
          const error = rounded * 100_000n - exact;
          expect(lossless).toBe(error === 0n);
          expect(error >= -50_000n && error <= 50_000n).toBe(true);
          if (error === 50_000n || error === -50_000n) expect(rounded % 2n).toBe(0n);
          expect(nanoFromUsd(formatUsd(rounded, 9).replace('$', '')).rounded).toBe(rounded);
        },
      ),
      { numRuns: 300 },
    );
  });

  it('a measured text is never smaller than its UTF-8 bytes, and holds none of it', () => {
    fc.assert(
      fc.property(fc.string({ unit: 'grapheme', maxLength: 200 }), (content) => {
        const request = { model: 'm', messages: [{ role: 'user', content }], max_tokens: 8 };
        const measured = measureRequest('openai', 'chat.completions', request);
        expect(measured.textBytes).toBeGreaterThanOrEqual(Buffer.byteLength(content));
        if (content.length > 12) expect(JSON.stringify(measured)).not.toContain(content);
      }),
      { numRuns: 150 },
    );
  });

  it('a report keeps every counter exactly and no free text', () => {
    fc.assert(
      fc.property(
        fc.dictionary(fc.stringMatching(/^count_[a-z_]{0,15}$/), fc.nat()),
        fc.stringMatching(/^[a-z]{4,10} [a-z]{4,10}$/),
        (counters, note) => {
          const usage = { ...counters, details: { ...counters, note }, note };
          const report = usageReporter('openai', 'chat.completions').respond({ model: 'm', usage });
          expect(report.usage).toEqual({ ...counters, details: { ...counters, note: '' }, note: '' });
          expect(JSON.stringify(report)).not.toContain(note);
        },
      ),
      { numRuns: 100 },
    );
  });

  it('retry backoff jitter stays within the provider SDK bounds', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 0, max: 12 }),
        fc.double({ min: 0, max: 0.999999, noNaN: true }),
        (retriesTaken, sample) => {
          const delay = OPENAI_RETRY.delay(
            retriesTaken,
            { status: 500, headers: {}, transport: false },
            sample,
          );
          const base = Math.min(0.5 * 2 ** retriesTaken, 8);
          expect(delay).toBeLessThanOrEqual(base + 1e-12);
          expect(delay).toBeGreaterThanOrEqual(base * 0.75 - 1e-12);
        },
      ),
      { numRuns: 100 },
    );
  });

  it('usage records reject contradictory evidence classes', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 0, max: 1000 }),
        (count) => {
          expect(
            () =>
              new UsageRecord({
                provider: 'openai',
                api: 'chat.completions',
                model: 'gpt-4o-mini',
                status: 'complete',
                confirmed: { 'input.text': count },
                lowerBounds: { 'output.text': count },
                source: 'response',
              }),
          ).toThrow();
          expect(
            () =>
              new UsageRecord({
                provider: 'openai',
                api: 'chat.completions',
                model: 'gpt-4o-mini',
                status: 'complete',
                confirmed: { 'input.text': count },
                lowerBounds: { 'input.text': count },
                source: 'response',
              }),
          ).toThrow();
        },
      ),
      { numRuns: 30 },
    );
  });
});
