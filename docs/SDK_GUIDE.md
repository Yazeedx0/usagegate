# UsageGate Python SDK — Guide

Status: **Implemented in M6** (`packages/usagegate`). Design rationale: `SDK_DESIGN.md`.
Failure semantics: `FAILURE_SEMANTICS.md`. Provider coverage: `PROVIDER_MATRIX.md`.

The SDK admits every provider request against your budgets **before** it is sent, records a
durable dispatch intent, sends the request **directly to the provider** with the official
provider SDK, and settles the provider-reported usage afterwards. No gateway or proxy sits in
the request path, and you do not change your provider endpoint.

## Install

```bash
pip install "usagegate[openai]"  # or [anthropic], [gemini]
```

To work from a clone of this repository instead, run `uv sync`.

Supported SDK ranges (retry semantics derived from these sources and differentially tested):
`openai>=3.74.1,<4`, `anthropic>=2.23.0,<3`, `google-genai>=3.12.0,<4`.

## Configure

```python
import usagegate

ug = usagegate.Client(
    server_url="https://usagegate.internal",  # the UsageGate API (admission + ingest)
    api_key=os.environ["USAGEGATE_API_KEY"],  # needs the admit and ingest scopes
    spool_dir="/var/lib/usagegate/spool",  # LOCAL persistent disk (not NFS)
    tags={"service": "search-api"},  # default tags, merged per call
)
```

- One client per process is typical. `Client` is thread-safe; `AsyncClient` has the same
  financial semantics for asyncio code.
- `spool_dir` holds the durable dispatch intents and settlement facts (P2). A background thread
  ships them to the API. When a process crashes, the next process that opens the same
  directory adopts its spool and ships it.
- Nothing is configured globally and no provider module is patched.
- `close()` / `aclose()` (or a `with` block) flushes, with a bound, and stops the shipper.

## Guarded calls

Pass your own provider client, then the provider SDK's usual arguments:

```python
reply = ug.openai.chat(
    openai_client, tags={"team": "search"}, model="gpt-4o-mini", messages=[...], max_tokens=256
)
reply = ug.anthropic.messages(anthropic_client, model=..., max_tokens=512, messages=[...])
reply = ug.gemini.generate_content(
    genai_client, model="gemini-2.5-flash", contents=..., config={"max_output_tokens": 256}
)
```

Return values are the SDK's own types. Provider exceptions propagate unchanged, so the caller
sees the final attempt's exception.

| Namespace method | SDK call |
|---|---|
| `chat`, `chat_stream` | `client.chat.completions.create` |
| `responses`, `responses_stream` | `client.responses.create` |
| `embeddings` | `client.embeddings.create` |
| `messages`, `messages_stream` | `client.messages.create` |
| `generate_content`, `generate_content_stream` | `client.models.generate_content[_stream]` (async: `client.aio.models…`) |

Every method also takes these keyword arguments:

- `tags=` selects the budget nodes;
- `bound=` passes an explicit `usagegate.Bound`;
- `strict=` overrides the client default.

### Streams

```python
with ug.openai.chat_stream(client, model=..., messages=..., max_tokens=256) as stream:
    for chunk in stream:  # native SDK events, never buffered
        ...
print(stream.usage)
```

A stream settles exactly once, however it ends:

- **exhausted** → the final usage;
- **closed early, failed, cancelled, or garbage-collected** → the usage observed so far as a
  lower bound, with the rest of the hold kept **uncertain**. The provider may have billed
  more than was delivered.

The first event is read before the call returns, so failures before any data arrives are
retried like a normal request. Failures after data has arrived are never retried. For chat
streams the SDK sets `stream_options.include_usage=true`, because usage is only reported when
it is set.

### Batches

OpenAI, Anthropic and Gemini process many requests at half price within a day. Pass pairs of a unique id and
the arguments of the single call:

```python
batch = ug.openai.submit_batch(
    openai_client,
    [
        (f"doc-{n}", {"model": "gpt-4o-mini", "messages": m, "max_tokens": 200})
        for n, m in enumerate(docs)
    ],
    tags={"team": "search"},
)
batch.wait(poll=60)
for result in batch.results():
    print(result.custom_id, result.outcome, result.response or result.error)
```

Every request is reserved before anything is submitted, at standard prices. If one part is denied, nothing is
submitted. Each request is settled as its result is read, at batch prices. The batch is settled once all results
are read; `batch.settle()` does that without returning them. Use `api="responses"` or `api="embeddings"` for the
other OpenAI endpoints.

