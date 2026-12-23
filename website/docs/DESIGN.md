# Design notes

## Three directions

1. **The Ledger.** The site as an accounting book: ruled columns, entries, corrections in the margin. Honest and calm, but it explains what happens after spending, not the moment a call is refused.
2. **Twenty-two milliseconds.** The whole page is one API call and scrolling is time. Strong for engineers, but it leads with latency, where UsageGate currently misses its own target.
3. **Spend up to here.** A limit is a place on the page. **Chosen**, because the product's one promise becomes something you can see and push against.

## The system

- **One line.** An ink bar, the latch, runs down the site. Green is money inside the limit. Orange is money past it, and it is used only for that: refused, missed, not done, or added by us in code samples.
- **State is texture.** Hatched is held, solid is spent, dashed is free or not there yet. No state relies on colour alone.
- **Pressure type.** Headlines are squeezed towards the bar using the width axis of Anybody. Letter advances are linear in that axis, so the fit is computed exactly, on the server for the first paint and in the browser while dragging.
- **Every slider is a small latch.** The hero, the race, the budgets and the call cost share one control.
- **Motion means force.** The bar hits the words and recoils, calls pile up, bars grow to their value. Nothing fades in for decoration. With reduced motion everything is shown in its final state.
- **On phones** the latch moves to the right margin and the race becomes a small stage of its own.

## Refinement passes

1. Split the header across the bar, rebuilt the evidence section around the latency target we miss, enlarged the race totals, drew overflow as crisp strokes, let the ledger headline straddle the bar, fixed stretched console images, added the evidence page.
2. Rebuilt the phone layout, where code lines had widened the page. Put code before its error list. Moved the 404 past the line. Replaced faded ledger entries with empty dashed slots, after the accessibility check failed them.
3. Rendered phone letter widths on the server and changed the hero entrance to a recoil, to reduce layout shift.

## Tagline

The site leads with "Spend up to here." The repository's "Control AI spending without a proxy" is unchanged elsewhere.

## Proposed mark

The site uses the existing mark. `proposed-mark.svg` is an **alternative for discussion only**: calls queueing up against a limit, in the site's own language. It is not used in the product or on the site.

## The simulation

The race runs in the browser with invented timings, and says so. The latched result, 10 of 1,000, matches a real test (`docs/sdks/CONFORMANCE.md`). The check-then-send result is a model: calls that read the balance within 8 ms of each other don't see each other's spending. No live or customer traffic is shown. The console screenshots are the real console with its demo data.

## Measurements

Production build, served locally, headless Chromium, December 2026, median of five runs (`node scripts/measure.mjs`). These are lab numbers from a laptop, not field data. Compression and network distance depend on the host.

| | First paint | Largest paint | Layout shift | Blocking |
|---|---|---|---|---|
| Desktop, no throttling | 36 ms | 36 ms | 0.036 | 0 ms |
| Phone, 1.6 Mbps, 150 ms, 4x slower CPU | 652 ms | 652 ms | 0.060 | 0 ms |

First load is 143 KB in 14 requests, most of it three fonts. Console images load only when approached.

`npm run verify` covers axe (WCAG 2.2 AA and best practices) on every page at two sizes, keyboard use, all interactions, reduced motion, no JavaScript, the 404 status, and that nothing is requested from another host. Checked in Chromium only.

## Known limitations

- The GitHub repository isn't public, so its links and the clone command fail for visitors.
- There is no domain yet. Without `SITE_URL`, canonical and social addresses point at localhost.
- Packages aren't published, so the site gives clone instructions only.
- Not tested in Safari or Firefox, or on a physical phone.
- The Gemini samples are type-checked. Unlike OpenAI and Anthropic, their price bound isn't computed by the check.
- `npm audit` reports moderate advisories in Astro's SVG tooling. It runs at build time and isn't shipped.
- Numbers are copied from the repository's reports by hand. When a benchmark is rerun, update `evidence.astro` and the matching section.
