# usagegate-sdk

UsageGate TypeScript/JavaScript SDK for **proxyless budget enforcement and cost accounting**.

The SDK admits every billable AI request against your hierarchical UsageGate budgets **before**
dispatch, records a durable dispatch intent and provider-reported usage in a local SQLite spool,
and ships those facts to your self-hosted UsageGate server. Requests travel directly from your
application to the AI provider: there is no gateway, no proxy, and no provider endpoint change.

- Native TypeScript with strict types, dual ESM/CommonJS output and generated declarations.
- No prices and no price rules: the SDK measures requests and reports usage, and the server computes
  bounds and charges. A price correction needs no new SDK release.
- `bigint` nano-USD amounts; never uses JavaScript `number` for money.
- Durable spool on `node:sqlite` in a worker thread (Node.js >= 22.13.0); zero runtime dependencies.
- UsageGate-owned retries with provider-exact profiles and one admission per attempt.
- Official OpenAI, Anthropic, Google GenAI, OpenAI-compatible and Vercel AI SDK integrations.
- Tree-shakable subpath exports and optional provider packages (no provider package is a runtime
  dependency of `usagegate-sdk`).

## Install

The package is `usagegate-sdk`. It is not published to npm yet, and the `@usagegate/sdk` package there is not ours. Build it here with
`npm ci && npm run build && npm pack`, then install the resulting file:

```bash
npm install ./usagegate-sdk-0.1.0.tgz
# install only the provider SDKs your application already uses:
npm install openai            # optional integration
npm install @anthropic-ai/sdk # optional integration
npm install @google/genai     # optional integration
npm install ai                # optional Vercel AI SDK integration
```

Requires a UsageGate server that reads measurements and usage reports (upgrade the server first; an
older one is refused with `IncompatibleServer`), and Node.js **>= 22.13.0** (for the built-in `node:sqlite` module, run in a worker thread).
No Python runtime is required. Edge/browser runtimes and ephemeral serverless environments do not
provide the durable storage required for strict enforcement; see **Durability** below.

## Quick start

```ts
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,      // e.g. http://usagegate.internal:8000
  apiKey: process.env.USAGEGATE_API_KEY!,     // admit + ingest scopes
  spoolDir: '/var/lib/usagegate/spool',       // local persistent disk, not NFS
  tags: { service: 'search-api' },
});

const openaiClient = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
const calls = openai(ug);

const reply = await calls.chat(
  openaiClient,
  {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'hello' }],
    max_tokens: 128,
  },
  { customer: 'acme-corporation', tags: { team: 'search' } },
);

console.log(reply.choices[0]?.message.content);

await ug.flush(); // optional before exit; close() flushes with a bound too
await ug.close();
```

The provider client is your own SDK client, and the return value is the provider SDK's native
response object. Provider exceptions propagate unchanged from the final attempt.

### What is sent to UsageGate

One admission request per call carries sizes and price-relevant parameters: UTF-8 bytes of text,
numbers of messages and tools, the output cap, the model, service tier and similar names. After the
call, the provider's token counters are sent, with its model and tier names. Prompts, answers, tool
arguments and results, documents, images and provider keys never leave your process for UsageGate,
and are not written to the spool.

### Trusted customer identity

Customer identity must come from trusted application context, never from untrusted request input:

```ts
import { withCustomer } from 'usagegate-sdk';

await withCustomer('customer-123', async () => {
  // AsyncLocalStorage keeps identity isolated across concurrent requests.
  return calls.chat(openaiClient, { model: 'gpt-4o-mini', messages, max_tokens: 64 });
});

// Or configure a scoped facade for one customer:
const scoped = ug.forCustomer('customer-123', { team: 'search' });
```

`tags.customer` cannot replace a trusted `customer` from the call option, `withCustomer()`, or the
client default: a conflicting tag throws `UsageError`.

## Provider integrations

Each integration receives your existing provider SDK client; UsageGate never patches provider
modules globally and preserves native responses and streams.

