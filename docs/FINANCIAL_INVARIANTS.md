# UsageGate — Financial Invariants & Consistency Guarantees

Status: **DRAFT rev 2 for review** · 2026-12-20
Rev 2 changes:
- one money unit end to end (nano-USD), with a rounding drift analysis;
- a lease state machine;
- release proofs restricted to evidence;
- strict-budget bound requirements;
- the enforcement theorem moved to FAILURE_SEMANTICS §4 with per-policy bounds.

Every invariant has an ID. Tests reference IDs, and CI fails if an ID has no test. **Structural** = holds by construction under all failures in the failure model. **Conditional** = holds under the listed assumptions.

---

## 1. Money and precision

### 1.1 Representation

| ID | Invariant | Kind |
|---|---|---|
| **M1** | No floating point in any cost computation, storage, comparison, or transport. Python uses `int` and `fractions.Fraction`; `decimal.Decimal` is used only to parse provider decimal strings, with an exact context. A lint rule rejects `float` in the `money`, `pricing`, `ledger`, and `admission` modules. | Structural |
| **M2** | **One unit everywhere: nano-USD (10⁻⁹ USD) in `bigint`.** Counters, holds, leases, settlements, postings, adjustments, and API payloads all use it. There is no second enforcement unit; the rev-1 micro-USD Redis unit is gone with Redis. | Structural |
| **M3** | Capacity: `bigint` max ≈ 9.22 × 10¹⁸ nano ≈ $9.22 × 10⁹. Per-node limits are capped at $10⁹. SQL aggregates use `sum(bigint)`, which returns `numeric`, so totals cannot overflow. | Structural |
| **M4** | Prices are exact decimals per unit block (`numeric`, e.g. 37,500,000 nano per 10⁶ tokens). Fractional nano per block is allowed. | Structural |

### 1.2 Rounding points (the complete list)

There are exactly five places where a value is rounded. Everything else is integer addition or subtraction of stored values.

| # | Where | Rule | Why |
|---|---|---|---|
| R-a | **Bound → hold** | `ceil` to nano of the exact rational upper bound | Holds must never under-reserve |
| R-b | **Settlement** (exact or lower-bound usage → charge) | Line items are summed **exactly**, then rounded **once per settlement** with ROUND_HALF_EVEN. The exact pre-rounding value is stored. | Unbiased; reproducible |
| R-c | **Provider amount → nano** (reconciliation input) | Exact if the provider decimal has ≤ 9 fractional USD digits; otherwise ROUND_HALF_EVEN with the residue stored on the cost line | Provider precision varies |
| R-d | **Display** | Presentation only, never stored | — |
| R-e | **Policy settlement of an uncertain charge** | No rounding: settles at the stored integer hold (or a stored estimator output that is already an integer) | — |

Not rounded: releases subtract the **stored** hold integer, never a recomputed one. Lease grants, returns, refills, and compaction move stored integers. Reversals negate stored integers. Adjustments are differences of stored integers. Rollups are integer sums.

### 1.3 Drift analysis

| ID | Quantity | Bound | Kind |
|---|---|---|---|
| **M5** | Counters vs. sources: `held`, `uncertain`, `spent` per (node, window) vs. Σ of the stored integers in reservations, leases, and postings | **Exactly 0.** They are updated with the same integers in the same transaction; the counter audit verifies it. | Structural |
| **M6** | Hold lifecycle residue: Σ(hold increments) − Σ(hold decrements) over all closed reservations | **Exactly 0**: increments and decrements use the same stored integer | Structural |
| **M7** | Ledger vs. exact rational truth, over N settlements | `|Σ rounded − Σ exact| ≤ N × 0.5 nano` worst case. Expected ≈ 0, since half-even is unbiased when residues are spread evenly. 10⁹ settlements → ≤ $0.50 worst case. Measured in benchmark B8. | Structural (bound) |
| **M8** | Reproducibility: re-pricing stored raw usage with the stored rule IDs and catalog version reproduces the stored exact and rounded amounts bit for bit | Exact | Structural |
| **M9** | Hierarchy: an ancestor's spend = Σ descendants' postings (rollup), with no separate rounding | Exact | Structural |

**Alternative considered: carry-forward rounding** (per-account running exact total; each posting = round(cumulative) − previously posted). It bounds total drift to 0.5 nano regardless of N. It was rejected because it needs serialized per-account state, which is a hot row on every settlement, to remove at most $0.50 per billion calls.

### 1.4 Refunds, credits, adjustments, corrections

