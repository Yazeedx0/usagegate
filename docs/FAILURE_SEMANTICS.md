# UsageGate — Failure Semantics

Status: **DRAFT rev 2 for review** · 2026-12-20
Rev 2 changes: the backend is PostgreSQL with leases (ARCHITECTURE §3). Added the exact pre-dispatch persistence rule, a crash matrix for every step pair, failure policies with mathematical bounds, the database failover / fencing / pausing protocol, and reconstruction procedures. The `local_allowance` policy is **removed**.

---

## 1. Failure model

- **Processes** crash at any instruction. **Hosts** can disappear with their local disk.
- **Networks** drop, delay, duplicate, and reorder messages, and partition any pair of {app, admission API, Postgres, provider}.
- **Postgres** commits are durable on the node that acknowledged them. Whether they survive failover depends on the durability mode (ARCHITECTURE §4.6).
- **Providers** may bill requests whose responses never arrive, may bill after returning 5xx, may stop or continue generating after a client disconnects (undocumented), and expose no idempotency keys for generation requests [A].
- **Storage honours fsync.** Spools on network filesystems or storage that acknowledges fsync without persisting are **unsupported**; startup warns on detected network filesystems. On Apple platforms `fsync()` does not flush the drive cache, so the spool sets SQLite `fullfsync`/`checkpoint_fullfsync` (F_FULLFSYNC); these are no-ops elsewhere (M6, B9).
- **Clocks.** Decisions use Postgres `now()` and, inside processes, the local monotonic clock. Wall clocks on app hosts are never trusted for decisions.
- **Out of scope:** Byzantine applications inside their own org; split-brain with two writable Postgres primaries (a contract violation by the HA tooling, see §5); loss of Postgres together with its backups.

## 2. Durable admission and dispatch

### 2.1 Steps of one guarded call

| Step | What happens | Durable where | Atomic? |
|---|---|---|---|
| **O1 Reservation** | Admission transaction commits: reservation row HELD + counters (or escrow-lease row) incremented. In client-lease mode, O1 is the earlier lease grant plus a local debit merged into O2. | Postgres | Yes (transaction) |
| **O2 Dispatch intent** | `attempt_intent(reservation_id, attempt_no, intent_id, bound)` fsync'd to the spool (with the lease debit in client-lease mode, in the same SQLite transaction) | Local spool | Yes (SQLite transaction) |
| **O3 Provider dispatch** | Request bytes written to the socket | — (external effect) | No: may be partial |
| **O4 Usage observation** | Response/stream terminal event received, or failure observed | Process memory | No: streams arrive incrementally |
| **O5 Settlement record** | `attempt_finished` + `reservation_settled` (usage, confidence, outcome or release proof) fsync'd | Local spool | Yes |
| **O6 Event persistence** | Shipper's batch committed into `event_inbox`; ack received; spool rows deleted | Postgres | Yes (per batch) |
| **O7 Ledger acknowledgment** | Poster commits reservation transition + counter/lease update + journal postings | Postgres | Yes |

### 2.2 The pre-dispatch rule

**Attempt k may be dispatched only after both P1 and P2 hold:**

- **P1**: a committed server-side admission whose *remaining* capacity ≥ bound(attempt k). The first attempt uses the reservation. A retry needs remaining hold or a **top-up** admission (a new reservation linked by `logical_call_id`).
- **P2**: an fsync'd O2 intent for attempt k.

If P1 cannot be obtained, the failure policy (§4) decides. If P2 cannot be written (disk full, I/O error), the call is refused under every policy except `fail_open`, which records the call as `unenforced` with in-memory best effort.

### 2.3 Evidence of non-dispatch

A hold may be **released** after a crash only with positive evidence that no attempt was dispatched. Absence of an intent is evidence **only** if the spool that would contain it is **intact**:

- the spool file for the crashed `instance_id` is found (adopted by a restarted process on the same volume);
- it passes `PRAGMA integrity_check`;
- its local sequence numbers are gap-free;
- its highest sequence ≥ the highest sequence the server has acknowledged for that instance.

