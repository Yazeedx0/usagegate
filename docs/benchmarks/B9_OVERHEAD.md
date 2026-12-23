# B9 — Hot-path overhead of a guarded call

Executed 2026-12-21 for milestone M6. Script: `packages/usagegate/benchmarks/b9_overhead.py`.
Raw results: [b9_overhead.json](b9_overhead.json).

**Target**: added p99 ≤ 15 ms in direct admission mode, on the
**reference environment**.

**Result on a development laptop: missed.** Added p99 is 36.7 ms (sync) and 37.5 ms (async),
with spool durability correct on macOS. This is **not** the reference environment, which is
Linux with server-class storage. Gate G1 is decided on the reference environment, and B9 has
not been run there.

## Environment

| Item | Value |
|---|---|
| Hardware | Apple M5, 10 cores, 16 GiB RAM, internal SSD |
| OS | macOS 27.3 (arm64) |
| Python | CPython 3.11.18 (uv 0.13.15) |
| PostgreSQL | 17 in Docker 29.10.1 (Docker Desktop VM; every admission crosses the VM network boundary) |
| Provider | in-process, zero-latency fake provider (official `openai` SDK over an httpx2 transport) |
| Calls | 2,000 measured per mode after 100 warm-up calls; one client, sequential calls |

## Method

The benchmark measures the same `chat.completions` call (`gpt-4o-mini`, `max_tokens=64`)
in two ways:

- **direct:** `sdk.chat.completions.create(...)`;
- **guarded:** `ug.openai.chat(sdk, ...)`. This path includes bound calculation, the
  real admission HTTP round trip (API server plus PostgreSQL), the durable spool commits,
  usage extraction and the background shipper.

"Added" is guarded minus direct at each percentile. After the run, the poster settles
everything and the financial audit must report no differences (it reported 0).

## Results

| Mode | Direct p50 / p95 / p99 | Guarded p50 / p95 / p99 / max | **Added p50 / p95 / p99** |
|---|---|---|---|
| sync | 0.16 / 0.18 / 0.20 ms | 22.0 / 29.0 / 36.9 / 54.2 ms | **21.9 / 28.8 / 36.7 ms** |
| async | 0.17 / 0.21 / 0.52 ms | 24.1 / 30.1 / 38.0 / 73.9 ms | **23.9 / 29.9 / 37.5 ms** |

## Where the time goes (measured)

Script: `packages/usagegate/benchmarks/b9_breakdown.py`. Raw results:
[b9_breakdown.json](b9_breakdown.json). 2,000 calls each, same environment.

| Component | p50 | p95 | p99 |
|---|---|---|---|
| One durable spool commit (`fullfsync=ON`, F_FULLFSYNC) | 3.9 ms | 4.1 ms | 5.9 ms |
| Guarded call, shipper off | 21.9 ms | 25.1 ms | 29.0 ms |
| Guarded call, shipper on | 22.0 ms | 29.1 ms | 36.1 ms |
| *For comparison, before the fix: one commit with plain `fsync` (**not durable on macOS**)* | *0.03 ms* | *0.05 ms* | *0.16 ms* |

- A successful call makes **3 durable spool commits** (counted):
  - the tracking record before admission, used to prove nothing was dispatched;
  - the O2 dispatch intent;
  - the O5 settlement.

  At about 4 ms per F_FULLFSYNC, that is about 12 ms.
- The admission round trip through Docker Desktop costs about 3.5 ms at p50. Before
  `fullfsync` was enabled, a guarded call took 3.5 ms at p50 in total, and that figure was
  almost entirely the round trip.
- **The background shipper causes about 7 ms of the p99 tail.** Its acknowledgement
  commits hold the spool lock during an F_FULLFSYNC while the call path waits.

### Defect found by this benchmark

The first B9 run reported 0.03 ms per spool commit, which is too fast to be durable. On Apple
platforms, `fsync()` does not flush the drive's write cache. SQLite issues `F_FULLFSYNC` only
when `PRAGMA fullfsync` is set. Before the fix, the spool's O2 and O5 records could therefore
be lost on power failure on macOS, which violates FAILURE_SEMANTICS §1 ("storage honours
fsync") and S6.

The spool now sets `fullfsync` and `checkpoint_fullfsync`; SQLite ignores both on other
platforms. Regression test: `test_spool_requests_full_fsync`. The superseded run reported
added p99 values of 16.0 ms (sync) and 11.2 ms (async). Those numbers are **invalid**,
because they were measured without durable commits.

## What this means for G1

- Spool cost depends on the platform. On Linux, `fsync` on enterprise NVMe with power-loss
  protection usually completes in well under a millisecond, but this has **not been
  measured** in this project. The reference-environment run decides G1. Do not
  extrapolate these numbers to it.
- If the reference environment also misses the target, these are the tuning candidates, in
  order. Each one needs design review, because it changes a durability point or a cadence:
  1. **Make the pre-admission tracking commit non-durable.** It would still reach the
     kernel, so it survives process crashes. The O2 commit that follows it is fsync'd
     before dispatch, so if O2 exists, the tracking record exists too. On power loss before
     O2, the admitted hold would stay held until the lease deadline and then be resolved as
     uncertain. That outcome is conservative and never under-counts, but it is a change to
     FAILURE_SEMANTICS §2.4 (O1–O2 row). Saves one commit per call.
  2. **Shipper linger.** Under sustained load, wait briefly between partial batches so
     acknowledgement commits do not compete with the call path. B7 catch-up throughput
     must be checked first. Expected to remove most of the ~7 ms tail.
  3. **Client leases** (M8) are the documented path to the ≤ 1 ms target. The leases are
     pre-allocated, so a call does not need an admission round trip.

## Reproduce

```bash
uv run python packages/usagegate/benchmarks/b9_overhead.py --calls 2000 --warmup 100 --out docs/benchmarks/b9_overhead.json
```

The script exits non-zero when the target is missed.
