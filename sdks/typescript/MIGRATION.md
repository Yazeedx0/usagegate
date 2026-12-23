# Migrating to the UsageGate TypeScript SDK

## From raw provider calls

1. Create one `UsageGateClient` per process with your server URL, API key and a local persistent
   `spoolDir`.
2. Create the integration for your provider (`usagegate-sdk/openai`, `/anthropic`, `/google`,
   `/compatible` or `/vercel`).
3. Pass your existing provider SDK client and the **same request parameters** to the guarded
   method. The provider endpoint and credentials are unchanged; only `maxRetries` is disabled per
   request so UsageGate can own retries and account for every attempt.
4. Remove/avoid retry loops around provider calls that duplicate UsageGate's retry ownership.

```diff
-const reply = await openai.chat.completions.create({ model, messages, max_tokens });
+const reply = await openaiCalls.chat(openaiClient, { model, messages, max_tokens }, { customer });
```

If your provider or endpoint is not in the registry, pass a `Bound.manual(...)` (non-strict) or
register an OpenAI-compatible protocol endpoint per client. `Bound.manual` is provisional and is
always rejected by strict budgets.

## From the Python SDK

| Python | TypeScript |
|---|---|
| `usagegate.Client(server_url=..., api_key=..., spool_dir=...)` | `new UsageGateClient({ serverUrl, apiKey, spoolDir })` |
| `usagegate.AsyncClient(...)` | same `UsageGateClient` (all methods are async) |
| `ug.quote(provider, api, request)` | `ug.quote(provider, api, request)` |
| `ug.reserve(bound, tags=...)` context manager | `const r = ug.reserve(bound, { tags }); await r.open(); try { ... } finally { await r.close(); }` |
| `for attempt in r.attempts(profile=..., max_retries=...)` | `await r.run(fn, { profile, maxRetries })` or `for await (const attempt of r.attempts(...))` |
| `r.settle(usage, http_status=..., provider_request_id=...)` | `await r.settle(usage, { httpStatus, providerRequestId })` |
| `ug.openai.chat(client, tags=..., **kwargs)` | `openai(ug).chat(client, params, { tags, ... })` |
| `ug.anthropic.messages(...)` | `anthropic(ug).messages(...)` |
| `ug.gemini.generate_content(...)` | `google(ug).generateContent(...)` |
| `ug.provider("groq").chat(...)` | `providerCalls(ug, "groq").chat(...)` |
| `Bound.manual(provider=..., api=..., model=..., nano=...)` | `Bound.manual({ provider, api, model, nano })` (nano is `bigint`) |
| `with ug.openai.chat_stream(...) as stream:` | `const stream = await openai(ug).chatStream(...); try { for await (...) } finally { await stream.close() }` |
| `Client(client_leases=True, fail_open=True)` | `new UsageGateClient({ clientLeases: true, failOpen: true, ... })` |
| `Client(ephemeral=True, fail_open=True)` | `new UsageGateClient({ durability: 'ephemeral', failOpen: true, ... })` |
| `ug.enforcement_status()` | `ug.enforcementStatus()` (amounts are `bigint`) |
| `ug.flush(timeout)` / `ug.close(timeout)` | `await ug.flush(timeoutMs)` / `await ug.close(timeoutMs)` |
| `ManagementClient` / `AsyncManagementClient` | `new ManagementClient(...)` from `usagegate-sdk/management` |
| `contextvars` customer context | `withCustomer(id, fn)` / `client.forCustomer(id)` using `AsyncLocalStorage` |

Financial parity notes:

- Money is `bigint` nano-USD in TypeScript. JSON wire fields stay compatible with the existing
  server: monetary integers are encoded as exact JSON integer tokens and decoded with a lossless
  JSON parser, rejecting unsafe JavaScript numbers instead of rounding them.
- The TypeScript SDK reports the provider's counters (`UsageReport`), and the server normalizes them.
  The Python SDK sends the same reports. A `UsageRecord` that the application fills in itself has the
  same dimensions and evidence classes in both, in camelCase here.
