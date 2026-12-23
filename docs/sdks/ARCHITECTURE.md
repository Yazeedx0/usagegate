# Multi-language SDK Architecture

Status: **Implemented for Python, TypeScript/JavaScript, Go and Java/Kotlin (v0.1)** · 2026-12-23
Related: `SDK_DESIGN.md`, `FINANCIAL_INVARIANTS.md`, `FAILURE_SEMANTICS.md`, `ADR-0022`,
`docs/sdks/ARCHITECTURE.md` (this document), `docs/sdks/CONFORMANCE.md`.

## 1. Goals and invariants

UsageGate SDKs are thin financial clients, not enforcement engines. They exist to:

1. Measure a request where it is made: sizes and price-relevant parameters, never content. (Or
   pass on an explicit provisional bound.)
2. Obtain a server-authoritative admission decision **before** any provider dispatch.
3. Persist a durable per-attempt dispatch intent (P2) and per-attempt outcome (O5) locally.
4. Preserve provider-native behavior, responses and streams while owning retries where the
   official SDK would otherwise hide billable attempts.
5. Copy the usage counters that a provider reported, without interpreting them, and ship
   immutable facts at-least-once to the server.
6. Never silently lose precision, fabricate usage, release budget without evidence, or turn
   missing data into zero.

**The server remains the only authority** for budget evaluation, hierarchy resolution, customer
plans/overrides/suspension, escrow leases, durable inbox/ledger posting, prices, cost bounds, the
meaning of usage counters, settlement, reconciliation, and audit. SDKs never invent a spend
decision, never mutate ledger facts, and never bypass strict-budget eligibility.

Prices, tiers, rounding, bound rules and usage semantics exist once, in `usagegate-core`, and run
on the server. Correcting one of them is a server release; no SDK has to follow. The Python SDK
depends on `usagegate-core` and can run the same code locally (section 3.3).

## 2. Layered design

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ Application code                                                              │
│  provider SDK call sites · framework middleware (Vercel AI SDK) · core API   │
└───────────────┬──────────────────────────────────────────────────────────────┘
                │ handwritten high-level SDK
┌───────────────▼──────────────────────────────────────────────────────────────┐
│ Public SDK surface (per language)                                             │
│  Client · Reservation/Attempt · Guarded provider adapters · ManagementClient │
│  typed errors · customer context (AsyncLocalStorage / contextvars)            │
└───────┬───────────────────────────┬──────────────────────────┬───────────────┘
        │ shared contracts          │ local durability          │ provider adapters
┌───────▼──────────────┐  ┌─────────▼───────────────┐  ┌───────▼───────────────┐
│ Language-neutral     │  │ Spool + Shipper          │  │ Official provider SDK │
│ contracts/fixtures   │  │ (SQLite WAL/FULL, actor) │  │ (optional dependency) │
│ measurements/reports │  │  O2/O5 fsync, adoption   │  │  retries disabled on  │
│ facts/retry/errors   │  └─────────┬───────────────┘  │  the per-attempt call │
└──────────────────────┘            │ gzip batch        └───────────────────────┘
                                    ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ UsageGate server (existing, authoritative)                                    │
│  POST /v1/admissions · topups · extend · quotes · ingest · GET /durability   │
│  prices · bounds · usage semantics (usagegate-core) · ledger · management    │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 2.1 Generated API bindings are separate

`docs/frontend/openapi.json` is the authoritative HTTP contract snapshot. The TypeScript
package contains a generated metadata module (`src/generated/public-operations.ts`, produced by
`scripts/generate-openapi-bindings.mjs`) covering only the public admission/ingest/durability
and management surface. It is intentionally **not** exported as the developer-facing SDK and
**never** includes dashboard/internal routes. Handwritten financial contracts
(`src/contracts.ts`) define validated runtime behavior; conformance fixtures and mixed-language
tests keep them aligned with the server. Future languages should follow the same split.

### 2.2 Shared language-neutral contracts

Under `contracts/conformance/` live JSON fixtures that every official SDK executes:

- nano-USD conversion from decimal strings, large integers;
- provider requests and what an SDK must measure in them, including requests it must refuse;
- provider answers and event streams (OpenAI Chat/Responses/Embeddings, Anthropic Messages,
  Gemini GenerateContent, Vercel AI SDK) and the usage report an SDK must make of them;