Another process can continue, as long as it uses the same `spool_dir`:

```python
for batch in ug.openai.batches(openai_client):  # every batch that is not settled yet
    if batch.refresh() is usagegate.BatchStatus.ENDED:
        batch.settle()
```

Poll at least once an hour, or the reservations become uncertain until the results are read. Requests that were
cancelled, expired or failed stay charged as uncertain, because UsageGate releases a hold only on verified
evidence. `trust_batch_results=True` on the client accepts the provider's own statement instead.

If the creation request gets no answer, the SDK raises the provider's exception and keeps the batch. Do not
submit it again. `ug.openai.batches(...)` returns it, and `refresh()` looks for it at the provider. Anthropic
batches cannot be found that way: look in the Anthropic Console, then call `batch.attach(id)`, or `batch.forget()`
if it was never created.

### Agent frameworks

A framework calls the provider SDK itself. `guard()` returns a copy of your SDK client for it: every model call
through the copy is reserved and accounted for, retries included, and a denied call raises `BudgetExceeded`
before the request is sent.

```python
api = ug.guard(openai.AsyncOpenAI())  # ug is a usagegate.AsyncClient
model = OpenAIChatCompletionsModel("gpt-4o-mini", openai_client=api)
agent = Agent(name="triage", model=model, model_settings=ModelSettings(max_tokens=500))

with usagegate.tags(agent="triage"):
    await Runner.run(agent, "hi")
```

`usagegate.tags()` adds tags to every reservation inside the block. Blocks nest, and concurrent tasks keep their
own tags.

- Set an output limit in the framework (`max_tokens`). UsageGate refuses a call whose cost it cannot bound.
- Endpoints that UsageGate does not meter, such as images or audio, raise `UsageError` on the copy. Your original
  client is unchanged; what you call on it is not counted.
- Use `AsyncClient` for an asynchronous SDK client and `Client` for a synchronous one.
- Name the provider if the client does not use the SDK's own endpoint: `ug.guard(client, provider="groq")`.

| Framework | Where the guarded client goes | Tested version |
|---|---|---|
| OpenAI Agents SDK | `OpenAIChatCompletionsModel(openai_client=)`, `OpenAIResponsesModel(openai_client=)` | 0.29.0 |
| LangChain, LangGraph | `ChatOpenAI(root_client=api, client=api.chat.completions)`, or the `async` pair | langchain-openai 1.8.11, langgraph 1.3.5 |
| Pydantic AI | `OpenAIProvider(openai_client=)`, `AnthropicProvider(anthropic_client=)`, `GoogleProvider(client=)` | 2.83.0 |
| LlamaIndex | `OpenAI(openai_client=)`, `OpenAI(async_openai_client=)` | 0.9.1 |
| Google ADK | `Gemini(client=)` | 2.17.1 |
| CrewAI | `llm._client = api` on `LLM(model="openai/...")` | 1.15.54 |
| Temporal | in an activity, never in workflow code | temporalio 1.38.0 |
| Mastra | `new Agent({ model })` with a model wrapped by `usagegateMiddleware` (TypeScript) | 1.91.0 |
| Vercel AI SDK | `wrapLanguageModel({ middleware: usagegateMiddleware(ug) })` (TypeScript) | ai 7.1.18 |

LangChain's `ChatAnthropic` has no parameter for a client. Setting its cached `_client` works with version 1.9.2,
but it is a private attribute that may change. The same is true of CrewAI's `_client`. Also set its `_async_client`,
or to `None`, because CrewAI creates an unguarded one. CrewAI requires `openai` 2.x: it was tested with 2.54, in an
environment without the `usagegate[openai]` extra, which asks for 3.x.

With Temporal, turn off the SDK client's own retries (`max_retries=0`) and add `BudgetExceeded` to
`non_retryable_error_types`. If a worker fails after the provider answered, Temporal runs the activity again: the
provider bills both requests, and UsageGate records both.

The tests run against a local fake provider, not the real APIs. n8n is not supported yet: its model nodes create
their own clients.

### Other providers

Every endpoint in `PROVIDER_MATRIX.md` is available by id:

```python
groq = openai.OpenAI(base_url="https://api.groq.com/openai/v1", api_key=...)
ug.provider("groq").chat(groq, model="llama-3.3-70b-versatile", messages=..., max_tokens=128)

vertex = genai.Client(vertexai=True, project=..., location=...)
ug.provider("google-vertex").generate_content(vertex, model=..., contents=..., config=...)
```

