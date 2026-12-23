# Direct admission: bursts, open-loop rates and a 30-minute run

What one shared budget row costs when escrow is off. These are local measurements of the database
layer, taken on 2026-12-20. They include no HTTP, no settlement and no provider calls, and they are
not production results.

## Escrow-off measurements

Local macOS arm64, Python 3.15.3, Docker PostgreSQL 17.12, 256 MiB shared buffers, fsync
and synchronous commit on, single node. Each run used a fresh database, 1,000 $1 requests
released together, eight initial connections and a pool ceiling of 32. The hierarchy used
10,000 customer ranks with Zipf exponent 1, seed 42, and 533 distinct sampled customers.
Times below are milliseconds in p50 / p95 / p99 order. Throughput includes denials.

| Raw run | Accepted / denied | Decisions/s | End to end | Pool wait | Statement incl. commit | Sampled lock age |
|---|---:|---:|---|---|---|---|
| [Root](m3-local.json) | 1000 / 0 | 2091 | 266 / 441 / 454 | 252 / 427 / 444 | 8.7 / 36.1 / 53.7 | 0.69 / 1.38 / 1.87 |
| [Root limited to $10](m3-denials.json) | 10 / 990 | 2170 | 279 / 428 / 439 | 268 / 418 / 430 | 12.2 / 17.0 / 23.5 | 5.61 / 11.65 / 13.90 |
| [Root → project → customer](m3-hierarchy.json) | 1000 / 0 | 1892 | 284 / 491 / 508 | 271 / 475 / 495 | 6.8 / 76.1 / 115.1 | 1.44 / 11.92 / 17.53 |

Each run observed zero deadlocks, retries, serialization failures, pool request errors and
decision-count mismatches. Each operation issued one application query and one logical
request/response, excluding pool setup, driver preparation and sampling. Internal function
statements are separate. The sampler queries pg_locks for pending tuple and transaction ID
locks and sleeps 1 ms between queries. It measures age at observation. Short waits can be
missed and long waits counted repeatedly. Pool queueing dominates burst latency. A shared
parent serializes otherwise independent requests. These samples cannot isolate its exact
contribution or establish a sustainable rate.

The linked EXPLAIN plans use the reservation primary key for replay and the complete
counter primary key below LockRows. The due-hold scan uses reservations_due, incremental
sorting by deadline and reservation ID, then LockRows and Limit. These are representative
point queries on small datasets. They do not measure recursive chain selection or predict
large-tenant plans.

## Open-loop investigation

The original 508 ms p99 measured 1,000 simultaneous submissions to a pool capped at 32.
The 495 ms pool p99 and 115 ms transaction p99 are separate distributions. They cannot
be added or subtracted to time an individual request. A synchronized burst measures
drain time as well as processing time. It does not establish latency at 1,000 arrivals/s.

[Reproduction and metric definitions](../../testing/bench/README.md) ·
[Complete per-run CSV](m3-open-loop.csv) ·
[Rate matrix](m3-matrix.json) ·
[Controls](m3-controls.json) ·
[EXPLAIN ANALYZE](m3-plans.json)

These runs used local PostgreSQL 17.12 with pg_stat_statements tracking nested SQL,
I/O timing, fsync, synchronous local commit, 512 MiB shared buffers, an eight-core
ceiling and 6 GiB container memory. The generator and Docker shared a Mac. The application
store ran directly against the database. Each request kept its original scheduled time,
even after all 256 workers were busy. The generator drained every arrival and disabled
retries. Reported arrival latency includes backlog, scheduling and pool acquisition.
The audit expanded every stored reservation chain and compared summed holds to the
corresponding original counters. Errors and durable denials are counted separately.

### Short rate matrix

Each of the 48 cells used a fresh database, 32 ready connections and ten seconds of
constant aggregate arrivals. One organization or 32 round-robin organizations received
$1 requests on a root or a root → project → customer chain. A zero root limit exercised
the durable denial path. Across 428,000 requests, PostgreSQL persisted the expected
214,000 holds and 214,000 denials. There were zero counter mismatches, infrastructure
failures or deadlocks. All 48 clock checks passed.

