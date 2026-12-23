# Escrow leases against direct admission

Escrow is **off by default**. These local runs show when it helps and when it hurts. The design is in
ADR-0019 and the accounting rules are in
[FINANCIAL_INVARIANTS §3.1](../FINANCIAL_INVARIANTS.md#31-escrow-accounting-equations).

## Direct versus escrow

[Raw runs](m4-escrow.json) · [CSV](m4-escrow.csv) · 2026-12-20, macOS arm64,
Python 3.15.3, Docker PostgreSQL 17.12 (`postgres:17-alpine`, 8-CPU and 6 GiB limits, 512 MiB
shared buffers, fsync and synchronous commit on, single node, no standby). The open-loop
generator and the M3 sampler are unchanged. Each cell is a fresh database and a single
10-second run at a constant arrival rate. There are 32 connections split evenly over the
simulated workers (separate pools and holders), and limits are twice the demand. Escrow is on
the root and project; the per-customer template leaf is always direct. Latency is from
scheduled arrival to result, in milliseconds. "Lock share" is the fraction of sampled active
admission backends waiting on a lock. "Counter locks" counts executions of the counter
`FOR UPDATE` statements (all levels, `pg_stat_statements`). Every cell below was decided
completely (`valid`) with zero audit mismatches, zero deadlocks and zero denials with stranded
capacity, except the $1-grant cell (see below).

**Hot organization (4 workers × 2 slots, $50 grant)**

| Rate/s | Levels | Mode | Decisions/s | p50 | p99 | p99.9 | Pool p99 | Lock share | Counter locks | Refills |
|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 1 | direct | 1,000.0 | 0.93 | 2.90 | 27.7 | 0.02 | 9.0% | 10,000 | — |
| 1,000 | 1 | escrow | 998.9 | 1.07 | 2.42 | 39.3 | 0.02 | 8.2% | 251 | 195 |
| 1,000 | 3 | direct | 1,000.0 | 1.28 | 2.05 | 32.3 | 0.01 | 7.0% | 30,000 | — |
| 1,000 | 3 | escrow | 999.9 | 1.42 | 4.18 | 33.5 | 0.01 | 4.7% | 10,432 | 392 |
| 2,000 | 1 | direct | 1,999.9 | 0.82 | 18.6 | 49.7 | 2.38 | 17.0% | 20,000 | — |
| 2,000 | 1 | escrow | 1,999.8 | 0.96 | 5.11 | 43.5 | 0.01 | 5.7% | 456 | 396 |
| 2,000 | 3 | direct | 1,999.9 | 1.08 | 33.6 | 69.4 | 15.9 | 34.1% | 60,000 | — |
| 2,000 | 3 | escrow | 1,999.8 | 1.33 | 10.5 | 58.3 | 0.02 | 9.0% | 20,844 | 790 |
| 3,000 | 1 | direct | **2,601.9** | 179 | **1,549** | 1,568 | 280 | 69.7% | 30,000 | — |
| 3,000 | 1 | escrow | 2,999.8 | 1.41 | **34.2** | 48.1 | 23.4 | 16.9% | 643 | 595 |
| 3,000 | 3 | direct | **2,289.1** | 1,528 | **3,089** | 3,126 | 224 | 76.5% | 90,000 | — |
| 3,000 | 3 | escrow | 2,999.6 | 2.31 | **50.1** | 71.3 | 40.4 | 22.9% | 31,250 | 1,192 |

At three levels the remaining counter locks are the 20,000 (or 30,000) per-customer leaf locks
plus about one refill per 50 admissions per lease. The root and project counters are locked
only for grants and refills. A row-version test confirms it: the counter row's `xmin` and
`xmax` are unchanged by escrow admissions (EL6). **The central hot-row bottleneck is reduced.**
At 3,000/s on one hot organization, direct admission could not keep up. Throughput fell to
2,602 and 2,289 decisions/s and p99 grew to 1.5–3.1 s with a growing backlog. Escrow sustained
the offered 3,000/s at 34 and 50 ms p99. At 2,000/s, three-level p99 fell from 33.6 to 10.5 ms
and the lock-wait share from 34% to 9%. Server execution time per admission
(`pg_stat_statements` mean) was 1.95 ms with escrow against 13.07 ms direct at 3,000/s, three
levels. Escrow **costs** a little when uncontended: 0.64 against 0.50 ms server time at
1,000/s, and +25–30% database CPU (container cores) from the lease update and chain rewrite. Its p99 was not
better at 1,000/s three-level (4.2 against 2.0 ms, single runs).

**Other series (2,000/s, three levels unless stated)**

| Series | Mode | p99 | p99.9 | Pool p99 | Lock share | Notes |
|---|---|---:|---:|---:|---:|---|
| 32 organizations | direct | 11.1 | 44.5 | 0.02 | 1.0% | Independent orgs do not contend |
| 32 organizations | escrow | 15.4 | 45.3 | 0.04 | 0.2% | No benefit without a shared hot row; slight cost |
| 1 worker × 1 slot | escrow | **5,122** | 5,192 | 242 | 91% | **One lease row per counter serializes all 32 connections**: worse than direct (68.6 ms) |
| 4 workers × 1 slot | escrow | 27.6 | 69.1 | 12.3 | 13% | |
| 4 workers × 4 slots | escrow | 32.1 | 74.6 | 18.2 | 12% | Not better than 2 slots in this single run |
| 8 workers × 4 slots | escrow | 71.6 | 128 | 55.8 | 11% | Pools of 4 connections queue; its direct control has 48.7 ms p99 and 34 ms pool p99 |
| $1 grant (= bound) | escrow | **7,078** | 7,128 | 548 | 94% | **Refill on every admission holds lease and counter together: far worse than direct.** 9 lock timeouts; cell not fully decided |
| $5 grant | escrow | 61.3 | 127 | 45.1 | 29% | 7,986 refills |
| $500 grant | escrow | 20.9 | 62.3 | 4.06 | 9% | 72 refills |
| Near limit, 10,000 of 20,000 fit | direct | 47.1 | 78.4 | 33.1 | 37% | Exactly 10,000 admitted |
| Near limit (threshold $500) | escrow | 19.5 | 68.9 | 0.54 | 16% | **Exactly 10,000 admitted**; 8 leases returned at the switch; no stranded denials |
| Idle reclaim every 250 ms, 1 s idle | escrow | 28.0 | 77.6 | 16.2 | 9% | 41 reclaim runs; 0 leases reclaimed, because every lease kept being used and renewed |

**Reading these numbers.** Each row is one 10-second run on a shared laptop. The 3,000/s
contrast is large and consistent across both chain depths. Differences of a few milliseconds
between neighbouring configurations (slots, grants of $50 versus $500) are within the
unmeasured run-to-run variance. Two configurations are clearly harmful: **a single lease per
counter** (no slots) and **a grant equal to the bound**. Both turn the lease row into a worse
hot row than the counter. They argue for operator guidance (grant ≫ bound, slots ≥ 2), not
yet for defaults. Settlements were not part of any run.

## Limits

One laptop ran both the load generator and Docker, with no synchronous standby, one run per cell and
ten seconds per run. Settlement was not part of any run. The tests planned for the reference
environment have not been run, so there is no recommendation to turn escrow on.

## Reproduce

Docker, about 10 minutes. Run nothing else on the machine meanwhile.

```bash
testing/bench/run.sh escrow-smoke /tmp/m4-smoke.json
testing/bench/run.sh escrow docs/benchmarks/m4-escrow.json
PYTHONPATH=packages/usagegate-server/tests:. uv run python -m testing.bench.escrow_summary \
  docs/benchmarks/m4-escrow.json
```
