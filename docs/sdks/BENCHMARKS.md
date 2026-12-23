# TypeScript SDK Benchmarks

Status: Measured 2026-12-23 on a development laptop. Raw output:
`sdks/typescript/benchmarks/results.json`. Reproduce:

```bash
cd sdks/typescript
npm run build
node --expose-gc benchmarks/bench.mjs > benchmarks/results.json
```

## Environment

- Hardware: Apple M5, macOS 27.3 (Darwin 27.3.0, arm64), development laptop.
- Node.js v26.15.0, npm 11.21.3.
- Local deterministic HTTP server on loopback implementing admission, ingest and OpenAI Chat
  Completions (no external network, no paid provider calls).
- Real official `openai` 7.80.0 SDK; real `node:sqlite` spool worker with WAL +
  `synchronous=FULL` + fullfsync pragmas. `--expose-gc` around memory sampling.
- This is not the reference environment. The numbers show where time goes, not what a server
  deployment reaches.

## Results

| Measurement | Result |
|---|---|
| Client initialization (`new` + worker/spool start), 20 samples | p50 35.4 ms, p95/p99 40.0 ms, max 43.2 ms |
| Admission round trip + durable track (shipper off), 100 samples | p50 4.9 ms, p95 6.3 ms, p99 7.3 ms |
| Durable write group (dispatch intent + attempt + close, shipper off), 100 samples | p50 4.0 ms, p95 4.8 ms, p99 5.2 ms |
| Direct provider call (local server), 50 samples | p50 0.46 ms, p95 0.74 ms, p99 1.05 ms |
| Guarded call (admission, durable intent, provider, settlement, shipping), 100 samples | p50 18.1 ms, p95 22.0 ms, p99 23.0 ms, max 31.0 ms |
| Added by the guard | p50 +17.6 ms, p99 +21.9 ms |
| Event-loop delay during 100 guarded calls (`monitorEventLoopDelay`) | p50 1.15 ms, p99 1.95 ms, max 3.77 ms |
| Direct stream (100 chunks), 20 samples | p50 1.0 ms, p95 2.9 ms |
| Guarded stream (100 chunks), 20 samples | p50 12.2 ms, p95 15.0 ms, max 51.1 ms |
| Added to a stream | p50 +11.1 ms (one admission, one durable intent, one settlement) |
| Requests to UsageGate before a call | 1 (the admission; it carries the measurement) |
| Size of an admission request / of an `attempt_finished` fact | 430 / 912 bytes, before compression |
| Background shipping, 300 facts in one gzip batch (crash-adoption consumer) | 52.2 ms, 5,748 facts/s, 1 ingest request |
| Heap kept after 100 guarded calls and a full collection | 0.2 MB |
| Package | 0 runtime dependencies; 1.49 MB packed, 6.7 MB unpacked (`dist` 6.3 MB with source maps and declarations, `data` 0.35 MB) |
| Packed consumer install | ESM and CommonJS smoke tests pass from the `npm pack` artifact |

## Interpretation

- Most of a guarded call is durable storage: about 4 ms per commit on macOS with `F_FULLFSYNC`, plus
  the call to the worker thread that does it. Without it a crash could lose a dispatched call.
- Measuring the request and collecting the usage are done in memory and need no request of their own.
- The package has no price catalogs. The server has the prices.
- Shipping is one batch over loopback from an adopted spool, not a sustained load against a database.
