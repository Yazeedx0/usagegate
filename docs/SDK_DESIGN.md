# UsageGate — SDK Design

Status: **rev 2, implemented in M6** (2026-12-21) · Code blocks below are design sketches; the shipped API is documented in `SDK_GUIDE.md`. Implementation deltas from this design are listed in §12.
Rev 2 changes:
- the admission client talks to the admission API (no Redis);
- a verified upper-bound registry for strict budgets (§4);
- retry ownership with provider-exact semantics taken from SDK source (§6);
- complete cancellation, interruption, and ambiguity lifecycle (§7);
- certain charges only from provider-reported usage.

## 1. Requirements

1. Admit before dispatch (P1 + P2, FAILURE_SEMANTICS §2.2). Meter after dispatch. Supports sync, async, streaming, and non-streaming calls.
2. See every billable attempt, including retries.
3. No monkey-patching.
4. Work with the user's provider SDK across a tested version matrix.
5. No prompt or completion content leaves the process.
6. Runtime dependencies: `httpx` (admission + shipper) and stdlib `sqlite3`. Provider SDKs are optional extras.

## 2. Integration strategy

Unchanged from rev 1 (ADR-0008):

- **Core `reserve()` API** for any provider or endpoint.
- **Guarded calls** for supported endpoints, which call the user's own client with that SDK's retries disabled.
- **Optional transport observer** that reports provider HTTP traffic outside guarded calls as `unmetered_call_detected`.

Rejected: monkey-patching; full-client wrappers (a missed endpoint would leak unmetered spend silently); transport-level enforcement (a denial would surface as a retried connection error, and it would be fragile across SDK HTTP-stack changes; openai-python now builds on `httpx2` [V: SDK constants reference `httpx2.Timeout`]).

## 3. Public API (sketch)

```python
ug = usagegate.Client(
    server_url="https://usagegate.internal",
    api_key=os.environ["USAGEGATE_KEY"],  # key ⇒ org (server-side)
    spool_path="/var/lib/usagegate/spool",
)
aml = usagegate.AsyncClient(...)

# Core
with ug.reserve(
    bound=usagegate.bounds.anthropic_messages(request_kwargs), tags={"customer": "acme"}
) as r:
    for attempt in r.attempts():  # UsageGate-owned retry loop with provider retry profile
        with attempt:  # P2 intent fsync on enter; outcome recorded on exit
            resp = client.with_options(max_retries=0).messages.create(**request_kwargs)
    r.settle(usagegate.usage.anthropic.from_message(resp))

# Guarded calls (same semantics, less code)
resp = ug.anthropic.messages(client, tags=..., **request_kwargs)
stream = ug.openai.chat_stream(
    client, tags=..., **request_kwargs
)  # context manager; closes → settles
```

Exceptions:

- `BudgetExceeded(node, headroom_nano, resets_at)`
- `UnboundedRequest(dimension, reason)`: no bound, or a strict budget without a verified one. Decided by the server at admission
- `EnforcementUnavailable(policy)`: fail-closed path
- `SpoolUnavailable`

Provider exceptions propagate unchanged: the SDK's own exception from the final attempt.

## 4. Maximum billable cost (bounds)

### 4.1 Rules

- A bound is the **maximum** cost of one attempt, computed exactly, as a rational, from the request **before** dispatch, then rounded up (R-a).
- The SDK measures the request in the process; the server computes the bound from the measurement, inside the admission request. The text of the request never leaves the process. An offline admission uses rates the server sent with an earlier answer.
- Each request is decomposed into **billable dimensions**. Every present dimension must be covered by a **bound profile** entry for `(provider, api, model, dimension)`.
- Profile entries are `VERIFIED` (cites primary documentation **and** an E4 controlled experiment, with a date; expires after 180 days unless the live contract job re-verifies it) or `PROVISIONAL`.
- **Strict budgets accept only VERIFIED coverage for every present dimension.** Otherwise the admission is refused with `UnboundedRequest(dimension)`: nothing is reserved, and nothing is sent to the provider.
- Non-strict budgets accept PROVISIONAL coverage and record `bound_quality=provisional`. Overdrafts on provisional bounds are alerted, and they feed back into the registry.

### 4.2 Dimensions

