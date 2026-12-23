import re
from pathlib import Path

from alembic import op

# M4 — server-side escrow leases (ARCHITECTURE §4.3, ADR-0019).
#
# Accounting (FINANCIAL_INVARIANTS §3.1). Per counter c = (node, scope, window):
#   held = D + escrow       D = direct holds of HELD reservations, escrow = Σ amount of its
#                           non-CLOSED leases (budget_counters.escrow_nano)
#   K    = limit - spent - uncertain - held          unallocated central capacity
# Per lease l:  amount = free + reserved + consumed  (LS1)
#               granted = amount + returned + expired (cumulative, EL2)
# Every nano of a limit is in exactly one of spent, uncertain, D, reserved, consumed, free, K.
# Moves: grant/refill K->free (counter lock, requires K - m >= exact threshold);
#        consume free->reserved (lease lock only; the counter row is not touched);
#        return/close free->K (lease lock then counter lock);
#        expiry reserved->uncertain (never back to K: R2).
#
# Lock order (deadlock freedom, ADR-0019): reservation rows, then budget_nodes rows (only when
# this transaction created a counter, or a configuration change), then per chain key ascending
# by (node_id, scope_key, window_id): that key's lease rows by lease_id, then its counter row.
# A transaction that holds a counter row never waits for a lease row of the same key: a new
# lease is inserted (invisible to others) and an insert conflict falls back to a direct hold.
#
# Every counter access is a primary-key point lookup. This also removes the M3 org-wide join
# whose cached generic plan degraded to an organization-only scan (docs/benchmarks/M3_ADMISSION.md).
#
# New SQLSTATE: UGPAU organization admission paused.

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UPGRADE = r"""
-- ---------------------------------------------------------------- configuration columns
ALTER TABLE orgs ADD COLUMN admission_paused boolean NOT NULL DEFAULT false;

-- 'auto' is deliberately not representable: it needs gate G2 evidence first (D4).
ALTER TABLE budget_nodes
    ADD COLUMN escrow text NOT NULL DEFAULT 'off' CHECK (escrow IN ('off', 'on')),
    ADD COLUMN escrow_grant_nano bigint NULL
        CHECK (escrow_grant_nano BETWEEN 1 AND 1000000000000000000),
    ADD COLUMN escrow_exact_threshold_nano bigint NULL
        CHECK (escrow_exact_threshold_nano BETWEEN 0 AND 1000000000000000000),
    ADD COLUMN escrow_idle_seconds integer NULL CHECK (escrow_idle_seconds BETWEEN 1 AND 3600),
    ADD COLUMN suspended boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT budget_nodes_escrow_parameters CHECK (
        (escrow = 'on') = (escrow_grant_nano IS NOT NULL AND escrow_exact_threshold_nano IS NOT NULL
                           AND escrow_idle_seconds IS NOT NULL));

-- The counter row carries the authoritative copy of the node configuration for its window,
-- read under the counter lock. config_version detects a copy taken from an older version.
ALTER TABLE budget_counters
    ADD COLUMN config_version integer NOT NULL DEFAULT 1,
    ADD COLUMN suspended boolean NOT NULL DEFAULT false,
    ADD COLUMN escrow_on boolean NOT NULL DEFAULT false,
    ADD COLUMN escrow_grant_nano bigint NULL,
    ADD COLUMN escrow_exact_threshold_nano bigint NULL,
    ADD COLUMN escrow_idle_seconds integer NULL,
    ADD COLUMN escrow_exact boolean NOT NULL DEFAULT false,
    ADD COLUMN escrow_nano bigint NOT NULL DEFAULT 0,
    ADD CONSTRAINT budget_counters_escrow_within_held CHECK (escrow_nano BETWEEN 0 AND held_nano),
    ADD CONSTRAINT budget_counters_escrow_parameters CHECK (
        escrow_on = (escrow_grant_nano IS NOT NULL AND escrow_exact_threshold_nano IS NOT NULL
                     AND escrow_idle_seconds IS NOT NULL));

ALTER TABLE reservation_topups ADD COLUMN denied_reason text NULL;

-- ---------------------------------------------------------------- escrow leases
CREATE TABLE escrow_leases (
    org_id          uuid NOT NULL,
    lease_id        uuid NOT NULL,
    node_id         uuid NOT NULL,
    scope_key       text NOT NULL,
    window_id       text NOT NULL,
    holder          text NOT NULL CHECK (length(holder) BETWEEN 1 AND 128),
    state           text NOT NULL CHECK (state IN ('ACTIVE', 'DRAINING', 'CLOSED')),
    amount_nano     bigint NOT NULL CHECK (amount_nano BETWEEN 0 AND 1000000000000000000),
    free_nano       bigint NOT NULL CHECK (free_nano >= 0),
    reserved_nano   bigint NOT NULL CHECK (reserved_nano >= 0),
    -- Settlement debits (reserved -> consumed) and compaction arrive with the poster (M5).
    consumed_nano   bigint NOT NULL DEFAULT 0 CHECK (consumed_nano >= 0),
    granted_nano    bigint NOT NULL CHECK (granted_nano >= 0),
    returned_nano   bigint NOT NULL DEFAULT 0 CHECK (returned_nano >= 0),
    expired_nano    bigint NOT NULL DEFAULT 0 CHECK (expired_nano >= 0),
    idle_seconds    integer NOT NULL CHECK (idle_seconds BETWEEN 1 AND 3600),
    refills         integer NOT NULL DEFAULT 0 CHECK (refills >= 0),
    admissions      bigint NOT NULL DEFAULT 0 CHECK (admissions >= 0),
    event_seq       integer NOT NULL DEFAULT 1 CHECK (event_seq >= 1),
    granted_at      timestamptz NOT NULL,
    last_used_at    timestamptz NOT NULL,
    expires_at      timestamptz NULL,
    closed_at       timestamptz NULL,
    close_reason    text NULL CHECK (close_reason IN ('idle', 'near_limit', 'shutdown',
                                                      'disabled', 'suspended', 'reconfigured')),
    PRIMARY KEY (org_id, lease_id),
    FOREIGN KEY (org_id, node_id, scope_key, window_id)
        REFERENCES budget_counters (org_id, node_id, scope_key, window_id),
    CONSTRAINT escrow_lease_composition                                  -- LS1
        CHECK (amount_nano = free_nano + reserved_nano + consumed_nano),
    CONSTRAINT escrow_lease_conservation                                 -- EL2
        CHECK (granted_nano = amount_nano + returned_nano + expired_nano),
    CONSTRAINT escrow_lease_free_only_when_active CHECK (state = 'ACTIVE' OR free_nano = 0),
    CONSTRAINT escrow_lease_closed_is_empty CHECK (state <> 'CLOSED' OR amount_nano = 0),
    CONSTRAINT escrow_lease_expiry CHECK ((state = 'ACTIVE') = (expires_at IS NOT NULL)),
    CONSTRAINT escrow_lease_reason CHECK ((state = 'ACTIVE') = (close_reason IS NULL)),
    CONSTRAINT escrow_lease_closed_at CHECK ((state = 'CLOSED') = (closed_at IS NOT NULL))
) WITH (fillfactor = 70);
-- One ACTIVE lease per (counter, holder): a holder's admissions always find the same row.
CREATE UNIQUE INDEX escrow_leases_active_holder
    ON escrow_leases (org_id, node_id, scope_key, window_id, holder) WHERE state = 'ACTIVE';
CREATE INDEX escrow_leases_open_by_key
    ON escrow_leases (org_id, node_id, scope_key, window_id, lease_id) WHERE state <> 'CLOSED';
CREATE INDEX escrow_leases_idle ON escrow_leases (org_id, expires_at) WHERE state = 'ACTIVE';
CREATE INDEX escrow_leases_idle_global ON escrow_leases (expires_at) WHERE state = 'ACTIVE';

-- Append-only audit trail of every capacity movement into or out of a lease. Consumption
-- (free -> reserved) is recorded on the reservation instead, to keep it off this table.
CREATE TABLE escrow_lease_events (
    org_id       uuid NOT NULL,
    lease_id     uuid NOT NULL,
    seq          integer NOT NULL CHECK (seq >= 1),
    kind         text NOT NULL CHECK (kind IN ('grant', 'refill', 'return', 'expire')),
    amount_nano  bigint NOT NULL CHECK (amount_nano >= 0),
    at           timestamptz NOT NULL,
    detail       jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (org_id, lease_id, seq),
    FOREIGN KEY (org_id, lease_id) REFERENCES escrow_leases (org_id, lease_id)
);
CREATE TRIGGER escrow_lease_events_append_only
    BEFORE UPDATE OR DELETE ON escrow_lease_events
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER escrow_lease_events_no_truncate
    BEFORE TRUNCATE ON escrow_lease_events
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- Ownership and lifecycle are enforced by the database, not only by the functions: a lease
-- never changes identity or holder, never reopens, and is never deleted (EL5).
CREATE FUNCTION ug_escrow_lease_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'escrow leases are never deleted' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.org_id, NEW.lease_id, NEW.node_id, NEW.scope_key, NEW.window_id, NEW.holder,
        NEW.granted_at)
       IS DISTINCT FROM (OLD.org_id, OLD.lease_id, OLD.node_id, OLD.scope_key, OLD.window_id,
                         OLD.holder, OLD.granted_at) THEN
        RAISE EXCEPTION 'escrow lease identity and ownership are immutable' USING ERRCODE = 'UGSTA';
    END IF;
    IF OLD.state <> NEW.state AND NOT (
        (OLD.state = 'ACTIVE' AND NEW.state IN ('DRAINING', 'CLOSED'))
        OR (OLD.state = 'DRAINING' AND NEW.state = 'CLOSED')) THEN
        RAISE EXCEPTION 'illegal escrow lease transition % -> %', OLD.state, NEW.state
            USING ERRCODE = 'UGSTA';
    END IF;
    IF NEW.granted_nano < OLD.granted_nano OR NEW.returned_nano < OLD.returned_nano
       OR NEW.expired_nano < OLD.expired_nano THEN
        RAISE EXCEPTION 'escrow lease cumulative amounts never decrease' USING ERRCODE = 'UGSTA';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER escrow_leases_guard
    BEFORE UPDATE OR DELETE ON escrow_leases
    FOR EACH ROW EXECUTE FUNCTION ug_escrow_lease_guard();

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['escrow_leases', 'escrow_lease_events']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (org_id = current_setting(''usagegate.org_id'')::uuid) '
            'WITH CHECK (org_id = current_setting(''usagegate.org_id'')::uuid)', t);
    END LOOP;
END $$;
-- The reclaimer's and the shutdown path's org listings run as the owner (ids only).
CREATE POLICY owner_cross_org_read ON escrow_leases FOR SELECT TO usagegate_owner USING (true);

-- ---------------------------------------------------------------- chain resolution
-- Same matching rules as M3; also returns the configuration a new counter row copies.
DROP FUNCTION ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer,
                       uuid);
DROP FUNCTION ug_resolve_chain(uuid, jsonb, timestamptz);
CREATE FUNCTION ug_resolve_chain(p_org uuid, p_tags jsonb, p_at timestamptz)
RETURNS TABLE (node_id uuid, scope_key text, matched boolean, strict boolean, limit_nano bigint,
               window_id text, window_start timestamptz, window_end timestamptz,
               version integer, suspended boolean, escrow boolean, escrow_grant_nano bigint,
               escrow_exact_threshold_nano bigint, escrow_idle_seconds integer)
LANGUAGE sql STABLE AS $$
    WITH RECURSIVE current_nodes AS (
        SELECT * FROM budget_nodes n WHERE n.org_id = p_org AND n.valid_to IS NULL
    ), matched_nodes AS (
        SELECT n.node_id FROM current_nodes n
        WHERE NOT EXISTS (
            SELECT 1 FROM jsonb_each_text(n.selector) s (k, v)
            WHERE NOT (p_tags ? s.k AND (s.v = '*' OR p_tags ->> s.k = s.v)))
    ), walk (node_id, matched) AS (
        SELECT m.node_id, true FROM matched_nodes m
        UNION
        SELECT n.parent_id, false
        FROM walk w JOIN current_nodes n ON n.node_id = w.node_id
        WHERE n.parent_id IS NOT NULL
    )
    SELECT n.node_id,
           CASE
               WHEN EXISTS (SELECT 1 FROM jsonb_each_text(n.selector) s (k, v)
                            WHERE s.v = '*' AND NOT p_tags ? s.k) THEN NULL
               ELSE coalesce((SELECT jsonb_object_agg(s.k, p_tags ->> s.k)::text
                              FROM jsonb_each_text(n.selector) s (k, v) WHERE s.v = '*'), '')
           END AS scope_key,
           bool_or(w.matched), n.strict, n.limit_nano, win.window_id, win.window_start,
           win.window_end, n.version, n.suspended, n.escrow = 'on', n.escrow_grant_nano,
           n.escrow_exact_threshold_nano, n.escrow_idle_seconds
    FROM walk w
    JOIN current_nodes n ON n.node_id = w.node_id
    CROSS JOIN LATERAL ug_window(n.window_kind, n.window_tz, n.window_seconds, n.window_anchor,
                                 p_at) win
    GROUP BY n.node_id, n.selector, n.strict, n.limit_nano, win.window_id, win.window_start,
             win.window_end, n.version, n.suspended, n.escrow, n.escrow_grant_nano,
             n.escrow_exact_threshold_nano, n.escrow_idle_seconds
$$;

-- ---------------------------------------------------------------- lease capacity movements
-- Return a lease's free capacity to its counter (free -> K) and stop further consumption.
-- Locks the lease, then its counter (the global order). Reserved capacity stays in the lease
-- (DRAINING) until its reservations resolve; time never returns it (R2, EL4).
CREATE FUNCTION ug_escrow_return(p_org uuid, p_lease_id uuid, p_reason text, p_now timestamptz)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    l escrow_leases;
    v_closed boolean;
BEGIN
    SELECT * INTO l FROM escrow_leases
    WHERE org_id = p_org AND lease_id = p_lease_id FOR UPDATE;
    IF NOT FOUND OR l.state <> 'ACTIVE' THEN
        RETURN 0;
    END IF;
    PERFORM 1 FROM budget_counters
    WHERE org_id = p_org AND node_id = l.node_id AND scope_key = l.scope_key
      AND window_id = l.window_id
    FOR UPDATE;
    v_closed := l.reserved_nano + l.consumed_nano = 0;
    UPDATE escrow_leases
    SET free_nano = 0, amount_nano = amount_nano - l.free_nano,
        returned_nano = returned_nano + l.free_nano,
        state = CASE WHEN v_closed THEN 'CLOSED' ELSE 'DRAINING' END,
        expires_at = NULL, close_reason = p_reason,
        closed_at = CASE WHEN v_closed THEN p_now END,
        event_seq = event_seq + 1
    WHERE org_id = p_org AND lease_id = p_lease_id;
    INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind, amount_nano, at, detail)
    VALUES (p_org, p_lease_id, l.event_seq + 1, 'return', l.free_nano, p_now,
            jsonb_build_object('reason', p_reason, 'reserved_nano', l.reserved_nano));
    UPDATE budget_counters
    SET held_nano = held_nano - l.free_nano, escrow_nano = escrow_nano - l.free_nano
    WHERE org_id = p_org AND node_id = l.node_id AND scope_key = l.scope_key
      AND window_id = l.window_id;
    RETURN l.free_nano;
END $$;

-- Return the free capacity of every ACTIVE lease of one counter that matches the filters.
-- Lease rows first (by lease_id), then the counter: the caller must not already hold this
-- key's counter row. p_wait = false skips leases another transaction is using (reclaimer).
CREATE FUNCTION ug_escrow_drain_key(p_org uuid, p_node uuid, p_scope text, p_window text,
                                    p_reason text, p_now timestamptz, p_wait boolean,
                                    p_holder_prefix text, p_idle_only boolean)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    v_ids uuid[];
    v_id uuid;
BEGIN
    IF p_wait THEN
        SELECT array_agg(s.lease_id ORDER BY s.lease_id) INTO v_ids FROM (
            SELECT el.lease_id FROM escrow_leases el
            WHERE el.org_id = p_org AND el.node_id = p_node AND el.scope_key = p_scope
              AND el.window_id = p_window AND el.state = 'ACTIVE'
              AND (p_holder_prefix IS NULL OR starts_with(el.holder, p_holder_prefix))
              AND (NOT p_idle_only OR el.expires_at <= p_now)
            ORDER BY el.lease_id
            FOR UPDATE) s;
    ELSE
        SELECT array_agg(s.lease_id ORDER BY s.lease_id) INTO v_ids FROM (
            SELECT el.lease_id FROM escrow_leases el
            WHERE el.org_id = p_org AND el.node_id = p_node AND el.scope_key = p_scope
              AND el.window_id = p_window AND el.state = 'ACTIVE'
              AND (p_holder_prefix IS NULL OR starts_with(el.holder, p_holder_prefix))
              AND (NOT p_idle_only OR el.expires_at <= p_now)
            ORDER BY el.lease_id
            FOR UPDATE SKIP LOCKED) s;
    END IF;
    IF v_ids IS NULL THEN
        RETURN 0;
    END IF;
    PERFORM 1 FROM budget_counters
    WHERE org_id = p_org AND node_id = p_node AND scope_key = p_scope AND window_id = p_window
    FOR UPDATE;
    FOREACH v_id IN ARRAY v_ids LOOP
        PERFORM ug_escrow_return(p_org, v_id, p_reason, p_now);
    END LOOP;
    RETURN cardinality(v_ids);
END $$;

-- Called by a transaction that already holds this key's counter row and found too little
-- unallocated capacity. Recalls the free capacity of every lease nobody is using right now
-- (SKIP LOCKED: a counter holder never waits for a lease row) and enters near-limit mode.
-- Returns true when free capacity remains in a lease another transaction holds: the caller then
-- must not deny (the true headroom may suffice) and raises a retryable contention error (EL7).
CREATE FUNCTION ug_escrow_recall(p_org uuid, p_node uuid, p_scope text, p_window text,
                                 p_now timestamptz)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    v_id uuid;
BEGIN
    FOR v_id IN
        SELECT el.lease_id FROM escrow_leases el
        WHERE el.org_id = p_org AND el.node_id = p_node AND el.scope_key = p_scope
          AND el.window_id = p_window AND el.state = 'ACTIVE'
        ORDER BY el.lease_id
        FOR UPDATE SKIP LOCKED
    LOOP
        PERFORM ug_escrow_return(p_org, v_id, 'near_limit', p_now);
    END LOOP;
    UPDATE budget_counters SET escrow_exact = true
    WHERE org_id = p_org AND node_id = p_node AND scope_key = p_scope AND window_id = p_window
      AND escrow_on AND NOT escrow_exact;
    RETURN EXISTS (SELECT 1 FROM escrow_leases el
                   WHERE el.org_id = p_org AND el.node_id = p_node AND el.scope_key = p_scope
                     AND el.window_id = p_window AND el.state = 'ACTIVE' AND el.free_nano > 0);
END $$;

-- ---------------------------------------------------------------- admission
CREATE FUNCTION ug_admit(p_org uuid, p_reservation_id uuid, p_logical_call_id uuid,
                         p_fingerprint bytea, p_tags jsonb, p_bound bigint, p_quality text,
                         p_provider text, p_api text, p_model text, p_lease_seconds integer,
                         p_subtree uuid, p_holder text DEFAULT NULL)
RETURNS ug_decision
LANGUAGE plpgsql
SET lock_timeout = '100ms'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_existing reservations;
    v_nodes uuid[];
    v_scopes text[];
    v_windows text[];
    v_starts timestamptz[];
    v_ends timestamptz[];
    v_limits bigint[];
    v_versions integer[];
    v_suspended boolean[];
    v_escrow boolean[];
    v_grants bigint[];
    v_thresholds bigint[];
    v_idles integer[];
    v_matched uuid[];
    v_any_strict boolean;
    v_n integer;
    v_chain jsonb;
    v_inserted uuid;
    v_new_nodes uuid[];
    v_seen integer;
    v_rounds integer := 0;
    v_lease uuid[];
    v_direct boolean[];
    v_denied uuid;
    v_denied_reason text;
    v_denied_detail jsonb := '{}';
    v_deadline timestamptz;
    v_go_direct boolean;
    v_have boolean;
    v_on boolean;
    v_exact boolean;
    v_reason text;
    v_need bigint;
    v_room numeric;
    v_new_lease uuid;
    v_cnt budget_counters;
    v_ls escrow_leases;
    v_node budget_nodes;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_bound IS NULL OR p_bound < 1 OR p_bound > 1000000000000000000
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 1 AND 3600
       OR p_tags IS NULL OR jsonb_typeof(p_tags) <> 'object'
       OR p_quality IS NULL OR p_quality NOT IN ('verified', 'provisional', 'partial')
       OR (p_holder IS NOT NULL AND length(p_holder) NOT BETWEEN 1 AND 128) THEN
        RAISE EXCEPTION 'invalid admission arguments' USING ERRCODE = 'UGARG';
    END IF;

    -- Fast idempotent replay: the reservation row is the idempotency record.
    SELECT * INTO v_existing FROM reservations
    WHERE org_id = p_org AND reservation_id = p_reservation_id;
    IF FOUND THEN
        IF NOT ug_in_scope(p_org, p_subtree, v_existing.chain) THEN
            RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
        END IF;
        RETURN ug_replay(v_existing, p_fingerprint);
    END IF;
    IF (SELECT o.admission_paused FROM orgs o WHERE o.org_id = p_org) THEN
        RAISE EXCEPTION 'admission is paused for this organization' USING ERRCODE = 'UGPAU';
    END IF;

    SELECT array_agg(ch.node_id ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.scope_key ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_id ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_start ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_end ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.limit_nano ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.version ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.suspended ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.escrow ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.escrow_grant_nano ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.escrow_exact_threshold_nano
                     ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.escrow_idle_seconds ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.node_id) FILTER (WHERE ch.matched),
           bool_or(ch.strict)
    INTO v_nodes, v_scopes, v_windows, v_starts, v_ends, v_limits, v_versions, v_suspended,
         v_escrow, v_grants, v_thresholds, v_idles, v_matched, v_any_strict
    FROM ug_resolve_chain(p_org, p_tags, v_now) ch;

    IF v_nodes IS NULL OR v_matched IS NULL THEN
        RAISE EXCEPTION 'no budget node matches the tags' USING ERRCODE = 'UGNOB';
    ELSIF cardinality(v_nodes) > 16 THEN
        RAISE EXCEPTION 'chain has % nodes (max 16)', cardinality(v_nodes) USING ERRCODE = 'UGNOB';
    ELSIF EXISTS (SELECT 1 FROM unnest(v_scopes) s WHERE s IS NULL) THEN
        RAISE EXCEPTION 'a template ancestor needs a tag the request does not carry'
            USING ERRCODE = 'UGNOB';
    END IF;
    IF v_any_strict AND p_quality <> 'verified' THEN
        RAISE EXCEPTION 'a strict budget node requires a VERIFIED bound, got %', p_quality
            USING ERRCODE = 'UGSTR';
    END IF;
    SELECT jsonb_agg(jsonb_build_object('node_id', k.n, 'scope_key', k.s, 'window_id', k.w)
                     ORDER BY k.n, k.s, k.w)
    INTO v_chain FROM unnest(v_nodes, v_scopes, v_windows) AS k (n, s, w);
    IF NOT ug_in_scope(p_org, p_subtree, v_chain) THEN
        RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
    END IF;
    v_deadline := v_now + make_interval(secs => p_lease_seconds);
    v_n := cardinality(v_nodes);

    INSERT INTO reservations (org_id, reservation_id, logical_call_id, fingerprint, state,
                              bound_nano, hold_nano, bound_quality, provider, api,
                              model_requested, tags, chain, deadline, created_at)
    VALUES (p_org, p_reservation_id, p_logical_call_id, p_fingerprint, 'HELD', p_bound, p_bound,
            p_quality, p_provider, p_api, p_model, p_tags, v_chain, v_deadline, v_now)
    ON CONFLICT (org_id, reservation_id) DO NOTHING
    RETURNING reservation_id INTO v_inserted;
    IF v_inserted IS NULL THEN
        SELECT * INTO v_existing FROM reservations
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
        IF NOT ug_in_scope(p_org, p_subtree, v_existing.chain) THEN
            RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
        END IF;
        RETURN ug_replay(v_existing, p_fingerprint);
    END IF;

    -- Counter rows for windows not seen before, copying the configuration resolved above.
    WITH created AS (
        INSERT INTO budget_counters (org_id, node_id, scope_key, window_id, window_start,
                                     window_end, limit_nano, config_version, suspended,
                                     escrow_on, escrow_grant_nano, escrow_exact_threshold_nano,
                                     escrow_idle_seconds)
        SELECT p_org, k.n, k.s, k.w, k.ws, k.we, k.l, k.v, k.su, k.e,
               CASE WHEN k.e THEN k.g END, CASE WHEN k.e THEN k.t END,
               CASE WHEN k.e THEN k.i END
        FROM unnest(v_nodes, v_scopes, v_windows, v_starts, v_ends, v_limits, v_versions,
                    v_suspended, v_escrow, v_grants, v_thresholds, v_idles)
             AS k (n, s, w, ws, we, l, v, su, e, g, t, i)
        ORDER BY k.n, k.s, k.w
        ON CONFLICT (org_id, node_id, scope_key, window_id) DO NOTHING
        RETURNING node_id)
    SELECT array_agg(c.node_id ORDER BY c.node_id) INTO v_new_nodes FROM created c;

    -- Configuration serialization for counters created here (ADR-0019). A configuration change
    -- updates its node row (FOR NO KEY UPDATE) before updating that node's counters. Sharing the
    -- current node row makes this transaction either wait for that change and then copy the
    -- new version, or commit first so the change's counter update sees the new row.
    IF v_new_nodes IS NOT NULL THEN
        LOOP
            v_rounds := v_rounds + 1;
            IF v_rounds > 5 THEN
                RAISE EXCEPTION 'budget configuration changed repeatedly during admission'
                    USING ERRCODE = 'lock_not_available';
            END IF;
            v_seen := 0;
            FOR v_node IN
                SELECT * FROM budget_nodes n
                WHERE n.org_id = p_org AND n.node_id = ANY (v_new_nodes) AND n.valid_to IS NULL
                ORDER BY n.node_id
                FOR SHARE
            LOOP
                v_seen := v_seen + 1;
                UPDATE budget_counters bc
                SET limit_nano = v_node.limit_nano, config_version = v_node.version,
                    suspended = v_node.suspended, escrow_on = v_node.escrow = 'on',
                    escrow_grant_nano = v_node.escrow_grant_nano,
                    escrow_exact_threshold_nano = v_node.escrow_exact_threshold_nano,
                    escrow_idle_seconds = v_node.escrow_idle_seconds
                FROM unnest(v_nodes, v_scopes, v_windows) AS k (n, s, w)
                WHERE k.n = v_node.node_id AND bc.org_id = p_org AND bc.node_id = k.n
                  AND bc.scope_key = k.s AND bc.window_id = k.w
                  AND bc.config_version <> v_node.version;
            END LOOP;
            EXIT WHEN v_seen = cardinality(v_new_nodes);
        END LOOP;
    END IF;

    -- Decide every chain key in the canonical order before changing any hold (all-or-nothing).
    -- Capacity-neutral moves (refills, returns, near-limit drains) may commit with a denial.
    v_lease := array_fill(NULL::uuid, ARRAY[v_n]);
    v_direct := array_fill(false, ARRAY[v_n]);
    FOR i IN 1 .. v_n LOOP
        v_go_direct := true;
        IF p_holder IS NOT NULL AND v_escrow[i] THEN
            -- Unlocked read: only selects the path. Every capacity decision below is made on
            -- a locked lease or counter row.
            SELECT bc.escrow_on, bc.escrow_exact INTO v_on, v_exact FROM budget_counters bc
            WHERE bc.org_id = p_org AND bc.node_id = v_nodes[i] AND bc.scope_key = v_scopes[i]
              AND bc.window_id = v_windows[i];
            IF v_on AND v_exact THEN
                -- Near-limit mode: return every lease's free capacity, then decide exactly.
                PERFORM ug_escrow_drain_key(p_org, v_nodes[i], v_scopes[i], v_windows[i],
                                            'near_limit', v_now, true, NULL, false);
            ELSIF v_on THEN
                SELECT * INTO v_ls FROM escrow_leases el
                WHERE el.org_id = p_org AND el.node_id = v_nodes[i]
                  AND el.scope_key = v_scopes[i] AND el.window_id = v_windows[i]
                  AND el.holder = p_holder AND el.state = 'ACTIVE'
                FOR UPDATE;
                v_have := FOUND;
                IF v_have AND v_ls.free_nano >= p_bound THEN
                    v_lease[i] := v_ls.lease_id;     -- consumed below; counter untouched
                    v_go_direct := false;
                ELSE
                    SELECT * INTO v_cnt FROM budget_counters bc
                    WHERE bc.org_id = p_org AND bc.node_id = v_nodes[i]
                      AND bc.scope_key = v_scopes[i] AND bc.window_id = v_windows[i]
                    FOR UPDATE;
                    v_reason := CASE WHEN v_cnt.suspended THEN 'suspended'
                                     WHEN NOT v_cnt.escrow_on THEN 'disabled'
                                     ELSE 'near_limit' END;
                    IF v_cnt.escrow_on AND NOT v_cnt.escrow_exact AND NOT v_cnt.suspended THEN
                        v_need := greatest(v_cnt.escrow_grant_nano,
                                           p_bound - CASE WHEN v_have THEN v_ls.free_nano
                                                          ELSE 0 END);
                        v_room := v_cnt.limit_nano::numeric - v_cnt.spent_nano
                                  - v_cnt.uncertain_nano - v_cnt.held_nano - v_need;
                        IF v_room >= v_cnt.escrow_exact_threshold_nano THEN
                            v_new_lease := NULL;
                            IF v_have THEN
                                UPDATE escrow_leases
                                SET amount_nano = amount_nano + v_need,
                                    free_nano = free_nano + v_need,
                                    granted_nano = granted_nano + v_need,
                                    refills = refills + 1, event_seq = event_seq + 1,
                                    last_used_at = v_now,
                                    expires_at = v_now + make_interval(secs => idle_seconds)
                                WHERE org_id = p_org AND lease_id = v_ls.lease_id;
                                INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind,
                                                                 amount_nano, at)
                                VALUES (p_org, v_ls.lease_id, v_ls.event_seq + 1, 'refill',
                                        v_need, v_now);
                                v_new_lease := v_ls.lease_id;
                            ELSE
                                -- A concurrent grant to the same holder slot made this key's
                                -- lease first: do not wait for it (lock order); hold directly.
                                INSERT INTO escrow_leases (org_id, lease_id, node_id, scope_key,
                                                           window_id, holder, state, amount_nano,
                                                           free_nano, reserved_nano,
                                                           granted_nano, idle_seconds,
                                                           granted_at, last_used_at, expires_at)
                                VALUES (p_org, gen_random_uuid(), v_nodes[i], v_scopes[i],
                                        v_windows[i], p_holder, 'ACTIVE', v_need, v_need, 0,
                                        v_need, v_cnt.escrow_idle_seconds, v_now, v_now,
                                        v_now + make_interval(secs => v_cnt.escrow_idle_seconds))
                                ON CONFLICT DO NOTHING
                                RETURNING lease_id INTO v_new_lease;
                                IF v_new_lease IS NOT NULL THEN
                                    INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind,
                                                                     amount_nano, at, detail)
                                    VALUES (p_org, v_new_lease, 1, 'grant', v_need, v_now,
                                            jsonb_build_object('holder', p_holder));
                                END IF;
                            END IF;
                            IF v_new_lease IS NOT NULL THEN
                                UPDATE budget_counters
                                SET held_nano = held_nano + v_need,
                                    escrow_nano = escrow_nano + v_need
                                WHERE org_id = p_org AND node_id = v_nodes[i]
                                  AND scope_key = v_scopes[i] AND window_id = v_windows[i];
                                v_lease[i] := v_new_lease;
                                v_go_direct := false;
                            END IF;
                        ELSE
                            -- Headroom below the exact threshold: stop refilling. Other holders
                            -- return their free capacity on their next admission here.
                            UPDATE budget_counters SET escrow_exact = true
                            WHERE org_id = p_org AND node_id = v_nodes[i]
                              AND scope_key = v_scopes[i] AND window_id = v_windows[i];
                        END IF;
                    END IF;
                    IF v_go_direct AND v_have THEN
                        PERFORM ug_escrow_return(p_org, v_ls.lease_id, v_reason, v_now);
                    END IF;
                END IF;
            END IF;
        END IF;

        IF v_go_direct THEN
            SELECT * INTO v_cnt FROM budget_counters bc
            WHERE bc.org_id = p_org AND bc.node_id = v_nodes[i] AND bc.scope_key = v_scopes[i]
              AND bc.window_id = v_windows[i]
            FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'counter row missing for node %', v_nodes[i];
            END IF;
            v_room := v_cnt.limit_nano::numeric - v_cnt.spent_nano - v_cnt.uncertain_nano
                      - v_cnt.held_nano - p_bound;
            IF v_room < 0 AND NOT v_cnt.suspended AND v_cnt.escrow_nano > 0 THEN
                -- Part of `held` may be free capacity parked in leases: recall it before
                -- deciding, so a denial reflects the true headroom (no fragmentation denial).
                IF ug_escrow_recall(p_org, v_nodes[i], v_scopes[i], v_windows[i], v_now) THEN
                    SELECT * INTO v_cnt FROM budget_counters bc
                    WHERE bc.org_id = p_org AND bc.node_id = v_nodes[i]
                      AND bc.scope_key = v_scopes[i] AND bc.window_id = v_windows[i];
                    IF v_cnt.limit_nano::numeric - v_cnt.spent_nano - v_cnt.uncertain_nano
                       - v_cnt.held_nano - p_bound < 0 THEN
                        RAISE EXCEPTION 'escrow capacity is held by a concurrent admission'
                            USING ERRCODE = 'lock_not_available',
                                  HINT = 'retry with the same reservation id';
                    END IF;
                END IF;
                SELECT * INTO v_cnt FROM budget_counters bc
                WHERE bc.org_id = p_org AND bc.node_id = v_nodes[i]
                  AND bc.scope_key = v_scopes[i] AND bc.window_id = v_windows[i];
                v_room := v_cnt.limit_nano::numeric - v_cnt.spent_nano - v_cnt.uncertain_nano
                          - v_cnt.held_nano - p_bound;
            END IF;
            IF v_cnt.suspended OR v_room < 0 THEN
                v_denied := v_nodes[i];
                v_denied_reason := CASE WHEN v_cnt.suspended THEN 'suspended'
                                        ELSE 'insufficient_capacity' END;
                -- Diagnostics only (an unlocked snapshot; never used for a decision): capacity
                -- that other leases still held free when this denial was made.
                v_denied_detail := jsonb_build_object(
                    'escrow_nano', v_cnt.escrow_nano,
                    'stranded_free_nano', (
                        SELECT coalesce(sum(el.free_nano), 0) FROM escrow_leases el
                        WHERE el.org_id = p_org AND el.node_id = v_nodes[i]
                          AND el.scope_key = v_scopes[i] AND el.window_id = v_windows[i]
                          AND el.state = 'ACTIVE'));
                EXIT;
            END IF;
            -- Near-limit mode is sticky for the counter's window: it ends only with a
            -- configuration change or a new window. Leaving it automatically on recalled
            -- capacity oscillated between recall and re-grant (mode flapping).
            v_direct[i] := true;
        END IF;
    END LOOP;

    IF v_denied IS NOT NULL THEN
        UPDATE reservations SET state = 'DENIED', hold_nano = 0, deadline = NULL,
                                denied_node = v_denied, denied_reason = v_denied_reason,
                                terminal_at = v_now
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
        INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                             cause_kind, at, detail)
        VALUES (p_org, p_reservation_id, 1, NULL, 'DENIED', 'admit', v_now,
                jsonb_build_object('bound_nano', p_bound, 'denied_node', v_denied,
                                   'reason', v_denied_reason) || v_denied_detail);
        RETURN ROW(p_reservation_id, 'denied', 'DENIED', 0::bigint, NULL::timestamptz, v_denied,
                   v_denied_reason, false)::ug_decision;
    END IF;

    FOR i IN 1 .. v_n LOOP
        IF v_lease[i] IS NOT NULL THEN
            UPDATE escrow_leases
            SET free_nano = free_nano - p_bound, reserved_nano = reserved_nano + p_bound,
                admissions = admissions + 1, last_used_at = v_now,
                expires_at = v_now + make_interval(secs => idle_seconds)
            WHERE org_id = p_org AND lease_id = v_lease[i];
        ELSE
            UPDATE budget_counters SET held_nano = held_nano + p_bound
            WHERE org_id = p_org AND node_id = v_nodes[i] AND scope_key = v_scopes[i]
              AND window_id = v_windows[i];
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM unnest(v_lease) l WHERE l IS NOT NULL) THEN
        SELECT jsonb_agg(jsonb_build_object('node_id', k.n, 'scope_key', k.s, 'window_id', k.w)
                         || CASE WHEN k.l IS NULL THEN '{}'::jsonb
                                 ELSE jsonb_build_object('lease_id', k.l, 'lease_nano', p_bound)
                            END
                         ORDER BY k.n, k.s, k.w)
        INTO v_chain FROM unnest(v_nodes, v_scopes, v_windows, v_lease) AS k (n, s, w, l);
        UPDATE reservations SET chain = v_chain
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
    END IF;
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, at, detail)
    VALUES (p_org, p_reservation_id, 1, NULL, 'HELD', 'admit', v_now,
            jsonb_build_object('bound_nano', p_bound, 'escrow_keys',
                               (SELECT count(*) FROM unnest(v_lease) l WHERE l IS NOT NULL)));
    RETURN ROW(p_reservation_id, 'admitted', 'HELD', p_bound, v_deadline, NULL::uuid, NULL::text,
               false)::ug_decision;
END $$;

-- Top-ups always hold directly on each counter (never through a lease): a top-up may arrive at
-- any API worker, and a direct hold needs no ownership. Same order: reservation, then counters.
DROP FUNCTION ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid);
CREATE FUNCTION ug_top_up(p_org uuid, p_reservation_id uuid, p_topup_id uuid,
                          p_fingerprint bytea, p_amount bigint, p_subtree uuid DEFAULT NULL)
RETURNS ug_decision
LANGUAGE plpgsql
SET lock_timeout = '100ms'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_res reservations;
    v_top reservation_topups;
    v_cnt budget_counters;
    v_denied uuid;
    v_reason text;
    c record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_amount IS NULL OR p_amount < 1 OR p_amount > 1000000000000000000 THEN
        RAISE EXCEPTION 'top-up amount out of range' USING ERRCODE = 'UGARG';
    END IF;
    SELECT * INTO v_res FROM reservations
    WHERE org_id = p_org AND reservation_id = p_reservation_id FOR UPDATE;
    IF NOT FOUND OR NOT ug_in_scope(p_org, p_subtree, v_res.chain) THEN
        RAISE EXCEPTION 'reservation % not found', p_reservation_id USING ERRCODE = 'UGNTF';
    END IF;
    SELECT * INTO v_top FROM reservation_topups
    WHERE org_id = p_org AND reservation_id = p_reservation_id AND topup_id = p_topup_id;
    IF FOUND THEN
        IF v_top.fingerprint <> p_fingerprint THEN
            RAISE EXCEPTION 'top-up % was requested with different parameters', p_topup_id
                USING ERRCODE = 'UGIDC';
        END IF;
        RETURN ROW(p_reservation_id, v_top.decision, v_res.state, v_res.hold_nano,
                   v_res.deadline, v_top.denied_node,
                   CASE WHEN v_top.decision = 'denied'
                        THEN coalesce(v_top.denied_reason, 'insufficient_capacity') END,
                   true)::ug_decision;
    END IF;
    IF v_res.state <> 'HELD' OR v_res.deadline <= v_now THEN
        RAISE EXCEPTION 'reservation % is % (deadline %); top-ups need an active hold',
            p_reservation_id, v_res.state, v_res.deadline USING ERRCODE = 'UGSTA';
    END IF;

    FOR c IN
        SELECT k.node_id, k.scope_key, k.window_id
        FROM jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text, window_id text)
        ORDER BY k.node_id, k.scope_key, k.window_id
    LOOP
        SELECT * INTO v_cnt FROM budget_counters bc
        WHERE bc.org_id = p_org AND bc.node_id = c.node_id AND bc.scope_key = c.scope_key
          AND bc.window_id = c.window_id
        FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'counter row missing for node %', c.node_id;
        END IF;
        IF NOT v_cnt.suspended AND v_cnt.escrow_nano > 0
           AND v_cnt.spent_nano::numeric + v_cnt.held_nano + v_cnt.uncertain_nano + p_amount
               > v_cnt.limit_nano THEN
            IF ug_escrow_recall(p_org, c.node_id, c.scope_key, c.window_id, v_now) THEN
                SELECT * INTO v_cnt FROM budget_counters bc
                WHERE bc.org_id = p_org AND bc.node_id = c.node_id
                  AND bc.scope_key = c.scope_key AND bc.window_id = c.window_id;
                IF v_cnt.spent_nano::numeric + v_cnt.held_nano + v_cnt.uncertain_nano + p_amount
                   > v_cnt.limit_nano THEN
                    RAISE EXCEPTION 'escrow capacity is held by a concurrent admission'
                        USING ERRCODE = 'lock_not_available',
                              HINT = 'retry with the same top-up id';
                END IF;
            END IF;
            SELECT * INTO v_cnt FROM budget_counters bc
            WHERE bc.org_id = p_org AND bc.node_id = c.node_id AND bc.scope_key = c.scope_key
              AND bc.window_id = c.window_id;
        END IF;
        IF v_cnt.suspended OR v_cnt.spent_nano::numeric + v_cnt.held_nano + v_cnt.uncertain_nano
                              + p_amount > v_cnt.limit_nano THEN
            v_denied := c.node_id;
            v_reason := CASE WHEN v_cnt.suspended THEN 'suspended' ELSE 'insufficient_capacity'
                        END;
            EXIT;
        END IF;
    END LOOP;

    IF v_denied IS NOT NULL THEN
        INSERT INTO reservation_topups (org_id, reservation_id, topup_id, fingerprint, amount_nano,
                                        decision, denied_node, denied_reason, created_at)
        VALUES (p_org, p_reservation_id, p_topup_id, p_fingerprint, p_amount, 'denied', v_denied,
                v_reason, v_now);
        RETURN ROW(p_reservation_id, 'denied', 'HELD', v_res.hold_nano, v_res.deadline, v_denied,
                   v_reason, false)::ug_decision;
    END IF;

    FOR c IN
        SELECT k.node_id, k.scope_key, k.window_id
        FROM jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text, window_id text)
        ORDER BY k.node_id, k.scope_key, k.window_id
    LOOP
        UPDATE budget_counters SET held_nano = held_nano + p_amount
        WHERE org_id = p_org AND node_id = c.node_id AND scope_key = c.scope_key
          AND window_id = c.window_id;
    END LOOP;
    UPDATE reservations SET hold_nano = hold_nano + p_amount, bound_nano = bound_nano + p_amount
    WHERE org_id = p_org AND reservation_id = p_reservation_id;
    INSERT INTO reservation_topups (org_id, reservation_id, topup_id, fingerprint, amount_nano,
                                    decision, created_at)
    VALUES (p_org, p_reservation_id, p_topup_id, p_fingerprint, p_amount, 'admitted', v_now);
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, cause_id, at, detail)
    VALUES (p_org, p_reservation_id, ug_next_seq(p_org, p_reservation_id), 'HELD', 'HELD',
            'topup', p_topup_id::text, v_now, jsonb_build_object('amount_nano', p_amount));
    RETURN ROW(p_reservation_id, 'admitted', 'HELD', v_res.hold_nano + p_amount, v_res.deadline,
               NULL::uuid, NULL::text, false)::ug_decision;
END $$;

-- Sweeper (R2): HELD past its deadline -> UNCERTAIN. The whole hold moves to `uncertain` on
-- every chain counter; a lease-backed part also leaves its lease (reserved -> expired), so the
-- lease can never hand it out again (EL4). Locks: reservations (SKIP LOCKED), then per key
-- ascending, the referenced leases by lease_id and then the counter.
DROP FUNCTION ug_sweep(uuid, integer);
CREATE FUNCTION ug_sweep(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql
SET lock_timeout = '1s'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_ids uuid[];
    v_count integer;
    v_seq integer;
    v_p_nodes uuid[];
    v_p_scopes text[];
    v_p_windows text[];
    v_p_leases uuid[];
    v_p_holds bigint[];
    v_p_leased bigint[];
    k record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 10000 THEN
        RAISE EXCEPTION 'sweep limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    SELECT array_agg(d.reservation_id ORDER BY d.reservation_id) INTO v_ids FROM (
        SELECT r.reservation_id FROM reservations r
        WHERE r.org_id = p_org AND r.state = 'HELD' AND r.deadline <= v_now
        ORDER BY r.deadline, r.reservation_id
        LIMIT p_limit
        FOR UPDATE SKIP LOCKED) d;
    IF v_ids IS NULL THEN
        RETURN 0;
    END IF;

    -- Expand the batch into (key, lease) parts once; v_ids is bounded by p_limit.
    SELECT array_agg(e.node_id), array_agg(e.scope_key), array_agg(e.window_id),
           array_agg(e.lease_id), array_agg(r.hold_nano), array_agg(coalesce(e.lease_nano, 0))
    INTO v_p_nodes, v_p_scopes, v_p_windows, v_p_leases, v_p_holds, v_p_leased
    FROM reservations r,
         jsonb_to_recordset(r.chain)
             AS e (node_id uuid, scope_key text, window_id text, lease_id uuid, lease_nano bigint)
    WHERE r.org_id = p_org AND r.reservation_id = ANY (v_ids);

    FOR k IN SELECT DISTINCT p.n, p.s, p.w
             FROM unnest(v_p_nodes, v_p_scopes, v_p_windows) AS p (n, s, w)
             ORDER BY p.n, p.s, p.w
    LOOP
        PERFORM 1 FROM escrow_leases el
        WHERE el.org_id = p_org AND el.lease_id IN (
            SELECT p.l FROM unnest(v_p_nodes, v_p_scopes, v_p_windows, v_p_leases)
                AS p (n, s, w, l)
            WHERE p.n = k.n AND p.s = k.s AND p.w = k.w AND p.l IS NOT NULL)
        ORDER BY el.lease_id
        FOR UPDATE;
        PERFORM 1 FROM budget_counters bc
        WHERE bc.org_id = p_org AND bc.node_id = k.n AND bc.scope_key = k.s
          AND bc.window_id = k.w
        FOR UPDATE;
    END LOOP;

    FOR k IN SELECT p.l, sum(p.a)::bigint AS amount
             FROM unnest(v_p_leases, v_p_leased) AS p (l, a)
             WHERE p.l IS NOT NULL GROUP BY p.l ORDER BY p.l
    LOOP
        UPDATE escrow_leases
        SET reserved_nano = reserved_nano - k.amount, amount_nano = amount_nano - k.amount,
            expired_nano = expired_nano + k.amount, event_seq = event_seq + 1,
            state = CASE WHEN state = 'DRAINING' AND amount_nano - k.amount = 0 THEN 'CLOSED'
                         ELSE state END,
            closed_at = CASE WHEN state = 'DRAINING' AND amount_nano - k.amount = 0 THEN v_now
                             ELSE closed_at END
        WHERE org_id = p_org AND lease_id = k.l
        RETURNING event_seq INTO v_seq;
        INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind, amount_nano, at)
        VALUES (p_org, k.l, v_seq, 'expire', k.amount, v_now);
    END LOOP;

    FOR k IN SELECT p.n, p.s, p.w, sum(p.h)::bigint AS hold, sum(p.a)::bigint AS leased
             FROM unnest(v_p_nodes, v_p_scopes, v_p_windows, v_p_holds, v_p_leased)
                 AS p (n, s, w, h, a)
             GROUP BY p.n, p.s, p.w ORDER BY p.n, p.s, p.w
    LOOP
        UPDATE budget_counters
        SET held_nano = held_nano - k.hold, uncertain_nano = uncertain_nano + k.hold,
            escrow_nano = escrow_nano - k.leased
        WHERE org_id = p_org AND node_id = k.n AND scope_key = k.s AND window_id = k.w;
    END LOOP;

    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, at, detail)
    SELECT p_org, r.reservation_id, ug_next_seq(p_org, r.reservation_id), 'HELD', 'UNCERTAIN',
           'deadline', v_now,
           jsonb_build_object('hold_nano', r.hold_nano, 'deadline', r.deadline)
    FROM reservations r WHERE r.org_id = p_org AND r.reservation_id = ANY (v_ids);

    UPDATE reservations r SET state = 'UNCERTAIN', deadline = NULL
    WHERE r.org_id = p_org AND r.reservation_id = ANY (v_ids);
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END $$;

-- ---------------------------------------------------------------- lease lifecycle
-- Reclaimer: close ACTIVE leases idle past their expiry and return only their free capacity.
-- Leases in use right now are skipped (SKIP LOCKED); a use renews the expiry anyway.
CREATE FUNCTION ug_escrow_reclaim(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql
SET lock_timeout = '1s'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_total integer := 0;
    k record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 10000 THEN
        RAISE EXCEPTION 'reclaim limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    FOR k IN SELECT DISTINCT el.node_id, el.scope_key, el.window_id FROM escrow_leases el
             WHERE el.org_id = p_org AND el.state = 'ACTIVE' AND el.expires_at <= v_now
             ORDER BY el.node_id, el.scope_key, el.window_id
             LIMIT p_limit
    LOOP
        v_total := v_total + ug_escrow_drain_key(p_org, k.node_id, k.scope_key, k.window_id,
                                                 'idle', v_now, false, NULL, true);
    END LOOP;
    RETURN v_total;
END $$;

-- Graceful worker shutdown: return the free capacity of every ACTIVE lease whose holder starts
-- with the worker's prefix.
CREATE FUNCTION ug_escrow_release(p_org uuid, p_holder_prefix text) RETURNS integer
LANGUAGE plpgsql
SET lock_timeout = '1s'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_total integer := 0;
    k record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_holder_prefix IS NULL OR length(p_holder_prefix) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'invalid holder prefix' USING ERRCODE = 'UGARG';
    END IF;
    FOR k IN SELECT DISTINCT el.node_id, el.scope_key, el.window_id FROM escrow_leases el
             WHERE el.org_id = p_org AND el.state = 'ACTIVE'
               AND starts_with(el.holder, p_holder_prefix)
             ORDER BY el.node_id, el.scope_key, el.window_id
    LOOP
        v_total := v_total + ug_escrow_drain_key(p_org, k.node_id, k.scope_key, k.window_id,
                                                 'shutdown', v_now, true, p_holder_prefix,
                                                 false);
    END LOOP;
    RETURN v_total;
END $$;

-- ---------------------------------------------------------------- configuration changes
-- Controlled escrow activation, limit changes and suspension (versioned, SCD2). Locks the node
-- row first; then, per open-window counter in key order, drains its leases when the change
-- could otherwise let a lease spend capacity the new configuration does not grant (escrow off,
-- suspension, or a lower limit), and updates the counter's copy of the configuration.
CREATE FUNCTION ug_configure_node(p_org uuid, p_node uuid, p_limit bigint, p_escrow text,
                                  p_grant bigint, p_threshold bigint, p_idle integer,
                                  p_suspended boolean)
RETURNS integer
LANGUAGE plpgsql
SET lock_timeout = '1s'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_old budget_nodes;
    v_version integer;
    v_drain boolean;
    v_reason text;
    k record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_escrow = 'auto' THEN
        RAISE EXCEPTION 'escrow=auto is unavailable until gate G2 evidence exists (D4)'
            USING ERRCODE = 'UGARG';
    END IF;
    IF p_escrow IS NULL OR p_escrow NOT IN ('off', 'on') OR p_suspended IS NULL
       OR p_limit IS NULL OR p_limit NOT BETWEEN 0 AND 1000000000000000000
       OR (p_escrow = 'on') <> (p_grant IS NOT NULL AND p_threshold IS NOT NULL
                                AND p_idle IS NOT NULL)
       OR (p_escrow = 'off' AND (p_grant IS NOT NULL OR p_threshold IS NOT NULL
                                 OR p_idle IS NOT NULL)) THEN
        RAISE EXCEPTION 'invalid node configuration' USING ERRCODE = 'UGARG';
    END IF;
    UPDATE budget_nodes SET valid_to = v_now
    WHERE org_id = p_org AND node_id = p_node AND valid_to IS NULL
    RETURNING * INTO v_old;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'budget node % not found', p_node USING ERRCODE = 'UGNTF';
    END IF;
    IF p_escrow = 'on' AND EXISTS (SELECT 1 FROM jsonb_each_text(v_old.selector) s (k, v)
                                   WHERE s.v = '*') THEN
        RAISE EXCEPTION 'escrow is for shared nodes; template nodes hold directly'
            USING ERRCODE = 'UGARG';
    END IF;
    v_version := v_old.version + 1;
    INSERT INTO budget_nodes (org_id, node_id, version, parent_id, name, selector, limit_nano,
                              window_kind, window_tz, window_seconds, window_anchor, strict,
                              valid_from, escrow, escrow_grant_nano, escrow_exact_threshold_nano,
                              escrow_idle_seconds, suspended)
    VALUES (p_org, p_node, v_version, v_old.parent_id, v_old.name, v_old.selector, p_limit,
            v_old.window_kind, v_old.window_tz, v_old.window_seconds, v_old.window_anchor,
            v_old."strict", v_now, p_escrow, p_grant, p_threshold, p_idle, p_suspended);

    v_drain := p_escrow = 'off' OR p_suspended OR p_limit < v_old.limit_nano;
    v_reason := CASE WHEN p_suspended THEN 'suspended' WHEN p_escrow = 'off' THEN 'disabled'
                     ELSE 'reconfigured' END;
    FOR k IN SELECT bc.scope_key, bc.window_id FROM budget_counters bc
             WHERE bc.org_id = p_org AND bc.node_id = p_node
               AND (bc.window_end IS NULL OR bc.window_end > v_now)
             ORDER BY bc.scope_key, bc.window_id
    LOOP
        IF v_drain THEN
            PERFORM ug_escrow_drain_key(p_org, p_node, k.scope_key, k.window_id, v_reason,
                                        v_now, true, NULL, false);
        END IF;
        UPDATE budget_counters
        SET limit_nano = p_limit, config_version = v_version, suspended = p_suspended,
            escrow_on = p_escrow = 'on', escrow_grant_nano = p_grant,
            escrow_exact_threshold_nano = p_threshold, escrow_idle_seconds = p_idle,
            -- A new configuration re-evaluates near-limit mode on the next refill attempt.
            escrow_exact = false
        WHERE org_id = p_org AND node_id = p_node AND scope_key = k.scope_key
          AND window_id = k.window_id;
    END LOOP;
    RETURN v_version;
END $$;

-- Pause or resume every new admission for an organization (replays still answer). Effective
-- for admissions whose check runs after this commits; holds already granted are unaffected.
CREATE FUNCTION ug_set_admission_paused(p_org uuid, p_paused boolean) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_paused IS NULL THEN
        RAISE EXCEPTION 'paused must be true or false' USING ERRCODE = 'UGARG';
    END IF;
    UPDATE orgs SET admission_paused = p_paused WHERE org_id = p_org;
END $$;

-- ---------------------------------------------------------------- audit
-- Recomputes every escrow and counter balance from its sources (M5/EL1/EL3 in the M4 scope:
-- no settlements yet, so spent must be 0). Returns one row per mismatch; empty means exact.
CREATE FUNCTION ug_escrow_audit(p_org uuid)
RETURNS TABLE (check_name text, subject text, expected numeric, actual numeric)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    RETURN QUERY
    WITH parts AS (
        SELECT e.node_id, e.scope_key, e.window_id, e.lease_id, r.state, r.hold_nano,
               coalesce(e.lease_nano, 0) AS lease_nano
        FROM reservations r,
             jsonb_to_recordset(r.chain)
                 AS e (node_id uuid, scope_key text, window_id text, lease_id uuid,
                       lease_nano bigint)
        WHERE r.org_id = p_org AND r.state IN ('HELD', 'UNCERTAIN')
    ), by_key AS (
        SELECT p.node_id, p.scope_key, p.window_id,
               sum(CASE WHEN p.state = 'HELD' THEN p.hold_nano - p.lease_nano ELSE 0 END) direct,
               sum(CASE WHEN p.state = 'UNCERTAIN' THEN p.hold_nano ELSE 0 END) uncertain
        FROM parts p GROUP BY 1, 2, 3
    ), leases AS (
        SELECT el.node_id, el.scope_key, el.window_id, sum(el.amount_nano) amount
        FROM escrow_leases el WHERE el.org_id = p_org AND el.state <> 'CLOSED'
        GROUP BY 1, 2, 3
    ), expected AS (
        SELECT bc.node_id, bc.scope_key, bc.window_id, bc.held_nano, bc.uncertain_nano,
               bc.spent_nano, bc.escrow_nano,
               coalesce(k.direct, 0) + coalesce(l.amount, 0) AS want_held,
               coalesce(k.uncertain, 0) AS want_uncertain, coalesce(l.amount, 0) AS want_escrow
        FROM budget_counters bc
        LEFT JOIN by_key k USING (node_id, scope_key, window_id)
        LEFT JOIN leases l USING (node_id, scope_key, window_id)
        WHERE bc.org_id = p_org
    ), reserved AS (
        SELECT p.lease_id, sum(p.lease_nano) AS amount FROM parts p
        WHERE p.state = 'HELD' AND p.lease_id IS NOT NULL GROUP BY 1
    )
    SELECT 'counter_held', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_held, x.held_nano::numeric
    FROM expected x WHERE x.want_held <> x.held_nano
    UNION ALL
    SELECT 'counter_uncertain', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_uncertain, x.uncertain_nano::numeric
    FROM expected x WHERE x.want_uncertain <> x.uncertain_nano
    UNION ALL
    SELECT 'counter_escrow', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_escrow, x.escrow_nano::numeric
    FROM expected x WHERE x.want_escrow <> x.escrow_nano
    UNION ALL
    SELECT 'counter_spent', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           0::numeric, x.spent_nano::numeric
    FROM expected x WHERE x.spent_nano <> 0
    UNION ALL
    SELECT 'lease_reserved', el.lease_id::text, coalesce(rs.amount, 0), el.reserved_nano::numeric
    FROM escrow_leases el LEFT JOIN reserved rs USING (lease_id)
    WHERE el.org_id = p_org AND coalesce(rs.amount, 0) <> el.reserved_nano
    UNION ALL
    SELECT 'lease_events', el.lease_id::text, el.granted_nano::numeric,
           coalesce((SELECT sum(ev.amount_nano) FROM escrow_lease_events ev
                     WHERE ev.org_id = p_org AND ev.lease_id = el.lease_id
                       AND ev.kind IN ('grant', 'refill')), 0)
    FROM escrow_leases el
    WHERE el.org_id = p_org AND el.granted_nano <> coalesce(
        (SELECT sum(ev.amount_nano) FROM escrow_lease_events ev
         WHERE ev.org_id = p_org AND ev.lease_id = el.lease_id
           AND ev.kind IN ('grant', 'refill')), 0);
END $$;

-- ---------------------------------------------------------------- cross-org, owner-defined
CREATE FUNCTION ug_orgs_with_idle_leases(p_limit integer) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
    SELECT DISTINCT el.org_id FROM escrow_leases el
    WHERE el.state = 'ACTIVE' AND el.expires_at <= ug_now()
    LIMIT p_limit
$$;

CREATE FUNCTION ug_orgs_with_holder_leases(p_holder_prefix text, p_limit integer)
RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
    SELECT DISTINCT el.org_id FROM escrow_leases el
    WHERE el.state = 'ACTIVE' AND starts_with(el.holder, p_holder_prefix)
    LIMIT p_limit
$$;

-- ---------------------------------------------------------------- privileges
REVOKE ALL ON escrow_leases, escrow_lease_events FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON escrow_leases TO usagegate_app;
GRANT SELECT, INSERT ON escrow_lease_events TO usagegate_app;
-- valid_to: SCD2 versioning by ug_configure_node; it also permits the FOR SHARE handshake.
GRANT UPDATE (valid_to) ON budget_nodes TO usagegate_app;
GRANT UPDATE (admission_paused) ON orgs TO usagegate_app;
GRANT EXECUTE ON FUNCTION
    ug_resolve_chain(uuid, jsonb, timestamptz),
    ug_escrow_return(uuid, uuid, text, timestamptz),
    ug_escrow_drain_key(uuid, uuid, text, text, text, timestamptz, boolean, text, boolean),
    ug_escrow_recall(uuid, uuid, text, text, timestamptz),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid, text),
    ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid), ug_sweep(uuid, integer),
    ug_escrow_reclaim(uuid, integer), ug_escrow_release(uuid, text),
    ug_configure_node(uuid, uuid, bigint, text, bigint, bigint, integer, boolean),
    ug_set_admission_paused(uuid, boolean), ug_escrow_audit(uuid),
    ug_orgs_with_idle_leases(integer), ug_orgs_with_holder_leases(text, integer)
TO usagegate_app;
"""

