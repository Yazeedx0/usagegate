# Cross-Language Conformance

Status: Implemented · `contracts/conformance/`.

## 1. Principle

The server computes bounds, reads usage and prices it. The SDKs must agree on what they send: the
measurement of a request, the report of an answer, facts, retry and outcome decisions, and errors.
Expected values are language-neutral JSON fixtures under `contracts/conformance/`. Four runners
execute them:

- Python: `packages/usagegate/tests/test_conformance.py`
- TypeScript: `sdks/typescript/test/conformance.test.ts`
- Go: `sdks/go/conformance_test.go`
- Java: `sdks/java/core/src/test/java/io/github/yazeedx0/usagegate/ConformanceTest.java`

Python is also the server's implementation. It checks the interpretation of every report (`expected`
usage, status and lower bounds), prices and bounds; the other SDKs contain none of that.

Expected values were derived independently of the implementations: exact rational arithmetic, raw
catalog prices, the providers' documented schemas, and standard canonical JSON and SHA-256. None was
copied from the output of an SDK. If a runner disagrees, investigate the implementation before changing
anything; do not weaken a fixture to pass.

## 2. Fixture categories

| File | Coverage | Runners |
|---|---|---|
| `manifest.json` | format version and category list | all |
| `measurements.json` | the measurement of a request for every supported protocol: text bytes, messages, tools, token ids, output cap, choices, cache lifetimes, requested tier, speed and region, unsupported features; requests that cannot be measured | all |
| `usage.json` | the report of a complete answer; what the server reads from it: exclusive leaves, status, lower bounds; contradictory counters | all (interpretation: Python) |
| `streaming.json` | the report of finished, cut, failed, repeated and unreadable streams, and its interpretation | all (interpretation: Python) |
| `ai_sdk.json` | reports made from Vercel AI SDK results | TypeScript, Python (interpretation) |
| `envelopes.json` | bounds computed offline from the rates the server sent; when rates are unusable or belong to another class of request | TypeScript, Python |
| `bounds.json` | bounds from the shipped catalog and profiles: hold, quality, tokens; strict refusals; unknown model | Python |
| `pricing_catalog.json` + `pricing.json` | snapshot fingerprint, exact charges, aliases and prefixes, tier cliffs, batch multipliers, half-even settlement, missing prices | Python |
| `money.json` | rounding R-a to R-d, int64 sums and overflow, lossless JSON integers | all (each SDK the parts it has) |
| `facts.json` | fact schema v1 and v2 (`reported`), canonical JSON, SHA-256 payload hash, duplicate identity | all |
| `retry.json` | retry decisions (`x-should-retry`, status sets, transport), backoff, server delays | all |
| `errors.json` | HTTP error mapping, denials, incompatible servers and the `UsageGate-Contracts` header, retry with an identical body, outcome classification, non-billable registry | all |
| `lifecycle.json` | customer identity, admission request bodies with a bound and with a measurement, exact large integers | all |

Provider SDK retry behavior that differs between languages is tested in each language's contract suite
and documented in `COMPATIBILITY.md`; shared fixtures assert only what all have in common.

## 3. How a new SDK uses the suite

1. Load each JSON fixture without modifying it.
2. Measure requests as in `measurements.json`. The measurement holds sizes and settings, never text.
3. Copy the usage of an answer into a report as in `usage.json` and `streaming.json`. Do not add,
   subtract or judge counters: the server does.
4. Serialize facts with the same canonical JSON and hash. UTC timestamps look like Python's
   `datetime.isoformat()`, e.g. `2026-06-01T12:00:00+00:00`.
5. Keep amounts as 64-bit integers; never use binary floating point.
6. Refuse a server that does not read the contracts, as in `errors.json`.
7. Add a worker to `testing/cross_language/` and share a real budget with the other languages.

An SDK needs no price, no bound profile and no usage rules.

## 4. Additional cross-language verification (not fixture-only)

`testing/cross_language/test_shared_budget.py` starts 250 reservations of $1 in each of Python,
TypeScript, Go and Java at once, against one $10 budget. Exactly 10 are admitted, 990 are denied, no
request fails, and the audit is clean after the release.

`testing/cross_language/go` and `testing/cross_language/java` test Go and Java together with Python.
`packages/usagegate/tests/test_cross_language.py` tests Python and TypeScript. All use the real
UsageGate server process and real PostgreSQL:

- 500 Python + 500 TypeScript $1 reservations against shared organization, project and
  customer-plan $10 budgets with no settlement during the burst → exactly 10 admitted,
  distinct IDs, correct counters, no tenant leakage, clean audit after release;
- shared project exhaustion;
- simultaneous customer materialization (one day/week/month node set);
- concurrent customer suspension (both SDKs denied with reason `suspended` after suspension);
- mixed-language settlement and ledger audit against independently computed catalog prices;
- streaming interruption (deterministic local Anthropic SSE server cut) → lower-bound
  settlement with uncertain remainder;
- lost acknowledgement through a local proxy that commits then drops the first ack → identical
  batch replay, one inbox copy, clean ledger;
- SDK crash without close followed by restart/adoption of the durable spool;
- cross-language idempotency with the same `reservation_id` and `bound_nano = 2^53 + 1`,
  verifying exact large-integer JSON serialization;
- async customer context isolation with concurrent TypeScript requests against real customer
  plans.

Provider contract tests use deterministic local protocol servers and official SDKs; no paid
provider calls are made.

## 5. Adding fixtures

- Place new fixtures in `contracts/conformance/`, update `manifest.json` categories if needed,
  and implement assertions in **all** existing conformance runners.
- Document the independent derivation of new expected values in a short note (fixture `note`
  field, this document, or a derivation script that does not import SDK implementation code).
- Run all runners and the mixed-language tests. Never weaken an invariant to make a test pass.