| Subpath | Factory | Methods | Tested SDK |
|---|---|---|---|
| `usagegate-sdk/openai` | `openai(ug)` / `withOpenAI(ug)` | `chat`, `chatStream`, `responses`, `responsesStream`, `embeddings` | `openai` 7.80.0 |
| `usagegate-sdk/anthropic` | `anthropic(ug)` / `withAnthropic(ug)` | `messages`, `messagesStream` | `@anthropic-ai/sdk` 1.23.0 |
| `usagegate-sdk/google` | `google(ug)` / `withGoogle(ug)` | `generateContent`, `generateContentStream` | `@google/genai` 3.12.0 |
| `usagegate-sdk/compatible` | `providerCalls(ug, id)` | all protocol methods | via registered protocol |
| `usagegate-sdk/vercel` | `usagegateMiddleware(ug, opts)` | `wrapLanguageModel` middleware | `ai` 7.1.16 |

Every guarded call accepts `{ tags, customer, bound, strict, signal, requestOptions, maxRetries,
retryProfile, sample }`. `bound` overrides the computed bound; `Bound.manual(...)` is provisional
and never accepted by strict budgets.

```ts
// Anthropic
import Anthropic from '@anthropic-ai/sdk';
import { anthropic } from 'usagegate-sdk/anthropic';

const messages = await anthropic(ug).messages(
  new Anthropic(),
  { model: 'claude-3-5-haiku-latest', max_tokens: 256, messages: [{ role: 'user', content: 'hi' }] },
);

// Google Gemini
import { GoogleGenAI } from '@google/genai';
import { google } from 'usagegate-sdk/google';

const gemini = await google(ug).generateContent(
  new GoogleGenAI({ apiKey: process.env.GEMINI_API_KEY }),
  { model: 'gemini-2.5-flash', contents: 'hello', config: { maxOutputTokens: 256 } },
);

// OpenAI-compatible provider (registered in the provider matrix, e.g. Groq)
import { providerCalls } from 'usagegate-sdk/compatible';
const groq = providerCalls(ug, 'groq');
await groq.chat(groqClient, { model: 'llama-3.3-70b-versatile', messages, max_tokens: 128 });

// Self-hosted runtime without catalog prices: supply a manual bound
const vllm = providerCalls(ug, 'vllm');
await vllm.chat(localClient, { model: 'my-llama', messages, max_tokens: 64 }, {
  bound: Bound.manual({ nano: 2_000_000n, provider: 'vllm', api: 'chat.completions', model: 'my-llama' }),
});
```

Custom endpoints are registered per client and are always provisional:

```ts
ug.registerProvider('acme-llm', { protocol: 'openai', apis: ['chat.completions'], baseUrl: 'https://llm.acme.internal/v1' });
```

Streams are async iterables of native provider events, primed before the call returns so failures
before the first event are retried. Use `for await` or `try/finally { await stream.close(); }`;
exhaustion reports the final usage. After an early close or a failure, what was counted so far is
reported, and the server keeps the rest uncertain:

```ts
const stream = await calls.chatStream(openaiClient, {
  model: 'gpt-4o-mini', messages, max_tokens: 256,
});
try {
  for await (const chunk of stream) process.stdout.write(chunk.choices[0]?.delta?.content ?? '');
} finally {
  await stream.close();
}
console.log(stream.usage?.usage); // the provider's counters; the server interprets them
```

### Batches

OpenAI, Anthropic and Gemini process many requests at half price within a day. Pass pairs of a
unique custom id and the parameters of the single call:

```ts
const batch = await openai(ug).submitBatch(
  openaiClient,
  docs.map((messages, n) => [`doc-${n}`, { model: 'gpt-4o-mini', messages, max_tokens: 200 }] as const),
  { tags: { team: 'search' } },
);
await batch.wait({ pollMs: 60_000 });
for await (const result of batch.results()) {
  console.log(result.customId, result.outcome, result.response ?? result.error);
}
```

Every request is measured, and the server bounds and reserves all of them before anything is
submitted, at standard prices, in groups of 100 per model. If one group is denied, nothing is submitted. Each request is settled as its
result is read, at batch prices (`processing=batch`); the batch is settled once all results are
read, and `batch.settle()` does that without returning them. OpenAI results are read as a stream.
Use `{ api: 'responses' }` or `{ api: 'embeddings' }` for the other OpenAI endpoints, and
`createOptions` for what the SDK's creation call takes.