- Retry profiles are derived from the current official JavaScript/TypeScript SDK versions
  (`openai` 7.80.0, `@anthropic-ai/sdk` 1.23.0, `@google/genai` 3.12.0), not copied mechanically
  from Python; where the JavaScript SDKs differ (for example OpenAI's 60-second server-delay cap),
  the SDK follows the JavaScript SDK behaviour.
- The Python and TypeScript SDKs run the same language-neutral conformance fixtures under
  `contracts/conformance/` in CI.

## From a proxy/gateway

UsageGate is not a gateway and does not proxy requests. Remove the gateway base URL from your
provider client configuration, restore the provider's official endpoint, and wrap provider calls
with the guarded integration as above. Budget enforcement happens at admission before dispatch;
provider requests remain direct.

## Upgrading / compatibility

### Prices and bounds moved to the server

Upgrade **all server replicas first**. This SDK refuses an older server with `IncompatibleServer`
before the provider is called. Older SDKs keep working with a new server, also on the same budgets,
and the spool files of an older SDK are adopted and shipped unchanged.

| Before | Now |
|---|---|
| `new UsageGateClient({ catalog, profiles })` | `ConfigurationError`. Upload prices of your organization to the server (`POST /v1/manage/catalog/stage`, then approve); they apply to every client |
| `ug.quote(...)` returned a priced `Bound` | It measures only. Reading `holdNano` or `quality` throws `UsageError` until the bound is priced. Use `await ug.fetchQuote(...)` to see the amount |
| `ug.quote(..., { at })` | Removed: the server uses the prices of the time of admission |
| `ug.quote` threw `UnboundedRequest` for unknown models and strict calls | `open()` or the guarded call throws `UnboundedAdmission`, a subclass, with `status` and `reasons`. One admission request is made |
| `stream.usage` was a `UsageRecord` with `status` and `confirmed` | A `UsageReport`: the provider's own counters in `usage`, and how the stream ended in `stream` |
| `BatchItem.outcome` was `exact`, `lower_bound` or `uncertain` for an answered request | `reported`; what the usage proves is decided by the server and shown there |
| `Rational`, `roundSettlement`, `roundHold`, `parseDecimal`, `formatDecimal`, `CatalogStack`, `PricingContext`, `ProfileRegistry`, `quote`, `chatCompletionUsage`, `ChatCompletionStream` and similar exports | Removed. `usageReporter(protocol, api)` replaces the usage functions |
| `nanoFromUsd(text)` returned `rounded`, `exact` and `residue` | It returns `rounded` and `lossless` |

Other changes in what is recorded:

- Provider tools of the Vercel AI SDK, files in tool results, response schemas and the Anthropic
  thinking budget are now part of what is measured. Such calls were bounded too low before.
- A stream of the Vercel AI SDK that ended without a finish reason no longer counts as complete.

### Behaviour changes with client leases and failure policies

- **`durability: 'ephemeral'` now needs `failOpen: true`.** Without it the constructor throws
  `ConfigurationError`. An ephemeral spool cannot hold a durable dispatch intent, so it is only used
  for calls whose budgets all have the `fail_open` policy on the server. Before, every call that was
  not strict was accepted. To migrate, either move `spoolDir` to persistent storage and remove the
  option, or set the policy on the budgets (this acknowledges that their exposure is unbounded
  during an outage) and enable `failOpen`. Other calls are refused before dispatch with
  `DurableSpoolRequired`.
- A `spoolDir` on `tmpfs` or `ramfs` is refused unless the client is `ephemeral`.
- A reservation that was closed or refused cannot be opened again (`UsageError`): reserve again.
- `EnforcementUnavailable.policy` can be `client_lease` as well as `fail_closed`.
- The SDK holds an exclusive SQLite lock on its spool. Tools that read a live spool file now fail
  with `database is locked`.
- `clientLeases` and `failOpen` are off by default. They send new kinds of facts, so upgrade the
  server first. Existing spool files are adopted without a migration step.

### General

- The package follows semantic versioning from `0.x` to `1.0`. Minor versions may add endpoints or
  provider registry entries; breaking wire/API changes require a major version.
- Supported Node.js: `>= 22.13.0` (Node 22 LTS, 24 LTS, 26 current tested in CI). ESM and CommonJS
  are both built and tested from the packed npm artifact.
- Provider SDK compatibility ranges are listed in `README.md`; provider packages are optional, so
  applications only install the SDKs they use.
- Facts with usage reports, and calls admitted by a lease with rates of the server, have `v: 2`. All
  other facts are still `v: 1`. Monetary wire fields remain JSON integers; SDKs must decode losslessly.
