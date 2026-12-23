# UsageGate architecture documents

Start with [ARCHITECTURE](ARCHITECTURE.md). To run it, read [DEPLOYMENT](DEPLOYMENT.md). To call it from code, read the [SDK guide](SDK_GUIDE.md).

| Document | Purpose |
|---|---|
| [DEPLOYMENT.md](DEPLOYMENT.md) | Deployment, image roles, external PostgreSQL, headless init, backup/restore and the experimental Helm chart |
| [BENCHMARKS_DEPLOYMENT.md](BENCHMARKS_DEPLOYMENT.md) | Measured demo timing/footprint and pending capacity targets |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, stack evaluation, enforcement, events, recovery, reconciliation, API, security |
| [FINANCIAL_INVARIANTS.md](FINANCIAL_INVARIANTS.md) | Money rules, reservation state machine, idempotency, ledger, the bounded-enforcement theorem |
| [FAILURE_SEMANTICS.md](FAILURE_SEMANTICS.md) | Per-operation failure behaviour, overshoot bound, failure policies, partitions |
| [DATA_MODEL.md](DATA_MODEL.md) | Usage model, Postgres schema (counters, leases, ledger, RLS roles), event wire format |
| [SDK_DESIGN.md](SDK_DESIGN.md) | Integration strategy, public API, hold estimation, per-provider usage extraction, retries, spool |
| [SDK_GUIDE.md](SDK_GUIDE.md) | Using the Python SDK: configuration, guarded calls, streams, providers, core API, failure effects (M6) |
| [sdks/ARCHITECTURE.md](sdks/ARCHITECTURE.md) | Multi-language SDK architecture, shared contracts, durability and provider integration model |
| [sdks/COMPATIBILITY.md](sdks/COMPATIBILITY.md) | Runtime/provider compatibility matrix and versioning policy |
| [sdks/CONFORMANCE.md](sdks/CONFORMANCE.md) | Fixtures that all four SDKs run, and mixed-language verification |
| [sdks/BENCHMARKS.md](sdks/BENCHMARKS.md) | TypeScript SDK measured overhead, memory, shipping, package footprint |
| [contracts/conformance/](../contracts/conformance/README.md) | Language-neutral conformance fixtures and independent derivations |
| [PRICING.md](PRICING.md) | Money types, rounding boundaries, catalog model, pricing algorithm, snapshot import contract, upstream import |
| [benchmarks/M3_ADMISSION.md](benchmarks/M3_ADMISSION.md) | Direct admission: bursts, open-loop rates and a 30-minute run |
| [benchmarks/M4_ESCROW.md](benchmarks/M4_ESCROW.md) | Escrow leases against direct admission |
| [benchmarks/B4_FAILOVER.md](benchmarks/B4_FAILOVER.md) | Measured B4 results (store failover: sync loss, async D, stale primary, pause) |
| [benchmarks/B8_ROUNDING_DRIFT.md](benchmarks/B8_ROUNDING_DRIFT.md) | Measured B8 results (rounding drift), with methodology and environment |
| [PROVIDERS.md](PROVIDERS.md) | Usage normalization per provider, streaming state machine, capability matrix (M2), extended registry (M6) |
| [PROVIDER_MATRIX.md](PROVIDER_MATRIX.md) | Generated compatibility matrix: 303 providers, per-capability evidence levels (M6) |
| [invariants.toml](invariants.toml) | Machine-checked ownership of every invariant ID by milestone (enforced in CI) |

Evidence labels: **[V]** verified in primary docs · **[S]** secondary source · **[A]** assumption with a validating milestone.

## Primary sources consulted (2026-12)

- OpenAI spend limits — https://developers.openai.com/api/docs/guides/spend-limits
- OpenAI Admin APIs / Costs — https://developers.openai.com/api/docs/guides/admin-apis , https://developers.openai.com/api/reference/resources/organization/subresources/audit_logs/methods/get_costs
- OpenAI chat streaming events — https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events
- Anthropic Usage & Cost API — https://platform.claude.com/docs/en/api/usage-cost-api
- Anthropic streaming — https://platform.claude.com/docs/en/api/messages-streaming
- Anthropic Python SDK (retries) — https://platform.claude.com/docs/en/cli-sdks-libraries/sdks/python
- LiteLLM budgets & reservation — https://docs.litellm.ai/docs/proxy/budget_reservation , https://docs.litellm.ai/docs/proxy/proxy_budget , https://docs.litellm.ai/docs/proxy/cost_tracking
- Portkey budget limits — https://portkey.ai/docs/product/ai-gateway/virtual-keys/budget-limits
- Helicone rate limits — https://docs.helicone.ai/features/advanced-usage/custom-rate-limits
- Vercel AI Gateway budgets — https://vercel.com/docs/ai-gateway/observability-and-spend/budgets
- Cloudflare AI Gateway spend limits — https://developers.cloudflare.com/ai-gateway/features/spend-limits
- Langfuse cost tracking — https://langfuse.com/docs/observability/features/token-and-cost-tracking
- OpenMeter entitlements — https://openmeter.io/docs/billing/entitlements/overview
- Stripe token billing — https://docs.stripe.com/billing/token-billing
- Redis WAITAOF (basis for rejecting Redis as durable admission store) — https://redis.io/docs/latest/commands/waitaof/
- Redis multi-key / CROSSSLOT — https://redis.io/docs/latest/develop/using-commands/multi-key-operations/
- Redis licensing — https://redis.io/legal/licenses/
- OpenAI / Anthropic Python SDK retry logic (source) — https://github.com/openai/openai-python/blob/main/src/openai/_base_client.py , https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/_base_client.py
- OpenAI chat `max_completion_tokens` (includes reasoning) — https://developers.openai.com/api/reference/resources/chat
- Anthropic token counting (estimate) — https://platform.claude.com/docs/en/build-with-claude/token-counting
- Gemini thinking — https://ai.google.dev/gemini-api/docs/thinking
- Google Cloud Billing export — https://docs.cloud.google.com/billing/docs/how-to/export-data-bigquery-tables/standard-usage

Secondary (used only where labelled [S]): OpenAI community forum threads on streaming usage, the Gemini developer forum on usage metadata and billing labels, the openai-python README (httpx2), and dev.to/GitHub listings of in-process budget libraries.