# Downgrade never discards financial state: it refuses while any escrow lease, suspension or
# admission pause exists (dropping them would release counted capacity or weaken enforcement).
# Drain leases (escrow off, then let reservations resolve) and remove the configuration first.
DOWNGRADE_GUARD = r"""
-- FORCE row-level security also binds the owner; lift it for this check only. DDL is
-- transactional, and FORCE is restored below in the same migration transaction.
ALTER TABLE escrow_leases NO FORCE ROW LEVEL SECURITY;
ALTER TABLE budget_nodes NO FORCE ROW LEVEL SECURITY;
ALTER TABLE orgs NO FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM escrow_leases) THEN
        RAISE EXCEPTION 'refusing to downgrade: escrow lease records exist (financial state)';
    END IF;
    IF EXISTS (SELECT 1 FROM budget_nodes WHERE valid_to IS NULL
               AND (escrow <> 'off' OR suspended))
       OR EXISTS (SELECT 1 FROM orgs WHERE admission_paused) THEN
        RAISE EXCEPTION 'refusing to downgrade: escrow, suspension or pause is configured';
    END IF;
END $$;
ALTER TABLE budget_nodes FORCE ROW LEVEL SECURITY;
ALTER TABLE orgs FORCE ROW LEVEL SECURITY;
"""