Otherwise the absence of an intent proves nothing, and the hold becomes UNCERTAIN.

### 2.4 Crash matrix (client process crash between steps)

"Spool intact" means the process restarts or is adopted on the same volume. "Spool lost" means the host or disk is gone.

| Crash between | State left behind | Budget effect until resolved | Resolution, spool intact | Resolution, spool lost | Final ledger |
|---|---|---|---|---|---|
| before O1 | Nothing (O1 transaction rolled back if in flight) | None | — | — | No entry |
| O1 committed, response lost (client never learned the decision) | HELD reservation | Hold counted | The SDK's retry with the same `reservation_id` returns the stored decision. If the SDK gives up, it fsyncs `reservation_abandoned(not_dispatched)` **before** returning control; release with proof. | Lease deadline → UNCERTAIN → policy settlement (D11) | Released (proof) / uncertain → settled |
| O1 → O2 | HELD, no intent | Hold counted | Adopted spool shows no intent for the reservation (§2.3) → release, proof `no_dispatch_intent` | UNCERTAIN → policy | Released / settled |
| O2 → O3 (intent written, send not started or partial) | HELD + intent, no outcome | Hold counted | Intent present, outcome absent ⇒ **cannot** prove non-dispatch (crash may be mid-send) → UNCERTAIN | UNCERTAIN | Uncertain → settled by evidence or policy |
| O3 → O4 (sent, response not observed) | as above | Hold counted | UNCERTAIN (billable possible) | UNCERTAIN | Uncertain → settled |
| O4 → O5 (observed in memory, not fsync'd) | as above | Hold counted | UNCERTAIN. The observation is lost; no fabrication. | UNCERTAIN | Uncertain → settled |
| O5 → O6 (settlement in spool, not shipped) | HELD on server; settlement in spool | Hold counted (conservative) | Adopted spool ships → exact settlement | UNCERTAIN → policy (the real settlement is lost) | Exact / settled |
| O6 → O7 (in inbox, not posted) | Inbox row durable | Hold counted until posted | Poster applies → exact | same (server-side) | Exact |
| after O7 | Terminal | Final | — | — | Exact |

**Server-side crashes:**

- An API crash during O1 rolls back. The SDK retries with the same `reservation_id` (I1).
- A shipper request whose ingest transaction committed but whose ack was lost → retry → `duplicate` ack (I2).
- A poster crash mid-transaction rolls back and is retried (I3).

**Client-lease mode:** the per-call debit and the intent are one SQLite transaction, so "debit without intent" cannot happen. A crash anywhere after O2 leaves lease capacity consumed locally. That is reported when the spool is shipped. With the spool lost, the lease is reclaimed as uncertain (§3.5).

### 2.5 Per-attempt outcomes (no response ≠ no charge)

| Outcome observed | Classification | Release allowed? |
|---|---|---|
| Exception before connection established (`ConnectError`, `ConnectTimeout`, pool timeout, local validation, DNS) | `not_dispatched` | **Yes**: no request bytes left the process |
| Any exception after the connection was established (read timeout, `RemoteProtocolError`, reset, write error) | `uncertain` | No |
| Complete 2xx with usage | `exact` (E1) | n/a |
| Complete 2xx stream with terminal usage event | `exact` (E1) | n/a |
| Stream ended without terminal usage (cut, cancelled, timeout) | `lower_bound` from provider-reported partial usage only; remainder uncertain | No |
| Complete 4xx/429 response | `uncertain` **until** the (provider, status, error type) triple is in the **verified non-billable registry** (backed by E4 controlled-experiment evidence); then `rejected_unbilled` | Only when registry-verified |
| Complete 5xx / 408 / 409 | `uncertain` | No |
| `asyncio.CancelledError` / `KeyboardInterrupt` after dispatch started | `uncertain` (O5 written synchronously, then re-raised) | No |

## 3. Per-operation failure semantics

### 3.1 Admission (`POST /v1/admissions`)

| Failure | SDK observes | Result |
|---|---|---|
| Connection refused / API down | `AdmissionUnavailable` → policy (§4) | No reservation |
| Timeout after commit | Retry with same `reservation_id` (bounded retries, total ≤ `admission_timeout`) | Stored decision returned; or abandon (fsync `reservation_abandoned`), then release with proof |
| DB unavailable / failover in progress | 503 + `retry-after` → retry, then policy | — |
| `lock_timeout` on hot row | 503 `contention` → retry with jitter. Counted in benchmarks; escrow should make it rare. | — |
| DENIED | `BudgetExceeded(node, headroom, window_resets_at)` | DENIED row (idempotent) |
| Bound unknown on a strict node | `UnboundedRequest(dimension)` before any I/O | No reservation |

### 3.2 Extend (lease heartbeat for long calls)

Failure → retry. If the deadline passes, the reservation becomes UNCERTAIN; a later settlement is a late commit and still exact.

### 3.3 Settlement path (O5–O7)

Never surfaced to the application as an error (the provider call already happened). The facts sit in the spool until acknowledged.

- Settlement for a reservation unknown to the database (lost in async failover) is posted as an **orphan settlement**: charged, flagged, counters updated (`spent += actual`, no hold to release).
- A conflicting duplicate settlement (same reservation, different usage) is flagged `conflict`. The first settlement wins and the second is quarantined for review.

### 3.4 Ingest and poster

As in §2.4. A poison event (illegal transition, schema error) is quarantined without blocking other reservations, and an alert is raised. Missing price → `unpriced_suspense` at *unknown cost* (never zero) plus an alert.

### 3.5 Leases

| Event | Escrow lease (server-held) | Client lease (process-held) |
|---|---|---|
| Holder crash | Free capacity returned by the reclaimer once the lease is idle for `idle_seconds` (safe: every use is a durable row under the same lock); open per-call reservations stay HELD individually and expire to uncertain | After `ttl + grace`: unreported capacity → **uncertain** (not released). Spool adoption ships facts → exact. Spool lost → policy settlement. |
| Holder restart | New process, new holder id: it never reuses the dead holder's leases; it gets fresh grants from central capacity | n/a (see §4.3) |
| Stale holder after reclaim | Cannot consume: consumption requires the lease row lock and `state = ACTIVE`; the close set `free = 0` under that lock and the state never reopens (EL5) | n/a |
| Crash, lost connection or rollback mid-admission | The whole admission (lease consumption, refill, chain update) is one transaction: all or nothing. Unknown outcome → re-send the same reservation id | n/a |
| Free capacity in a lease another admission is using | Near-limit decisions return 503 `contention` (retry the same id), never a denial (EL7) | n/a |
| Configuration change (escrow off, suspension, lower limit) | Free capacity of open-window leases returns to the counter in the same transaction as the change (EL9) | n/a |
| Holder partitioned from server/DB | Cannot admit (needs DB) | Continues admitting **within its lease**; stops at its local monotonic deadline; facts queue locally |
| Renewal failure | n/a | Holder stops admitting at `t_request + ttl·(1−ρ) − δ` (local monotonic; ρ = max clock-rate error, default 1%; δ default 2 s). Admits continuing past reclaim are still within counted capacity, so this is availability hygiene, not safety. |
| Return | Immediate (under lock) | Released only after all facts up to the returned `used_by_seq` are ingested |

### 3.6 Reconciliation and alerts

Reconciliation runs are idempotent per `(account, period, fetch_version)`; revisions are reversal + re-post. Alert delivery is at-least-once via outbox with deduplication keys.

## 4. Failure policies and overshoot bounds

### 4.1 Notation

For a node `n` and window `w`:

- `L`: the limit.
- `A`: the set of calls admitted under `(n, w)`. For call `a`, `b_a` = admitted bound and `x_a` = actual billed cost.
- `O = Σ_{a∈A} max(0, x_a − c_a)`: **overdraft**. Here `c_a` is the amount call a was finally counted at: `b_a` while held or uncertain, the settled amount once settled, or 0 if released. O is non-zero only when a bound was violated, or a release proof was wrong (a call released as non-billable was in fact billed). `O = 0` when every bound and every non-billable registry entry is verified (strict budgets, §4.6).
- `D`: total of admissions and lease grants acknowledged by Postgres and then **lost in a failover**. `D = 0` in `synchronous` and `single_node` modes. In `async` mode, D is the total admitted in the lost WAL suffix; Postgres async replication lag has no hard upper bound, so **D has no a-priori finite bound**.
- `U`: cost of calls dispatched for scope n **without** admission (`fail_open` activations, plus code that bypasses UsageGate: assumption A1).

**Theorem.** Spend by admitted calls satisfies `Σ_{a∈A} x_a ≤ L + O + D`. Total spend in scope is therefore `Σ_{a∈A} x_a + U ≤ L + O + D + U`, where `U = U_policy + U_bypass`. Proof sketch: admission (direct, escrow, or lease grant) only succeeds if `spent + held + uncertain + b ≤ L` under the same lock that updates `held`. Holds leave `held` only by moving to `spent` (settled amount), to `uncertain` (unchanged total), or by release with proof of non-billing. So the counted total never exceeds `L` except by settlement amounts above holds (O), lost acknowledged increments (D), and spend that never passed admission (U).

### 4.2 `fail_closed` (default for every node)

On `AdmissionUnavailable`, `STATE` errors, or an unwritable spool → `EnforcementUnavailable`; no dispatch.

| Scenario | Overshoot |
|---|---|
| API/DB outage of any duration | **0** (no dispatch) |
| Process crashes (any step) | **0** (holds durable; crash → uncertain, never released without evidence) |
| Network partitions | **0** |
| Replica churn / autoscaling / restarts | **0** (each new process must admit) |
| DB failover | `D`: 0 in synchronous/single_node; **unbounded a priori** in async |
| **Total** | `O + D`. For strict budgets, **= 0 under assumptions S1–S7** (§5.1); otherwise as stated |

Availability cost: no LLM calls for affected scopes while admission is unavailable.

### 4.3 Client leases (opt-in per node: `client_lease={amount, ttl}`; acquired before outages)

Processes that already hold a lease keep admitting **locally within it** during an outage. Processes without one fail closed.

| Scenario | Overshoot | Other exposure |
|---|---|---|
| Outage of any duration | **0**: lease capacity was counted at grant | Calls stop when local lease capacity runs out or at the local deadline |
| Autoscaling during outage | **0**: new processes cannot obtain leases → fail closed | — |
| Process crash / restart | **0**: the restarted process never inherits its predecessor's in-memory lease; the old lease is reclaimed as uncertain | **Stranded capacity** ≤ Σ amounts of leases held by crashed processes, until spool facts arrive (adoption) or `uncertain_settle_after` |
| Partition of a lease holder | **0**: debits are within counted capacity even after the server reclaims | Capacity unavailable to others until return/reclaim + resolution |
| Lease recovery (reclaim) | **0**: reclaim never releases unreported capacity | — |
| DB failover | `D` includes lost grants: 0 in synchronous mode; unbounded a priori in async | — |
| **Total** | `O + D` (+ lease amount × clones if spool files are cloned, §4.3a). For strict budgets, **= 0 under S1–S7** | Stranded capacity ≤ `Σ_{p ∈ crashed holders} amount_p`. Lease grants are limited so that `Σ outstanding leases ≤ lease_fraction × headroom` (default 50%), keeping direct admissions possible. |

### 4.3a Client-lease consumption integrity

A client lease is the durable Postgres admission made in advance: the grant commits `amount` into `held` before any local use. Local consumption must never exceed it, and must never happen twice:

- Each debit + dispatch intent is one SQLite `BEGIN IMMEDIATE` transaction. It re-reads the remaining capacity, enforces `Σ debits ≤ amount`, assigns a gap-free per-lease sequence, and is fsync'd before dispatch.
- A lease is bound to one holder `instance_id` plus a lease secret held only in that process's spool. Renew/return require the secret.
- Forked children drop inherited leases (pid check).
- The bound of an offline debit is computed from rates the server sent with an earlier online admission of the same class: the same provider, API, model and price-relevant settings, of any size. With the same prices it equals the online hold. Without such rates, or after they expire (24 hours at most, sooner if a price or a verification ends), the call is not debited: it goes online, and is refused if the server cannot be reached. A lease of a strict budget accepts only rates with a VERIFIED bound.
- Prices that change while a process is offline do not change its rates. The server settles with its own prices, and charges the difference to the budget; the hold can then be too small by the size of the price increase, for calls dispatched within the lifetime of the rates.
- Adopted spools ship their lease facts but never debit them again (read-only adoption).
- A `fcntl` lock prevents two live owners of one spool.
- A debit fact whose `(lease_id, seq)` was already used by another call, or that comes from another holder, is never dropped: its full bound is counted in addition to the lease, flagged `lease_duplicate_consumption`, and alerted.
- Two processes that continue copies of one spool file collide on `(instance_id, local_seq)`. The server keeps the copy's facts under a separate identity (at most 32 per spool), alerts `spool_copied`, and lets them release nothing.

**Assumption:** spool files are not cloned while in use (VM snapshot restore, copied volumes). That cannot be prevented, only detected. If it happens, the additional overshoot ≤ lease amount × number of clones.

### 4.4 `fail_open` (explicit opt-in; forbidden on strict nodes and on any chain containing a strict or fail_closed node)

The call proceeds without admission and is recorded as `unenforced` (spool best effort; P2 still attempted).

| Scenario | Overshoot `U_policy` |
|---|---|
| Outage of duration T | `Σ_{p ∈ P(T)} ∫_T r_p(t) dt`, where `P(T)` = all processes alive during the outage and `r_p` = spend rate of process p |
| Autoscaling | `P(T)` grows without UsageGate control |
| Restarts | Each restart is a new process; any per-process cap resets |
| Partitions | Same as outage, per partitioned process |
| **Bound** | **No finite bound exists within UsageGate.** `U` grows linearly with outage duration, process count, and per-process spend rate. The only rates that limit it are provider rate limits, which are not monetary bounds. |

The only finite bound available is **external**: a provider-native hard spend limit (e.g., OpenAI project/key monthly limits, which have documented enforcement lag and possible slight overshoot [V]), or an operator-fixed maximum replica count × an operator-configured per-process cap. UsageGate cannot verify either, so it does not claim a bound. Configuring `fail_open` requires `acknowledge_unbounded_exposure: true`. Every activation emits an alert and is recorded per call.

### 4.5 Policy composition

The strictest policy along the chain applies, ordered `fail_closed` ≻ `client_lease` (falls back to closed when no lease is held) ≻ `fail_open`. One `fail_closed` node in the chain makes the whole call fail closed.

A process learns the policy of a chain from the server and keeps it in memory for at most 24 h. A policy it has not learned, for example after a restart during the outage, is `fail_closed`. `fail_open` also needs `fail_open=True` in the client. A configuration change reaches a lease holder at its next renewal, so within the lease's TTL; until then the holder can use only capacity reserved before the change.

A spool on storage that does not survive the machine (`ephemeral=True`, D20) is accepted only when the server reports `fail_open` for the whole chain. A tmpfs or ramfs spool directory is refused otherwise (detected on Linux).

### 4.6 Strict budgets

`strict=true` requires all of:

1. every request has a **verified** upper bound (SDK_DESIGN §4; else `UnboundedRequest`), so O = 0;
2. durability mode `synchronous` or `single_node` (ARCHITECTURE §4.6), evaluated in the admitting transaction; otherwise the admission is refused with 422 `durability_unverified` before any capacity is touched (ADR-0020), so D = 0;
3. policy `fail_closed` or `client_lease`, so U_policy = 0.

Then, **under assumptions S1–S7 (§5.1)**, total spend ≤ L + U_bypass. U_bypass (code that doesn't use UsageGate) cannot be bounded by UsageGate, only detected by reconciliation. If any of S1–S7 does not hold, the D or O terms are no longer zero, and the guarantee degrades to the general theorem (§4.1). `GET /v1/durability` reports which assumptions are verified by the server, attested by the operator, or not established; each reservation records the mode and assumption set it was admitted under (`durability_mode`, `durability_assumptions`).

## 5. Database failover: fencing, pausing, recovery

### 5.1 Durability assumptions for strict enforcement (S1–S7)

Strict-budget zero overshoot holds **only** when all of the following hold. The server verifies what it can and records operator attestations for the rest:

| ID | Assumption | Verified by UsageGate? |
|---|---|---|
| **S1** | Every admission commit is durable on a synchronous standby before it is acknowledged: `synchronous_commit` ∈ {`on`, `remote_apply`} with a non-empty `synchronous_standby_names`, or `single_node` with fsync on | Yes (settings evaluated in every admitting transaction, `ug_durability()`); attested instead under `managed_zero_loss` |
| **S2** | Failover promotes **only** a standby that was synchronous at failure time (e.g. Patroni `synchronous_mode_strict`, or a managed service documented as zero-loss) | No: operator attestation |
| **S3** | The old primary is **fenced** before or at promotion (DCS leader lease + watchdog/STONITH, or the managed equivalent), so it cannot keep acknowledging commits to any client | No: operator attestation |
| **S4** | A commit is treated as successful only if Postgres acknowledges it **without** the warning "canceling wait for synchronous replication … committed locally but might not have been replicated". UsageGate treats that warning (any WARNING on an admission, top-up, extension or ingest), a commit not completed within the commit timeout (default 5 s; the store then cancels the server-side wait), and any lost/unknown COMMIT outcome, as a **failed** operation: 503 `commit_unconfirmed`, SDK retries with the same `reservation_id`, never reports HELD. A replay of an existing admission takes a row lock, so it also waits for the standby. | Yes (enforced in code; tested against a cluster with a lost synchronous standby, ADR-0020) |
| **S5** | Connections target only a writable primary (`target_session_attrs=read-write`, plus `pg_is_in_recovery() = false` on connect) | Yes (the pool adds `target_session_attrs=read-write` and refuses a weaker value; a session that turns read-only is dropped). **Behind PgBouncer** the check sees PgBouncer, not each server session: PgBouncer must point only at the primary |
| **S6** | Spool files are on local storage that honours fsync and are not cloned while in use | Partially (network-FS detection; clone detection via duplicate lease sequences) |
| **S7** | Every bound used by a strict budget is VERIFIED (ADR-0014) and every release used is evidence-based (FINANCIAL_INVARIANTS §2.4) | Yes (registry status checked at admission) |

**Protection against admission on a stale primary.** Under S1, an isolated old primary cannot complete a synchronous commit, because its synchronous standby now follows the new primary. Admission commits on it block until the client times out or cancels. By S4, a timed-out or cancelled commit is never reported as admitted, even though Postgres may have committed it locally; `pg_rewind` discards that local record when the node rejoins. S3 closes the remaining window (an old primary that reconfigures itself as `single_node`). Without S3, UsageGate cannot exclude a stale primary acknowledging admissions, and strict guarantees are void. The docs and the API say so.

1. **Fencing** of the old primary is the HA tool's responsibility (Patroni leader lock + watchdog, or the managed service). UsageGate connects with `target_session_attrs=read-write` and verifies on each new connection that `pg_is_in_recovery() = false`.
2. **Detection**: connection errors, a session that turned read-only (SQLSTATE 25006), or a change in `(system_identifier, timeline_id)` observed at connection setup mark the worker's DB view as stale. The identifier comes from `pg_control_system()`; the timeline from the current WAL file name, because `pg_control_checkpoint()` lags until the first checkpoint after promotion. A connection to an **older** timeline of a cluster already seen on a newer one is refused (an unfenced old primary). That is best effort and per worker; it does not replace S3.
3. **Admission pause**: the API worker returns 503 `failover` for admissions, top-ups and extensions until it has re-verified that it reaches a writable primary and recorded the identity in `db_topology_events`. Escrow-lease state lives in the database (ADR-0019), so there is no in-process cache to discard. SDKs apply their policy: fail closed, or continue within client leases.
4. **Resume**: idempotent SDK retries reuse `reservation_id`s and get stored decisions. Ingest resumes; spools drain.
5. **After async-mode failover only**: admissions lost with the WAL suffix surface as **orphan settlements** (charged, flagged) or lease reclaims. An orphan whose earliest fact occurred no earlier than 120 s before a recorded topology change is also flagged `failover_loss`. The time of a fact is the application's clock, but never later than when the database received it, so a fast application clock does not hide a loss that is reported promptly. If the clock is more than 120 s fast and the facts also arrive more than 120 s after the failover, the orphan is charged but not flagged; `ug_failover_loss(org)` and `usagegate-server failover-report` list them. That is the measured D. The flag is a reporting classification; the charge is the same as for any orphan.
6. **Lost acknowledgements**: a spool deletes facts once the server acknowledged them. If a failover or a restore loses that acknowledgement, the spool's next batch starts after a gap. The server accepts it only if such an event happened after it last heard from the spool (with 5 minutes of tolerance for clock differences), and records the range in `spool_gaps`. The lost facts release nothing: their holds become uncertain at the deadline. There is no finite bound on the cost of calls whose admission and facts were both lost. An unexplained gap is refused with 409.

## 6. Reconstruction from durable state

### 6.1 Primary architecture (Postgres)

Counters are not derived state, but they are *redundant* with reservations, leases, and postings, so they can be recomputed. Repair procedure (should never be needed; triggered by a counter-audit mismatch):

1. Set `orgs.admission_paused = true` → admissions return 503 `repair`.
2. Wait for in-flight admission transactions (the per-org advisory lock taken in share mode by admissions, exclusive by repair).
3. In one transaction, per `(node, window)`:
   - `held = Σ hold(HELD direct reservations) + Σ (lease.free + lease.reserved + lease.consumed_uncompacted)` over open leases;
   - `uncertain = Σ uncertain amounts (UNCERTAIN, PARTIAL remainders, reclaimed leases)`;
   - `spent = Σ postings to the node's spend accounts`.
4. Unpause and record the repair in the audit log.

### 6.2 If fallback C (Redis) is ever triggered

Redis state is rebuilt per org from Postgres:

- `held` = Σ bounds of reservations whose state is HELD **or** that have unresolved attempts (intent present, no outcome);
- `uncertain` = Σ UNCERTAIN / PARTIAL remainders / reclaimed leases;
- `spent` = Σ ledger postings per window;
- outstanding client leases are re-created as lease hashes with their reported usage.

Fencing uses the replication-ID protocol in ARCHITECTURE §3.2. Admission is paused automatically between promotion and registration of the new replication ID.

## 7. Partition matrix

| Partition | Effect |
|---|---|
| App ↔ admission API | Policy (§4). Spool keeps facts. |
| API ↔ Postgres | 503 → policy. Client leases continue locally. |
| App ↔ provider | Attempt outcomes per §2.5 |
| Worker ↔ Postgres | Sweeper/poster stall. Holds stay HELD (conservative). Settlements are delayed, so budgets look more consumed. |
| App ↔ server for longer than the client-lease TTL | Lease reclaimed as uncertain; local admissions within it stay safe (§4.3) |

## 8. Explicitly not handled

Calls that bypass UsageGate (detected only by reconciliation); spool loss before shipping (uncertain → policy; detected in aggregate); provider billing errors (surfaced as reconciliation deltas); HA split-brain with two writable primaries.
