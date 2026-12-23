# TypeScript SDK Provider Capability Matrix

Status: `usagegate-sdk` 0.1.0, 2026-12-21. Full generated registry:
`data/provider_capabilities.json` (mirrors `docs/PROVIDER_MATRIX.md`); runtime lookup via
`client.capability(provider, api)`. **No provider is strict-eligible** until bound profiles are
experimentally verified (gate G3).

Legend: doc. = implemented against official SDK/docs and fixture/local-protocol tested;
prov. = provisional (derived protocol compatibility or unverified upstream price/bound);
— = unsupported; tested = official SDK version used by contract tests.

## Native integrations

| Provider / API | Integration subpath | Tested SDK | Usage | Stream | Pricing | Bound | Retry | Strict |
|---|---|---|---|---|---|---|---|---|
| `openai` / `chat.completions` | `usagegate-sdk/openai` | `openai` 7.80.0 | doc. | doc. | prov. (upstream_unverified) | prov. | doc. (JS source) | no |
| `openai` / `responses` | `usagegate-sdk/openai` | `openai` 7.80.0 | doc. | doc. | prov. | prov. | doc. | no |
| `openai` / `embeddings` | `usagegate-sdk/openai` | `openai` 7.80.0 | doc. | — | prov. | prov. | doc. | no |
| `anthropic` / `messages` | `usagegate-sdk/anthropic` | `@anthropic-ai/sdk` 1.23.0 | doc. | doc. | prov. | prov. | doc. | no |
| `google` / `generate_content` | `usagegate-sdk/google` | `@google/genai` 3.12.0 | doc. | prov.* | prov. | prov. | prov.* | no |

\* Google JS SDK `generateContentStream` usage is cumulative snapshots; adapter is fixture-tested
and contract-tested against the installed SDK but streaming capability remains provisional, as
in the Python evidence matrix. Retries occur only if the caller configures
`httpOptions.retryOptions`; the guarded call disables SDK retries per request and reproduces
the configured attempts/profile.

## Cloud platforms (protocol-compatible, provisional)

| Provider ids | Protocol | SDK passed by caller | Evidence |
|---|---|---|---|
| `azure` | OpenAI (chat/responses/embeddings) | `openai` client with Azure base URL/options | prov.; not strict |
| `amazon-bedrock` | Anthropic messages | `@anthropic-ai/sdk` compatible client/proxy | prov. |
| `google-vertex`, `google-vertex-anthropic` | Google / Anthropic | `@google/genai` Vertex client / Anthropic compatible client | prov. |

## Compatible hosting platforms and gateways

Registry includes 294 compatible endpoints (Groq, xAI, Mistral, DeepSeek, Together, Fireworks,
OpenRouter, Perplexity, Cerebras, DeepInfra, Cohere compatibility, etc.) and 12 self-hosted
runtimes (vLLM, Ollama, llama.cpp, SGLang, TGI, LocalAI, LM Studio). They are accepted only
through the registry (`providerCalls(ug, id)`) or explicit `ug.registerProvider(...)`; arbitrary
OpenAI-looking URLs are rejected with `UsageError`. They are measured and read by the rules of the
native protocol, are always **provisional**, never strict-eligible, and use the protocol retry
profile. The server has builtin prices for 25 of these providers; endpoints without prices
require `Bound.manual(...)` (provisional) or an organization catalog; server-side unrecognized
pricing attributes stay in `unpriced_suspense` rather than being priced as standard.

## Vercel AI SDK

| Integration | Tested `ai` | Workflows verified | Retry boundary |
|---|---|---|---|
| `usagegate-sdk/vercel` `usagegateMiddleware` | 7.1.16 (`LanguageModelV4Middleware`) | `generateText`, `streamText`, structured output (`Output.object`), tools, multi-step (`stopWhen: stepCountIs`), AI SDK retries, nested guarded-call duplicate prevention, customer context | AI SDK retries execute above middleware and are metered individually; provider-internal retries below middleware are not observable — disable in provider config for strict attempt visibility |

## Explicitly unsupported

Realtime/WebSocket APIs, fine-tuning, file/vector storage fees, strict budgets for server-side
tools, browser/Edge runtimes, durable spool without persistent storage, and claiming provider
compatibility from an OpenAI-compatible shape alone without a registry entry/capability record.
