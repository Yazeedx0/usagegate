# UsageGate language-neutral conformance fixtures

Status: format `usagegate.conformance/1`. Run by Python
(`packages/usagegate/tests/test_conformance.py`), TypeScript
(`sdks/typescript/test/conformance.test.ts`), Go (`sdks/go/conformance_test.go`,
`conformance_wire_test.go`) and Java (`ConformanceTest`, `ConformanceWireTest`). A new SDK must run the
same files. `docs/sdks/CONFORMANCE.md` lists which SDK runs which file.

## File map

| File | Contents |
|---|---|
| `manifest.json` | format version and category list |
| `measurements.json` | provider request → measurement (sizes and settings, no content), and error cases |
| `usage.json` | provider answer → `report`, and the usage the server reads from it (`expected`) |
| `streaming.json` | provider stream events → `report` and its interpretation |
| `ai_sdk.json` | Vercel AI SDK result → `report` and its interpretation |
| `envelopes.json` | measurement + rates from the server → offline bound; unusable rates |
| `bounds.json` | bounds from the shipped catalog and profiles, strict and error cases |
| `pricing_catalog.json` | synthetic versioned `usagegate.price-catalog/1` snapshot with fingerprint |
| `pricing.json` | exact pricing cases, tiers, multipliers, aliases, half-even settlement, error cases |
| `money.json` | exact rounding, hold ceiling, USD→nano, display, large sums, lossless JSON |
| `facts.json` | fact serialization v1 and v2, canonical JSON, SHA-256 payload hash, duplicate identity |
| `retry.json` | shared retry decisions, backoff formulas, server-directed delays |
| `errors.json` | admission errors, server contracts, retry idempotency, denial, outcomes, registry expiry |
| `lifecycle.json` | customer identity and admission request serialization with the integer 2^53+1 |

## Derivation of expected values (independent of SDK implementations)

- **Measurements:** counted by hand from the request: the UTF-8 bytes of every text that a model reads
  (role names included), compact JSON for tools, schemas and tool arguments, and the settings that change
  a price. `unsupported` names each part whose cost has no bound.
- **Reports:** the provider's own counters under their own names. A label that is not a short identifier
  becomes `unrecognized`; a counter that cannot be read is counted in `unreadable`.
- **Envelopes:** the rates in the file are small whole numbers, so that every bound is a sum that can be
  checked by hand: the most expensive outcome of input tokens × input rate + output tokens × output rate, divided by
  `scale` and rounded up.
- **Money:** expected rounded/residue values are computed from plain rational arithmetic
  (ties-to-even; residue = rounded − exact), including negative values and int64 boundaries.
  `nano_from_usd` cases are exact decimal × 10⁹ round-half-even; the `1.2345678905` case was
  corrected after independent calculation showed tie-to-even rounds down to `1234567890`
  (residue `-1/2`), not up.
- **Pricing:** `pricing_catalog.json` prices are decimal USD per unit block and arithmetic is
  done by hand/simple fractions:
  - basic: `1234 × 0.5 + 567 × 1.5 = 1467.5` USD-block nano units → `1467500` nano;
  - alias/cache: `10 × 0.5 + 1000 × 0.25 = 255` → `255000` nano;
  - tier cliff: quantity `1,000,001 > 1,000,000` reprices all units at 3 USD/1M →
    `1,000,001 × 3000 = 3,000,003,000` nano;
  - batch multiplier ×0.5: input `1e6 × 500 × 0.5 = 250,000,000`; output
    `1000 × 1500 × 0.5 = 750,000`; total `250,750,000` nano;
  - half-even: 1 token × 1.5 nano = 1.5 → 2; 3 tokens × 1.5 = 4.5 → 4 (hold ceil 5).
  The snapshot fingerprint is SHA-256 of the canonical encoded snapshot (sorted sources,
  models, rules, multipliers, keys; no floats). `written_by_hand` is a snapshot with offsets,
  trailing zeros, mixed-case ids and a `/` in a pattern; its digest is that of the canonical
  content (UTC with microseconds, shortest decimals, byte order), which was also written by hand.
- **Usage/streaming:** expected leaves follow provider schema semantics and the exclusive-leaf
  rule (cached/write/audio/image/reasoning/tool subsets subtracted from parent totals; nested
  contradiction rejected; unknown provider counters, unknown objects with a positive number, unknown detail counters and tokens found only
  in `total_tokens` degrade to PARTIAL; reasoning tokens reported beside the output counter (xAI) are added to it; missing usage
  stays MISSING; interrupted streams provide only provider-reported lower bounds). Cumulative
  counters are final only if the closing totals were read: `*_unreadable_*`, `*_without_totals`
  and `*_end_without_usage` expect the counters seen so far as lower bounds, never COMPLETE.
- **Bounds:** expected quotes are computed by hand from shipped catalog prices and profile
  framing constants:
  - OpenAI chat gpt-4o-mini, message `"hello"` + role `"user"` = 9 UTF-8 bytes +
    8 request + 8 message = 25 input tokens; output cap 64; worst case priority tier
    `25 × 0.25 USD/1M + 64 × 1 USD/1M = $0.00007025` → `70250` nano (quality partial due to
    unpriced flex/scale outcomes);
  - Anthropic claude-3-5-haiku-latest `"hi"` = 6 bytes + 16 request + 8 message = 30 input;
    cap 100; worst standard tier `30 × 0.8/M + 100 × 4/M = 424,000` nano;
  - OpenAI text-embedding-3-small two strings = 10 bytes + 2×1 framing = 12 input;
    `12 × 0.02/M = 240` nano;
  - Gemini 2.5 Flash `"hello"` = 5 bytes + 8 request + 8 message = 21 input; no-thinking cap
    64; max `21 × 0.3/M + 64 × 2.5/M = 166,300` nano.
  - `openai_chat_tools_and_schema`, `anthropic_tool_use_input` and
    `gemini_function_call_and_schema`: messages count their values as above; tools, output schemas
    and tool arguments count as compact JSON in UTF-8, names and punctuation included, because the
    model reads them. The totals 389, 93 and 115 were computed with the standard library alone.
- **Facts:** canonical JSON is sorted-key compact JSON with UTF-8 strings; timestamps use UTC
  ISO matching Python `datetime.isoformat()` (`+00:00`); payload hash is SHA-256 hex. Expected
  values were generated with standard-library canonical JSON/SHA-256 from the fixture object.
- **Retry:** backoff formula `min(0.5 × 2^n, 8) × (1 − 0.25·sample)`, status sets and
  `x-should-retry` precedence from the documented SDK profiles; server delay within both
  language cap agreements (2 s ≤ both caps); unknown header `retry-after: 0` falls back to
  backoff.
- **Errors/lifecycle:** status/code/message mappings, idempotent identical request body,
  pre-connect vs post-connect outcome classification and registry expiry windows are checked
  explicitly; admission request `bound_nano` uses `2^53+1 = 9007199254740993` and must appear
  as exact decimal digits on the wire.

## Runner rules

- Pass fixtures through unmodified. Decimal strings compare as numbers; JavaScript cannot tell `5.0`
  from `5`. Compare rationals numerically where `0` vs `0/1` differs
  between language string representations.
- If a fixture expectation is found incorrect, fix the derivation and all runners in the same
  change with an explanation (see the money `1.2345678905` correction).