| Dimension | How bounded | Status at time of writing | Strict v1 |
|---|---|---|---|
| **Text input tokens** | Upper bound = UTF-8 bytes of all text fields (messages, system, tool definitions, tool results) + provider framing overhead `F(model, #messages, #tools)`. Byte-level BPE gives ≥ 1 byte per content token [A]. F (message/role framing, tool-use system prompts) must be a verified per-model constant table. Provider count endpoints are **not** bounds unless their error is verified one-sided: Anthropic documents its count as "an estimate" that "may differ by a small amount" [V]. Exact tokenizers (tiktoken for OpenAI) tighten the bound only where parity with billing is verified. | Byte rule [A]; F [A] | Allowed once F is verified per model |
| **Long-context price tier** | If the input upper bound exceeds the tier threshold, the whole request is priced at the higher tier (input **and** output) | Catalog data | Allowed |
| **Cached input** | Every input token priced at max(uncached, applicable cache-write class) when `cache_control` is present (Anthropic cache writes cost more than base input). Cache reads only lower cost. Provider-automatic caching only discounts [A]. | [A] per provider | Allowed when the price rules are verified |
| **Explicit cache storage** (e.g. Gemini cached contents billed per token-hour) | Not a per-request cost. A cache-creation call needs its own bound (tokens × TTL × storage price) | [A] | Reject unless TTL is given and the profile is verified |
| **Output text + reasoning** | Output cap × max applicable output rate × `n` (choices). OpenAI `max_completion_tokens` is documented as an upper bound "including visible output tokens and reasoning tokens" [V: OpenAI API reference; one conflicting Azure community answer, S]. Anthropic thinking tokens count toward `max_tokens` [V]. Gemini `maxOutputTokens` as a combined ceiling for thinking + candidates is reported by a Google staff forum reply only [S]; the thinking guide says thinking budgets may overflow [S]. | OpenAI/Anthropic: doc-verified, E4 pending. Gemini: unverified. | OpenAI/Anthropic after E4. **Gemini thinking models rejected** until E4 verifies. |
| **No output cap in request** | Non-strict: hold at the model's maximum output from the catalog (PROVISIONAL). Never inject a cap silently. | — | **Reject** |
| **Audio output tokens** | Whether the output cap covers audio tokens is unknown | [A] | Reject |
| **Image input** | Provider formula from pixel dimensions/detail, parsed locally from PNG/JPEG/GIF/WebP headers (small built-in parsers, no dependency). Remote image URLs have unknown dimensions. | Formulas [A] per provider | Local images after verification; **URLs rejected** unless a verified fixed-cost mode applies (e.g. low-detail) |
| **Audio / video input** | Duration × per-second rate; needs trusted duration metadata | [A] | Reject in v1 |
| **Documents / PDF** | Pages × per-page bound (text + image) | [A] | Reject in v1 |
| **Server-side tools** (web search, code execution, built-in Responses tools, web fetch) | Per-call fees × max calls (e.g. `max_uses`), **plus** tool-result tokens re-entering the model's context across internal iterations, which is not bounded by request parameters | Unbounded in general | **Reject** in v1 |
| **Client-side function calling** | Each turn is its own request; tool definitions count as text input | — | Allowed |
| **Batch discount** | Bound at the undiscounted price unless the discount is verified unconditional | [A] | Allowed (undiscounted) |
| **Service tier** | Bound at the most expensive tier the request can be served at (`auto` → most expensive tier available to the account) | [A] | Allowed with explicit tier, or `auto` bounded at max |
| **Regional / data-residency multipliers** | From request/endpoint configuration; unknown → max multiplier | Catalog | Allowed |
| **Model aliases** | An alias may resolve to snapshots with different prices: bound at the max over possible targets | Catalog | Require pinned snapshot, or bound at max |
| **Fixed per-request fees** | Added as listed | Catalog | Allowed |

## 5. Usage extraction (certain charges only from provider-reported usage)

