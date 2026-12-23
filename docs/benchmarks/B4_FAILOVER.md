# B4 — Store failover

Executed 2026-12-21 for milestone M7. Script: `packages/usagegate-server/benchmarks/b4_failover.py`.
Raw results (per round, including error counts): [b4_failover.json](b4_failover.json).

## Environment

| Item | Value |
|---|---|
| Hardware | Apple M5, 10 cores, 16 GiB RAM (development laptop, not the reference environment) |
| OS | macOS 27.3 (arm64) |
| Python | CPython 3.11.18 |
| PostgreSQL | 17 (`postgres:17-alpine`) in Docker 29.10.1: one primary and one streaming standby on a private Docker network, fsync on, `synchronous_commit=on` |
| Synchronous mode | `synchronous_standby_names='*'`. Async mode: empty |
| Load | the production admission path in one process: `AdmissionStore` with `Topology`, commit timeout 2 s, pool of 64 on `host=primary,standby target_session_attrs=read-write`; 1,000 admissions/s paced (B1 rate), 64 concurrent requests |
| Rounds | 20 kills per mode; 5 unfenced and 5 fenced stale-primary rounds per mode; 50 rounds, 139,170 acknowledged admissions |

## Method

Each round creates a new organization with one node and a lifetime limit of 2,500 admissions
(1,000/s × 2.5 s, so the budget runs out shortly after the failover). Every request carries a
new `reservation_id` and a 1,000,000-nano bound. A transient failure (`failover`,
`commit_unconfirmed`, `outcome_unknown`, `contention`) is re-sent **with the same id**, as the
SDK does, until it is acknowledged (limit 120 s; no request hit it). After 1.5 s of load:

| Scenario | Event |
|---|---|
| `kill` | `docker kill` (SIGKILL) of the primary's container, then `pg_promote()` on the standby |
| `stale-unfenced` | Replication from primary to standby stopped (`primary_conninfo=''`), standby promoted. The old primary keeps running and stays reachable by the clients, which list it first, for 3 s. Then it is killed. |
| `stale-fenced` | Replication stopped, the old primary fenced (`default_transaction_read_only=on` plus every client session terminated), standby promoted |

The old primary is then discarded and a new standby is built from the new primary
(`pg_basebackup`). Load continues until 0.5 s after the first acknowledgement following the
promotion.

**Afterwards.** The surviving primary is compared with the set of acknowledged ADMITTED
decisions (*lost* = acknowledged but absent). For **every** acknowledged call, the facts its
client's spool would hold (intent, an exact 1,000-token Gemini result, close) are ingested
through the real API, and the real poster runs. Every lost admission then arrives as an orphan
settlement; the poster charges it, and M7 flags it `failover_loss`. *D* is the charged amount
of the flagged reservations (`ug_failover_loss`). *Overshoot* is acknowledged × bound − limit,
when positive. *Pause* is the longest gap between consecutive acknowledgements, from the last
one before the event.

## Results

| Mode / scenario | Rounds | Acknowledged | **Lost** | Lost, started after the event | Overshoot | **D** | Flagged failover_loss (false +, missed) | Pause p50 / p99 / max |
|---|---|---|---|---|---|---|---|---|
| sync / kill | 20 | 41,642 | **0** | 0 | 0 | $0 | 0 (0, 0) | 1.01 / 1.61 / 1.61 s |
| sync / stale-unfenced | 5 | 10,966 | **0** | 0 | 0 | $0 | 0 (0, 0) | 4.43 / 4.64 / 4.64 s |
| sync / stale-fenced | 5 | 10,564 | **0** | 0 | 0 | $0 | 0 (0, 0) | 1.51 / 1.66 / 1.66 s |
| async / kill | 20 | 45,383 | **1** (one round) | 1 | 0 | $0.0003 | 1 (0, 0) | 0.99 / 1.12 / 1.12 s |
| async / stale-unfenced | 5 | 18,038 | **5,538** (1,078–1,125 per round) | 5,538 | 5,538 bounds | $1.6614 | 5,538 (0, 0) | 2.01 / 2.07 / 2.07 s |
| async / stale-fenced | 5 | 12,577 | **77** (15–16 per round) | 77 | 77 bounds | $0.0231 | 77 (0, 0) | 0.98 / 0.99 / 0.99 s |

