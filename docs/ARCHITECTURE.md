# UsageGate — Architecture

Status: **DRAFT rev 2 for review** · 2026-12-20 · Evidence labels [V]/[S]/[A] as defined in README.md.
Rev 2 changes: the enforcement backend was re-evaluated against explicit requirements (§3). **The recommendation changed from Redis-only to PostgreSQL transactional admission with budget leases.** Failure policies, durable dispatch, tenant isolation, and reconciliation evidence rules were redesigned.

---

## 1. Requirements that drive the architecture

These are the requirements every backend option is judged against. They are numbered so that benchmarks and design decisions can refer to them.

| ID | Requirement | Type |
|---|---|---|
| **REQ-1** | No provider request is dispatched without a **durable** admission record covering its maximum cost, except under explicitly opted-in `fail_open`. "Durable" means it survives the crash of any single process or host and, for strict budgets, a database failover. | Correctness |
| **REQ-2** | Every failure policy has a stated overshoot bound. Where no finite bound exists, the documentation and API say so explicitly. | Correctness |
| **REQ-3** | Unknown usage is never recorded as zero. Holds are never released without evidence that the request was not billable. | Correctness |
| **REQ-4** | No database transaction or connection is held while a provider call is in flight. | Correctness / scalability |
| **REQ-5** | Every financial fact (admission, attempt, observed usage, settlement) lands in the system of record exactly once in effect, regardless of retries, crashes, and reordering. | Correctness |
| **REQ-6** | Hot-path overhead added per guarded call: p99 ≤ 15 ms in direct mode, p99 ≤ 1 ms in client-lease mode. Measured under benchmark B1/B2. | Performance (acceptance criterion, not an assumption) |
| **REQ-7** | One hot organization sustains ≥ 1,000 admissions/s **and** ≥ 1,000 settlements/s with zero overshoot. Many-tenant aggregate ≥ 5,000 admissions/s. | Performance (acceptance criterion) |
| **REQ-8** | Minimal operational footprint for a self-hoster: as few stateful systems as possible, and no message broker. | Operability |
| **REQ-9** | Organization isolation holds even if application code has bugs in tagging. Tenant context comes only from authenticated credentials. | Security |

Priority when they conflict: REQ-1/2/3/5/9 (correctness, isolation) > REQ-8 (operability) > REQ-6/7 (performance).

## 2. Architecture summary (recommended)

```
 Application process (many, on many hosts)
 ┌──────────────────────────────────────────────────────────────────────┐
 │ app ─► usagegate guarded call ─► provider SDK (retries disabled) ─► HTTPS ─► OpenAI / Anthropic / Gemini
 │            │  ▲                                                       │
 │  1 admit   │  │ decision (+ lease capacity)                           │
 │            ▼  │            2 fsync intent / usage / settlement        │
 │      ┌──────────────┐     ┌────────────────────────┐                  │
 │      │ Admission    │     │ Spool (SQLite WAL)      │──3 ship (async)─┼──┐
 │      │ client +     │     │ + local client leases   │                  │  │
 │      │ lease cache  │     └────────────────────────┘                  │  │
 │      └──────┬───────┘                                                 │  │
 └─────────────┼─────────────────────────────────────────────────────────┘  │
               │ HTTPS keep-alive (metadata only)                            │
               ▼                                                             ▼
     ┌────────────────────────────────────────────────────────────────────────────┐
     │ usagegate-server (stateless replicas; one image)                           │
     │  api:    /v1/admissions  /v1/leases  /v1/ingest  /v1/manage  dashboard      │
     │  worker: poster · sweeper · lease reclaimer · reconciler · alerts · rollups │
     └───────────────────────────────────┬────────────────────────────────────────┘
                                         │ short transactions only (REQ-4)
                                         ▼
                              ┌───────────────────────────┐
                              │ PostgreSQL (system of      │
                              │ record: counters, leases,  │
                              │ reservations, ledger,      │
                              │ config, prices, recon)     │
                              └───────────────────────────┘
```