Each cell below is **p99 milliseconds for accepted / denied requests** in separate runs.
The CSV includes p50, p95, p99, actual throughput, CPU, database activity, SQL, transaction,
pool, wait and commit measurements. Empty wait percentiles mean no sampled waits.

| Offered/s | Hot root | Hot three levels | 32 roots | 32 three-level chains |
|---:|---:|---:|---:|---:|
| 100 | 11.069 / 9.251 | 9.218 / 6.226 | 5.981 / 110.883 | 22.770 / 7.462 |
| 250 | 49.080 / 5.759 | 5.205 / 5.234 | 5.754 / 5.468 | 5.170 / 6.015 |
| 500 | 1.971 / 1.865 | 1.892 / 2.499 | 1.926 / 1.950 | 2.682 / 4.120 |
| 1000 | 1.733 / 1.613 | 3.545 / 3.250 | 1.969 / 1.585 | 1.843 / 1.878 |
| 1500 | 3.823 / 2.054 | 9.259 / 7.347 | 1.564 / 1.725 | 2.044 / 1.821 |
| 2000 | 9.799 / 18.402 | 25.958 / 11.429 | 2.707 / 1.560 | 2.060 / 1.841 |

At 2,000/s, three-level admissions delivered 1,999.9 decisions/s in both configurations.
For the hot tenant, worker scheduling p99 was 0.188 ms, pool p99 13.094 ms and transaction
p99 14.229 ms. Across 32 organizations these fell to 0.175, 0.011 and 1.932 ms.
Locks accounted for 35.7% versus 0.59% of active backend samples. PostgreSQL consumed
1.21 versus 1.15 CPU cores. Shared counter serialization explains the high-rate contrast
better than CPU exhaustion. The generator used 0.36 and 0.33 cores respectively.

The highest tested hot three-level admission rate below 50 ms p99 was 2,000/s. The
highest below 15 ms was 1,500/s. These are short observations, insufficient to locate
saturation or choose an escrow threshold. The 100/s multi-org root denial outlier had
98.2 ms transaction p99 and 0.032 ms pool p99 with no observed lock waits. Its cause
remains unresolved. The single pass per cell and fixed order limit comparisons.

### Controlled diagnosis

**Queueing and pool size.** With all 1,000 arrivals due together, pool sizes 8, 32 and
64 yielded end-to-end p99 of 313, 394 and 481 ms. Pool p99 was 284, 353 and 438 ms.
Sampled lock age p99 increased from 0.36 to 22.48 to 55.16 ms. The 64-connection run
had two lock timeouts, 998 holds and no mismatch. More writers waiting on the same
counters amplified the delay. The measurements do not justify increasing the pool.

**Query plan.** A cached generic plan compiled at three counters estimated two rows
for the organization. After growth, its bitmap scan still selected by organization alone.
It visited 10,003 rows to find three. The counter lock and increment took 1.443 and
1.293 ms. ANALYZE invalidated the plan. Three lookups using all four primary-key columns
then took 0.043 and 0.064 ms respectively. These are isolated EXPLAIN ANALYZE executions
under the app role with RLS. The forced generic plan demonstrates the mechanism. It
does not identify the precise plan of every live backend.

Two 60-second runs at 1,000/s tested the effect with automatic counter maintenance
disabled only on the disposable comparison tables. Both persisted all 60,000 holds.
A single ANALYZE five seconds into the second run took 3.25 ms. Average shared buffer
hits per admission fell from 602 to 78, mean server SQL time from 1.711 to 0.480 ms
and arrival p99 from 6.861 to 1.587 ms. The update runs under the counter locks, so
excess scan work can lengthen the queue for every competing writer.

