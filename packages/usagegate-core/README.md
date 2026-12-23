# usagegate-core

The UsageGate financial domain. Pure Python, with no runtime dependencies and no I/O.

- `usagegate_core.money`: integer nano-USD amounts (`NanoUSD`), exact intermediate amounts
  (`ExactNano`), and the documented rounding boundaries (hold ceil, settlement half-even,
  provider-amount conversion, display).
- `usagegate_core.pricing`: versioned, effective-dated price catalogs with tiers, multipliers,
  organization overrides and provenance; the exact pricing engine; the catalog snapshot format
  (the import contract for all price sources); change review and cross-source discrepancy
  detection.

- `usagegate_core.measurement` and `usagegate_core.bounds`: the size of a request without its
  content, and the most that one attempt of it can cost.
- `usagegate_core.report` and `usagegate_core.providers`: what a provider reported, and the one
  place that decides what its counters mean.

The server is the only component that prices calls. The SDKs for other languages send measurements
and reports; they contain no prices.

See `docs/FINANCIAL_INVARIANTS.md` §1 and `docs/PRICING.md` in the UsageGate repository.