Promotion (`pg_promote` until writable) took a median of 0.32 s in `kill` rounds and 0.20 s in
`stale-fenced` rounds. In `stale-unfenced` rounds, 3.37 s including the 3 s unfenced window.

## Assessment against the B4 criteria

| Criterion | Result |
|---|---|
| Sync: 0 lost acknowledged writes | **Met**: 0 of 63,172 across 30 rounds |
| Sync: 0 overshoot | **Met**: 0 |
| Sync: admission pause p99 ≤ 30 s | **Met**: 1.61 s (kill). See the caveats on what the pause excludes. |
| Stale primary: no admission ever acknowledged from the isolated primary (S4) | **Met** in sync mode: during 15 s of unfenced isolation across 5 rounds, the isolated primary acknowledged nothing (5 `commit_unconfirmed`, 2,163 `contention`: requests queued behind backends that were waiting for a standby that no longer followed them). In async mode it is **not** met, by design: async does not claim it. |
| Async: D reported per kill; all losses surfaced as orphans/failover_loss | **Met**: every lost admission came back as an orphan, was charged, and was flagged. None was missed, and no surviving admission was flagged. |

**What the numbers show.**

- **Synchronous replication plus S4 makes D = 0 even without fencing.** In `stale-unfenced`
  rounds the clients kept writing to the isolated old primary. Its commits waited for a standby
  that had left. The commit timeout cancelled them and reported them as unconfirmed, and the
  replay lock kept the retries waiting too. Every acknowledged admission was on the new
  primary.
- **With asynchronous replication, D depends on the failure, not only on lag.**
  - A crash of the primary lost 1 admission in 20 kills, because replication lag on one host
    is well under a millisecond.
  - An unfenced old primary lost everything it acknowledged while isolated: about 1,100 per
    3 s at 1,000/s. D grows without bound with the time to fence.
  - A fence lost what was acknowledged between the partition and the fence (about 15 ms here).
  - Whenever the round's budget was exhausted, overshoot equalled the loss exactly. The new
    primary granted the lost admissions' capacity a second time, which is the D term of
    FAILURE_SEMANTICS §4.1. The kill rounds mostly ended before the budget was exhausted, so
    their overshoot reads 0 even in the one round with a loss.

## Caveats

- **Pause excludes failure detection.** The script itself is the failover manager: it promotes
  as soon as it kills, and it fences immediately. Detection in a real HA manager (for example,
  the Patroni leader TTL, 30 s by default) adds to the pause. The ~1 s pause measured here is
  the client side: the first failed request, the pool's reconnect backoff (psycopg_pool waits
  about 1 s before its first reconnect), and re-verification.
- **Two nodes, one host.** In sync mode the new primary has no standby until one is rebuilt.
  Rebuilding took about 0.4 s for this small database, which is fast enough that blocked
  commits completed inside the commit timeout. With a large database, a two-node strictly
  synchronous cluster blocks admissions until the rebuild finishes (`commit_unconfirmed`,
  retried); three nodes avoid that. Cross-host replication lag is larger than on one host, so
  async D would be larger.
- **The partition is simulated.** Replication was stopped; the client-to-primary path stayed
  up. That is the hazardous case (clients can still reach the stale primary), but it is not a
  network partition with packet loss. The fence was `default_transaction_read_only` plus
  session termination, not STONITH.
- The settlement facts are synthetic (a fixed 1,000-token Gemini call per admission).
- During this run, `ug_durability()` had a defect in the branch for synchronous mode with S2
  attested. B4 attests nothing, so it never ran that branch, and the run is unaffected. The
  defect was found afterwards by `test_synchronous_replication_alone_does_not_allow_strict` and
  fixed.