Batches use online admission only: no client lease, no `failOpen`, and an `ephemeral` client is
refused. A ticket in `<spoolDir>/batches` records the reservations before the creation request,
which is sent once with SDK retries off. Another process, or the Python SDK, can continue from the
same `spoolDir`:

```ts
for (const open of await openai(ug).batches(openaiClient)) {
  if ((await open.refresh()) === 'ended') await open.settle();
}
```

Poll at least once an hour, or the reservations become uncertain until the results are read.
Requests that were cancelled, expired or failed stay charged as uncertain, because UsageGate
releases a hold only on verified evidence; `trustBatchResults: true` on the client accepts the
provider's own statement instead. If the creation request gets no answer, the provider's exception
is raised unchanged (with `usagegateNotes` on it) and the batch is kept: do not submit it again.
`batches()` returns it and `refresh()` looks for it at the provider. Anthropic batches cannot be
found that way: look in the Anthropic Console, then call `batch.attach(id)`, or `batch.forget()`
if it was never created. See ADR-0025.

## Vercel AI SDK

```ts
import { generateText, streamText, wrapLanguageModel } from 'ai';
import { openai as openaiProvider } from '@ai-sdk/openai';
import { usagegateMiddleware } from 'usagegate-sdk/vercel';

const model = wrapLanguageModel({
  model: openaiProvider('gpt-4o-mini'),
  middleware: usagegateMiddleware(ug, { tags: { surface: 'assistant' } }),
});

const { text } = await generateText({ model, prompt: 'Hello', maxOutputTokens: 256 });
```

The middleware uses `wrapLanguageModel` and observes each `doGenerate`/`doStream` invocation. The
Vercel AI SDK executes its retry loop **above** the middleware, so AI SDK retries are observed as
separate admissions and durable attempts. Provider-internal hidden retries below the middleware
are not observable; disable them in provider configuration if you need strict attempt visibility.
If a UsageGate-guarded provider call also runs inside the middleware's operation, the SDK detects
the outer metering context and does not meter it twice.

See `examples/nextjs-route.ts` for App Router route handlers and `examples/vercel-ai-sdk.ts` for
structured output, tools and multi-step agents.

## Core API (any provider or endpoint)

```ts
import { Bound, UsageRecord } from 'usagegate-sdk';

const bound = ug.quote('openai', 'chat.completions', {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'hello' }],
  max_tokens: 64,
}); // measures the request; no network I/O

const reservation = ug.reserve(bound, { tags: { team: 'batch' }, customer: 'cust-1' });
await reservation.open(); // O1: atomic server admission
try {
  const response = await reservation.run(
    async (attempt) => {
      // dispatch your own request; attempt.retriesTaken gives the attempt index
      return myProviderCall(attempt.retriesTaken);
    },
    { maxRetries: 2, profile: OPENAI_RETRY },
  );
  await reservation.settle(usageRecord, { httpStatus: 200, providerRequestId: 'req_1' });
} catch (error) {
  await reservation.close(); // abandons if never dispatched, otherwise records uncertain
  throw error;
}
```

- `reserve(bound).open()` sends the measurement, and the server reserves what the request can cost. It
  throws `UnboundedAdmission` if there is no price or no bound; then nothing is reserved. The amount
  is in `reservation.attemptNano` afterwards. `await ug.fetchQuote(provider, api, request)` returns
  the same bound beforehand, with a request that reserves nothing. No call needs it.
- `settle()` takes a `UsageReport` from `usageReporter(protocol, api).respond(response)` for the
  supported APIs, or a `UsageRecord` for anything else.
- `reservation.topUp(amount?)`, `reservation.extend(seconds?)` are explicit; P1 (top-up/extension)
  and P2 (durable intent) happen automatically before every attempt.
- `reservation.release()` releases a reservation that was never dispatched; it rejects after any
  dispatch because only evidence can release budget.
- `reservation.close()` is idempotent and safe in `finally`.
- `settle(null)` records the attempt uncertain; missing usage is never treated as zero.
- Usage from a different provider endpoint is recorded uncertain, not mispriced.

