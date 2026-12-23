# SDK Compatibility Matrix and Versioning

Status: 2026-12-23. Applies to the Python, TypeScript, Go and Java/Kotlin SDKs 0.1.0.

## 1. Language/runtime support

| SDK | Language/runtime | Minimum | Tested | Package format | Runtime dependencies |
|---|---|---|---|---|---|
| Python | CPython | 3.11 | 3.11, 3.12, 3.13, 3.14, 3.15 | wheel/sdist | `httpx`, stdlib `sqlite3`; provider SDKs optional extras |
| Go | Go | 1.26 | 1.27 | Go modules | `modernc.org/sqlite` |
| Java/Kotlin | JVM | 17 | 17, 25 | Maven jars | `sqlite-jdbc`, `jspecify` |
| TypeScript/JS | Node.js | 22.13.0 | Node 22 LTS, 24 LTS, 26 current (CI) | dual ESM + CommonJS + `.d.ts`/`.d.cts` | none (`node:sqlite`, `worker_threads`, `fetch`, `zlib` built-ins) |

TypeScript ships `engines.node >=22.13.0`. Browser and Edge runtimes are not supported because
the durable SQLite spool requires a Node worker and local filesystem. Serverless runtimes are
rejected in default `durable` mode and require an explicit `durability: 'ephemeral'` opt-in
(strict budgets rejected).

## 2. Provider SDK compatibility (TypeScript)

| UsageGate integration | Official provider package | Tested version range | Evidence |
|---|---|---|---|
| OpenAI Chat/Responses/Embeddings | `openai` | `>=7.80.0 <8` | deterministic fake protocol server + real SDK contract tests; retry profile derived from `client.js` |
| Anthropic Messages | `@anthropic-ai/sdk` | `>=1.23.0 <2` | real SDK contract/stream tests; retry profile derived from `client.js` |
| Google GenAI `generateContent` | `@google/genai` | `>=3.12.0 <4` | real SDK contract/stream tests; retries disabled via `httpOptions.retryOptions` unless explicitly configured |
| Vercel AI SDK language model middleware | `ai` | `>=7.1.16 <8` | `generateText`, `streamText`, structured output, tools, multi-step, retry tests; `LanguageModelV4Middleware` spec v4 |
| OpenAI-compatible providers | any client implementing `chat.completions.create` | protocol-compatible | registry capability evidence; provisional only |

OpenAI-compatible client compatibility is not inferred just because an endpoint looks like
OpenAI: only providers present in `data/provider_capabilities.json` (or explicitly registered
with `registerProvider`) are accepted, and derived entries are always provisional and
non-strict-eligible. The SDK never imports an optional provider package at runtime; only
applications install/use the packages they need.

Python provider compatibility is documented in `docs/PROVIDERS.md` / `PROVIDER_MATRIX.md`:
`openai>=3.74.1,<4`, `anthropic>=2.23.0,<3`, `google-genai>=3.12.0,<4`.

## 3. Behavioral differences that are intentional

| Area | Python SDK | TypeScript SDK | Reason |
|---|---|---|---|
| Money type | `int` | `bigint` | exact integers without floats |
| Prices in the process | optional `catalog=`/`profiles=`, same code as the server | none | Python depends on `usagegate-core` |
| Public API style | sync `Client` + `AsyncClient` | async/await only | Node I/O and worker RPC are asynchronous; same financial semantics |
| Stream lifecycle | context manager / async context manager | `for await` + `close()` / `AsyncIterator.return` | idiomatic JS; still settles exactly once |
| Customer context | explicit `customer=` or `contextvars` | `AsyncLocalStorage` `withCustomer` + call/scoped options | async context isolation without leakage |
| OpenAI retry delay cap | 120 s (Python SDK source) | 60 s (JS SDK v7.80 source) | each SDK matches its own provider SDK semantics |
| Anthropic delay cap | 4.29e6 s | 2³¹−1 ms | matches JS SDK timer representability |
| Google retry delay | tenacity `wait_exponential_jitter` | p-retry exponential ±25% jitter | matches current JS SDK configuration behavior |
| Spool worker | synchronous SQLite in caller thread; shipper thread | SQLite in worker thread; async shipper | keeps JS event loop responsive |