- for the server: what each report means, exact prices, tiers, multipliers, bounds;
- rates for offline admission and the holds they give;
- immutable Fact wire schema v1 and v2, canonical JSON, SHA-256 payload hash, duplicate identity;
- retry profile decisions/delays, error decoding, contract negotiation, budget-denial mapping,
  outcome classification, non-billable registry expiry, customer identity and large-integer JSON;
- lifecycle admission request serialization with 64-bit monetary fields.

Language SDKs may not change expected values to match an implementation; discrepancies are
investigated (see `CONFORMANCE.md`).

## 3. Financial model

### 3.1 Where each step runs

| Step | Runs in | Why |
|---|---|---|
| Measure a request (`measurement`) | SDK | the content must not leave the process |
| Bound of a request, prices, tiers, organization prices | server | one implementation, current prices |
| Admission | server; SDK only for a prepaid client lease | budgets are shared by all processes |
| Hold of an offline call | SDK (Python, TypeScript), from integer rates the server computed | the server cannot be reached |
| Copy usage counters, observe how a stream ended (`report`) | SDK | only the SDK sees the answer |
| Meaning of the counters, completeness, price, rounding | server, at ingest | corrections need no SDK release |
| Retries, attempt intents, spool, shipping | SDK | they surround the provider call |

### 3.2 The two contracts

**Measurement, version 1.** Sent inside the admission request; there is no separate quote request.
It has exactly these fields: `v`, `protocol`, `text_bytes`, `messages`, `tools`, `token_ids`,
`output_cap`, `choices`, `reasoning_disabled`, `cache_writes`, `requested` (`service_tier`, `speed`,
`inference_geo`) and `unsupported`. A token is never shorter than one UTF-8 byte, so `text_bytes`
bounds the tokens of any text without a tokenizer. `unsupported` names what an SDK found but nobody
can bound, for example `multimodal_input` or `server_tools`: such a request is never verified.

**Usage report, version 1.** Sent in an `attempt_finished` fact with `outcome: "reported"`. It holds
the provider's usage object as a projection: field names that look like identifiers, integers,
decimal strings, and text only in the few fields that decide a price, only if it is a short
identifier. It also says how the answer ended (`stream`), how many billable output items it had
(`items`) and how many events could not be read (`unreadable`). The server stores the report, what it
concluded, and the price, so a report can be interpreted again later.

Both have an allowlist that the server enforces: an unknown field or a free text is refused, and
the refusal does not repeat it. A value that is missing stays missing; it never becomes zero.

A price or a bound that changes while an admission is computed is noticed by its revision in the
same transaction that reserves. The server then computes again with the new prices.

### 3.3 Rules

- **Representation.** Monetary amounts are exact integers in nano-USD (10⁻⁹ USD): Python `int`,
  TypeScript `bigint`, Go `int64`, Java `long`. No SDK uses binary floating point for money.
- **Wire compatibility.** Server fields may be JSON numbers or strings, and SDKs decode both without
  loss. TypeScript uses `parseJsonLossless` and `toBigIntLossless`.
- **Rounding points.** Only documented boundaries round: R-a ceiling for holds, R-b half-even once
  per settlement, R-c provider USD decimals to nano, R-d display, R-e stored-integer policy
  settlement. The only one left in the SDKs besides display is the ceiling of an offline hold.
- **Quotes** come from `POST /v1/quotes` and reserve nothing. The bound is computed again at
  admission.
- **Missing data.** Unknown prices, dimensions, attributes or usage produce explicit errors or
  `partial`/`missing` usage that keeps capacity uncertain; never zero.
- **Python with prices of its own.** A Python client with `catalog=` or `profiles=` computes bounds
  in the process, with the same code as the server. Other clients do not load a catalog.

### 3.4 Offline rates

An admitted request also brings the *rates* of its class: all requests to the same provider, API and
model with the same cache lifetimes, reasoning setting and requested parameters, whatever their size.
The server resolves prices, tiers, multipliers and bound rules once into a few integers per input
size. A bound is then

    ceil(max over rates (input rate × input tokens + output rate × output tokens) / scale)

The server computes online bounds with the same rates, so with the same prices an offline hold equals
the online one: client leases do not make reservations larger. Rates never change. Their id is the
hash of their content, they name the price revision, and they expire.

A call is admitted offline only if its class has current rates and a client lease has room for it.
Otherwise it goes online, and if the server cannot be reached the failure policy decides. So the
first call of each class needs the server, also after a restart or when its rates have expired.
Leases of strict budgets accept only verified bounds.

## 4. Admission and failure lifecycle

Shared with the Python SDK and server:

1. `track(reservation_id)` locally before admission so an intact adopted spool can prove
   non-dispatch.
