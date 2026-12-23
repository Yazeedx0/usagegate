# UsageGate — Provider Usage, Streaming and Capabilities

Status: **Implemented** (`usagegate_core.usage`, `usagegate_core.report`, `usagegate_core.providers`, `usagegate_core.bounds`).
Machine-readable registry: `packages/usagegate-core/src/usagegate_core/data/provider_capabilities.json`.

Evidence was gathered on 2026-12-20 from the pinned official SDK sources (openai 3.74.1, anthropic 2.23.0,
google-genai 3.12.0, dev-only dependency group `providers`) and from official documentation.
**No paid provider calls were made.** Every fixture is synthetic, shaped after official schemas, and
validated against the pinned SDK models (contract tests).

## 0. Who reads what

An SDK copies the provider's usage counters into a **usage report** (`usagegate_core.report`) and
notes how the answer ended. The server interprets the report when it ingests the fact: which counters
are nested, which are final, what they cost. The tables below describe that interpretation. It exists
once, in `usagegate_core.providers`, for all SDKs.

`adapter_for(protocol, api)` returns the reader of one API. `respond(answer)` reads a whole answer,
`feed(event)` and `report(interrupted=...)` read a stream; both give a `UsageReport`.
`interpret(report)` gives the normalized usage. Reports that the server cannot make sense of are
`missing` usage: the cost stays uncertain.

## 1. Normalized usage

Usage is expressed in **exclusive leaf dimensions** (`usagegate_core.usage.DIMENSIONS`). Each leaf
is described by facets (direction, token type, modality, cache TTL, tool type), which is how upstream
prices are matched (PRICING.md §8).

| Family | Leaves |
|---|---|
| Input tokens | `input.{text,audio,image,video}` (uncached), `input.cache_read.{text,audio,image,video}`, `input.tool.{text,audio,image,video}` (tool results fed back as input), `input.cache_write.text` (retention not reported), `input.cache_write_{5m,30m,1h,12h}.text` |
| Output tokens | `output.{text,audio,image,video}` (excluding reasoning), `output.reasoning` |
| Provider tools | `tool.web_search.calls`, `tool.web_fetch.calls`, `tool.file_search.calls`, `tool.code_interpreter.sessions`, `tool.image_generation.calls` |
| Storage | `storage.cache.token_hours` (explicit cache storage; billed outside requests, never in a usage record) |

Evidence classes (FINANCIAL_INVARIANTS U2, R8):

| Field | Meaning | Billable? |
|---|---|---|
| `confirmed` | Final provider-reported quantities (includes confirmed zeros) | Yes, when `status = complete` |
| `lower_bounds` | Provider-reported values that may still grow (cut streams) | Only as the certain part of an uncertain charge |
| `estimated` | Client-side estimates | Never |
| `unknown` | Dimensions that may hold unreported billable usage | Never as zero |

`status`: `complete` / `partial` / `missing`. Optional sub-counters that a provider omits are
treated as no activity **and recorded in `notes`**, mirroring the upstream dataset's extractors.
Contradictory counters (a subset larger than its parent) are never clamped: such usage counts as
missing, and the cost stays uncertain.

### 1.1 Executed attributes (ADR-0017)

Adapters report the executed attributes **verbatim**, including neutral values. Pricing semantics
live in `usagegate_core.pricing.attributes.BUILTIN_ATTRIBUTES`.

| Provider | Attribute (source) | Values and semantics |
|---|---|---|
| OpenAI | `service_tier` (response) | `default` neutral; `priority`, `flex`, `fast` priced; `scale` unsupported. A request for `fast` reports `priority`. |
| Anthropic | `service_tier` (usage) | `standard` neutral; `priority` priced (commitment-based, no builtin price); `batch` → `processing=batch` (priced) |
| Anthropic | `speed` (usage) | `standard` neutral; `fast` priced |
| Anthropic | `inference_geo` (usage) | `global` neutral; `us` priced at 1.1× on token dimensions for Claude 4.6+ (not in upstream data, so refused until priced). Server-tool fees under `us` are undocumented. |
| Gemini | `usage_metadata.service_tier`, else Vertex `traffic_type` | `standard`/`unspecified`/`ON_DEMAND` neutral; `priority`, `flex` priced; `provisioned` unsupported; `offpeak` and anything new are unknown. Contradicting fields raise `InconsistentUsageError`. |

An executed value that is not reported is implied only when the request determines it uniquely.
For example, Anthropic `inference_geo` on a 4.6+ model may be the workspace default `us`.

## 2. Capability matrix

Levels:
- `documented`: implemented against official docs or SDK schemas, fixture-tested only.
- `provisional`: rests on an unconfirmed assumption.
- `experimentally_verified`: confirmed by a controlled E4 experiment. No capability has this level yet.
- `unsupported`.