- Compatible endpoints are read like the native protocol they copy, and are marked **provisional**.
- Endpoints without builtin prices (self-hosted runtimes and many gateways) need prices of your
  organization or an explicit bound. Set the prices on the server (`POST /v1/manage/catalog/stage`,
  then `approve`): they apply to every SDK and every process at once. An explicit bound looks like
  this:

```python
bound = usagegate.Bound.manual(
    nano=2_000_000, provider="vllm", api="chat.completions", model="my-llama"
)
ug.provider("vllm").chat(local_client, bound=bound, model="my-llama", messages=..., max_tokens=64)
```

When a compatible endpoint reports a pricing attribute that UsageGate has no documented
semantics for (for example an OpenAI-style `service_tier` echoed by another provider), the
server never prices that usage at the standard rate. It holds the usage in
`unpriced_suspense` and keeps the capacity held until prices are resolved.

Endpoints not in the registry are registered per client. There is no global registry:

```python
ug.register_provider("acme-llm", protocol="openai", base_url="https://llm.acme.internal/v1")
```

## Core API (any call)

```python
bound = ug.fetch_quote("openai", "chat.completions", request)  # raises UnboundedRequest
sdk = client.with_options(max_retries=0)  # UsageGate owns retries
with ug.reserve(bound, tags={"team": "batch"}) as reservation:
    for attempt in reservation.attempts(profile=usagegate.retry.OPENAI, max_retries=2):
        with attempt:  # P1 (top-up if needed) and P2 (fsync'd intent) on enter
            reply = sdk.chat.completions.create(**request)
    reservation.settle(adapter_for("openai", "chat.completions").respond(reply), http_status=200)
```

`adapter_for` is in `usagegate_core.providers`; it copies the usage counters of an answer. For an API it
does not know, pass a `UsageRecord` with the quantities you counted.

`ug.fetch_quote` asks the server what it would reserve, and reserves nothing. `ug.quote` computes the bound
in the process, with the prices that ship with the package, without a request. Guarded calls need neither.

A reservation that is left without any attempt is abandoned, and its hold is released with proof.

## What happens to your money

| Situation | Effect |
|---|---|
| Admission denied | `BudgetExceeded`; nothing is sent |
| Admission API unreachable past `admission_timeout` | `EnforcementUnavailable` (fail-closed); nothing is sent; the possibly committed hold is abandoned |
| Spool cannot be written | `SpoolUnavailable`; nothing is sent |
| Unboundable request (unknown model, no output cap with no model maximum) | `UnboundedRequest` from the server; nothing is reserved or sent to the provider |
| Server too old for this SDK | `IncompatibleServer`; nothing is sent to the provider. Upgrade the server first |
| `strict=True` | Requires a **verified** bound; no shipped profile is verified yet (gate G3), so strict calls are refused |
| Success with usage | Charged exactly from the provider's usage |
| Success without usage, cancellation or timeout after sending, provider 4xx/5xx | **Uncertain**: the attempt's bound stays charged until evidence resolves it. Never assumed free |
| Connection never established | Not dispatched; released |
| Retry | A new attempt with its own intent and outcome, plus a top-up admission when the remaining hold is too small; a denied top-up raises `BudgetExceeded` |

- 4xx responses are released as `rejected_unbilled` only when they match an entry in the
  non-billable registry that is backed by E4 evidence. That registry is empty until X1/X2 run.
- Providers expose no idempotency key (I5), so a request the provider billed before failing,
  followed by a retry that is billed again, is **recorded** as two potentially billable
  attempts. It is never hidden.

## What the server receives

Before a call: the provider, API and model, your tags, and a measurement of the request. That is the number of
UTF-8 bytes of its text, the number of messages, tools and token ids, the output cap, the number of choices, the
cache lifetimes, the service tier, speed and region you asked for, and the names of features that cannot be
bounded, such as image input. The server computes the bound from it.

After a call: the provider's usage counters, the executed model and tier, the HTTP status, the provider's request
id and error type, and whether a stream was cut. The server decides what the counters mean and prices them.

Prompts, answers, tool arguments and results, files, provider keys and headers never leave your process. The
server refuses fields it does not know and text that is not a short identifier.

If you pass `catalog=` or `profiles=` to the client, bounds are computed in the process with those prices. The
server still prices what was used, with its own.

## Outages: failure policies and client leases

By default nothing is sent while the admission API is unreachable (`fail_closed`). A budget can be
configured to behave differently. The strictest budget on the chain decides, and the client has to
opt in as well:

```python
ug = usagegate.Client(..., client_leases=True)  # use capacity reserved in advance

admin.set_failure_policy(
    node,
    {
        "version": 3,
        "reason": "Keep serving through short outages",
        "policy": "client_lease",
        "lease": {"amount_nano": 5_000_000_000, "ttl_seconds": 600, "max_percent": 50},
    },
)
```

| Policy | During an outage | Added exposure |
|---|---|---|
| `fail_closed` (default) | `EnforcementUnavailable`; nothing is sent | 0 |
| `client_lease` | Calls continue until the lease is used up or expires, then fail closed | 0: the amount was reserved when the lease was granted |
| `fail_open` | Calls continue without a budget check, are recorded and counted afterwards, and raise an alert | **No finite bound.** It grows with the outage, the number of processes and their spend rate |

`fail_open` needs `"acknowledge_unbounded_exposure": true` in the policy and `fail_open=True` in the client.
It is refused on strict budgets and below a `fail_closed` one.

What to expect from client leases:

- They also remove the network round trip while everything is healthy. A call covered by a lease is
  admitted from the local spool.
- Only a process that already holds a lease is covered. One that starts or restarts during the outage
  fails closed, and so does one that made no call for half the lease time (its lease was returned).
- Capacity in a lease is reserved. Other processes may be denied while it is unused, so keep the amount
  small compared with the budget. After a crash it stays reserved until the spool is adopted or the
  uncertain hold is resolved.
- Each distinct budget selection needs its own lease. They suit projects, teams and agents, not thousands
  of customers. A process tracks at most 256 selections; the rest use normal admission.
- A process can admit a call offline once the server has admitted one like it: the same provider, API,
  model and price-relevant parameters, of any size. That answer brought the rates it needs. After a restart,
  or for a new model, the first call needs the server.
- A changed policy, a lower limit or a suspension reaches the process at its next renewal, at the latest
  when the lease time ends.
- Do not copy or snapshot a spool directory that is in use. The server detects two processes continuing one
  spool, counts both and raises `spool_copied`, but the copy can spend the lease amount again.

`ug.enforcement_status()` reports the leases held, the remaining capacity and whether calls are running
without enforcement.

Customer budgets created from a plan take their policy from the plan (`failure` in
`PUT /v1/manage/plans/{plan}`).

### Spool storage

The spool must survive a restart. A directory on tmpfs or ramfs is refused with `SpoolUnavailable` (detected
on Linux). If you accept losing the records of in-flight calls together with the machine, pass
`ephemeral=True`. That requires `fail_open=True`, and UsageGate accepts it only for budgets whose whole
chain is `fail_open`.

## Retries

UsageGate disables the SDK's hidden retries and reproduces its policy exactly. Each retry is
its own admitted, durably recorded attempt.

| SDK | Policy reproduced |
|---|---|
| openai | status 408/409/429/≥500 and transport errors; `x-should-retry`; `retry-after-ms`/`retry-after` (seconds or HTTP date) honoured in (0, 120] s, otherwise it does not retry; backoff `min(0.5·2ⁿ, 8)·(1−0.25·U)`; `max_retries` from the client |
| anthropic | the same statuses; `x-should-retry` overrides; server delays honoured when > 0 |
| google-genai | **no retries unless `HttpRetryOptions` are set** (X7). Then tenacity `wait_exponential_jitter` over the configured status codes and httpx timeouts / connect errors; per-request options override the client's |

`tests/test_differential_retry.py` and `tests/test_differential_genai.py` check every scenario
against the real SDK: the same requests, retry headers, delays and final outcome.

## Detecting unmetered calls

```python
observer = usagegate.UnmeteredCallObserver(on_unmetered=lambda method, host: ...)
client = openai.OpenAI(http_client=httpx2.Client(event_hooks=observer.event_hooks()))
```

The observer reports provider requests made **outside** guarded calls (method and host only).
It never blocks or alters a request.

## Operational notes

- Fork: a forked child opens its own spool and admission connections the first time it uses
  them. Open provider clients in the child, too.
- `flush(timeout)` waits until recorded facts are shipped, for example in batch jobs before
  exit. `AsyncClient.flush` is a coroutine and does not block the event loop; neither does
  `aclose()`.
- The spool must be on local persistent storage. Network filesystems break the locking and
  durability assumptions (FAILURE_SEMANTICS §2.3).

## Examples

`examples/` contains runnable scripts (see `examples/README.md`). `tests/test_examples.py`
executes each example against the fake provider. `examples/budget_demo.py` runs the $10
concurrent budget demonstration end to end on a throwaway local stack.