**Commit cost.** The normal path includes commit in a single query. A separate logged
write probe samples commit conditions. A second control explicitly split BEGIN, admission
SQL and COMMIT for five seconds per rate. It held locks across an extra round trip and
substantially increased high-rate latency. At 1,000/s its statement and commit p99 were
10.725 and 0.636 ms. At 2,000/s they were 110.163 and 0.713 ms. Commit acknowledgment
alone does not explain the burst tail. Synchronous replication would change this result.

### Sustained direct admission

[Uninterrupted run and per-minute data](m3-sustained.json) · 2026-12-20
18:21:23–18:51:23 UTC. The generator scheduled **1,800,000** $1 requests over 30 minutes
against one three-level tenant. The clock difference was 2.47 ms over the run. All but
one attempt finished inside the window. Draining took another 2 ms.

- **1,799,954 admitted**, zero budget denials, **46 lock timeouts** (0.00256%),
  999.973 successful admissions/s. No deadlocks, serialization failures or pool timeouts.
- **1,799,954 HELD reservations and transitions**. Every chain had three levels.
  Held amounts matched the sum of reservations on each original counter. No overspend,
  partial financial effect or counter discrepancy was detected. The financial check passed.
  The all-requests-successful flag is false because the 46 timeouts got no decision.
- **421.805 ms p99** exceeded 15 ms. Sixteen of thirty one-minute windows exceeded
  15 ms, with the worst p99 of 2,246.551 ms in minute two. A ten-second 1,000/s test
  of the same shape had p99 of just 3.545 ms.

| Duration in ms | p50 | p95 | p99 |
|---|---:|---:|---:|
| Scheduled arrival to result | 1.231 | 2.809 | 421.805 |
| Schedule delay before worker start | 0.120 | 0.251 | 167.995 |
| Store call including pool | 1.030 | 2.586 | 245.108 |
| Pool acquisition | 0.005 | 0.013 | 206.142 |
| Query through implicit commit response | 0.995 | 2.533 | 37.682 |
| Sampled tuple or transaction lock age | 0.852 | 2.317 | 8.923 |
| Separate commit probe | 0.307 | 0.721 | 1.922 |

The load process used 0.283 cores and the database container 0.731 cores on average
(9.14% of its CPU ceiling). The sampler observed 1.50 active admission backends on
average, with lock waits in 43.65% of active samples. Average WAL sync time was 0.115 ms.
PostgreSQL recorded 1.416 ms mean outer SQL execution, including 0.778 ms for the locking
read. Lock age is a snapshot of an ongoing wait. Exact per-request lock duration and
implicit commit duration are unavailable from these counters.

**Where the time went.** In the 15-second interval ending around second 75, the counter
index returned 222 million entries and the lock query averaged 21.383 ms. PostgreSQL
auto-analyzed the table around second 89. Over the interval from roughly seconds 90 to
105, the index returned 145,141 entries and the locking query averaged 0.012 ms.
The plan experiment and statistics control explain how unnecessary scan work lengthens
the shared critical section. Waiting writers then occupy the pool, and the backlog spills
into the generator. The maximum schedule delay was 2,069 ms. Removing that delay from
the reported end-to-end figure would hide much of what a caller experienced.
Later spikes persisted after the statistics refresh. The samples cannot attribute every
individual timeout to one cause.

**Excluded trial.** The host entered idle sleep during the [first trial](m3-interrupted.json).
Its [progress log](m3-interrupted-progress.jsonl) shows a 91.5-second wall
interval with about 15 seconds of arrivals. The launcher now inhibits idle sleep on macOS
during a run and checks for clock drift. Only the uninterrupted repeat contributes to
the comparison CSV.

## Limits

One laptop ran both the load generator and Docker, with a single PostgreSQL node, no standby and one
run per cell. The full test is still open: 1,000 admissions and 1,000
settlements a second for 30 minutes on the reference environment. It has not been run.

## Reproduce

Follow [testing/bench/README.md](../../testing/bench/README.md) and run its commands one after
another. They start their own [Compose stack](../../testing/compose/benchmark.yml). Use a disposable
cluster: the harness changes role passwords for the whole cluster.