## Durability and deployment modes

Facts live in a per-process SQLite spool (`WAL`, `synchronous=FULL`, `fullfsync` on macOS) inside a
worker thread so large/busy writes do not block the event loop. A background shipper batches
(≤1000 facts / ≤1 MiB, gzip) to `POST /v1/ingest`. Orphaned spools from crashed processes in the
same directory are adopted, their waiting reservations become release evidence
(`no_dispatch_intent`), and their recorded facts are shipped. A cleanly closed drained spool is
removed. `flush(timeoutMs)` waits for facts to ship; `close(timeoutMs)` flushes with a bound, stops
the shipper and closes the worker. `installGracefulShutdown(client)` installs SIGTERM/SIGINT
handling that calls `close()`.

Deployment expectations:

- **Persistent Node.js server**: pass a local persistent directory (e.g. `/var/lib/usagegate/spool`)
  and keep the default `durability: 'durable'`. Use `installGracefulShutdown`.
- **Container with a persistent volume**: mount a local volume at `spoolDir`; each process gets its
  own spool file and lock. Do not place the spool on NFS/SMB/CephFS (the SDK warns when detected).
- **Ephemeral serverless** (Vercel/Lambda/Netlify/Azure Functions): the default durable mode is
  rejected with `ConfigurationError`. You may explicitly opt in with `durability: 'ephemeral'` and
  `failOpen: true` using `/tmp`. Such a spool can lose the record of a dispatched call, so the SDK
  uses it only for calls whose budgets **all** have the `fail_open` policy on the server. It asks
  the server for the policy before the first call. Calls under any other policy are refused with
  `DurableSpoolRequired`, and calls whose policy is unknown with `EnforcementUnavailable`. `strict`
  and `clientLeases` are not available. For other budgets use a persistent Node server.
- **Memory filesystems** (`tmpfs`, `ramfs`; detected on Linux): refused with `SpoolUnavailable`
  unless the client is `ephemeral`.
- **Edge/browser runtime**: unsupported — there is no durable SQLite worker or file system;
  importing/constructing the client raises `ConfigurationError`.

Corrupt adopted spool files are skipped without blocking recovery. Disk-full/read-only spool errors
surface as `SpoolUnavailable` **before** dispatch. Two live processes never steal each other's
spool lock; a spool from a dead process is adopted by the next process on the same host and volume.
A process also keeps SQLite's exclusive lock on its spool, so no other program can read the file
while it runs. Give Python and Node.js processes separate spool directories: they are safe in a
shared one, but each Python start then waits about 5 seconds per live Node.js process.

## Failure policies and client leases

By default nothing is dispatched while the admission API is unavailable (`fail_closed`). A budget
can have another failure policy on the server. The strictest policy of a call's budget chain
applies, and a client acts on it only if you enable the matching option:

```ts
const ug = new UsageGateClient({
  serverUrl, apiKey, spoolDir,
  clientLeases: true, // budgets with the client_lease policy
  failOpen: true,     // budgets with the fail_open policy
});
ug.enforcementStatus();
// { leases, leaseRemainingNano, failOpenActive, unenforcedCalls, unenforcedBoundNano, unwrittenFacts }
```

- **`clientLeases`**: the process reserves an amount of the budget in advance and admits calls from
  it without a network request, also during an outage. The spool records each debit in the same
  transaction as the dispatch intent. Together, calls cannot exceed the leased amount, which already
  counts against the budget. When the lease is used up or expires during an outage, calls fail
  closed. `close()` returns the unused rest. After a crash the rest stays reserved until another
  process adopts the spool.
  The rates for these calls come with the answer to an online admission of the same class of requests
  (provider, API, model, tier and cache settings). They are used until the server names other prices
  or they expire. The first call of a class therefore asks the server, and is refused during an
  outage. `Bound.manual` needs no rates.
- **`failOpen`**: while admission is unavailable, calls are dispatched **without enforcement, and
  their total cost has no bound**. Each one is recorded, and it counts against the budget after
  recovery. The recorded amount uses the last known rates of the class; a class that this process
  never had admitted is refused, because there is no amount to record. The start and the end of such
  an episode are reported through `onError` and as a process
  warning. Denials and other definitive refusals never fail open.