DOWNGRADE = r"""
DROP FUNCTION ug_orgs_with_holder_leases(text, integer), ug_orgs_with_idle_leases(integer),
    ug_escrow_audit(uuid), ug_set_admission_paused(uuid, boolean),
    ug_configure_node(uuid, uuid, bigint, text, bigint, bigint, integer, boolean),
    ug_escrow_release(uuid, text), ug_escrow_reclaim(uuid, integer), ug_sweep(uuid, integer),
    ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid, text),
    ug_escrow_recall(uuid, uuid, text, text, timestamptz),
    ug_escrow_drain_key(uuid, uuid, text, text, text, timestamptz, boolean, text, boolean),
    ug_escrow_return(uuid, uuid, text, timestamptz), ug_resolve_chain(uuid, jsonb, timestamptz);
DROP TABLE escrow_lease_events, escrow_leases;
DROP FUNCTION ug_escrow_lease_guard();
ALTER TABLE reservation_topups DROP COLUMN denied_reason;
ALTER TABLE budget_counters
    DROP CONSTRAINT budget_counters_escrow_parameters,
    DROP CONSTRAINT budget_counters_escrow_within_held,
    DROP COLUMN escrow_nano, DROP COLUMN escrow_exact, DROP COLUMN escrow_idle_seconds,
    DROP COLUMN escrow_exact_threshold_nano, DROP COLUMN escrow_grant_nano,
    DROP COLUMN escrow_on, DROP COLUMN suspended, DROP COLUMN config_version;
-- Older node versions are history; only versions written as plain M3 rows are representable.
ALTER TABLE budget_nodes
    DROP CONSTRAINT budget_nodes_escrow_parameters,
    DROP COLUMN suspended, DROP COLUMN escrow_idle_seconds,
    DROP COLUMN escrow_exact_threshold_nano, DROP COLUMN escrow_grant_nano, DROP COLUMN escrow;
ALTER TABLE orgs DROP COLUMN admission_paused;
"""

DOWNGRADE_GRANTS = r"""
REVOKE UPDATE (valid_to) ON budget_nodes FROM usagegate_app;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ug_resolve_chain(uuid, jsonb, timestamptz),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid),
    ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid), ug_sweep(uuid, integer)
TO usagegate_app;
"""

_M3_RESTORED = ("ug_resolve_chain", "ug_admit", "ug_top_up", "ug_sweep")


def _m3_definitions() -> str:
    """The exact M3 function definitions, taken from the frozen revision 0001 source."""
    source = Path(__file__).with_name("m3_0001_admission_core.py").read_text()
    definitions = []
    for name in _M3_RESTORED:
        match = re.search(
            rf"^CREATE FUNCTION {name}\(.*?^(?:END )?\$\$;$", source, re.MULTILINE | re.DOTALL
        )
        if match is None:
            raise RuntimeError(f"revision 0001 no longer defines {name}")
        definitions.append(match.group(0))
    return "\n\n".join(definitions)


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(DOWNGRADE)
    op.execute(_m3_definitions())
    op.execute(DOWNGRADE_GRANTS)