| Provider / API | Usage | Streaming | Pricing | Upper bound | Strict |
|---|---|---|---|---|---|
| `openai` / `chat.completions` | documented | documented | provisional | provisional | no |
| `openai` / `responses` | documented | documented | provisional | provisional | no |
| `openai` / `embeddings` | documented | unsupported | provisional | provisional | no |
| `anthropic` / `messages` | documented | documented | provisional | provisional | no |
| `google` / `generate_content` | documented | provisional | provisional | provisional | no |

Pricing is `provisional` everywhere because every builtin price is `upstream_unverified`
(ADR-0016). Upper bounds are `provisional` because no bound profile is VERIFIED; that needs E4
experiments. **No provider is strict-eligible yet.** This is the honest state, not a defect.

### 2.1 Extended provider registry (M6)

M6 extends the registry from the 5 native endpoints above to every provider endpoint that
speaks one of their protocols. The full generated matrix is in `PROVIDER_MATRIX.md`, built
by `usagegate-devtools catalog build` from:

- `catalog/registry/native.json`: the native entries above, plus SDK integration and retry
  levels;
- pinned models.dev `provider.toml` files (339 providers at a fixed revision, sha256 in
  `catalog/sources.toml`). Every provider whose endpoint is explicitly OpenAI-compatible
  (chat completions) or Anthropic-compatible (messages) with a base URL is included, except
  subscription plans and non-API products (`catalog/registry/providers.toml [exclude]`);
- curated entries for providers with their own JS SDKs in models.dev (Groq, xAI, Mistral,
  Cerebras, Together, DeepInfra, Perplexity, Cohere compatibility), cloud platforms (Azure
  OpenAI, Bedrock and Vertex for Anthropic models, and Vertex for Gemini) and self-hosted
  runtimes (vLLM, Ollama, llama.cpp, SGLang, TGI, LocalAI, and LM Studio from models.dev);
- genai-prices, which provides per-provider price catalogs (`data/catalogs/<id>.json`,
  loaded lazily by the SDK and by server ingest) for the 25 providers with per-request
  prices.

Rules for derived entries (enforced by `test_derived_providers_never_claim_more_than_provisional`):

- Usage, streaming, upper bound, SDK integration and retry are at most **provisional**. The
  entry reuses the native protocol's adapter, measurement and bound profile; the profile id is
  `<provider>~<native profile>` and the bound quality is PROVISIONAL or PARTIAL.
- Dialect counters that duplicate interpreted counters are ignored per provider (DeepSeek's
  `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`). Any **other** unrecognized
  positive integer usage counter turns the record PARTIAL: lower bounds, with every API
  dimension unknown. Examples are xAI's legacy `reasoning_tokens` and Perplexity's
  `citation_tokens`. Such a counter is never silently ignored.
- Pricing is `provisional` with a catalog and `unsupported` without one. Unsupported
  endpoints need an organization catalog or `Bound.manual`, and the server holds their
  usage in suspense (unpriced) until organization price management (M9).
- No derived entry is strict-eligible.

## 3. OpenAI

**Endpoints:** Chat Completions, Responses, Embeddings (`providers/openai.py`).

| Provider field | Relation | Leaf |
|---|---|---|
| `prompt_tokens` / `input_tokens` | inclusive parent | `input.text` = parent − nested |
| `prompt_tokens_details.cached_tokens` / `input_tokens_details.cached_tokens` | ⊂ parent, disjoint from writes | `input.cache_read.text` |
| `…cache_write_tokens` | ⊂ parent | `input.cache_write.text`, or `input.cache_write_30m.text` + `input.cache_write_12h.text` when `cache_write_tokens_details` is present (split must sum) |
| `prompt_tokens_details.audio_tokens` / `image_tokens` | ⊂ parent | `input.audio` / `input.image` |
| `completion_tokens` / `output_tokens` | inclusive parent | `output.text` = parent − nested |
| `…reasoning_tokens` | ⊂ output | `output.reasoning` |
| `completion_tokens_details.audio_tokens` | ⊂ output | `output.audio` |
| Responses `output[*].type` = `web_search_call` / `file_search_call` / `code_interpreter_call` / `image_generation_call` | per call (not in the usage object) | `tool.*` |
| `service_tier` (response) | pricing attribute | `service_tier=…` |

Sources: `openai/types/completion_usage.py`, `responses/response_usage.py`, and the prompt-caching
guide: "Both counts are included in `usage.input_tokens`; don't add them to that total", and the TTL
split "sum to `cache_write_tokens`".

**Streaming.**
- Chat: OpenAI sends usage only in a final chunk with empty `choices`, and only with
  `stream_options.include_usage=true`. Without it, or if the stream is cut, the outcome is `missing`.
  Some compatible providers repeat a running total in every chunk. Usage is final only in a chunk
  without choices, or with or after a finish reason. A running total of a stream that was cut is
  `partial`.
