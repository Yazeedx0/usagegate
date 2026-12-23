# UsageGate — Data Model

Status: **DRAFT rev 2 for review** · 2026-12-20
Rev 2 changes:
- Redis structures removed;
- budget counters, escrow and client leases, and attempt intents added as Postgres tables;
- a single money unit (nano-USD);
- explicit RLS and role model;
- reconciliation evidence separation.

Conventions:

- Every tenant table's primary key starts with `org_id`, and every foreign key includes `org_id`.
- RLS is `ENABLE` + `FORCE` on every tenant table, with a policy on `current_setting('usagegate.org_id')::uuid`.
- Money is `bigint` nano-USD (`*_nano`). Exact pre-rounding values are `numeric`.
- IDs are UUIDv7. Timestamps come from server `now()`.

---

## 1. Normalized usage

Unchanged from rev 1 in shape: exclusive buckets, open key set, unknown keys → `unpriced`.
Added: `evidence_class ∈ {E1_provider, E2_client_estimate}` per bucket. Only E1 buckets produce certain charges (R8).

Implemented in M2 as `usagegate_core.usage.UsageRecord` (see PROVIDERS.md §1):
`confirmed` (E1, final), `lower_bounds` (E1, may still grow), `estimated` (E2), `unknown`
(dimensions with possibly unreported usage), and `status ∈ {complete, partial, missing}`.
Leaf dimension names are the registry in `usagegate_core.usage.DIMENSIONS` (e.g. `input.text`,
`input.cache_read.text`, `input.cache_write_5m.text`, `output.reasoning`, `tool.web_search.calls`).
Only `complete` records produce `BillableUsage`; the rest become uncertain charges (M5).

## 2. Postgres schema (logical)

### 2.1 Tenancy, credentials, roles

```sql
orgs(org_id PK, name, created_at, admission_paused bool DEFAULT false, settings jsonb)

api_credentials(org_id, key_id, verifier bytea,          -- HMAC-SHA256(pepper, secret)
                scopes text[],                          -- admit | ingest | read | admin
                node_subtree uuid NULL,                 -- optional budget-subtree restriction
                expires_at NULL, revoked_at NULL, created_at, created_by,
                PK(org_id, key_id), UNIQUE(key_id))     -- key_id lookup happens before org context exists (see §3)
```

**Database roles:**

- `usagegate_owner`: owns tables, migrations only.
- `usagegate_app`: API and workers; NOBYPASSRLS; not owner.
- `usagegate_maint`: partition/catalog maintenance; no tenant-table grants except audited SECURITY DEFINER functions.

### 2.2 Budget configuration (SCD2-versioned)

```sql
budget_nodes(org_id, node_id, version, parent_id NULL, name, selector jsonb, is_template bool,
             limit_nano bigint CHECK (limit_nano BETWEEN 0 AND 1e18),     -- ≤ $1e9
             window_kind, window_tz, window_seconds NULL, window_anchor NULL,
             strict bool, failure_policy text CHECK (failure_policy IN ('fail_closed','client_lease','fail_open')),
             fail_open_acknowledged bool,                                  -- required for fail_open
             escrow text CHECK (escrow IN ('off','on','auto')),
             client_lease_amount_nano bigint NULL, client_lease_ttl_seconds int NULL,
             client_lease_max_percent int NULL,                            -- LS2 share of the headroom
             lock_rank bigint,                                             -- global lock order for chains
             alert_thresholds jsonb, valid_from, valid_to NULL,
             PK(org_id, node_id, version))
```

### 2.3 Enforcement state