- **One stateful system: PostgreSQL.** Redis is removed from v1 (decision D1, §3).
- **The admission API is on the request path, but LLM traffic is not.** It is self-hosted and stateless, and it receives metadata only. This is a deliberate refinement of "no mandatory control plane". In the rev-1 design, Redis was a mandatory request-path dependency; this design swaps it for a stateless HTTP service in front of Postgres. Client leases (§4.4) let processes keep admitting during admission-API or database outages, within pre-allocated capacity.
- **Settlement is asynchronous.** Observed usage is fsync'd to the local spool and shipped. The poster applies settlements in batched short transactions. Until then, the reservation's hold keeps the budget conservatively consumed.

## 3. Enforcement backend evaluation

### 3.1 Options

**A. Redis Lua admission, Postgres ledger fed asynchronously** (rev-1 design).
The SDK runs an atomic multi-node check-and-hold script on Redis; facts reach Postgres via the spool.

**B. PostgreSQL transactional reservation and accounting** (rev-2 recommendation).
The admission API runs one short transaction per admission: insert reservation, lock the chain's counter rows in a fixed order, check, increment `held`, commit. Hot nodes use **escrow leases** (§4.3) so the hot row is not locked per call.

**C. Redis admission + durable dispatch-intent journal in Postgres.**
Redis Lua admits. Before dispatch, the SDK (via API) inserts an intent row in Postgres that carries the Redis fencing identity. Redis is rebuilt from Postgres intents + ledger after loss.

### 3.2 Comparison