- **Provider refunds and credits** are aggregate evidence (E3). They post as negative **unattributed adjustments** at the scope level and are never allocated to requests or customers (ARCHITECTURE §8.2).
- **Price corrections** produce reversal of the original journal + re-post at the corrected price. Both reference `correction_of`. Rounding R-b is applied to the re-post. The difference is visible as two entries.
- **Late truth after a provisional entry**: reversal of the provisional entry + exact settlement, linked (R9).
- **Write-offs**: transfer from `uncertain` to `writeoff` with justification. The amount is the stored integer.

## 1A. Usage, bounds and upstream pricing (M2)

| ID | Invariant | Kind |
|---|---|---|
| **U1** | Normalized usage is a set of **exclusive** leaf dimensions: for every provider payload, the leaves sum exactly to the provider's reported totals (no cached, reasoning, tool or modality token is counted twice). Contradictory nested counters raise `InconsistentUsageError`; they are never clamped. | Structural |
| **U2** | Unknown usage is never zero: only a `COMPLETE` usage record yields billable usage. `PARTIAL` records expose provider-reported lower bounds separately; `MISSING` records carry no quantities; client estimates are never billable. Absent optional sub-counters are recorded as explicit notes. | Structural |
| **U3** | Cumulative streaming counters (Anthropic `message_delta`, Gemini `usage_metadata`, OpenAI usage chunks) *replace* earlier values and are never added. Duplicated or replayed events cannot change the outcome. | Structural |
| **U4** | No silent attribute fallback: a price-relevant attribute (executed service tier, speed, region, batch, ...) is priced only by a rule or multiplier of the owning catalog layer that names it, or ignored only if the provider documents it as price-neutral for that model and dimension. Unknown, unsupported or unpriced values, and executed values that are neither reported nor uniquely implied by the request, raise `MissingPriceError` with structured reasons; bounds enumerate every documented execution outcome and are `PARTIAL` when any is unpriced. | Structural (registry evidence) |
| **B1** | Bound dominance: for every request whose quote is `VERIFIED`, any usage within the documented profile assumptions (input ≤ bytes + framing, output ≤ cap × n, the request's possible dimensions and attribute sets) costs **at most** the quote's exact bound, and the hold is its ceiling (R-a). | Conditional (profile assumptions) |
| **B2** | Strict quotes are only produced with complete coverage: every aspect backed by an unexpired `VERIFIED` profile (documentation **and** controlled-experiment evidence) and every price provider-verified or an organization override. Anything else raises `UnboundedRequestError`. Request parameters are never modified. | Structural |
| **P1** | Upstream import is exact and deterministic: numbers are parsed as decimals (never binary floats), imported prices equal the upstream decimal values exactly, and importing the same pinned revision twice yields the same catalog fingerprint. | Structural |
| **P2** | Upstream fidelity: for every imported model and supported dimension, the catalog prices usage exactly as the upstream dataset's own documented algorithm does (tiers, variants, fallback to the nearest priced ancestor); every untranslatable rule is reported, never approximated. | Structural (differential-tested) |

## 2. Reservation state machine

### 2.1 States

| State | Meaning | Counted as |
|---|---|---|
| `HELD` | Admitted; attempts may be in flight; lease deadline active | `held` (hold) |
| `DENIED` | Not admitted; terminal; no dispatch allowed | — |
| `SETTLED_EXACT` | All attempts' outcomes known with provider-reported usage (E1) or proven non-dispatch / registry-verified non-billable; terminal | `spent` (charge) |
| `PARTIAL` | Provider-reported lower bound known; rest unknown | `spent` (lower bound) + `uncertain` (hold − lower bound, floor 0) |
| `RELEASED` | Proven non-billable (§2.4); terminal | — |
| `UNCERTAIN` | Deadline passed without outcome, or an attempt outcome is uncertain | `uncertain` (hold) |
| `PROVISIONAL` | Unresolved after `uncertain_settle_after` (D11). Posted as a **provisional accounting entry** at the stored hold, distinct from confirmed charges. **Not terminal**: fully reversible. | `spent` (provisional, reported separately) |
| `SETTLED_RESOLVED` | Uncertain or provisional amount resolved by evidence: aggregate zero case, or operator write-off; terminal (reopenable only by late E1 evidence, as a correction) | `spent` (resolved amount) |

### 2.2 Transitions

| From | Event | To | Guard |
|---|---|---|---|
| — | admit | HELD | all chain nodes (or leases) have capacity; idempotency key unused or same fingerprint |
| — | admit | DENIED | some node lacks capacity |
| — | settlement for unknown reservation | SETTLED_EXACT (`orphan`) | always accepted (async-failover loss, `fail_open`) |
| HELD | extend | HELD | deadline not passed |
| HELD | top-up admit (same `logical_call_id`) | HELD (bound += top-up) | capacity |
| HELD | settle(all outcomes exact) | SETTLED_EXACT | — |
| HELD | settle(some lower bound / uncertain attempt) | PARTIAL or UNCERTAIN | — |
| HELD | release(proof) | RELEASED | proof ∈ §2.4 |
| HELD | deadline passed | UNCERTAIN | **never** RELEASED |
| UNCERTAIN, PARTIAL | late E1 settlement | SETTLED_EXACT | — |
| UNCERTAIN | release(proof from intact spool) | RELEASED | §2.4 proof type `no_dispatch_intent` |
| UNCERTAIN, PARTIAL | `uncertain_settle_after` elapsed | PROVISIONAL | posts a provisional entry (evidence class `provisional_policy`) |
| UNCERTAIN, PARTIAL, PROVISIONAL | resolve(evidence) | SETTLED_RESOLVED | evidence ∈ {`aggregate_zero_case`, `operator_writeoff`+justification}; for PROVISIONAL, the provisional entry is reversed first |
| PROVISIONAL | late E1 settlement | SETTLED_EXACT | reversal of the provisional entry + exact entry, linked |
| SETTLED_RESOLVED | late E1 settlement | SETTLED_EXACT (+ correction journal) | — |
| terminal | same op, same fingerprint | unchanged | idempotent replay |
| terminal | different op/fingerprint | unchanged | `IDEMPOTENCY_CONFLICT` anomaly |

### 2.3 Invariants

| ID | Invariant | Kind |
|---|---|---|
| **R1** | Only the transitions above. Every transition is appended to `reservation_transitions`. | Structural |
| **R2** | A deadline or lease expiry **never** releases capacity. It moves capacity to `uncertain`. | Structural |
| **R3** | Settlement is never refused for budget reasons. Settlement above the hold is recorded as overdraft and alerted. | Structural |
| **R4** | Capacity reaches zero only with evidence: a release proof (§2.4), the aggregate zero case (ARCHITECTURE §8.3), or an audited write-off. A policy timeout never zeroes; it produces a provisional entry at the hold amount. | Structural |
| **R9** | Provisional entries are always distinguishable from confirmed provider charges (separate account and evidence class), and every provisional entry is reversible by a linked reversal. No report or API sums them into confirmed spend. | Structural |
| **R5** | Counters equal Σ source integers (M5), checked in the same transaction and by the audit job. | Structural |
| **R6** | Transitions are monotone. Out-of-order or duplicate facts cannot regress state. | Structural |
| **R7** | One reservation (plus its top-ups) covers every attempt of a logical call. Every attempt has an intent (O2) before dispatch. The charge is the sum over billable attempts. | Structural |
| **R8** | Certain charges come only from provider-reported usage (E1). Client-side estimates never become certain charges; they may only bound holds or populate `estimated` fields. | Structural |

### 2.4 Release proofs (closed list)

| Proof | Evidence required |
|---|---|
| `not_dispatched` | Exception raised before a connection was established (connect error/timeout, pool timeout, DNS, local validation), recorded at O5 |
| `no_dispatch_intent` | Intact adopted spool for the instance contains no O2 intent for the reservation (FAILURE_SEMANTICS §2.3) |
| `abandoned_before_dispatch` | O5-equivalent `reservation_abandoned` fact fsync'd by the SDK before it returned control without dispatching |
| `registry_non_billable` | Complete provider response whose (provider, endpoint, status, error type) is in the **verified non-billable registry**. Each entry cites E4 controlled-experiment evidence and a date. Entries expire after 180 days unless re-verified by the live contract job. |

Opt-in only (`trust_batch_results`, ADR-0025, decision open): a provider's result that a batch request ended without a charge, recorded as `not_dispatched` with an `error_class` starting with `batch:`.

Never proofs: timeouts after connect, resets, 5xx, 408, 409, cancelled or cut streams, crashes after O2, any 4xx/429 not in the registry.

## 3. Lease state machines

**Escrow lease (server-held, per counter and worker; implemented in M4, ADR-0019):**

| From | Event | To | Capacity effect |
|---|---|---|---|
| — | grant (counter lock, `K − m ≥ exact_threshold`) | ACTIVE | `K −= m`, `free += m` |
| ACTIVE | consume (lease lock only) | ACTIVE | `free −= b`, `reserved += b` |
| ACTIVE | refill (lease lock, then counter lock) | ACTIVE | `K −= m`, `free += m` |
| ACTIVE | return: idle reclaim, shutdown, near-limit recall, escrow off, suspension, limit reduction | DRAINING (reserved > 0) or CLOSED | `free → K` |
| ACTIVE, DRAINING | admitted reservation expires (sweeper) | same; DRAINING → CLOSED when empty | `reserved −= h`, `uncertain += h` (never `K`) |
| CLOSED | — | terminal | `amount = 0`; never reopened |

`free > 0` only in ACTIVE. Every reservation admitted through a lease stays an individual HELD row; closing a lease never touches it. Settlement debits (`reserved → consumed`) and compaction (`consumed → spent`) are part of the settlement path (M5).

### 3.1 Escrow accounting equations

For one counter `c = (node, scope, window)` with limit `L`, spent `S`, uncertain `U` and held `H`:

```
H = D + E                       D = direct holds (HELD reservations, non-lease part)
E = Σ_{l ∈ open leases of c} amount_l          (budget_counters.escrow_nano)
amount_l = free_l + reserved_l + consumed_l    (LS1)
K = L − S − U − H               unallocated central capacity
X = S + U + D + Σ_l (reserved_l + consumed_l)  committed exposure
T = L − X = K + Σ_l free_l      true headroom
```

Every nano-USD of `L` is in exactly one of `S, U, D, reserved, consumed, free, K`. The only moves are: grant/refill `K → free`; consume `free → reserved`; direct hold or top-up `K → D`; return `free → K`; expiry `reserved → U` and `D → U`; a limit change adds `ΔL` to `K` (a reduction may make `K` negative; then no grant and no admission succeeds). No move increases `X` except an admission or top-up whose own check passed, so escrow cannot create spending capacity.

| ID | Invariant | Kind |
|---|---|---|
| **EL1** | Escrow conservation: per counter `H = D + E` and `E = Σ amount` of its non-CLOSED leases; per lease `reserved = Σ lease_nano` of the HELD reservations admitted through it; `U = Σ` of its UNCERTAIN holds. Verified by `ug_escrow_audit` after every model step and concurrency test. | Structural |
| **EL2** | Lease conservation: `granted = amount + returned + expired` (database CHECK), cumulative amounts never decrease (trigger), and grant/refill events sum to `granted` (append-only `escrow_lease_events`). | Structural |
| **EL3** | No capacity creation: a grant or refill of `m` happens only under the counter lock and only if `K − m ≥ exact_threshold ≥ 0`. Below that, the counter enters near-limit mode and admissions decide exactly on the counter. | Structural |
| **EL4** | Only free capacity is ever returned. Reclaim, shutdown release, near-limit recall and configuration drains move `free → K`; reserved capacity leaves a lease only through its reservations (expiry → `U` in M4). Time never returns reserved capacity (R2 for leases). | Structural |
| **EL5** | Fencing: free capacity is consumed only under the lease row lock while the lease is ACTIVE; every close sets `free = 0` under the same lock, and the database refuses reopening, re-owning or deleting a lease. A stale or reclaimed holder cannot consume. | Structural |
| **EL6** | An admission covered by its worker's lease neither locks nor updates the escrowed counter row (measured: row `xmin`/`xmax` unchanged; benchmark counter-lock counts). | Structural (verified experimentally) |
| **EL7** | Decision exactness: a DENIED decision on a counter with outstanding escrow is returned only when the true headroom `T` at the decision (counter locked, every idle lease recalled) is below the bound. Free capacity in a lease another transaction is using causes a retryable contention error, never a denial. Sequential escrow decisions equal direct-admission decisions. | Structural |
| **EL8** | Escrow is off by default (D4): new nodes are `off`, `auto` is not representable, `on` requires explicit grant, threshold and idle time, and a worker without a holder identity never uses leases. | Structural |
| **EL9** | Configuration safety: disabling escrow, suspending a node or lowering its limit returns every open-window lease's free capacity in the same transaction that changes the counter's configuration, so no lease can spend capacity granted under the old configuration. | Structural |
| **EL10** | Configuration serialization: a counter row created concurrently with a configuration change carries the configuration version current when the creating transaction commits (node-row share handshake, ADR-0019). | Structural |

**Client lease (process-held, per chain; implemented in M8, ADR-0023):**

Stored as a reservation: ACTIVE and RETURNING are `HELD` (RETURNING once `final_seq` is set), RECLAIMED is `UNCERTAIN`, CLOSED is terminal.

| From | Event | To | Capacity effect |
|---|---|---|---|
| — | grant | ACTIVE | `held += amount` on every chain node |
| ACTIVE | renew | ACTIVE | — |
| ACTIVE | return(used_by_seq) | RETURNING | none until facts ≤ seq ingested |
| RETURNING | facts ingested | CLOSED | consumed → `spent` (via postings); free → released |
| ACTIVE | silent past ttl + grace | RECLAIMED | unreported capacity → `uncertain` |
| RECLAIMED | holder facts arrive | RECLAIMED/CLOSED | uncertain → `spent` / released per facts |
| RECLAIMED | `uncertain_settle_after` | CLOSED | provisional entry for the unreported remainder (D11); reversible |

| ID | Invariant | Kind |
|---|---|---|
| **LS1** | For every lease: `hold = amount − Σ covered debits ≥ 0` (the hold is `uncertain` after reclaim). Each debited call is its own reservation; any part of its bound the lease does not cover, and any duplicate, foreign or unknown debit, is counted in addition, flagged and alerted. | Structural |
| **LS2** | Σ outstanding client-lease amounts on a node ≤ `max_percent × (limit − spent − uncertain − direct holds)` at grant time, for every node on the chain. | Structural (grant guard) |
| **LS3** | Reclaim never increases free capacity. A return releases only the remainder, and only after every debit up to its final sequence was posted. | Structural |

## 4. Idempotency

| ID | Invariant | Kind |
|---|---|---|
| **I1** | Admissions are keyed by client-generated `reservation_id` (UUIDv7) + request fingerprint. A replay returns the stored decision; a different fingerprint returns `IDEMPOTENCY_CONFLICT`. Leases are keyed by `lease_id` the same way. | Structural |
| **I2** | `(org_id, event_id)` is unique in `event_inbox`. | Structural |
| **I3** | `(org_id, source_kind, source_id)` is unique in `journal`. | Structural |
| **I4** | Idempotency records are kept forever in Postgres: the reservation, lease and inbox rows themselves or, after archival, their tombstones. | Structural (key, trigger) + tests |
| **I5** | Providers expose no idempotency key for generation requests [A]. The Stainless SDKs generate a `stainless-python-retry-<uuid>` key internally, but the base client sends it only when a subclass sets `_idempotency_header`; neither `openai` 3.74.1 nor `anthropic` 2.23.0 does [S: SDK source; M6: verified on the wire against the fake provider, `test_sdks_send_no_idempotency_key_and_duplicate_billing_is_recorded`]. Provider-side deduplication itself remains unverified (needs E4). **Duplicate billing from retries is therefore recorded, not prevented.** | Environment fact |

## 5. Ledger

| ID | Invariant | Kind |
|---|---|---|
| **L1** | Append-only: no UPDATE/DELETE privileges on ledger tables; trigger guard. | Structural |
| **L2** | Double-entry: Σ legs = 0 per journal (deferred constraint trigger). | Structural |
| **L3** | Each journal entry has exactly one source (event, reconciliation run, operator action, correction) and a reason. | Structural |
| **L4** | Request-level and customer-level postings originate only from E1/E2 evidence. Aggregate evidence posts only to `provider_adjustment` accounts (ARCHITECTURE §8.2). | Structural |
| **L5** | Rollups = Σ postings (audit job). | Conditional (audited) |

## 6. Enforcement guarantee

The theorem, the per-policy overshoot bounds, and the strict-budget conditions are in **FAILURE_SEMANTICS §4**. In short:

- spend ≤ `L + O + D + U`;
- strict budgets force `O = D = U_policy = 0` **under assumptions S1–S7** (FAILURE_SEMANTICS §5.1). Never unconditionally;
- `U_bypass` (calls not using UsageGate) cannot be bounded, only detected.

## 7. Consistency model

| Data | Consistency | Staleness |
|---|---|---|
| Admission decisions | Serializable per chain (ordered row locks or lease-row locks) | — |
| Counters vs. reservations/leases/postings | Transactionally equal (M5) | — |
| Settled spend | Lags admission by spool ship + poster time; holds cover the gap conservatively | Target p99 ≤ 10 s (acceptance criterion B3) |
| Budget configuration | Limit changes are effective for the next admission transaction (config read inside it) | 0 |
| Prices of an online admission or a settlement | One revision: it is checked again in the transaction that stores the result | 0 |
| Rates for offline admission | A snapshot with the id of its prices | Until the rates expire; the server settles with its own prices |
| Reconciliation | Eventual | Provider data latency + settle lag |