- Responses: only terminal events (`response.completed` / `.incomplete` / `.failed`) carry usage. A
  repeated or older `sequence_number` is ignored as a duplicate.
- Responses: output items named `*_call` that are neither priced per call nor known to cost only
  tokens make the usage `partial`.

**Limitations.**
- Modality details are assumed to describe uncached tokens.
- Code interpreter and image generation fees have no upstream price, so they stay unpriced.
- `previous_response_id` / `conversation` make input unboundable.

## 4. Anthropic

**Endpoint:** Messages (`providers/anthropic.py`).

| Field | Relation | Leaf |
|---|---|---|
| `input_tokens` | **exclusive** (after the last cache breakpoint) | `input.text` |
| `cache_read_input_tokens` | exclusive | `input.cache_read.text` |
| `cache_creation_input_tokens` | exclusive; split by `cache_creation.ephemeral_{5m,1h}_input_tokens` (split must sum) | `input.cache_write_5m.text` / `input.cache_write_1h.text`, else `input.cache_write.text` |
| `output_tokens` | inclusive billing total | `output.text` = total − thinking |
| `output_tokens_details.thinking_tokens` | ⊂ output | `output.reasoning` |
| `iterations[*]` of type `compaction` | **not** in the counters above | added to them |
| `iterations[*]` of another model (`advisor_message`, `fallback_message`) | not in the counters above, other prices | usage becomes `partial` |
| `server_tool_use.web_search_requests` / `web_fetch_requests` | calls | `tool.web_search.calls` / `tool.web_fetch.calls` |
| `service_tier` = `batch` / `priority`, `speed` = `fast`, `inference_geo` | attributes | `processing=batch`, `service_tier=priority`, `speed=fast`, `inference_geo=…` |

Sources: `anthropic/types/usage.py`, and platform.claude.com prompt caching: "total_input_tokens =
cache_read_input_tokens + cache_creation_input_tokens + input_tokens".

**Streaming.** `message_start` carries the initial usage. `message_delta` fields are **cumulative**
(SDK: "The cumulative number of …"): they replace earlier values and are never added. Usage is final
only on `message_stop` with no prior `error` event; an error is sticky. A cut stream yields
`partial` with lower bounds.

## 5. Google Gemini

**Endpoint:** `generate_content` / `generate_content_stream` (`providers/gemini.py`). Both camelCase REST JSON and snake_case SDK objects are accepted.

| Field | Relation | Leaf |
|---|---|---|
| `promptTokenCount` | **includes** cached content | uncached = prompt − cached, split by `promptTokensDetails` modality |
| `cachedContentTokenCount` | ⊂ prompt | `input.cache_read.*` by `cacheTokensDetails` modality |
| `toolUsePromptTokenCount` | **separate** from prompt | `input.tool.*` |
| `candidatesTokenCount` | separate | `output.*` by `candidatesTokensDetails` modality |
| `thoughtsTokenCount` | separate | `output.reasoning` |
| `trafficType` = `ON_DEMAND_PRIORITY` / `ON_DEMAND_FLEX` | attribute | `service_tier=priority` / `flex` |

Source: `google/genai/types.py` (`GenerateContentResponseUsageMetadata`): total = prompt + candidates
+ tool-use + thoughts. `DOCUMENT` modality is billed as image [A: mirrors the upstream extractor].

**Streaming.** Each chunk's `usageMetadata` is treated as a cumulative snapshot (the last one
wins) [A]. Usage is final once a candidate has a `finishReason`; otherwise the outcome is `partial`.

## 6. Vercel AI SDK

The AI SDK has usage objects of its own. The TypeScript SDK reports them together with the provider's
raw usage object (`protocol: "ai-sdk"`, `providers/ai_sdk.py`). The provider's own counters are used
if they are there. Otherwise the AI SDK's counters are used; if they contradict each other, or if a
tool ran at the provider, the usage is not complete.

## 7. Streams

A report says four things about a stream: `interrupted` (the caller stopped or the connection broke),
`errored` (the provider sent an error event), `ended` (the provider said that the generation is over)
and `totals` (the last usage covers the whole generation). The server decides:

| Observed | Usage |
|---|---|
| `ended` and `totals`, no error, nothing unreadable | `complete`, also if the caller stopped reading afterwards |
| the closing event with the whole usage (OpenAI Responses) | `complete`, whatever came before it |
| any other stream with counters | `partial`: the counters are lower bounds, every dimension stays unknown |
| no counters | `missing` |

- Readers keep **counters only**, never generated content, so memory is O(1) in output length.
- `feed()` never raises for malformed provider data: it is counted in `unreadable`, and usage is then
  not final.
- `feed()` after `report()` raises `StreamClosedError` (a caller bug). `report()` is idempotent.