| Criterion | A. Redis only | B. Postgres + leases | C. Redis + PG intent journal |
|---|---|---|---|
| **Durable before dispatch (REQ-1)** | ✗ Redis acks before replication; `WAIT`/`WAITAOF` "doesn't make Redis strongly consistent" [V] | ✓ commit precedes dispatch; with synchronous replication, survives failover | ✓ intent commit precedes dispatch |
| **Consistency of admission** | Linearizable per primary; regresses on failover | Serializable via row locks (ordered); counters, reservations, and ledger in **one** store, so counter == Σ reservations is a transactional invariant | Linearizable per Redis primary; correct across failover **only** with replication-ID fencing + admission pause (below) |
| **Overshoot on store failover** | Σ holds lost in the replication gap. **No a-priori finite bound** (async lag is unbounded) | **0** with synchronous replication. With async replication: Σ lost admissions/lease grants, again **no a-priori finite bound** | **0** if fencing works as designed; otherwise as A |
| **Hot org counters** | In-memory, single-threaded. Throughput limited by one primary per org (hash tag) | Row lock per hot node per transaction. Throughput ≈ 1 / (lock hold ≈ commit latency) per hot row. **Mitigated by escrow leases**: the hot node is touched once per lease refill, not per call | Redis handles hot counters. **But** fencing in Postgres needs every intent insert to validate the current epoch. A shared lock on one epoch row reintroduces a hot row (MultiXact churn); an unlocked read needs a drain protocol |
| **Request-path latency** | 1 Redis RTT (+ spool fsync) | 1 HTTP hop + 1 PG commit (+ sync-replica RTT for strict) | 1 Redis RTT + 1 HTTP hop + 1 PG commit. **Strictly worse than B**: B's cost is paid anyway, plus Redis |
| **Recovery** | Rebuild from PG with ingestion-lag undercount; drift checker needed | Nothing to rebuild: counters are transactional. Sweeper expires leases; an audit job verifies counters == Σ sources | Rebuild from PG intents + ledger; replication-ID registry; admission pause per failover |
| **Money units** | Lua doubles ⇒ micro-USD in Redis, nano-USD in PG; two units, drift | One unit (nano-USD `bigint`) end to end | Two units, as A |
| **Stateful systems** | Redis + PG | **PG only** | Redis + PG |
| **Operational complexity** | Medium (Redis HA, persistence, `noeviction`, ACLs) | Lowest (one database the user already runs; HA is the user's existing practice) | Highest (two HA systems, fencing registry, rebuild runbooks) |
| **Outage tolerance** | Redis down ⇒ policy | API/PG down ⇒ policy; client leases continue within pre-allocated capacity | Either system down ⇒ policy |

**Why C is strictly dominated on latency.** REQ-1 requires a durable write before dispatch, and the durable store is Postgres. Every option that satisfies REQ-1 therefore pays a Postgres commit on the request path. Redis in front of it adds a hop and a second consistency domain. Its only remaining benefit is relief for hot counters, and escrow leases provide that inside Postgres.

**How C would fence correctly** (kept in case the fallback trigger fires, §3.4). A promoted Redis replica generates a new replication ID [A: verify for Redis 7.2/8 and Valkey; also verify whether the replication ID is readable inside a script, or must be read atomically with admission some other way].
1. Every admission result carries the primary's replication ID.
2. The intent insert accepts only the currently registered ID. Admissions on a newly promoted primary are therefore rejected (admission pauses automatically) until a rebuild registers the new ID.
3. Rebuild order: (a) deregister the old ID, which rejects intents from a split-brained old primary; (b) wait for in-flight intent transactions to drain; (c) snapshot Postgres; (d) write counters to the new primary; (e) register the new ID.
4. Redis state then = Σ open intents (held) + Σ uncertain + Σ ledger (spent), all from Postgres.

This works, but it is the most complex design in the table.

### 3.3 Recommendation

**Primary architecture: B — PostgreSQL transactional admission and accounting, behind a stateless admission API, with escrow leases for hot nodes and optional client leases for outage tolerance.**

It is the only option that meets REQ-1/2/3/5 with one store, a single money unit, and no rebuild or fencing machinery. Its risk is REQ-7 (hot-org throughput). That risk is addressed by escrow leases and is **gated by benchmark B1**, not assumed.

### 3.4 Fallback trigger (not built unless triggered)

If B1/B2 show that B with escrow leases cannot meet REQ-6/REQ-7 on the reference environment, the documented fallback is **C** (never A, which fails REQ-1). The `AdmissionBackend` interface inside the server is kept narrow (admit, extend, lease grant/refill/return, settle-batch, reclaim) so C would be a contained addition. We do **not** build both.

## 4. Enforcement design (option B)

### 4.1 Budget model

- **Organization**: isolation boundary (§11). It contains a budget tree.
- **Budget node**: `{node_id, parent_id, selector, limit_nano, window, strict, failure_policy, escrow, client_lease}`. Templated nodes (`customer=*`) materialize per distinct value lazily.
- A call's **chain** is the set of nodes whose selectors match its tags. There may be several independent paths (e.g. a customer tree plus a per-model cap). Maximum 16 nodes, validated.
- **Windows**: calendar (day/week/month, IANA tz) or fixed-length or lifetime. A counter row exists per `(node, window_id)`, created lazily. Holds and settlements attach to the window in which the call was **admitted**. No sliding windows (ADR-0003 rationale retained).

### 4.2 Direct admission (one short transaction)

```
BEGIN                                              -- READ COMMITTED; statement_timeout 200 ms; lock_timeout 100 ms
  set_config('usagegate.org_id', <org from credential>, true)
  INSERT reservation (org, reservation_id, fingerprint, bound_nano, chain, state='HELD', lease_deadline)
         ON CONFLICT (org, reservation_id) DO NOTHING          -- idempotent retry ⇒ return stored decision
  INSERT counter rows for missing windows ON CONFLICT DO NOTHING
  SELECT counters WHERE (node, window) ∈ chain ORDER BY lock_rank FOR UPDATE   -- fixed global order: no deadlocks
  if ∀ n: spent+held+uncertain+bound ≤ limit  → UPDATE counters SET held = held + bound
  else → UPDATE reservation SET state='DENIED', denied_node=…
COMMIT  → respond {decision, reservation_id, lease_deadline (server time)}
```

No transaction spans the provider call (REQ-4). The connection returns to the pool on commit.

The request carries a measurement of the call, not its cost. The API computes `bound` from it before the
transaction, with prices it keeps in memory. The transaction then compares the price revision it finds with the one
that was used. If they differ, nothing is reserved, and the API computes again. The measurement, the rates and
their revision are stored with the reservation, so every hold can be reproduced.

### 4.3 Escrow leases for hot nodes (contention relief, server-held)

Implemented in M4; accounting and invariants EL1–EL10 in FINANCIAL_INVARIANTS §3.1.

A counter whose node has `escrow=on` is not locked per admission. Each admission-API worker holds **escrow leases** on it: slices of the counter's headroom, counted in its `held`. A lease belongs to one counter `(node, scope, window)` and one holder `"<worker>/<slot>"`. A worker stripes its admissions over `escrow_slots` leases.

- **Admission under escrow**: lock the holder's own lease row (uncontended across workers) instead of the counter row, and move `bound` from the lease's `free` to `reserved`. Non-escrow nodes in the chain (for example per-customer template leaves) are locked directly as in §4.2. Everything happens in the same single function call and transaction.
- **Refill**: when the lease cannot cover the bound, the same transaction locks the counter row (after the lease, which is the global order) and moves `max(grant, bound − free)` from unallocated capacity `K` into the lease. The grant must leave `K − m ≥ exact_threshold`. The counter row is touched once per refill instead of once per call.
- **Near-limit mode**: if a grant would leave less than `exact_threshold`, the counter enters exact mode. Admissions return free lease capacity (their own at once, the others' before deciding) and lock the counter directly. Exact mode is sticky for the counter's window; a configuration change or a new window ends it. An automatic exit oscillated in measurement.
- **No fragmentation denials**: a direct decision on a counter with outstanding escrow first recalls the free capacity of every lease not in use. If capacity remains in a lease that another transaction is using, the admission is retried (503 `contention`), never denied. A DENIED decision always reflects the true headroom.
- **Safety**: per-call reservations under an escrow lease are still durable rows (REQ-1). Lease free capacity can be reclaimed at any time under the lease row lock, because every use of it holds the same lock. Overshoot contribution: **0**.
- **Recovery**: every use renews the lease's idle expiry. The reclaimer returns idle leases' free capacity; graceful shutdown releases a worker's leases; a restarted worker uses a new holder id. Admitted reservations stay individual HELD rows; expiry moves them to `uncertain`, never back to free capacity (R2).
- **Configuration changes** (escrow off, suspension, lower limit) drain the free capacity of open-window leases in the same transaction that updates the counter's configuration copy. Counter creation and configuration changes serialize on the node row (EL10).
- **Settlement compaction** (M5): settlements debit the lease (`reserved → consumed`). A compaction transaction moves `consumed` from the node's `held` to `spent` at most every N seconds per lease. This doesn't change `spent + held` and doesn't affect enforcement.
- Which nodes are escrowed is configuration. **Default `off`** (D4, amended): escrow is enabled per node explicitly, with explicit grant, threshold and idle parameters, until B1/B2 evidence supports `auto` thresholds. Thresholds come from benchmarks, not guesses.

### 4.4 Client leases (outage tolerance + zero-RTT admission, process-held)

*Implemented in M8: a lease is a reservation of kind `client_lease`, and each debit becomes its own reservation when its fact is posted.*

A budget chain with `client_lease={amount, ttl}` lets an SDK process acquire a **durable** lease covering every node in the chain. The grant is one transaction that locks the chain rows and increments `held` by `amount` on each.

- **Local admission**: the SDK debits the lease's remaining capacity and fsyncs the dispatch intent **in one SQLite transaction** before dispatch. No network on the hot path.
- **Renewal** before `ttl` while the backend is reachable. **Return** on idle or shutdown: the SDK sends `return(lease_id, used_by_seq)`, and the server releases free capacity **only after** all facts up to `used_by_seq` are ingested.
- **Reclaim** (holder silent past `ttl + grace`): the server does **not** release anything. Unreported capacity becomes **uncertain**, and it resolves when the holder's spool facts arrive or by policy settlement. Clock skew therefore cannot cause overshoot: a process that keeps debiting after reclaim still debits capacity that is counted.
- **Consumption integrity** (D3): every debit + intent is one SQLite `BEGIN IMMEDIATE` transaction, which re-checks remaining capacity and assigns a gap-free per-lease sequence. A lease is bound to one holder instance and a lease secret. Forked children drop leases. Adopted spools never re-debit. The server detects duplicate `(lease_id, seq)` facts (cloned spools), counts them in full in addition to the lease, and alerts. Details: FAILURE_SEMANTICS §4.3a.
- **Applicability limit**: leases are per chain. They suit workloads with few distinct chains (agents, pipelines, per-feature budgets). They do not suit per-customer leaves with thousands of values; those use direct admission (or escrow on their hot ancestors).

### 4.5 Settlement

Settlement facts (exact usage, lower bound, release proof) are fsync'd to the spool and shipped. The poster applies them in batches. Per transaction, it aggregates per `(node, window)` and per lease, updates counters once per row, transitions reservations, and inserts ledger journal entries. Settlements are thus batched and amortized on hot rows. They never block the request path.

### 4.6 Database durability modes

| Mode | Configuration | Strict budgets allowed? |
|---|---|---|
| `synchronous` | fsync on, `synchronous_commit` ∈ {`on`, `remote_apply`} and `synchronous_standby_names` non-empty (S1, verified), with S2 (failover promotes only a synchronous standby, e.g. Patroni `synchronous_mode_strict`) and S3 (fencing) attested; **or** a managed service whose failover is documented as zero-loss, attested as `managed_zero_loss` (covers S1–S3) | Yes, **under S1–S7** (FAILURE_SEMANTICS §5.1) |
| `single_node` | fsync on, `synchronous_commit` not `off`, no connected replicas (verified), and `single_node` attested (the operator states that no failover to a replica will happen); recovery from WAL; downtime on node loss | Yes |
| `async` | Everything else, including the default (no attestations) and `synchronous` settings without S2/S3 attested | **No**: strict verified-bound admissions are refused (422 `durability_unverified`); the failover term D is unbounded and measured after the fact (`failover_loss`) |

The mode is evaluated **inside every admitting transaction** (`ug_durability()`, ADR-0020), because `synchronous_commit` is a per-session setting and replication can change at any time. Strict *budgets* can be configured in any mode; their admissions are refused while the mode does not allow them. Each new pooled connection is checked for writability (S5) and cluster identity/timeline (§5). Attestation covers what the server cannot see (promotion policy, fencing, managed services); attestations are append-only and owner-only. A COMMIT that returns a WARNING (the synchronous-replication cancellation), or that does not complete within the commit timeout, is a failed admission (S4), and a replay of an existing admission takes a row lock so that it, too, waits for the standby. Each reservation records its mode and assumption set. `GET /v1/durability` reports the current mode and S1–S7. Strict guarantees are always stated as conditional on S1–S7, never unconditional.

## 5. Durable admission and dispatch

The exact persistence requirements before dispatch, and the crash analysis between every pair of steps, are in FAILURE_SEMANTICS §2. Summary of the rule:

> **Before attempt k of a call is sent, two things must be durable:**
> (P1) server-side: a committed admission (direct reservation row, an escrow-lease debit row, or a client-lease grant) whose remaining capacity covers attempt k's maximum cost;
> (P2) client-side: an fsync'd dispatch intent `(reservation_id, attempt_no, intent_id)` in the spool, written in the same SQLite transaction as any client-lease debit.

P1 is what makes overshoot bounded. P2 is what allows a hold to be released after a crash, using positive evidence that attempt k was never dispatched. Without P2, crashes leave holds uncertain, which is safe but pessimistic.

## 6. Event lifecycle and durability

### 6.1 Facts

The SDK emits immutable facts, each with an `event_id` (UUIDv7), a per-reservation `sequence`, `instance_id`, and versions. The kinds are listed in DATA_MODEL §4.

### 6.2 Pipeline

```
spool (SQLite WAL, synchronous=FULL) ─► POST /v1/ingest (batched, gzip)
   └ ack after COMMIT of INSERT INTO event_inbox … ON CONFLICT (org_id, event_id) DO NOTHING
poster (worker): SELECT … FOR UPDATE SKIP LOCKED  → apply state transitions in sequence order
                 → batched counter/lease updates → journal + postings (unique source key) → mark posted. One transaction.
```

Delivery is at-least-once. Effect is at most once per `event_id` (unique constraints). Together that gives *effectively-once effect, given that the spool survives*. We make no exactly-once delivery claim.

### 6.3 Backpressure

| Condition | Behaviour |
|---|---|
| Server/DB slow or down | Spool grows; shipper backs off (exponential up to 60 s, jitter, honours 429 `retry-after`) and tries again early when the server answers an admission, or at `flush()` and `close()` |
| Spool > soft limit (default 256 MiB) | Health degraded; metric + warning |
| Spool > hard limit (default 1 GiB) or spool unwritable | **New admissions refused** (P2 cannot be satisfied). There is no "continue unrecorded" mode: dispatching without a durable intent violates REQ-1. |
| Ingest or admission overload | 429 with `retry-after`; bounded queues per organization, served in turn (§11.4) |
| Serverless / ephemeral disk | `spool=memory` is available only for budgets with `fail_open` semantics, because it cannot satisfy P2 durably. Documented as such. |

## 7. Recovery

- **Sweeper.** HELD reservations past `lease_deadline` → **UNCERTAIN** (hold moves from `held` to `uncertain`; never released). Client leases past `ttl + grace` → reclaimed as uncertain (§4.4). Escrow leases of dead workers → free capacity returned (safe, §4.3); their open per-call reservations stay individually HELD.
- **Uncertain resolution.** In order:
  1. late request-level evidence (spool facts from a restarted or adopted spool);
  2. a release proof from spool evidence (intent absent with an intact spool, see FAILURE_SEMANTICS §2.3);
  3. conclusive aggregate evidence (the zero case only, §8.3);
  4. a **provisional policy entry** after `uncertain_settle_after` (D11): posted to a distinct `provisional_charge` account, never shown as a confirmed provider charge, fully reversible by later evidence;
  5. audited operator write-off.
- **Counter audit.** A periodic job verifies `counters == Σ reservation/lease state` and `spent == Σ postings` per `(node, window)`. A mismatch is a P1 alert. It should be impossible, because the updates are transactional.
- **Database failover.** Handled by the operator's HA tooling. The API connects with `target_session_attrs=read-write`. During failover, admissions get 503 → SDK failure policy. SDK retries reuse the same `reservation_id` (idempotent). Nothing needs rebuilding.

## 8. Provider reconciliation

### 8.1 Evidence classes

| Class | Examples | Granularity | May create |
|---|---|---|---|
| **E1 Request-level provider evidence** | Usage in the response body or stream terminal event; per-item batch results; provider request ID | One attempt | Certain request-level charges |
| **E2 Request-level client evidence** | Dispatch intents, attempt outcomes, client-side estimates | One attempt | Uncertain charges (bounded by holds); release proofs (`not_dispatched`). **Never certain charges.** |
| **E3 Aggregate provider billing evidence** | OpenAI Costs API (daily buckets [V-partial]); Anthropic cost endpoints (by workspace/description; Priority Tier excluded [V]); GCP billing export (project/SKU [S]) | Scope × period × line item | **Only** scope-level adjustment entries. The zero-case resolution of uncertain charges (§8.3) |
| **E4 Controlled-experiment evidence** | Isolated project with only test traffic, used to verify provider behaviour (e.g. are 400s billed?) | Experiment | Entries in the verified-behaviour registry (SDK_DESIGN §4), never ledger entries |

### 8.2 Rules

1. Request-level ledger entries come only from E1 (certain) or E2 (uncertain, bounded).
2. Aggregate evidence (E3) **never** creates, modifies, or allocates request-level or per-customer charges. Differences are posted to `provider_adjustment:<account>:<scope>:<period>:<line_item>` and reported as **unattributed**.
3. Per-customer and per-node reports show certain, uncertain (open/settled), and, separately, org-level unattributed adjustments. If users want to allocate adjustments for COGS, they do it in their own export, labelled as their allocation.

### 8.3 The only conclusive aggregate inference: the zero case

For a reconciliation scope S (provider account/project, day, line item) whose traffic is fully known:

```
Δ = provider_total(S) − certain_total(S)
```

All unknown components (uncertain actuals, unmetered spend) are non-negative. If `Δ ≤ ε` (ε = the provider's reporting precision, e.g. one cent), then **Σ actual cost of all uncertain charges in S ≤ ε**. Those uncertain charges may be resolved at 0 with evidence `aggregate_bound(run_id, ε)`, and the residual Δ is posted as an aggregate adjustment.

Any other Δ is **not** attributable. It is consistent with uncertain charges being billed, with unmetered traffic, with price drift, or with any combination. Uncertain charges then remain open until E1/E2 evidence or policy.

### 8.4 Outcomes per scope

`matched` (|Δ_total| ≤ tolerance) · `provider_higher` (unattributed adjustment + candidate causes: unmetered keys, unpriced line items, price drift) · `provider_lower` (adjustment; possible credits/discounts; candidate cause: policy-settled uncertain charges that were never billed). Runs repeat until the provider's settle lag has passed; superseded adjustments are reversed and re-posted.

## 9. Management API and dashboard

FastAPI `/v1`: orgs, credentials, budget trees, price catalogs and overrides, reservations and leases (read), uncertain charges (resolve or write off, with justification), ledger read/export, reconciliation runs, alerts and webhooks, health. Analytics query hourly/daily rollup tables, not raw postings. Dashboard technology is decision D12.

## 10. Alerts

Threshold crossings are detected in the admission transaction (cheap: the counters are already locked) and inserted into a Postgres **outbox** in the same transaction. Delivery: webhook/email, at-least-once, deduplicated by `(node, window, threshold)`, with a signed payload and idempotency key. Operational alerts cover spool lag, uncertain backlog, reconciliation deltas, counter-audit mismatches, and the durability mode.

## 11. Tenant isolation

### 11.1 Trust boundaries

| Boundary | Enforced by |
|---|---|
| **Organization** (hard isolation) | Credential → org binding on the server; Postgres RLS; composite keys |
| **Budget subtree within an org** (optional) | Credential scope `nodes ⊆ subtree(X)` checked on admission/lease |
| **Customer/user attribution within an org** | **Not** a security boundary. Tags are trusted application input. |

### 11.2 Trusted organization context

- The org is derived **only** from the authenticated credential. Request bodies never carry an org that the server trusts. A body or path `org_id` that differs from the credential's org → 404 (not 403, to avoid leaking existence).
- **API keys** (programmatic access only): `ugk_<key_id>_<secret>` with a 256-bit random secret. The stored verifier is HMAC-SHA256(server_pepper, secret). A slow hash is not needed for high-entropy secrets, and would add latency on every admission. Scopes: `admit` (admissions + leases), `ingest`, `read`, `admin`; optional subtree restriction; optional expiry.
- **Revocation and cache invalidation** (D18):
  - Each API process caches verification results.
  - Revocation (and expiry or scope change) commits, then issues `NOTIFY usagegate_credentials, '<key_id>'`. Every process `LISTEN`s and evicts on receipt.
  - When the LISTEN connection drops, the process flushes its entire cache on reconnect, before serving further requests from it.
  - Every entry has a hard TTL of 30 s, and expiry timestamps are checked on every request regardless of cache.
  - **Bounds:** typical latency = notification delivery (acceptance p99 ≤ 1 s); worst case ≤ 30 s, even when notifications are lost. Both are tested.
- **Dashboard** (D13): server-side sessions, never API keys in browsers.
  - Users are org-bound, with passwords hashed via stdlib `hashlib.scrypt`.
  - An opaque 256-bit session ID travels in an `HttpOnly; Secure; SameSite=Strict` cookie; only its SHA-256 is stored in Postgres.
  - Idle and absolute timeouts; ID rotation on login and privilege change; server-side logout and revocation.
  - CSRF tokens on all mutations; login rate limiting.

### 11.3 PostgreSQL RLS under connection pooling

- Roles: `usagegate_owner` owns the tables and runs migrations. `usagegate_app` is the API/worker role: `NOSUPERUSER NOBYPASSRLS`, not the owner. All tenant tables have `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`. Owners bypass RLS unless FORCE is set; superusers always bypass [S: multiple RLS guides; verify against PG docs in M3].
- Policy on every tenant table: `USING (org_id = current_setting('usagegate.org_id')::uuid) WITH CHECK (same)`.
- Context is set **only** transaction-locally: `SELECT set_config('usagegate.org_id', $1, true)` as the first statement of every transaction, issued by the unit-of-work layer. Session-level `SET` is forbidden by a lint rule. Under PgBouncer transaction pooling, session state can leak to the next client; transaction-local settings end with the transaction [S].
- **Fail closed when unset.** Outside a transaction that set it, the setting is absent or `''`. `''::uuid` raises an error, so an unscoped query fails rather than returning another org's rows [A: verify in M3 for a pooled connection that previously had the setting set locally].
- No autocommit statements on tenant tables: the repository layer requires an active unit of work with org context. A test asserts every query issued by the API runs inside one.
- Cross-org worker jobs (sweeper, reconciler) iterate orgs and open one org-scoped transaction per org. Maintenance jobs that need cross-org access (partition management, catalog publication) use `usagegate_maint`, which has no grants on tenant data tables except explicitly listed, audited functions.
- Prepared statements under PgBouncer transaction mode: either PgBouncer ≥ 1.21 protocol-level prepared statement support or psycopg `prepare_threshold=None` [A: verify in M3].

### 11.4 Defence in depth

- Every tenant table's primary key starts with `org_id`, and every foreign key includes `org_id`, so cross-org references are unrepresentable.
- Queries also filter `org_id` explicitly (belt and braces).
- Inside each API process, organizations take turns at the database connections (`db/fairness.py`): a waiting request is served after at most a few requests of each other organization, however long their queues are. Admission may use every connection; ingestion at most half and the console and management API at most a quarter, so with four or more connections some always remain for admission. One organization may have 50 requests per connection waiting; beyond that it gets 429 `overloaded` with `retry-after`, which is neither a denial nor an admission. Ingestion additionally accepts four batches of an organization at a time.
- These limits hold per process, not across replicas, and they schedule connections only: an organization that keeps PostgreSQL itself busy still slows down everybody on that server. There is no quota on requests per second.
- A cross-tenant test suite calls every endpoint with org A credentials and org B identifiers.

## 12. Technology evaluation (rev 2)

| Proposed | Verdict |
|---|---|
| Python | Kept (not reopened) |
| Redis + Lua | **Removed from v1** (§3). Retained only as fallback C, behind a benchmark trigger. |
| PostgreSQL | System of record **and** admission store |
| FastAPI | API (admission, ingest, management, dashboard). Workers are asyncio loops in the same image. |
| Providers (OpenAI, Anthropic, Gemini) | Kept; see SDK_DESIGN |
| Sync + async SDK | Kept |
| Self-hosted, no gateway | Kept. The admission API carries metadata only and is not a gateway. |

Runtime dependencies:

- SDK: `httpx`, plus stdlib `sqlite3`. Provider SDKs are optional extras.
- Server: `fastapi`, `uvicorn`, `sqlalchemy` (Core), `alembic`, `psycopg`, `jinja2`.

### Management and financial operations implementation notes

FastAPI registers HTTP adapters from management/routes and dashboard/routes.
Management commands, catalog review, invoice reconciliation and console orchestration
are separate services. Database operations use the server pool, transaction-local
organization and RLS. Node changes continue through ug_configure_node. Admin history
stores append-only revisions and a latest-record view. The active catalog is a
versioned reference by layer with a snapshot copy. Ingestion reads both layers
together. Posting consumes the recorded evidence.

The first invoice scope is an exclusively mapped provider and local calendar day.
Aggregate adjustments use a separate unattributed account and carry no reservation.
See [reconciliation](RECONCILIATION.md) for coverage restrictions. Dashboard trends
select one node from spend_hourly to avoid adding parent and descendant rollups.
The agent boundary keeps optional interpretation outside
database transactions. Current limitations appear in the milestone reviews.