The process learns policies only from the server and keeps them in memory. A policy that is unknown,
or that could not be confirmed for 24 hours, means `fail_closed`. Consequently a process that starts
during an outage fails closed. A changed policy takes effect within about a minute; a lease that was
already granted ends at its next renewal, at most half its lifetime later.

`reservation.enforcement` is `admission`, `client_lease` or `unenforced`. Calls admitted locally
cannot be extended or topped up. A retry that the hold does not cover continues in a new reservation
with the same `logicalCallId`, so `reservationId` can change between attempts. Both options need
`ship: true` and a server that has client leases.

## Errors

`UsageGateClient` raises only its own classified errors; provider exceptions propagate unchanged.

| Error | Meaning |
|---|---|
| `BudgetExceeded` | Server denied admission/top-up (`node`, `reason`, `requestedNano`) |
| `UnboundedRequest` | The request is malformed, so that it cannot be measured; nothing was sent |
| `UnboundedAdmission` | The server finds no bound (unknown model or price, features without a bound, strict + unverified bound; see `reasons`); subclass of `UnboundedRequest`; nothing reserved or dispatched |
| `IncompatibleServer` | The server is older than this SDK (`contract`): upgrade it first; nothing dispatched |
| `EnforcementUnavailable` | Admission API unavailable past `admissionTimeoutMs` and the failure policy (`policy`) does not let the call proceed; nothing dispatched |
| `SpoolUnavailable` | Durable spool cannot be written/opened; nothing dispatched |
| `DurableSpoolRequired` | An ephemeral spool was used for a call that is not under `fail_open` (`policy`); subclass of `SpoolUnavailable`; nothing dispatched |
| `AdmissionRejected` | Definitive admission API refusal (`status`, `errorCode`, `serverMessage`) |
| `UsageError` / `ConfigurationError` | Caller/configuration mistakes |

Financial rules: nano-USD integers are `bigint` everywhere; JSON responses are decoded with a
lossless parser so large integers (above `2^53-1`) never silently lose precision, and outgoing
requests serialize bigint amounts as exact JSON integer tokens. Pricing, rounding, enforcement, ledger
posting, settlement and reconciliation happen on the server. The only calculation of an amount in this
SDK is the bound of a call admitted by a client lease: integer rates from the server times the measured
sizes, rounded up.

## Management API

```ts
import { ManagementClient } from 'usagegate-sdk/management';
const management = new ManagementClient({ serverUrl, apiKey: adminKey });
await management.putPlan(planId, { version: 0, name: 'Starter', month_limit_nano: 50_000_000_000n, reason: 'launch' });
await management.putCustomer('customer-123', {
  version: 0, plan: planId, suspended: false, overrides: { day: 5_000_000_000n }, reason: 'onboarding',
});
await management.suspendCustomer('customer-123', 'manual review');
```

## Supported provider matrix and honest limitations

See `PROVIDER_MATRIX.md` for the TypeScript-specific evidence matrix.

- No provider is strict-eligible yet: builtin prices are `upstream_unverified` and bound profiles are
  provisional until controlled experiments verify them. With `strict: true` the server therefore refuses
  requests with `UnboundedAdmission`, before the provider is called.
- OpenAI-compatible providers are measured and read by the rules of their protocol, are marked provisional and
  are never strict-eligible; compatibility is only claimed for endpoints listed in the provider
  registry (`capability()`), not for arbitrary OpenAI-looking URLs.
- Non-priced compatible/self-hosted endpoints need an organization catalog or `Bound.manual(...)`;
  unknown server-side attributes suspend usage in `unpriced_suspense` rather than pricing at zero.
- Real Realtime/WebSocket APIs, server-side tools under strict budgets, fine-tuning and vector
  storage fees are not supported; reconciliation surfaces unattributed differences.
- No paid provider calls are made by the test suite; provider integrations are tested against
  deterministic local protocol servers and official SDK versions listed above.

See `MIGRATION.md` for migrating from the Python SDK or from raw provider calls.