Common financial semantics are identical and cross-checked by
`contracts/conformance/` fixtures (measurements, usage reports, streams, offline rates, fact
serialization, retry decisions, errors, lifecycle).

## 4. Event / wire contract versioning

- Fact schema: `v: 1`, and `v: 2` for facts with a usage report or an offline measurement. Unknown
  fields are rejected by servers; adding fields requires a new schema version. Every fact without the
  new fields is still written as v1, byte for byte as before.
- Measurement contract: version 1. Usage report contract: version 1. A server that reads a newer
  version also reads the older ones.
- Admission API: `/v1/admissions`, `/v1/admissions/{id}/topups`, `/extend`, `/instances` etc.
  Current server contract in `docs/frontend/openapi.json`; generated public operation metadata
  is isolated in `sdks/typescript/src/generated/`.
- Ingest: gzip JSON array of facts, contiguous `instance_id`/`local_seq`, acknowledgement
  `{instance_id, local_seq}`.
- Monetary JSON literals: existing integer fields are preserved losslessly by SDK decoders.
  JavaScript consumers must not use plain `JSON.parse` on monetary integers without checking
  safe-integer bounds.

## 5. SDK release policy

- Semantic versioning. `0.x` releases may still refine APIs with documented migration notes;
  from `1.0` breaking changes require a major version.
- Minor releases can add provider registry entries, additive options/subpaths and new
  conformance fixtures without breaking existing calls.
- Patch releases fix correctness; financial correctness fixes may also tighten validation and
  are called out in release notes.
- No SDK publishes packages or deploys automatically; release steps are manual and authorized.
- Consumer installation tests pack the npm tarball and install it into clean ESM and CommonJS
  projects in CI; Python wheel build/install is checked by `uv build`.

## 6. Server compatibility

**Upgrade the database schema, then every server replica, then the SDKs.** The new server works with
old SDKs. The new SDKs need a server that reads measurements and usage reports.

A replica of the previous release that is already running keeps working on the new schema, but it does
not start there again. Reservations that are open during the upgrade, facts that are stored but not
posted yet, and spools that an older SDK left on disk are settled normally afterwards. A replica that
refuses a fact loses nothing: the SDK keeps the fact and sends it again.

| SDK | Server | Result |
|---|---|---|
| older (sends bounds, interprets usage) | new | works unchanged: its bounds and facts are accepted, and share budgets with new SDKs |
| new | new | the server computes bounds and interprets usage |
| new Python | older | measured calls raise `IncompatibleServer`; a client with `catalog=`/`profiles=` or a manual bound works, and usage is interpreted in the process |
| new TypeScript, Go, Java | older | every call fails with an incompatible-server error before anything is dispatched, also with a manual bound: that server could not settle it |

The server lists what it reads in the header `UsageGate-Contracts: measurement=1, report=1` of every
`/v1/` answer. An SDK decides from that header, never from a version number. If an older server
answered an admission that the SDK cannot use, the SDK releases the reservation; nothing was sent to
the provider. An SDK never falls back to weaker enforcement on its own.

Data written by older SDKs stays valid: spool files are adopted and shipped as they are, active
reservations settle after the server upgrade, and stored facts are not rewritten. Client leases
continue; a lease holder without rates asks the server once per request class.

Migration `0025` can be reverted only while no measured admission is stored, because what those bounds
were computed from is recorded nowhere else. An older server also refuses v2 facts, and a spool keeps
what is refused. So going back to an older server after new SDKs were in use is not supported.

Provider SDK ranges and SDK packages do not depend on prices any more. A price correction reaches all
SDKs when the server has it.

## 7. CI matrix

- Python quality matrix: Python 3.11–3.15, Ruff, mypy, devtools checks, core/SDK tests, build.
- PostgreSQL matrix: PostgreSQL 15/16/17, server tests, Python E2E, and (with Node 22/24/26
  build step) mixed-language integration tests against real PostgreSQL/server.
- Go and Java: format, static analysis, unit and conformance tests, and consumer packaging. The
  mixed-language tests against the real server (`testing/cross_language/`) need Docker and are run
  by hand; one of them shares a budget between all four languages.
- TypeScript matrix: Node 22, 24, 26: `npm ci`, `npm run build`, typecheck, type-level tests,
  Vitest unit/property/provider/conformance/durability suites, packed-artifact consumer check.