```sql
budget_counters(org_id, node_id, window_id text, limit_nano bigint,        -- limit copied at row creation; config changes update it
                held_nano bigint, uncertain_nano bigint, spent_nano bigint,
                CHECK (held_nano >= 0 AND uncertain_nano >= 0),
                PK(org_id, node_id, window_id))
  -- hot rows: org roots and shared ancestors. Relieved by escrow_leases.
  -- fillfactor < 100 to enable HOT updates [A: tune in M3].

reservations(org_id, reservation_id, logical_call_id, fingerprint bytea,
             state text, bound_nano bigint, hold_nano bigint,              -- hold = Σ bounds incl. top-ups
             charged_nano bigint NULL, uncertain_nano bigint DEFAULT 0,
             chain jsonb,                                                  -- [(node_id, window_id, via_lease_id NULL)]
             bound_quality text,                                           -- verified | provisional
             attribution jsonb, provider, api, model_requested,
             config_version bigint, durability_mode text, durability_assumptions text[],  -- M7: set by trigger from ug_durability()
             deadline timestamptz, created_at, terminal_at NULL,
             flags text[],                                                 -- orphan, overdraft, conflict, unenforced, failover_loss
             PK(org_id, reservation_id))
  PARTITION BY RANGE (created_at)

reservation_transitions(org_id, reservation_id, seq, from_state, to_state, cause_kind, cause_id, at, detail jsonb,
                        PK(org_id, reservation_id, seq))                   -- append-only (R1)

attempts(org_id, reservation_id, attempt_no, intent_id uuid, started_at, finished_at NULL,
         outcome text,      -- not_dispatched | exact | lower_bound | uncertain | rejected_unbilled
         http_status NULL, provider_request_id NULL, error_class NULL,
         usage jsonb NULL, proof jsonb NULL,
         PK(org_id, reservation_id, attempt_no))

-- Implemented in M4 (migration 0002, ADR-0019). The lease amount is part of the counter's held_nano;
-- budget_counters gains escrow_nano (Σ open lease amounts), escrow_exact (near-limit mode), the
-- node's escrow parameters, suspended and config_version (copied configuration, EL10).
escrow_leases(org_id, lease_id, node_id, scope_key, window_id,
              holder text,                                                 -- "<api worker>/<slot>"; immutable (trigger)
              state text,                                                  -- ACTIVE | DRAINING | CLOSED; never reopens
              amount_nano, free_nano, reserved_nano, consumed_nano,        -- LS1: amount = free + reserved + consumed
              granted_nano, returned_nano, expired_nano,                   -- EL2: granted = amount + returned + expired
              idle_seconds, refills, admissions, event_seq,
              granted_at, last_used_at, expires_at NULL, closed_at NULL, close_reason NULL,
              PK(org_id, lease_id), FK(org_id, node_id, scope_key, window_id) → budget_counters)
  UNIQUE (org_id, node_id, scope_key, window_id, holder) WHERE state = 'ACTIVE'
escrow_lease_events(org_id, lease_id, seq, kind, amount_nano, at, detail,  -- grant | refill | return | expire
                    PK(org_id, lease_id, seq))                             -- append-only (trigger)
-- reservations.chain elements carry {lease_id, lease_nano} when that key's hold came from a lease.

-- Implemented in M8 (migration 0020, ADR-0023). Capacity and state live in the reservation row with the
-- same id (kind = 'client_lease'): HELD = active or returning, UNCERTAIN = reclaimed, terminal = closed.
client_leases(org_id, lease_id, holder_instance_id, verifier bytea,         -- SHA-256(SHA-256(secret))
              amount_nano, ttl_seconds, strict, selector_keys text[],
              granted_at, renewed_at, renewals, expires_at,
              final_seq bigint NULL, returned_at NULL,                      -- set by the return fact
              PK(org_id, lease_id), FK(org_id, lease_id) → reservations)
-- A debited call is a reservation with client_lease_id, client_lease_seq and the part of its hold that
-- came out of the lease; client_lease_seq is NULL when the debit was not accepted against the lease.

-- Implemented by migration 0025. reservations.bound_basis is NULL when the client sent the bound; otherwise
-- {measurement, envelope_id, prices} (a batch: measurements, envelope_ids): what the server computed it from.
cost_envelopes(org_id, envelope_id text,         -- SHA-256 of the content
               envelope jsonb,                   -- integer rates of one class of request, with catalog fingerprints
               created_at, PK(org_id, envelope_id))   -- append-only (trigger)

uncertain_charges(org_id, reservation_id NULL, lease_id NULL, opened_at, amount_nano, reason,
                  resolved_at NULL, resolution NULL,   -- late_evidence | release_proof | aggregate_zero_case | policy_timeout | writeoff
                  resolved_amount_nano NULL, evidence_ref NULL, resolver NULL, justification NULL,
                  PK(org_id, uncertain_id))

spool_instances(org_id, instance_id, host_hint, first_seen, last_seen, max_acked_seq, adopted_by NULL)   -- intact-spool check
spool_gaps(org_id, instance_id, after_seq, before_seq, cause, last_heard, detected_at)   -- acknowledged facts lost by a failover or restore; append-only
```

### 2.4 Price catalog and bound registry

```sql
price_catalogs, price_rules        -- domain model implemented in M1; see docs/PRICING.md. Snapshots are stored
                                   -- immutably in the usagegate.price-catalog/1 format with their fingerprint (M9)

bound_profiles(profile_id, provider, api, model_pattern, dimension, method jsonb,
               status text,          -- VERIFIED | PROVISIONAL
               doc_refs text[], experiment_ids text[], verified_at, expires_at,
               PK(profile_id))

non_billable_registry(provider, api, http_status, error_type, status, experiment_ids text[], verified_at, expires_at,
                      PK(provider, api, http_status, error_type))
verification_experiments(experiment_id, provider, account_scope, design jsonb, started_at, evidence jsonb, conclusion)  -- E4
```

### 2.5 Ingestion

```sql
event_inbox(org_id, event_id, received_at, instance_id, local_seq bigint, reservation_id NULL, lease_id NULL,
            kind, sequence, payload jsonb, posted_at NULL, quarantined_reason NULL,
            PK(org_id, event_id))  PARTITION BY RANGE (received_at)
```

### 2.6 Ledger (double-entry, append-only)

