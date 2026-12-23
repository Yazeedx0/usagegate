# Local admission benchmarks (M3 direct path, M4 escrow comparison)

Use a machine with Docker Compose, uv, openssl and enough disk for several million rows plus
WAL. Run these commands **sequentially** from the repository root. Each invocation provisions
an isolated PostgreSQL 17 project on a random localhost port, migrates fresh databases, then
removes its own containers and volumes. Avoid sharing the cluster with any other program.
The harness creates cluster-wide roles, resets their passwords and needs superuser access to
database statistics and the container CPU counter.

```bash
uv sync --locked
testing/bench/run.sh smoke /tmp/m3-smoke.json
testing/bench/run.sh sustain docs/benchmarks/m3-sustained.json
testing/bench/run.sh matrix docs/benchmarks/m3-matrix.json
testing/bench/run.sh plans docs/benchmarks/m3-plans.json
testing/bench/run.sh controls docs/benchmarks/m3-controls.json
testing/bench/run.sh escrow-smoke /tmp/m4-smoke.json
testing/bench/run.sh escrow docs/benchmarks/m4-escrow.json
PYTHONPATH=packages/usagegate-server/tests:. uv run python -m testing.bench.escrow_summary docs/benchmarks/m4-escrow.json
PYTHONPATH=packages/usagegate-server/tests:. uv run python -m testing.bench.summary
```

On macOS the launcher uses `caffeinate -i` for the lifetime of the load process to inhibit
idle sleep. A clock drift of 100 ms or more between wall and monotonic elapsed time flags
the run and prevents inclusion in the summary. This catches host suspension during a test.

The last command validates all scheduled counts and persisted totals, then produces
`docs/benchmarks/m3-open-loop.csv`. An infrastructure failure counts in latency and errors.
Only a returned admission or denial counts toward decision throughput. The JSON flag
`valid` requires every arrival to get the expected decision, financial agreement and zero
deadlocks. The CSV reports financial agreement independently. The script retains a partial
file during each audit. Only completed audits appear in `runs`.

## Workloads

- **sustain** offers 1,000 admissions per second for 1,800 seconds against one organization,
  project and customer template. It records latency by minute of scheduled arrival. No sweep,
  settlement, dispatch, retries or releases run. The one-hour hold covers the entire test.
- **matrix** runs 48 fresh-database cells, ten seconds each, without a traffic warmup.
  A fully opened pool has 32 connections. Rates are aggregate across one or 32 organizations,
  assigned round-robin. One level selects the root, three select root, project and customer.
  The seeded customer distribution covers 10,000 ranks with Zipf exponent 1. Each hold is
  $1. The root can fund the entire test or has a zero limit. The latter exercises durable
  denials, including creation of any missing counter rows. These are short comparisons.
- **plans** executes the counter locking and increment queries under RLS with a forced generic
  plan, first at three keys, then after adding 10,000 scopes, then after ANALYZE. All fixture
  writes roll back. This demonstrates a possible cached plan, separate from live samples.
- **controls** replays a synchronized burst using three pool sizes. It also issues
  explicit BEGIN, admission SQL and COMMIT for five seconds at each rate to time their
  boundaries. Two 60-second runs compare stale statistics with a single ANALYZE after
  five seconds. Only these two disposable fixtures suppress automatic maintenance on
  budget_counters. No application role or production setting changes.
- **admission_baseline.py** is the earlier synchronized burst tool. Its throughput includes
  task preparation, and its pool starts with at most eight connections. Its results are
  kept for historical comparison.

- **escrow** (M4) runs 26 fresh-database cells of ten seconds. Every escrow cell has a direct
  control under the same rate, organizations, levels, worker split and limits. Limits are twice
  the offered demand (`capacity_factor=2`), so only the explicit near-limit pair approaches a
  limit. Escrow is enabled on the root and project; the customer template leaf always holds
  directly. A simulated worker is a separate pool and holder (`bench<i>`), and the 32
  connections are split evenly. Series: 1,000/2,000/3,000 per second for one and three levels;
  32 organizations; 1/4/8 workers with 1/2/4 slots; $1/$5/$50/$500 grants (a $1 grant refills on
  every admission); a near-limit pair where half the arrivals fit (exact count expected); idle
  reclaim every 250 ms with one-second leases. Each cell also records counter and lease lock
  statement counts (`pg_stat_statements`, nested), counter and lease row updates
  (`pg_stat_user_tables`), lease grants/refills/returns, contention retries, denials with
  stranded free capacity, and the escrow audit.

## Measurement boundaries

The direct path calls the application store over TCP, bypassing HTTP and credential lookup.
For request index i, the intended arrival is start + floor(i × 10⁹ / rate) nanoseconds.
Workers draw from that fixed schedule. If all 256 are busy, overdue requests keep their
original timestamps and drain after the window. Every arrival contributes to the nearest-rank
histogram, with microsecond bins. Overload therefore appears as a growing schedule delay.
There is no unbounded queue of asyncio tasks. Burst controls start 1,000 workers together.

| Field | Meaning |
|---|---|
| arrival | Intended arrival through returned outcome, including scheduler lag, request construction, pool delay and database work |
| schedule | Intended arrival to worker wake-up, including backlog beyond the worker limit |
| service | Store entry through return or error, including the pool |
| pool | Connection acquisition observed by the store |
| transaction | Client time after checkout through receiving the implicit transaction result, including transport, driver and commit |
| statement_mean_ms | PostgreSQL pg_stat_statements mean execution time for the outer admission SQL, including waits inside it. Nested statements overlap the outer total |
| statement / commit | Successful explicit-transaction controls only, measured at the client including round trips. Splitting extends lock residence |
| commit_probe | COMMIT round trip for a separate logged single-row write roughly every 100 ms. This estimates commit conditions independently of the admission |
| lock_age | Elapsed age of pending tuple or transaction-ID locks when sampled from pg_locks. Long waits can appear repeatedly. Empty means no observed wait |
| active_backend_samples | pg_stat_activity wait events on active admission queries with a 10 ms sleep between samples. Running means no reported wait event |
| db_cores / client_cores | Container cgroup CPU and load-process CPU seconds divided by elapsed seconds. Container CPU includes monitoring, setup boundary and background tasks |
| wal_sync_mean_ms | Change in cluster WAL synchronization time divided by sync count. Group commit, background activity and control probes affect this value |

The sampler and load generator share an event loop. Sampling can slow during overload.
End-to-end and component percentiles refer to different requests and cannot be added.
The Compose CPU ceiling is eight cores. Its 6 GiB memory cap and 512 MiB shared buffers fit
the local Docker VM. There is no synchronous standby. A single run per cell does not estimate
run-to-run variance. Keep the raw file with the host and server version when comparing runs.

Each run also records cumulative database snapshots using [progress.sql](progress.sql)
at approximately 15-second intervals. Subtract consecutive totals before dividing by the
call delta. Each query entry contains call count, total execution milliseconds and shared
buffer hits. [progress.sh](progress.sh) is an optional external read-only observer for a
live run. It takes the Compose container name and generated database name as arguments.