2. `POST /v1/admissions` with `reservation_id` (UUIDv7), `logical_call_id`, tags, the measurement
   (or a manual bound), provider/api/model, lease seconds, optional trusted `customer`. Retries
   reuse identical request identity; 429/502/503/504 and transport failures are retried until
   `admissionTimeoutMs`, then the outcome is unknown → `EnforcementUnavailable('fail_closed')`
   and the reservation is abandoned with durable proof. A request without a bound, or without a
   verified one where strict enforcement asks for it, is refused here (`UnboundedRequest`), also
   before anything was dispatched.
3. Denial → `BudgetExceeded(node, reason, requestedNano)`, nothing dispatched.
4. Per attempt: P1 extension/top-up if needed, then P2 `attempt_intent` fsync'd to SQLite.
5. Dispatch directly to the provider. Every potentially billable attempt has its own identity.
6. O5 `attempt_finished` outcome:
   - `reported` for every answer whose usage the SDK copied. The server turns it into `exact`
     (complete usage), `lower_bound` (counters of an answer that was cut) or `uncertain`;
   - `exact` and `lower_bound` directly only for usage that the application counted itself;
   - `rejected_unbilled` only for a complete response matching an unexpired verified
     non-billable registry entry (currently empty);
   - `not_dispatched` only for positive pre-connect evidence;
   - `uncertain` for everything else (5xx, 408/409, read timeout, cancellation after send,
     malformed/missing usage, unknown errors).
7. Reservation closure appends `reservation_settled`; an admitted reservation with no attempts
   writes `reservation_abandoned`. The server applies facts as a set and transitions its state
   machine idempotently.
8. Shipping is at-least-once: batches of ≤1,000 facts / ≤1 MiB, gzip, retried until
   acknowledged; a lost acknowledgement replays identical `event_id`s, which the server
   deduplicates in `event_inbox`.

Cancellation uses `AbortSignal` (TypeScript) with semantics matching Python cancellation:
before dispatch → abandonment proof, durable and re-thrown; after intent → uncertain outcome,
never released; the server settles the counters seen in a cut stream as lower bounds.

## 5. Durable spool runtime (TypeScript)

- **Storage:** `node:sqlite` (`DatabaseSync`) on Node.js ≥ 22.13.0, WAL, `synchronous=FULL`,
  fullfsync pragmas on Apple platforms. Schema matches the Python spool exactly:
  `state`, `queue`, `waiting`, `dispatched`. File name `<uuid>.spool.sqlite3` plus `.lock`.
- **Threading:** all synchronous SQLite/file I/O runs in a `worker_threads` worker. The event
  loop only exchanges RPC messages, so durable writes do not block timers or HTTP handling.
  The shipper runs on the main loop using async `fetch` + async gzip, preserving backpressure
  and timers. (Python uses a dedicated daemon thread with its own asyncio loop.)
- **Process ownership:** one spool per live process/client. A lock file stores pid/host;
  live owners are never stolen (including another worker in the same process). Orphan files
  with dead owners are adopted, validated (`PRAGMA integrity_check`, gap-free sequence),
  waiting reservations recover into `reservation_released` with intact-spool evidence, and
  queued facts drain. Corrupt files are skipped without blocking recovery.
- **Limits and failure:** configurable size limit (`spoolLimitBytes`), disk-full/read-only
  errors surface as `SpoolUnavailable` **before dispatch**. A clean close retires drained
  spools; unshipped facts remain for the next process.
- **Deployment modes:** persistent Node process and container-with-volume are durable;
  ephemeral serverless is rejected by default and requires explicit `durability: 'ephemeral'`
  (strict rejected); Edge/browser is unsupported with an actionable `ConfigurationError`.
  Network filesystems are detected on Linux and warned about (assumption S6).

## 6. Concurrency and customer identity

- One client per process; all operations are async and safe under concurrent requests.
- Node.js `AsyncLocalStorage` holds trusted customer identity (`withCustomer`) and the active
  guarded-attempt context for Vercel duplicate-metering prevention. Concurrent async requests
  cannot leak identity across `await` boundaries.
- Trusted customer identity comes from call option, `withCustomer`, or client/scope
  configuration. A conflicting `tags.customer` is rejected, never silently overriding the
  trusted identity. Python uses `contextvars`/client customer configuration with the same
  conflict rule.
- Server-side authorization derives the organization exclusively from the API key; SDKs
  never send an organization override.

## 7. Provider integration architecture