```sql
ledger_accounts(org_id, account_id, kind, ref jsonb, PK(org_id, account_id))
  -- kinds: budget_spend(node) | uncertain(node) | provider_payable(account) | provider_adjustment(account, scope, period, line_item)
  --        | unpriced_suspense | writeoff | provisional_charge(node)   -- D11: never merged with budget_spend in reports

journal(org_id, journal_id, posted_at, effective_at, source_kind, source_id, reason, evidence_class,  -- E1 | E2 | E3 | provisional_policy | operator
        correction_of NULL, PK(org_id, journal_id, effective_at), UNIQUE(org_id, source_kind, source_id, effective_at))
  PARTITION BY RANGE (effective_at)

postings(org_id, journal_id, leg, account_id, amount_nano bigint, effective_at,
         reservation_id NULL, attempt_no NULL, usage jsonb NULL, price_catalog_id NULL, price_rule_ids text[] NULL,
         exact_amount numeric NULL, attribution jsonb NULL,
         PK(org_id, journal_id, leg, effective_at))  PARTITION BY RANGE (effective_at)
-- constraint trigger: Σ amount_nano per journal = 0 (L2); UPDATE/DELETE revoked + trigger (L1)
-- CHECK via trigger: postings with evidence_class E3 may only target provider_adjustment accounts (L4)
```

Uniqueness on partitioned tables must include the partition key, so `effective_at` appears in the keys. The idempotency guarantee relies on `effective_at` being a deterministic function of the source (the reservation's admission time), so a replay always maps to the same partition [A: verify the constraint design in M5].

### 2.7 Rollups, reconciliation, operations

```sql
spend_hourly / spend_daily(org_id, bucket, node_id, provider, model, attribution_hash,
                           certain_nano, uncertain_open_nano, uncertain_policy_settled_nano, calls, ...)
-- unattributed adjustments are reported in a separate rollup, never merged into per-node/customer rows (L4)

provider_accounts, provider_cost_lines, reconciliation_runs     -- as rev 1, plus:
reconciliation_scopes(org_id, run_id, scope_key, provider_total_nano, certain_nano, uncertain_open_nano,
                      delta_nano, epsilon_nano, zero_case bool, outcome)

jobs(...)  -- SKIP LOCKED queue
alert_outbox(org_id, alert_id, dedup_key UNIQUE, payload, next_attempt_at, attempts, delivered_at NULL)
audit_log(org_id, audit_id, actor, action, target, before, after, at)            -- append-only
dashboard_users(org_id, user_id, email, scrypt_hash bytea, scrypt_params jsonb, role, disabled_at NULL, PK(org_id, user_id))
dashboard_sessions(session_hash bytea PK, org_id, user_id, created_at, last_seen_at, idle_expires_at,
                   absolute_expires_at, csrf_secret bytea, revoked_at NULL)              -- D13; only SHA-256 of the session ID stored
db_topology_events(event_id, at, system_identifier, timeline_id, durability_mode, detail,
                   UNIQUE(system_identifier, timeline_id))             -- M7: append-only; written only by ug_record_topology
durability_attestations(attestation_id, assumption, attested bool, evidence, actor, at)
  -- M7: append-only, owner-only (ug_attest); newest row per assumption decides.
  -- assumption ∈ S2, S3, single_node, managed_zero_loss (ADR-0020)
```

## 3. Credential lookup before org context

API-key verification happens before the org is known. Credential lookup therefore uses a `SECURITY DEFINER` function, `auth_lookup(key_id) → (org_id, verifier, scopes, subtree, expiry, revoked)`, owned by `usagegate_owner`. It is the only cross-org read path. It returns no other data, and only `usagegate_app` may execute it. Everything after authentication runs inside an org-scoped transaction.

## 4. Event (fact) schema v1

Envelope as in rev 1, plus `instance_id` and `local_seq` (gap-free per instance, used for the intact-spool check).

Kinds: `reservation_admitted`, `reservation_denied`, `reservation_abandoned`, `attempt_intent`, `attempt_finished`, `reservation_settled`, `lease_debit`, `lease_returned`, `unenforced_call`, `process_started`, `spool_adopted`, `heartbeat`.

## 5. Retention

Nothing is archived until an operator enables retention for an organization
(ADR-0024). The limits below are the defaults once enabled.

| Data | Retention |
|---|---|
| Ledger (`journal`, `postings`) | Forever, never archived |
| `event_inbox` | Archived 90 days after posting, when its request is finished; `inbox_tombstones` keep the identity forever |
| `reservations`, `attempts`, topups, transitions, `client_leases`, `client_evidence` | Archived together after 400 days, when finished; `request_tombstones` keep the identity and decision forever |
| `request_archive` (monthly partitions, `jsonb` with SHA-256) | Forever, unless `archive_days` is set |
| `archived_spend` | Forever: the archived share of each budget window and hour, part of the balance audit |
| Rollups | Forever |
| verification_experiments | Forever (they back the registry) |