| Provider / mode | Exact source (E1) | Interrupted: certain lower bound (provider-reported only) |
|---|---|---|
| OpenAI Chat, non-stream | `usage` incl. `prompt_tokens_details`, `completion_tokens_details` | n/a |
| OpenAI Chat, stream | Final chunk (empty `choices`) with `usage`, present only with `stream_options.include_usage=true` [V]. The guarded call sets it and tells the user. | **None**: usage arrives only at the end [V: SDK docs note interrupted streams may lack the usage chunk]. Whole hold uncertain; client estimate stored as `estimated` only. |
| OpenAI Responses | `response.usage` / terminal event | None → uncertain |
| Anthropic Messages | `usage` incl. cache creation/read | n/a |
| Anthropic stream | `message_start.message.usage` (input, cache) + `message_delta.usage` (cumulative; replace, don't add [S]) | Input exact from `message_start`; output = last cumulative value seen; remainder uncertain |
| Gemini generateContent / stream | `usageMetadata` (cached ⊂ prompt; thoughts separate [S]) | Last `usageMetadata` seen as lower bound [A: verify per-chunk semantics]; missing fields → remainder uncertain |
| Batch APIs | Per-item results on completion | One attempt per item, reservations extended while polling, durable ticket (ADR-0025) |

Adapters copy the provider's counters into a report; the server decides what they mean ([PROVIDERS.md](PROVIDERS.md) §0). Adapters never raise on unknown fields. Unknown usage keys → `unpriced` (suspense), never zero.

## 6. Retry ownership

### 6.1 Why own retries

Provider SDK retries are invisible to the caller: the final response's usage covers only the successful attempt. To satisfy R7 (an intent per attempt, top-up per retry), guarded calls disable SDK retries via `with_options(max_retries=0)` and run the loop themselves.

### 6.2 Preserve provider semantics exactly

Retry profiles are **derived from SDK source**, pinned per SDK version range, and **differentially tested** against the real SDK (§6.4). Verified from current `main` of both Stainless SDKs [S: source read via raw GitHub; re-verify per pinned version in M6]:

| Aspect | OpenAI Python | Anthropic Python |
|---|---|---|
| Default max retries | 2 | 2 |
| Retryable | connection errors; 408, 409, 429, ≥ 500 | same |
| `x-should-retry` | `false` → stop. `true` → retry, **unless** the server delay exceeds the cap | `true`/`false` override status-code logic entirely |
| Server delay headers | `retry-after-ms`, then `retry-after` (seconds or HTTP-date) | same order; lenient float parsing |
| Server delay cap | Honoured if `0 < delay ≤ 120 s`; **above 120 s → no retry** | Honoured if `> 0`; effectively no cap (≈ 4.29 × 10⁶ s) |
| Backoff (no server delay) | `min(0.5 × 2^n, 8.0) × (1 − 0.25·U[0,1))` | same |
| Default timeout | 600 s total, 5 s connect | same |
| `x-stainless-retry-count` header | Set to retries taken unless overridden | same |

Google `google-genai`: retry behaviour is configured via HTTP options [A: verify defaults and status set in M6]. Until verified, guarded Gemini calls use a profile of **no automatic retries**, and the user's explicit retry options are honoured.

### 6.3 Loop behaviour

1. Read the user's client configuration (`max_retries`, `timeout`) and use it, so behaviour matches what they configured.
2. Per attempt: ensure P1 (remaining hold ≥ bound, otherwise top-up admission; a denied top-up raises `BudgetExceeded`, and earlier attempts stay recorded); write P2; dispatch; record the outcome at O5.
3. Set `x-stainless-retry-count` to the UsageGate attempt index, so provider-side analytics see the same header values.
4. Retry decision: the profile's rules (§6.2). Delay: the profile's formula, honouring server delay headers and caps.
5. On exhaustion, raise the final attempt's SDK exception unchanged.
6. An attempt classified `not_dispatched` frees its bound for reuse. `rejected_unbilled` does too, only when registry-verified (FINANCIAL_INVARIANTS §2.4). Every other failed attempt keeps its bound counted (uncertain).

### 6.4 Differential retry tests

Against the fake provider, the same scripted failure sequence is run twice: through the real SDK with its retries enabled, and through UsageGate with SDK retries disabled. The runs must match on:

- the attempt count;
- the sequence of statuses and exceptions;
- the delays, compared as distributions within jitter bounds, and exact for server-directed delays;
- the final exception type and message.

Run in CI for every pinned SDK version.

## 7. Lifecycle: cancellation, interruption, ambiguity

| Event | When | Recorded outcome | Notes |
|---|---|---|---|
| Cancel/interrupt during admission request | Before O2 | `reservation_abandoned` fsync'd **synchronously** (no await), then re-raise | Release later with proof |
| Cancel after O2, before or during send | O2–O3 | `uncertain` | Partial send can't be excluded |
| Cancel while awaiting response / reading stream | O3–O4 | Lower bound from provider-reported partial usage; remainder uncertain; then close the HTTP response | `CancelledError` is always re-raised; never swallowed |
| Consumer breaks out of stream loop | O4 partial | Context-manager exit → same as above | Streams are context managers; unclosed streams emit `ResourceWarning`; the reservation deadline → UNCERTAIN |
| Read timeout mid-stream | O4 partial | Same as cut stream | Whether generation continues server-side after disconnect is undocumented [A] |
| Connect error / connect timeout | Before bytes sent | `not_dispatched` | Only this class is releasable without the registry |
| 5xx / 408 / 409 / any post-connect exception | — | `uncertain` | Retry per profile with top-up |
| 4xx / 429 complete response | — | `uncertain` unless registry-verified non-billable | The registry is filled by E4 experiments in M6 |
| Process exit without settle | — | Deadline → UNCERTAIN; spool adoption may add evidence | — |

O5 writes in async code are synchronous SQLite calls (bounded, ~ms). They are deliberately not awaited, so they cannot be cancelled. Latency is measured in benchmarks.

## 8. Spool, shipper, and leases in the SDK

- SQLite WAL, `synchronous=FULL`. One file per process instance. Orphaned spools are adopted via `fcntl` lock files, so a restarted container on a persistent volume ships its predecessor's facts and provides intact-spool evidence (FAILURE_SEMANTICS §2.3).
- Client leases (when configured, ADR-0023): the lease state and the local debit live in the spool. The debit and the O2 intent are one SQLite transaction. Policies are learned from the server, kept in memory only and trusted for at most 24 h. Grants, renewals and returns run on the shipper's event loop, never on the calling thread.
- Shipper batches up to 1,000 events / 1 MiB / 500 ms (gzip) and backs off on 429/503.
- Fork safety: a pid change reinitializes the HTTP pool, the spool handle, and the shipper.
- Network filesystems are detected and warned about (fsync semantics, FAILURE_SEMANTICS §1).

## 9. Compatibility matrix (CI)

- Python 3.11–3.15 (decision D16).
- openai / anthropic / google-genai: oldest supported minor + latest, pinned. A weekly job runs against the newest releases, executing fixture tests plus differential retry tests.

## 10. Unsupported in v1

Realtime/WebSocket APIs; server-side tools (strict: rejected; non-strict: provisional bounds only); fine-tuning; file/vector storage fees. Reconciliation surfaces these as unattributed `provider_higher` deltas.

## 12. Implementation notes (M6)

The M6 implementation follows this design. Where it differs:

- **Exceptions.**
  - `BudgetExceeded(reservation_id, node, reason, requested_nano)`: the server reports the
    denying node and reason, but not headroom or reset time.
  - `UnboundedRequest(reasons)` carries every reason the bound engine produced.
  - `AdmissionRejected(status, code, message)` covers non-retryable API errors, such as
    authentication or validation failures.
  - `UsageError` reports caller bugs.
- **Bounds API.** There is one `ug.quote(provider, api, request)` instead of per-provider
  helpers. `Bound.manual(...)` covers unpriced endpoints; manual bounds are always PROVISIONAL.
- **Retry profiles** live in the SDK (`usagegate.retry`), not in core, because core forbids
  floats (UG001). They were derived from openai 3.74.1, anthropic 2.23.0 and
  google-genai 3.12.0, and tested differentially. google-genai retries only timeouts and
  connect errors, never read errors (found by the differential tests).
- **Streams** prime the first event inside the attempt, so failures before any data are retried.
- **Async spool writes** are synchronous: a bounded fsync that is never awaited. A cancellation
  therefore cannot interrupt a durable record.
- **Admission outcome unknown.** When the admission outcome is unknown, the SDK writes only
  `reservation_abandoned`. The server releases on it, and never creates an orphan from it.
- **Transport heartbeat.** There is no heartbeat for very long streams. Leases are extended
  before each attempt only, so a stream that outlives the lease (default 600 s, at most
  3600 s) becomes UNCERTAIN at the deadline and is settled when its facts arrive.
- **Spool retirement.** A drained adopted spool is deleted, and so is a cleanly closed spool
  with no open call (`Spool.retire`). Before this, every crash or restart left a file behind
  forever, and each adoption rescanned all of them (found by B5).