Integrations accept the user's own provider SDK client and invoke it with hidden retries
disabled per call (`withOptions({maxRetries:0})` + request option for Stainless SDKs;
`httpOptions.retryOptions.attempts=1` for Google GenAI). No provider module is monkey-patched
and no provider package is a runtime dependency.

| Protocol | Native adapter | Streaming | Retry profile source |
|---|---|---|---|
| OpenAI Chat Completions / Responses / Embeddings | OpenAI measurement + report | native SDK stream, first event primed inside attempt | `openai` 7.80.0 JS source (server-delay cap 60 s) |
| Anthropic Messages | Anthropic measurement + report | native SDK stream, cumulative `message_delta` handling | `@anthropic-ai/sdk` 1.23.0 source |
| Google GenAI `generateContent` | Gemini measurement + report (snake/camel) | native SDK stream, cumulative snapshots | `@google/genai` 3.12.0 source (no retries unless `retryOptions`) |
| OpenAI-compatible registry endpoints | reuse the protocol, downgrade evidence to provisional | reuse protocol stream | protocol profile |
| Vercel AI SDK `LanguageModel` | `wrapLanguageModel` middleware observes each `doGenerate`/`doStream` | wraps `ReadableStream` with backpressure, settles on finish/cancel/error | AI SDK retries execute above middleware and are therefore observed per admission |

Retry ownership: UsageGate performs the retry loop, tops up admission before retry attempts,
sets `x-stainless-retry-count` matching attempt index, and propagates the provider's final
exception unchanged. Retry profiles follow the **language SDK's** pinned source, not a
mechanical translation of Python (documented in `COMPATIBILITY.md`).

Streaming: the first event is read inside the attempt so pre-data failures retry; after data
arrives failures never retry. Early close/cancellation reports the counters seen so far, and the
server leaves the remainder uncertain. Provider-native event types are preserved; streams are not buffered.

Vendor isolation/tree-shaking: the root entry contains only core contracts, money,
client/lifecycle, spool, measurements, usage reports and customer context. Provider integrations are
separate subpath exports (`usagegate-sdk/openai`, `/anthropic`, `/google`, `/compatible`,
`/vercel`, `/management`); bundlers can omit unused integrations. The Vercel middleware keeps
optional provider packages and `ai` external.

## 8. Management API separation

`ManagementClient` is a separate subpath with admin-scoped API keys. It exposes plans,
customers/overrides/suspension, budgets, history, usage and estimates. It is not part of the
runtime admission path and requires no management dependency for enforcement. Runtime
customer identity is carried on reservations; management controls plans/overrides.

## 9. Versioning and compatibility strategy

- **SDK version:** `0.1.0` (initial multi-language surface; semver from 1.0). Additive
  endpoints/provider registry entries are minor; breaking API changes are major.
- **Fact schema:** `v: 1`, and `v: 2` for facts that carry a usage report or the measurement of an
  offline call. Facts are immutable, and servers reject unknown fields, so a new field needs a new
  version. The server reads both; spools of older SDKs ship unchanged.
- **Contracts:** every `/v1/` answer names the newest measurement and report version that the server
  reads, in the header `UsageGate-Contracts`. SDKs check it. See `COMPATIBILITY.md`, section 6.
- **Admission API:** version in path `/v1/...`; new optional request fields are additive;
  clients pin wire contracts via conformance fixtures and OpenAPI snapshot tests.
- **Monetary wire fields:** JSON integers (exact bigint on wire) or decimal strings on
  summary APIs. All SDKs must decode losslessly; unsafe binary floats are rejected. A future
  additive string-typed duplicate field is compatible, but existing numeric literals require
  lossless parsers in JavaScript.
- **Prices and bound profiles** are server data. Organization prices are staged and approved through
  the management API and apply to all SDKs at once.
- **Provider SDK ranges:** pinned per language and documented in `COMPATIBILITY.md`; widen only
  after contract/differential tests against the new versions.
- **Deprecation:** announce in docs/README, retain for at least one minor release, remove in a
  major release; never break financial semantics silently.

## 10. Limitations and non-goals

- No gateway/proxy, routing, prompt management, agent orchestration, RAG or observability UI.
- No provider compatibility claim for arbitrary OpenAI-shaped endpoints; only registry
  entries or explicit per-client registration, always provisional.
- No strict-budget eligibility until provider bound profiles are experimentally verified.
- Edge/serverless without persistent storage cannot provide durable strict enforcement.
- Provider-internal retries below a Vercel middleware cannot be observed; disable them where
  strict attempt visibility is required.