Reproduce: `uv run python packages/usagegate-server/benchmarks/b4_failover.py --out b4.json`
(Docker required; about 30 minutes; `--kills`, `--stale`, `--modes`, `--rate` to scale down).

## With Patroni

Executed 2026-12-22. Script: `packages/usagegate-server/benchmarks/b4_patroni.py`, server code at
commit `57c6909`. Raw results: [b4_patroni.json](b4_patroni.json).

Above, the script decides when to promote. Here three PostgreSQL hosts and etcd run under Patroni
4.1.6, so **failure detection is part of the pause** and Patroni alone fences the old primary.
Patroni settings: `ttl` 20 s, `loop_wait` 5 s, `retry_timeout` 5 s. Load: 200 admissions/s, 32
workers, 5 rounds per cell, same laptop as above.

| Scenario | Event |
|---|---|
| `kill` | SIGKILL of the primary's host; it later rejoins as a standby |
| `partition` | The primary loses etcd and both standbys, but clients still reach it |
| `frozen` | Patroni on the primary stops while PostgreSQL continues. Nothing fences this primary until the script does, 10 s after the promotion. This violates assumption S3 on purpose. |

| Mode / scenario | Acknowledged | **Lost** | Overshoot | **D** | Flagged failover_loss (false +, missed) | Pause p50 / max | Promotion p50 |
|---|---|---|---|---|---|---|---|
| sync / kill | 4,000 | **0** | 0 | $0 | 0 (0, 0) | 28.9 / 29.2 s | 17.9 s |
| sync / partition | 4,000 | **0** | 0 | $0 | 0 (0, 0) | 19.1 / 21.0 s | 18.6 s |
| sync / frozen | 22,529 | **0** | 0 | $0 | 0 (0, 0) | 11.1 / 11.1 s after the promotion | 18.6 s |
| async / kill | 4,000 | **0** | 0 | $0 | 0 (0, 0) | 29.2 / 29.7 s | 19.3 s |
| async / partition | 5,241 | **1,241** (247–250 per round) | 1,241 bounds | $0.3723 | 1,241 (0, 0) | 19.1 / 20.2 s | 17.5 s |
| async / frozen | 33,200 | **10,965** (1,853–2,758 per round) | 0 | at least $2.5098 | 8,366 (0, **2,599**) | not meaningful: both primaries answer | 20.5 s |

**What it shows**

- **Synchronous mode lost nothing** in 15 rounds and 30,529 acknowledged admissions, including the
  rounds in which the old primary was never fenced by Patroni.
- **The pause stays under 30 s, but only just.** The longest was 29.2 s with `ttl` 20. With Patroni's
  default `ttl` of 30 s the criterion would probably not be met; that was not measured.
- **An unfenced primary stops admissions in synchronous mode.** After the promotion, clients that
  still reached the old primary got no confirmation until it was fenced. No money is at risk, but
  the service waits for the operator.
- **In asynchronous mode a partition costs what the old primary acknowledges before Patroni demotes
  it**, about 250 admissions per round here, and the new primary grants that capacity again.

**One round missed every loss.** In one `async / frozen` round none of the 2,599 lost admissions was
flagged. They were charged as orphans, but the failover report did not list them, so the D of that
cell is too low. The rule compared the application's clock with the database's, and an application
clock more than 120 s ahead put every loss after the failover. The laptop was asleep during the last
rounds, which stops Docker's clock, so this is the likely cause; the clocks were not recorded. The
rule is fixed in migration 0024 and tested with a clock one hour fast
(`test_a_fast_application_clock_does_not_hide_a_failover_loss`). The series was not run again.

**Limits.** All hosts are containers on one laptop. Other tests ran at the same time, and the laptop
slept during the last `async / frozen` rounds, so the times of that cell should not be used. The
first attempt at this series was stopped by a defect it found: posting in a new organization took
quadratic time until the planner had statistics (fixed in migration 0022).
