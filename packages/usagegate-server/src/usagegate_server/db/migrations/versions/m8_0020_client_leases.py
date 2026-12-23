from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

# M8: failure policies, client leases and unenforced (fail_open) calls. ADR-0023;
# ARCHITECTURE §4.4; FAILURE_SEMANTICS §3.5, §4.3-4.5; FINANCIAL_INVARIANTS §3 (LS1-LS3).
#
# A client lease is stored as a reservation (kind = 'client_lease') whose hold is the capacity
# the holder has not reported using yet. Everything that already accounts for reservations then
# accounts for leases without a second implementation: the grant is ug_admit, reclaim is the
# deadline sweep (HELD -> UNCERTAIN), the policy settlement is PROVISIONAL, and the audit and
# repair derive counters from the same rows. client_leases holds only what is lease-specific.
#
#   UGLPO  the composed failure policy of the chain does not allow a client lease (or changed)
#   UGLCA  no capacity for a client lease now (limit, LS2 share, or the window is ending)

TABLES = r"""
-- ---------------------------------------------------------------- failure policy per node
-- NULL on insert means "as in the previous version": ug_configure_node, ug_sync_customer and
-- the window/rename revisions write new versions without knowing about policies.
ALTER TABLE budget_nodes
    ADD COLUMN failure_policy text NOT NULL DEFAULT 'fail_closed',
    ADD COLUMN fail_open_acknowledged boolean NOT NULL DEFAULT false,
    ADD COLUMN client_lease_amount_nano bigint NULL,
    ADD COLUMN client_lease_ttl_seconds integer NULL,
    ADD COLUMN client_lease_max_percent integer NULL;
ALTER TABLE budget_nodes
    ALTER COLUMN failure_policy DROP DEFAULT,
    ALTER COLUMN fail_open_acknowledged DROP DEFAULT,
    ADD CONSTRAINT budget_nodes_failure_policy_check
        CHECK (failure_policy IN ('fail_closed', 'client_lease', 'fail_open')),
    ADD CONSTRAINT budget_nodes_strict_never_fails_open
        CHECK (NOT (strict AND failure_policy = 'fail_open')),
    ADD CONSTRAINT budget_nodes_fail_open_acknowledged
        CHECK (failure_policy <> 'fail_open' OR fail_open_acknowledged),
    ADD CONSTRAINT budget_nodes_client_lease_parameters CHECK (
        CASE WHEN failure_policy = 'client_lease'
             THEN client_lease_amount_nano IS NOT NULL
                  AND client_lease_amount_nano BETWEEN 1 AND 1000000000000000000
                  AND client_lease_ttl_seconds IS NOT NULL
                  AND client_lease_ttl_seconds BETWEEN 30 AND 86400
                  AND client_lease_max_percent IS NOT NULL
                  AND client_lease_max_percent BETWEEN 1 AND 100
             ELSE client_lease_amount_nano IS NULL AND client_lease_ttl_seconds IS NULL
                  AND client_lease_max_percent IS NULL END);

CREATE FUNCTION ug_inherit_failure_policy() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    prev budget_nodes;
BEGIN
    IF NEW.failure_policy IS NULL THEN
        SELECT * INTO prev FROM budget_nodes
        WHERE org_id = NEW.org_id AND node_id = NEW.node_id AND version = NEW.version - 1;
        IF NOT FOUND OR (NEW."strict" AND prev.failure_policy = 'fail_open') THEN
            -- A node that becomes strict loses fail_open: a strict budget is never weakened.
            NEW.failure_policy := 'fail_closed';
            NEW.fail_open_acknowledged := false;
        ELSE
            NEW.failure_policy := prev.failure_policy;
            NEW.fail_open_acknowledged := prev.fail_open_acknowledged;
            NEW.client_lease_amount_nano := prev.client_lease_amount_nano;
            NEW.client_lease_ttl_seconds := prev.client_lease_ttl_seconds;
            NEW.client_lease_max_percent := prev.client_lease_max_percent;
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER budget_failure_policy BEFORE INSERT ON budget_nodes
    FOR EACH ROW EXECUTE FUNCTION ug_inherit_failure_policy();

-- ---------------------------------------------------------------- leases and offline calls
-- client_lease_* on a call: the lease it was debited from, the gap-free debit number, and the
-- part of its hold that came out of the lease. client_lease_seq is NULL when the debit was not
-- accepted against the lease (duplicate, foreign holder, unknown lease): then the whole hold is
-- counted in addition. client_lease_id has no foreign key: after an asynchronous failover the
-- lease itself may be lost while its debits still arrive.
ALTER TABLE reservations
    ADD COLUMN kind text NOT NULL DEFAULT 'call' CHECK (kind IN ('call', 'client_lease')),
    ADD COLUMN client_lease_id uuid NULL,
    ADD COLUMN client_lease_seq bigint NULL CHECK (client_lease_seq >= 1),
    ADD COLUMN client_lease_nano bigint NULL CHECK (client_lease_nano >= 0),
    ADD CONSTRAINT reservations_client_lease_debit CHECK (
        (client_lease_id IS NULL) = (client_lease_nano IS NULL)
        AND (client_lease_id IS NOT NULL OR client_lease_seq IS NULL)
        AND (kind = 'call' OR client_lease_id IS NULL)),
    DROP CONSTRAINT reservations_release_proof_check,
    ADD CONSTRAINT reservations_release_proof_check CHECK (
        release_proof IN ('no_dispatch_intent', 'lease_returned', 'lease_exhausted'));
CREATE UNIQUE INDEX reservations_client_lease_debits
    ON reservations (org_id, client_lease_id, client_lease_seq) WHERE client_lease_id IS NOT NULL;
CREATE INDEX reservations_open_client_leases ON reservations (org_id)
    WHERE kind = 'client_lease' AND state = 'HELD';

CREATE TABLE client_leases (
    org_id              uuid NOT NULL,
    lease_id            uuid NOT NULL,
    holder_instance_id  text NOT NULL CHECK (holder_instance_id ~ '^[A-Za-z0-9._:-]{1,96}$'),
    -- SHA-256(SHA-256(secret)). Renewal presents the secret; the return fact presents
    -- SHA-256(secret), which cannot be turned back into the ability to renew.
    verifier            bytea NOT NULL CHECK (length(verifier) = 32),
    amount_nano         bigint NOT NULL CHECK (amount_nano >= 1),
    ttl_seconds         integer NOT NULL CHECK (ttl_seconds >= 1),
    strict              boolean NOT NULL,
    selector_keys       text[] NOT NULL,
    granted_at          timestamptz NOT NULL,
    renewed_at          timestamptz NOT NULL,
    renewals            integer NOT NULL DEFAULT 0,
    expires_at          timestamptz NOT NULL,
    final_seq           bigint NULL CHECK (final_seq >= 0),
    returned_at         timestamptz NULL,
    PRIMARY KEY (org_id, lease_id),
    FOREIGN KEY (org_id, lease_id) REFERENCES reservations (org_id, reservation_id)
);
ALTER TABLE client_leases ENABLE ROW LEVEL SECURITY;
ALTER TABLE client_leases FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON client_leases
    USING (org_id = current_setting('usagegate.org_id')::uuid)
    WITH CHECK (org_id = current_setting('usagegate.org_id')::uuid);
GRANT SELECT, INSERT, UPDATE ON client_leases TO usagegate_app;

ALTER TABLE reservation_transitions DROP CONSTRAINT reservation_transitions_cause_kind_check;
ALTER TABLE reservation_transitions ADD CONSTRAINT reservation_transitions_cause_kind_check
    CHECK (cause_kind IN ('admit', 'topup', 'extend', 'deadline', 'settle', 'provisional',
                          'resolve', 'orphan', 'lease_debit', 'lease_return', 'unenforced'));
ALTER TABLE event_inbox DROP CONSTRAINT event_inbox_kind_check;
ALTER TABLE event_inbox ADD CONSTRAINT event_inbox_kind_check
    CHECK (kind IN ('attempt_intent', 'attempt_finished', 'reservation_abandoned',
                    'reservation_settled', 'reservation_released',
                    'lease_debit', 'lease_returned', 'unenforced_call'));
CREATE INDEX event_inbox_offline_pending ON event_inbox (org_id, instance_id, local_seq)
    WHERE posted_at IS NULL AND kind IN ('lease_debit', 'lease_returned', 'unenforced_call');
"""

CONTROL = r"""
-- ---------------------------------------------------------------- policy
-- The strictest policy on the chain applies: fail_closed > client_lease > fail_open (§4.5).
-- Lease parameters are the smallest on the chain. selector_keys lets the SDK tell which tags can
-- influence chain resolution, so calls that differ only in other tags share one lease.
CREATE FUNCTION ug_failure_policy(p_org uuid, p_tags jsonb, p_subtree uuid DEFAULT NULL,
    OUT policy text, OUT is_strict boolean, OUT suspended boolean, OUT lease_amount_nano bigint,
    OUT lease_ttl_seconds integer, OUT lease_max_percent integer, OUT selector_keys text[],
    OUT chain jsonb)
LANGUAGE plpgsql AS $$
DECLARE
    v_matched integer;
    v_unscoped boolean;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_tags IS NULL OR jsonb_typeof(p_tags) <> 'object' THEN
        RAISE EXCEPTION 'tags must be an object' USING ERRCODE = 'UGARG';
    END IF;
    -- Resolution may materialize customer nodes, so configuration is read by a later statement.
    SELECT jsonb_agg(jsonb_build_object('node_id', ch.node_id, 'scope_key', ch.scope_key,
                                        'window_id', ch.window_id)
                     ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           count(*) FILTER (WHERE ch.matched), bool_or(ch.scope_key IS NULL)
    INTO chain, v_matched, v_unscoped FROM ug_resolve_chain(p_org, p_tags, ug_now()) ch;
    IF chain IS NULL OR v_matched = 0 OR v_unscoped THEN
        RAISE EXCEPTION 'no budget node matches the tags' USING ERRCODE = 'UGNOB';
    END IF;
    IF NOT ug_in_scope(p_org, p_subtree, chain) THEN
        RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
    END IF;
    SELECT CASE WHEN bool_or(n.failure_policy = 'fail_closed') THEN 'fail_closed'
                WHEN bool_or(n.failure_policy = 'client_lease') THEN 'client_lease'
                ELSE 'fail_open' END,
           bool_or(n.strict), bool_or(n.suspended), min(n.client_lease_amount_nano),
           min(n.client_lease_ttl_seconds), min(n.client_lease_max_percent)
    INTO policy, is_strict, suspended, lease_amount_nano, lease_ttl_seconds, lease_max_percent
    FROM jsonb_to_recordset(chain) AS k (node_id uuid)
    JOIN budget_nodes n ON n.org_id = p_org AND n.node_id = k.node_id AND n.valid_to IS NULL;
    IF policy <> 'client_lease' THEN
        lease_amount_nano := NULL; lease_ttl_seconds := NULL; lease_max_percent := NULL;
    END IF;
    SELECT coalesce(array_agg(DISTINCT s.key ORDER BY s.key), '{}') INTO selector_keys FROM (
        SELECT jsonb_object_keys(n.selector) AS key FROM budget_nodes n
        WHERE n.org_id = p_org AND n.valid_to IS NULL
        UNION ALL
        SELECT 'customer' WHERE EXISTS (SELECT FROM customers c WHERE c.org_id = p_org)
            OR EXISTS (SELECT FROM customer_plans p WHERE p.org_id = p_org AND p.valid_to IS NULL)
    ) s;
END $$;

-- Versioned like every other configuration change. fail_open needs the acknowledgment that no
-- finite bound exists and is refused below a strict or fail_closed ancestor, where it could
-- never take effect and would only suggest that it does (D6).
CREATE FUNCTION ug_set_failure_policy(p_org uuid, p_node uuid, p_policy text,
                                      p_acknowledged boolean, p_amount bigint, p_ttl integer,
                                      p_max_percent integer)
RETURNS integer LANGUAGE plpgsql SET lock_timeout = '1s' AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_old budget_nodes;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_policy IS NULL OR p_policy NOT IN ('fail_closed', 'client_lease', 'fail_open')
       OR (p_policy = 'client_lease') <> (p_amount IS NOT NULL)
       OR (p_policy = 'client_lease') <> (p_ttl IS NOT NULL)
       OR (p_policy = 'client_lease') <> (p_max_percent IS NOT NULL)
       OR p_amount NOT BETWEEN 1 AND 1000000000000000000
       OR p_ttl NOT BETWEEN 30 AND 86400 OR p_max_percent NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'invalid failure policy' USING ERRCODE = 'UGARG';
    END IF;
    UPDATE budget_nodes SET valid_to = v_now
    WHERE org_id = p_org AND node_id = p_node AND valid_to IS NULL RETURNING * INTO v_old;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'budget node % not found', p_node USING ERRCODE = 'UGNTF';
    END IF;
    IF p_policy = 'fail_open' THEN
        IF p_acknowledged IS NOT TRUE THEN
            RAISE EXCEPTION 'fail_open has no finite exposure bound: '
                            'acknowledge_unbounded_exposure is required' USING ERRCODE = 'UGARG';
        ELSIF v_old."strict" THEN
            RAISE EXCEPTION 'a strict budget cannot fail open' USING ERRCODE = 'UGARG';
        ELSIF EXISTS (
            WITH RECURSIVE above (node_id) AS (
                SELECT v_old.parent_id
                UNION
                SELECT n.parent_id FROM above JOIN budget_nodes n ON n.org_id = p_org
                    AND n.node_id = above.node_id AND n.valid_to IS NULL)
            SELECT FROM above JOIN budget_nodes n ON n.org_id = p_org
                AND n.node_id = above.node_id AND n.valid_to IS NULL
            WHERE n.strict OR n.failure_policy = 'fail_closed') THEN
            RAISE EXCEPTION 'fail_open is not allowed below a strict or fail_closed budget'
                USING ERRCODE = 'UGARG';
        END IF;
    END IF;
    INSERT INTO budget_nodes (org_id, node_id, version, parent_id, name, selector, limit_nano,
                              window_kind, window_tz, window_seconds, window_anchor, strict,
                              valid_from, escrow, escrow_grant_nano, escrow_exact_threshold_nano,
                              escrow_idle_seconds, suspended, failure_policy,
                              fail_open_acknowledged, client_lease_amount_nano,
                              client_lease_ttl_seconds, client_lease_max_percent)
    VALUES (p_org, p_node, v_old.version + 1, v_old.parent_id, v_old.name, v_old.selector,
            v_old.limit_nano, v_old.window_kind, v_old.window_tz, v_old.window_seconds,
            v_old.window_anchor, v_old."strict", v_now, v_old.escrow, v_old.escrow_grant_nano,
            v_old.escrow_exact_threshold_nano, v_old.escrow_idle_seconds, v_old.suspended,
            p_policy, p_policy = 'fail_open', p_amount, p_ttl, p_max_percent);
    RETURN v_old.version + 1;
END $$;

-- Customer budgets are created from their plan on first use, so the plan carries their policy.
-- A fail_open plan below a stricter budget gives fail_closed: composition would decide so anyway,
-- and materializing a customer must never fail an admission.
ALTER TABLE customer_plans ADD COLUMN failure jsonb NOT NULL DEFAULT '{"policy": "fail_closed"}';
CREATE FUNCTION ug_apply_plan_failure_policy(p_org uuid, p_customer uuid, p_failure jsonb)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    n record;
    v_policy text;
BEGIN
    FOR n IN SELECT b.* FROM customer_nodes c JOIN budget_nodes b ON b.org_id = c.org_id
                 AND b.node_id = c.node_id AND b.valid_to IS NULL
             WHERE c.org_id = p_org AND c.customer_id = p_customer ORDER BY b.node_id
    LOOP
        v_policy := p_failure ->> 'policy';
        IF v_policy = 'fail_open' AND (n."strict" OR EXISTS (
            WITH RECURSIVE above (node_id) AS (
                SELECT n.parent_id
                UNION
                SELECT u.parent_id FROM above JOIN budget_nodes u ON u.org_id = p_org
                    AND u.node_id = above.node_id AND u.valid_to IS NULL)
            SELECT FROM above JOIN budget_nodes u ON u.org_id = p_org
                AND u.node_id = above.node_id AND u.valid_to IS NULL
            WHERE u.strict OR u.failure_policy = 'fail_closed')) THEN
            v_policy := 'fail_closed';
        END IF;
        IF (n.failure_policy, n.client_lease_amount_nano, n.client_lease_ttl_seconds,
            n.client_lease_max_percent) IS DISTINCT FROM
           (v_policy, (p_failure ->> 'amount_nano')::bigint, (p_failure ->> 'ttl_seconds')::integer,
            (p_failure ->> 'max_percent')::integer) THEN
            PERFORM ug_set_failure_policy(
                p_org, n.node_id, v_policy, (p_failure ->> 'acknowledged')::boolean,
                (p_failure ->> 'amount_nano')::bigint, (p_failure ->> 'ttl_seconds')::integer,
                (p_failure ->> 'max_percent')::integer);
        END IF;
    END LOOP;
END $$;

-- ---------------------------------------------------------------- grant and renew
CREATE TYPE ug_client_lease AS (
    lease_id uuid, state text, amount_nano bigint, lifetime_ms bigint, expires_at timestamptz,
    strict boolean, selector_keys text[], replay boolean);

-- The end of a lease's validity: its ttl, but never beyond the first budget window on the chain
-- that closes, because later calls belong to the next window's counters.
CREATE FUNCTION ug_client_lease_expiry(p_org uuid, p_chain jsonb, p_now timestamptz,
                                       p_ttl integer) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
    SELECT least(p_now + make_interval(secs => p_ttl), min(bc.window_end))
    FROM jsonb_to_recordset(p_chain) AS k (node_id uuid, scope_key text, window_id text)
    JOIN budget_counters bc ON bc.org_id = p_org AND bc.node_id = k.node_id
        AND bc.scope_key = k.scope_key AND bc.window_id = k.window_id
$$;

-- Grace between the lease's expiry and its reclaim by the deadline sweep. Not a safety margin:
-- a debit reported after reclaim still consumes counted capacity (LS3).
CREATE FUNCTION ug_client_lease_grace() RETURNS interval LANGUAGE sql IMMUTABLE AS $$
    SELECT interval '60 seconds'
$$;

-- The grant is an ordinary admission of the lease amount on every chain key, plus the LS2 check
-- made while ug_admit's counter locks are still held. A refusal raises, so it stores nothing:
-- the SDK falls back to direct admission, and the durable denial record belongs to that call.
CREATE FUNCTION ug_grant_client_lease(p_org uuid, p_lease uuid, p_fingerprint bytea,
                                      p_tags jsonb, p_holder text, p_verifier bytea,
                                      p_subtree uuid DEFAULT NULL)
RETURNS ug_client_lease LANGUAGE plpgsql SET lock_timeout = '100ms' AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_res reservations;
    v_lease client_leases;
    p record;
    d ug_decision;
    v_blocked uuid;
    v_expires timestamptz;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    -- A replay takes a row lock so that its commit waits for the standby (S4), as in ug_admit.
    SELECT * INTO v_res FROM reservations
    WHERE org_id = p_org AND reservation_id = p_lease FOR KEY SHARE;
    IF FOUND THEN
        IF NOT ug_in_scope(p_org, p_subtree, v_res.chain) THEN
            RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
        ELSIF v_res.kind <> 'client_lease' OR v_res.fingerprint <> p_fingerprint THEN
            RAISE EXCEPTION 'lease % was requested with different parameters', p_lease
                USING ERRCODE = 'UGIDC';
        END IF;
        SELECT * INTO v_lease FROM client_leases WHERE org_id = p_org AND lease_id = p_lease;
        RETURN ROW(p_lease, v_res.state, v_lease.amount_nano,
                   greatest(0, extract(epoch FROM v_lease.expires_at - v_now) * 1000)::bigint,
                   v_lease.expires_at, v_lease."strict", v_lease.selector_keys,
                   true)::ug_client_lease;
    END IF;

    SELECT * INTO p FROM ug_failure_policy(p_org, p_tags, p_subtree);
    IF p.policy <> 'client_lease' THEN
        RAISE EXCEPTION 'the failure policy of this chain is %', p.policy USING ERRCODE = 'UGLPO';
    END IF;
    d := ug_admit(p_org, p_lease, p_lease, p_fingerprint, p_tags, p.lease_amount_nano,
                  'verified', 'unknown', 'client_lease', 'unknown', 60, p_subtree, NULL);
    IF d.replay THEN  -- a concurrent request with the same id committed first
        RETURN ug_grant_client_lease(p_org, p_lease, p_fingerprint, p_tags, p_holder, p_verifier,
                                     p_subtree);
    ELSIF d.decision <> 'admitted' THEN
        RAISE EXCEPTION 'no capacity for a client lease at node % (%)', d.denied_node,
            d.denied_reason USING ERRCODE = 'UGLCA';
    END IF;
    SELECT * INTO v_res FROM reservations WHERE org_id = p_org AND reservation_id = p_lease;

    -- LS2: outstanding lease capacity on a counter <= max_percent of what direct holds,
    -- uncertain exposure and spend leave of its limit.
    WITH outstanding AS (
        SELECT k.node_id, k.scope_key, k.window_id, sum(r.hold_nano) AS nano
        FROM reservations r CROSS JOIN LATERAL jsonb_to_recordset(r.chain)
            AS k (node_id uuid, scope_key text, window_id text)
        WHERE r.org_id = p_org AND r.kind = 'client_lease' AND r.state = 'HELD'
           OR (r.org_id = p_org AND r.reservation_id = p_lease)
        GROUP BY 1, 2, 3)
    SELECT k.node_id INTO v_blocked
    FROM jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text, window_id text)
    JOIN budget_counters bc ON bc.org_id = p_org AND bc.node_id = k.node_id
        AND bc.scope_key = k.scope_key AND bc.window_id = k.window_id
    JOIN outstanding o ON o.node_id = k.node_id AND o.scope_key = k.scope_key
        AND o.window_id = k.window_id
    WHERE o.nano * 100 > p.lease_max_percent * (bc.limit_nano::numeric - bc.spent_nano
                                                - bc.uncertain_nano - (bc.held_nano - o.nano))
    ORDER BY k.node_id LIMIT 1;
    IF v_blocked IS NOT NULL THEN
        RAISE EXCEPTION 'client leases may hold at most % percent of the headroom at node %',
            p.lease_max_percent, v_blocked USING ERRCODE = 'UGLCA';
    END IF;
    v_expires := ug_client_lease_expiry(p_org, v_res.chain, v_now, p.lease_ttl_seconds);
    IF v_expires < v_now + interval '5 seconds' THEN
        RAISE EXCEPTION 'the budget window is ending' USING ERRCODE = 'UGLCA';
    END IF;
    UPDATE reservations SET kind = 'client_lease', deadline = v_expires + ug_client_lease_grace()
    WHERE org_id = p_org AND reservation_id = p_lease;
    INSERT INTO client_leases (org_id, lease_id, holder_instance_id, verifier, amount_nano,
                               ttl_seconds, strict, selector_keys, granted_at, renewed_at,
                               expires_at)
    VALUES (p_org, p_lease, p_holder, p_verifier, p.lease_amount_nano, p.lease_ttl_seconds,
            p.is_strict, p.selector_keys, v_now, v_now, v_expires);
    RETURN ROW(p_lease, 'HELD', p.lease_amount_nano,
               (extract(epoch FROM v_expires - v_now) * 1000)::bigint, v_expires, p.is_strict,
               p.selector_keys, false)::ug_client_lease;
END $$;

-- Renewal extends time, never capacity. It is where a configuration change, a suspension or an
-- admission pause reaches a holder that admits locally: any difference from what was granted
-- refuses the renewal, and the holder returns the lease.
CREATE FUNCTION ug_renew_client_lease(p_org uuid, p_lease uuid, p_holder text, p_verifier bytea,
                                      p_subtree uuid DEFAULT NULL)
RETURNS ug_client_lease LANGUAGE plpgsql SET lock_timeout = '100ms' AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_res reservations;
    v_lease client_leases;
    p record;
    v_expires timestamptz;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    SELECT * INTO v_lease FROM client_leases WHERE org_id = p_org AND lease_id = p_lease
        AND holder_instance_id = p_holder AND verifier = p_verifier;
    SELECT * INTO v_res FROM reservations WHERE org_id = p_org AND reservation_id = p_lease;
    IF v_lease.lease_id IS NULL OR NOT ug_in_scope(p_org, p_subtree, v_res.chain) THEN
        RAISE EXCEPTION 'client lease % not found', p_lease USING ERRCODE = 'UGNTF';
    ELSIF (SELECT o.admission_paused FROM orgs o WHERE o.org_id = p_org) THEN
        RAISE EXCEPTION 'admission is paused for this organization' USING ERRCODE = 'UGPAU';
    END IF;
    SELECT * INTO p FROM ug_failure_policy(p_org, v_res.tags, p_subtree);
    IF p.policy <> 'client_lease' OR p.suspended OR p.chain <> v_res.chain
       OR p.is_strict <> v_lease."strict" OR p.selector_keys <> v_lease.selector_keys THEN
        RAISE EXCEPTION 'the budget configuration of lease % changed', p_lease
            USING ERRCODE = 'UGLPO';
    ELSIF p.is_strict AND NOT (SELECT strict_ok FROM ug_durability()) THEN
        RAISE EXCEPTION 'strict budgets need a verified durability mode' USING ERRCODE = 'UGDUR';
    END IF;
    SELECT * INTO v_res FROM reservations
    WHERE org_id = p_org AND reservation_id = p_lease FOR UPDATE;
    IF v_res.state <> 'HELD' OR v_res.deadline <= v_now THEN
        RAISE EXCEPTION 'client lease % is %', p_lease, v_res.state USING ERRCODE = 'UGSTA';
    ELSIF EXISTS (
        SELECT FROM jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text,
                                                          window_id text)
        JOIN budget_counters bc ON bc.org_id = p_org AND bc.node_id = k.node_id
            AND bc.scope_key = k.scope_key AND bc.window_id = k.window_id
        WHERE bc.spent_nano + bc.uncertain_nano + bc.held_nano > bc.limit_nano) THEN
        -- The limit was lowered below what is already counted: capacity goes back first.
        RAISE EXCEPTION 'a budget of lease % is over its limit', p_lease USING ERRCODE = 'UGLCA';
    END IF;
    v_expires := greatest(v_lease.expires_at, ug_client_lease_expiry(p_org, v_res.chain, v_now,
                                                                     p.lease_ttl_seconds));
    UPDATE reservations SET deadline = v_expires + ug_client_lease_grace()
    WHERE org_id = p_org AND reservation_id = p_lease;
    UPDATE client_leases SET expires_at = v_expires, renewed_at = v_now, renewals = renewals + 1
    WHERE org_id = p_org AND lease_id = p_lease;
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, at, detail)
    VALUES (p_org, p_lease, ug_next_seq(p_org, p_lease), 'HELD', 'HELD', 'extend', v_now,
            jsonb_build_object('deadline', v_expires + ug_client_lease_grace()));
    RETURN ROW(p_lease, 'HELD', v_lease.amount_nano,
               greatest(0, extract(epoch FROM v_expires - v_now) * 1000)::bigint, v_expires,
               v_lease."strict", v_lease.selector_keys, false)::ug_client_lease;
END $$;
"""

FACTS = r"""
-- ---------------------------------------------------------------- offline facts
CREATE TYPE ug_lease_step AS (
    reason text, deferred boolean, parts ug_part[], rollups ug_rollup_part[]);

-- Chain for a call nobody admitted (fail_open, or a debit whose lease was lost with an
-- asynchronous failover), creating counters it needs. Unresolvable tags give an empty chain:
-- the charge still reaches the ledger, unattributed, instead of blocking the poster.
CREATE FUNCTION ug_unadmitted_chain(p_org uuid, p_tags jsonb, p_at timestamptz) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_route jsonb;
BEGIN
    SELECT jsonb_agg(to_jsonb(c) ORDER BY c.node_id, c.scope_key, c.window_id) INTO v_route
    FROM ug_resolve_chain(p_org, p_tags, p_at) c WHERE c.scope_key IS NOT NULL;
    INSERT INTO budget_counters (org_id, node_id, scope_key, window_id, window_start, window_end,
                                 limit_nano, config_version, suspended, escrow_on,
                                 escrow_grant_nano, escrow_exact_threshold_nano,
                                 escrow_idle_seconds)
    SELECT p_org, c.node_id, c.scope_key, c.window_id, c.window_start, c.window_end,
           c.limit_nano, c.version, c.suspended, c.escrow, c.escrow_grant_nano,
           c.escrow_exact_threshold_nano, c.escrow_idle_seconds
    FROM jsonb_to_recordset(coalesce(v_route, '[]')) AS c (node_id uuid, scope_key text,
        window_id text, window_start timestamptz, window_end timestamptz, limit_nano bigint,
        version integer, suspended boolean, escrow boolean, escrow_grant_nano bigint,
        escrow_exact_threshold_nano bigint, escrow_idle_seconds integer)
    ORDER BY c.node_id, c.scope_key, c.window_id
    ON CONFLICT DO NOTHING;
    RETURN (SELECT coalesce(jsonb_agg(jsonb_build_object('node_id', c.node_id,
                       'scope_key', c.scope_key, 'window_id', c.window_id)
                       ORDER BY c.node_id, c.scope_key, c.window_id), '[]')
            FROM jsonb_to_recordset(coalesce(v_route, '[]'))
                AS c (node_id uuid, scope_key text, window_id text));
EXCEPTION WHEN SQLSTATE 'UGNOB' THEN
    RETURN '[]';
END $$;

-- lease_debit / unenforced_call: create the call's own reservation, HELD for its full bound.
-- A debit moves min(bound, remaining) out of the lease, so counters do not change while the
-- lease is open and shrink its uncertain (or provisional) part after reclaim. Whatever the
-- lease does not cover is counted in addition, flagged and alerted: exposure is never hidden.
CREATE FUNCTION ug_apply_offline_call(p_org uuid, e event_inbox, p_now timestamptz)
RETURNS ug_lease_step LANGUAGE plpgsql AS $$
DECLARE
    step ug_lease_step := ROW(NULL, false, '{}', '{}');
    v_call jsonb := e.payload -> 'call';
    v_bound bigint := (e.payload #>> '{call,bound_nano}')::bigint;
    v_at timestamptz := least((e.payload ->> 'occurred_at')::timestamptz, p_now);
    v_id uuid := (e.payload ->> 'lease_id')::uuid;
    v_seq bigint := (e.payload ->> 'lease_seq')::bigint;
    v_lease reservations;
    v_meta client_leases;
    v_covered bigint := 0;
    v_delta bigint;
    v_chain jsonb;
    v_flags text[] := '{}';
    v_policy text;
    v_applied ug_apply_out;
BEGIN
    IF EXISTS (SELECT FROM reservations WHERE org_id = p_org
               AND reservation_id = e.reservation_id) THEN
        step.reason := 'reservation_exists';
        RETURN step;
    END IF;
    IF e.kind = 'lease_debit' THEN
        SELECT * INTO v_lease FROM reservations WHERE org_id = p_org AND reservation_id = v_id
            AND kind = 'client_lease' FOR UPDATE;
        IF v_lease.reservation_id IS NULL THEN
            v_flags := ARRAY['lease_missing'];
            v_seq := NULL;
            PERFORM ug_alert(p_org, 'lease_missing', 'lease_missing:' || v_id,
                jsonb_build_object('lease_id', v_id, 'instance_id', e.instance_id));
        ELSE
            SELECT * INTO v_meta FROM client_leases WHERE org_id = p_org AND lease_id = v_id;
            v_chain := v_lease.chain;
            v_at := greatest(v_at, v_lease.created_at);
            IF v_meta.holder_instance_id <> e.instance_id OR v_lease.state = 'RELEASED'
               OR EXISTS (SELECT FROM reservations c WHERE c.org_id = p_org
                          AND c.client_lease_id = v_id AND c.client_lease_seq = v_seq) THEN
                v_seq := NULL;
            ELSE
                v_covered := least(v_bound, v_lease.hold_nano);
            END IF;
            IF v_covered < v_bound THEN
                v_flags := ug_add_flag(v_flags, 'lease_duplicate_consumption');
                PERFORM ug_alert(p_org, 'lease_duplicate_consumption', 'lease_dup:' || v_id,
                    jsonb_build_object('lease_id', v_id, 'instance_id', e.instance_id,
                                       'lease_seq', e.payload -> 'lease_seq',
                                       'uncovered_nano', v_bound - v_covered));
            END IF;
            IF v_meta."strict" AND v_call ->> 'bound_quality' <> 'verified' THEN
                v_flags := ug_add_flag(v_flags, 'strict_unverified_bound');
                PERFORM ug_alert(p_org, 'strict_unverified_bound', 'lease_strict:' || v_id,
                    jsonb_build_object('lease_id', v_id, 'reservation_id', e.reservation_id));
            END IF;
        END IF;
    ELSE
        v_flags := ARRAY['unenforced'];
        PERFORM ug_alert(p_org, 'fail_open_activated',
            'fail_open:' || e.instance_id || ':' || (e.payload ->> 'activation_id'),
            jsonb_build_object('instance_id', e.instance_id, 'since', e.payload -> 'occurred_at',
                               'activation_id', e.payload -> 'activation_id'));
        BEGIN
            SELECT f.policy INTO v_policy FROM ug_failure_policy(p_org, e.payload -> 'tags') f;
        EXCEPTION WHEN SQLSTATE 'UGNOB' THEN
            v_policy := NULL;
        END;
        IF v_policy IS DISTINCT FROM 'fail_open' THEN
            -- The policy was tightened while the process was cut off, or it misbehaved.
            v_flags := ug_add_flag(v_flags, 'unenforced_policy_conflict');
            PERFORM ug_alert(p_org, 'unenforced_policy_conflict',
                'fail_open_conflict:' || e.instance_id || ':' || (e.payload ->> 'activation_id'),
                jsonb_build_object('instance_id', e.instance_id, 'policy', v_policy,
                                   'reservation_id', e.reservation_id));
        END IF;
    END IF;
    IF v_chain IS NULL THEN
        v_chain := ug_unadmitted_chain(p_org, e.payload -> 'tags', v_at);
    END IF;

    INSERT INTO reservations (org_id, reservation_id, logical_call_id, fingerprint, state,
                              bound_nano, hold_nano, bound_quality, provider, api,
                              model_requested, tags, chain, deadline, created_at, flags,
                              client_lease_id, client_lease_seq, client_lease_nano)
    VALUES (p_org, e.reservation_id, (v_call ->> 'logical_call_id')::uuid, e.payload_hash, 'HELD',
            v_bound, v_bound, v_call ->> 'bound_quality', v_call ->> 'provider',
            v_call ->> 'api', v_call ->> 'model', e.payload -> 'tags', v_chain,
            p_now + make_interval(secs => (v_call ->> 'lease_seconds')::integer), v_at, v_flags,
            v_id, v_seq, CASE WHEN v_id IS NOT NULL THEN v_covered END);
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, to_state, cause_kind,
                                         cause_id, at, detail)
    VALUES (p_org, e.reservation_id, 1, 'HELD',
            CASE WHEN e.kind = 'lease_debit' THEN 'lease_debit' ELSE 'unenforced' END,
            e.event_id::text, p_now,
            jsonb_build_object('bound_nano', v_bound, 'client_lease_id', v_id,
                               'from_lease_nano', v_covered));

    v_delta := v_bound;
    IF v_covered > 0 THEN
        IF v_lease.state = 'HELD' THEN
            v_delta := v_bound - v_covered;  -- the capacity stays held, under the call's name
        END IF;
        UPDATE reservations SET hold_nano = hold_nano - v_covered,
            release_proof = CASE WHEN hold_nano = v_covered THEN 'lease_exhausted'
                                 ELSE release_proof END
        WHERE org_id = p_org AND reservation_id = v_id;
        IF v_lease.state <> 'HELD' OR v_lease.hold_nano = v_covered THEN
            v_applied := ug_reservation_apply(p_org, v_id, p_now, 'lease_debit', e.event_id);
            step.parts := v_applied.parts;
            step.rollups := v_applied.rollups;
        END IF;
    END IF;
    IF v_delta <> 0 THEN
        step.parts := step.parts || ARRAY(
            SELECT ROW(k.node_id, k.scope_key, k.window_id, NULL, v_delta, 0, 0, 0, 0, 0,
                       0)::ug_part
            FROM jsonb_to_recordset(v_chain) AS k (node_id uuid, scope_key text, window_id text));
    END IF;
    RETURN step;
END $$;

-- lease_returned: release what the holder did not use, but only once every debit up to its last
-- sequence number is accounted for. Until then the return waits and the capacity stays counted.
CREATE FUNCTION ug_apply_lease_return(p_org uuid, e event_inbox, p_now timestamptz)
RETURNS ug_lease_step LANGUAGE plpgsql AS $$
DECLARE
    step ug_lease_step := ROW(NULL, false, '{}', '{}');
    v_final bigint := (e.payload ->> 'lease_seq')::bigint;
    v_lease reservations;
    v_meta client_leases;
    v_applied ug_apply_out;
BEGIN
    SELECT * INTO v_lease FROM reservations WHERE org_id = p_org
        AND reservation_id = e.reservation_id AND kind = 'client_lease' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN step;  -- requested but never granted (or lost): there is nothing to release
    END IF;
    SELECT * INTO v_meta FROM client_leases WHERE org_id = p_org AND lease_id = e.reservation_id;
    IF v_meta.holder_instance_id <> e.instance_id
       OR sha256(decode(e.payload ->> 'return_key', 'hex')) <> v_meta.verifier THEN
        step.reason := 'lease_proof_invalid';
        RETURN step;
    END IF;
    IF (SELECT count(*) FROM reservations c WHERE c.org_id = p_org
        AND c.client_lease_id = e.reservation_id AND c.client_lease_seq <= v_final) < v_final THEN
        IF v_lease.state IN ('HELD', 'UNCERTAIN') THEN
            step.deferred := true;
        ELSE
            step.reason := 'lease_debits_missing';
        END IF;
        RETURN step;
    END IF;
    UPDATE client_leases SET final_seq = v_final, returned_at = p_now
    WHERE org_id = p_org AND lease_id = e.reservation_id AND returned_at IS NULL;
    IF v_lease.state IN ('HELD', 'UNCERTAIN', 'PROVISIONAL') THEN
        UPDATE reservations SET release_proof = 'lease_returned'
        WHERE org_id = p_org AND reservation_id = e.reservation_id;
        v_applied := ug_reservation_apply(p_org, e.reservation_id, p_now, 'lease_return',
                                          e.event_id);
        step.parts := v_applied.parts;
        step.rollups := v_applied.rollups;
    END IF;
    RETURN step;
END $$;

-- Runs before orphan reconstruction and settlement, which need these reservations to exist.
-- Lock order: facts, budget nodes (only when counters may be created), leases by id, counters.
CREATE FUNCTION ug_post_offline_facts(tenant uuid, batch_size integer) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp SET lock_timeout = '1s'
AS $$
DECLARE
    ts timestamptz := ug_now();
    ids uuid[];
    e event_inbox;
    step ug_lease_step;
    parts ug_part[] := '{}';
    rolls ug_rollup_part[] := '{}';
    n integer := 0;
BEGIN
    PERFORM set_config('usagegate.org_id', tenant::text, true);
    IF batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    SELECT array_agg(q.event_id) INTO ids FROM (
        SELECT i.event_id FROM event_inbox i WHERE i.org_id = tenant AND i.posted_at IS NULL
          AND i.kind IN ('lease_debit', 'lease_returned', 'unenforced_call')
          AND (i.retry_after IS NULL OR i.retry_after <= ts)
        ORDER BY i.instance_id, i.local_seq LIMIT batch_size FOR UPDATE SKIP LOCKED) q;
    IF ids IS NULL THEN
        RETURN 0;
    END IF;
    IF EXISTS (SELECT FROM event_inbox i WHERE i.org_id = tenant AND i.event_id = ANY (ids)
               AND (i.kind = 'unenforced_call' OR (i.kind = 'lease_debit' AND NOT EXISTS (
                    SELECT FROM client_leases c WHERE c.org_id = tenant
                      AND c.lease_id = (i.payload ->> 'lease_id')::uuid)))) THEN
        PERFORM 1 FROM budget_nodes WHERE org_id = tenant AND valid_to IS NULL
        ORDER BY node_id FOR SHARE;
    END IF;
    PERFORM 1 FROM reservations r WHERE r.org_id = tenant AND r.kind = 'client_lease'
        AND r.reservation_id IN (
            SELECT coalesce((i.payload ->> 'lease_id')::uuid, i.reservation_id)
            FROM event_inbox i WHERE i.org_id = tenant AND i.event_id = ANY (ids))
    ORDER BY r.reservation_id FOR UPDATE;
    FOR e IN SELECT i.* FROM event_inbox i WHERE i.org_id = tenant AND i.event_id = ANY (ids)
             ORDER BY i.instance_id, i.local_seq
    LOOP
        BEGIN
            IF e.kind = 'lease_returned' THEN
                step := ug_apply_lease_return(tenant, e, ts);
            ELSE
                step := ug_apply_offline_call(tenant, e, ts);
            END IF;
        EXCEPTION WHEN data_exception OR check_violation OR SQLSTATE 'UGSTA' THEN
            step := ROW('invalid_fact:' || SQLSTATE, false, '{}', '{}');
        END;
        IF step.deferred THEN
            UPDATE event_inbox SET retry_after = ts + interval '5 seconds'
            WHERE org_id = tenant AND event_id = e.event_id;
            CONTINUE;
        END IF;
        UPDATE event_inbox SET posted_at = ts, quarantined_reason = step.reason
        WHERE org_id = tenant AND event_id = e.event_id;
        parts := parts || step.parts;
        rolls := rolls || step.rollups;
        n := n + 1;
    END LOOP;
    PERFORM ug_apply_parts(tenant, parts, rolls, ts);
    RETURN n;
END $$;

-- S6: two processes continue the same spool file. Row-level security confines it to the caller's
-- organization (the owner is subject to it too).
CREATE FUNCTION ug_report_spool_copy(p_org uuid, p_instance text, p_stored_as text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
    SELECT ug_alert(p_org, 'spool_copied', 'spool_copied:' || p_stored_as,
                    jsonb_build_object('instance_id', p_instance, 'stored_as', p_stored_as));
$$;

REVOKE EXECUTE ON FUNCTION
    ug_report_spool_copy(uuid, text, text), ug_inherit_failure_policy(),
    ug_failure_policy(uuid, jsonb, uuid),
    ug_set_failure_policy(uuid, uuid, text, boolean, bigint, integer, integer),
    ug_apply_plan_failure_policy(uuid, uuid, jsonb),
    ug_client_lease_expiry(uuid, jsonb, timestamptz, integer), ug_client_lease_grace(),
    ug_grant_client_lease(uuid, uuid, bytea, jsonb, text, bytea, uuid),
    ug_renew_client_lease(uuid, uuid, text, bytea, uuid),
    ug_unadmitted_chain(uuid, jsonb, timestamptz),
    ug_apply_offline_call(uuid, event_inbox, timestamptz),
    ug_apply_lease_return(uuid, event_inbox, timestamptz),
    ug_post_offline_facts(uuid, integer)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ug_report_spool_copy(uuid, text, text), ug_inherit_failure_policy(),
    ug_failure_policy(uuid, jsonb, uuid),
    ug_set_failure_policy(uuid, uuid, text, boolean, bigint, integer, integer),
    ug_apply_plan_failure_policy(uuid, uuid, jsonb),
    ug_client_lease_expiry(uuid, jsonb, timestamptz, integer), ug_client_lease_grace(),
    ug_grant_client_lease(uuid, uuid, bytea, jsonb, text, bytea, uuid),
    ug_renew_client_lease(uuid, uuid, text, bytea, uuid),
    ug_post_offline_facts(uuid, integer)
TO usagegate_app;
"""

# Operators see leases as leases: request counts keep counting calls. The amounts are capacity,
# not spend: outstanding (usable by holders) and stranded (reclaimed, not yet accounted for).
LEASE_COLUMNS = r""",
       (SELECT count(*) FROM active_holds WHERE kind = 'client_lease') AS active_client_leases,
       (SELECT coalesce(sum(hold_nano), 0) FROM active_holds WHERE kind = 'client_lease')
          AS client_lease_nano,
       (SELECT coalesce(sum(uncertain_nano + provisional_nano), 0) FROM outstanding_charges
          WHERE kind = 'client_lease') AS client_lease_stranded_nano,
       (SELECT count(*) FROM reservations WHERE created_at >= now() - interval '1 hour'
          AND 'unenforced' = ANY (flags)) AS unenforced_calls_last_hour"""
STATUS = r"""
CREATE VIEW operating_status WITH (security_invoker = true) AS
SELECT d.mode, d.strict_ok, d.assumptions,
       (SELECT count(*) FROM active_holds@HELD_CALLS@) AS active_reservations,
       (SELECT count(*) FROM event_inbox WHERE posted_at IS NULL) AS backlog,
       (SELECT extract(epoch FROM now() - min(received_at))::bigint
          FROM event_inbox WHERE posted_at IS NULL) AS oldest_pending_seconds,
       (SELECT count(*) FROM event_inbox
          WHERE posted_at >= now() - interval '1 minute') AS facts_posted_last_minute,
       (SELECT max(last_seen) FROM spool_instances) AS last_spool_contact,
       (SELECT coalesce(sum(escrow_nano), 0) FROM budget_counters) AS escrow_nano,
       (SELECT count(*) FROM counter_findings) AS audit_findings,
       (SELECT count(*) FROM service_jobs WHERE status = 'failed') AS failed_jobs,
       m.admissions_last_minute,
       m.database_p50_us AS admission_database_p50_us,
       m.database_p95_us AS admission_database_p95_us,
       m.database_p99_us AS admission_database_p99_us,
       (SELECT percentile_disc(0.95) WITHIN GROUP (
                  ORDER BY extract(epoch FROM (posted_at - received_at)) * 1000)::bigint
          FROM event_inbox WHERE posted_at IS NOT NULL
            AND posted_at >= now() - interval '15 minutes') AS ingestion_lag_p95_ms,
       (SELECT count(*) FROM reservations
          WHERE terminal_at >= now() - interval '1 minute'@CALLS@) AS settlements_last_minute,
       (SELECT (100 * coalesce(sum(escrow_nano), 0))::numeric /
               nullif(sum(limit_nano), 0)
          FROM budget_counters) AS escrow_utilization_percent,
       (SELECT count(*) FROM db_topology_events) AS topology_changes,
       (SELECT max(at) FROM db_topology_events) AS last_topology_change_at,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                  'worker', worker, 'kind', kind, 'at', at,
                  'age_seconds', extract(epoch FROM now() - at)::bigint,
                  'detail', detail) ORDER BY worker), '[]'::jsonb)
          FROM worker_heartbeats) AS worker_heartbeats,
       (SELECT count(*) FROM worker_heartbeats
          WHERE at >= now() - interval '90 seconds') AS active_workers,
       now() AS db_time@LEASES@
  FROM ug_durability() d
  CROSS JOIN admission_metrics m;
GRANT SELECT ON operating_status TO usagegate_app;
"""
HOLDS = r"""
CREATE VIEW active_holds WITH (security_invoker=true) AS
    SELECT reservation_id,org_id,created_at,deadline,provider,model_requested,hold_nano,chain@KIND@
    FROM reservations WHERE state='HELD';
CREATE VIEW outstanding_charges WITH (security_invoker=true) AS
    SELECT reservation_id,org_id,created_at,state,provider,model_requested,uncertain_at,
      uncertain_nano,provisional_nano,charged_nano,flags@KIND@
    FROM reservations WHERE state IN ('UNCERTAIN','PARTIAL','PROVISIONAL');
GRANT SELECT ON active_holds, outstanding_charges TO usagegate_app;
"""
LEASE_VIEW = r"""
CREATE VIEW client_lease_status WITH (security_invoker = true) AS
SELECT l.org_id, l.lease_id, l.holder_instance_id, r.state, l.amount_nano,
       l.amount_nano - r.hold_nano AS debited_nano,
       CASE WHEN r.state = 'HELD' THEN r.hold_nano ELSE 0 END AS outstanding_nano,
       r.uncertain_nano + r.provisional_nano AS stranded_nano, l.strict, l.ttl_seconds,
       l.renewals, l.granted_at AS created_at, l.renewed_at, l.expires_at, l.returned_at,
       r.tags, r.chain
FROM client_leases l
JOIN reservations r ON r.org_id = l.org_id AND r.reservation_id = l.lease_id;
GRANT SELECT ON client_lease_status TO usagegate_app;
"""


def _views(*, leases: bool) -> str:
    """The operational views, with lease columns or exactly as revision 0017 left them."""
    replacements = {
        "@KIND@": ",kind" if leases else "",
        "@HELD_CALLS@": " WHERE kind = 'call'" if leases else "",
        "@CALLS@": " AND kind = 'call'" if leases else "",
        "@LEASES@": LEASE_COLUMNS if leases else "",
    }
    text = "DROP VIEW operating_status, active_holds, outstanding_charges;" + HOLDS + STATUS
    for marker, value in replacements.items():
        text = text.replace(marker, value)
    return text


_NOT_OFFLINE = "i.kind NOT IN ('lease_debit','lease_returned','unenforced_call')"

# Small, exact edits of functions defined by earlier revisions: (signature, before, after). Each
# must match exactly once; the downgrade applies them in reverse.
PATCHES = (
    (
        "ug_sync_customer(uuid,text,timestamptz)",
        "        UPDATE customers SET applied_config=v_config\n",
        (
            "        PERFORM ug_apply_plan_failure_policy(p_org,c.customer_id,p.failure);\n"
            "        UPDATE customers SET applied_config=v_config\n"
        ),
    ),
    # Settlement leaves offline facts to ug_post_offline_facts.
    (
        "ug_process_batch(uuid,integer,text)",
        "              AND (i.retry_after IS NULL OR i.retry_after <= ts)\n",
        (
            "              AND (i.retry_after IS NULL OR i.retry_after <= ts)\n"
            f"              AND {_NOT_OFFLINE}\n"
        ),
    ),
    (
        "ug_post_pending(uuid,integer)",
        "          AND (i.retry_after IS NULL OR i.retry_after<=ug_now())\n",
        (
            "          AND (i.retry_after IS NULL OR i.retry_after<=ug_now())\n"
            f"          AND {_NOT_OFFLINE}\n"
        ),
    ),
    # A settlement whose debit is still queued is not an orphan.
    (
        "ug_prepare_orphans(uuid,integer)",
        "                       AND r.reservation_id=i.reservation_id)\n",
        (
            "                       AND r.reservation_id=i.reservation_id)\n"
            "        AND NOT EXISTS(SELECT FROM event_inbox d WHERE d.org_id=tenant\n"
            "                       AND d.reservation_id=i.reservation_id AND d.posted_at IS NULL\n"
            "                       AND d.kind IN ('lease_debit','unenforced_call'))\n"
        ),
    ),
    # Recording an offline call is accounting for something that already happened, and a debit
    # only shrinks a lease: neither is a new admission that a repair has to exclude.
    (
        "ug_guard_repair()",
        "BEGIN\n    IF NOT pg_try",
        (
            "BEGIN\n"
            "    IF (TG_OP='INSERT' AND (NEW.client_lease_id IS NOT NULL\n"
            "                            OR 'unenforced'=ANY(NEW.flags)))\n"
            "       OR (TG_OP='UPDATE' AND NEW.hold_nano<=OLD.hold_nano) THEN\n"
            "        RETURN NEW;\n"
            "    END IF;\n"
            "    IF NOT pg_try"
        ),
    ),
    # D5 is decided when the lease is granted or renewed, not when its debits are reported.
    (
        "ug_reservation_durability()",
        "    IF NEW.state = 'HELD' AND NOT d.strict_ok",
        (
            "    IF NEW.state = 'HELD' AND NEW.client_lease_id IS NULL\n"
            "       AND NOT 'unenforced' = ANY (NEW.flags) AND NOT d.strict_ok"
        ),
    ),
    # A lease is not a call: only its holder's renewal extends it, and it never grows.
    (
        "ug_extend(uuid,uuid,integer,uuid)",
        "IF NOT FOUND OR NOT ug_in_scope(",
        "IF NOT FOUND OR v_res.kind <> 'call' OR NOT ug_in_scope(",
    ),
    (
        "ug_top_up(uuid,uuid,uuid,bytea,bigint,uuid)",
        "IF NOT FOUND OR NOT ug_in_scope(",
        "IF NOT FOUND OR v_res.kind <> 'call' OR NOT ug_in_scope(",
    ),
    # LS1: what a lease still holds is its amount minus every debit accepted against it.
    (
        "ug_financial_audit(uuid)",
        "    UNION ALL\n    SELECT 'hourly_'||v.kind",
        (
            "    UNION ALL\n"
            "    SELECT 'lease_client_balance',l.lease_id::text,\n"
            "           l.amount_nano-coalesce(d.used,0),r.hold_nano::numeric\n"
            "    FROM client_leases l JOIN reservations r\n"
            "        ON r.org_id=l.org_id AND r.reservation_id=l.lease_id\n"
            "    CROSS JOIN LATERAL (SELECT sum(c.client_lease_nano) AS used FROM reservations c\n"
            "        WHERE c.org_id=tenant AND c.client_lease_id=l.lease_id) d\n"
            "    WHERE l.org_id=tenant AND l.amount_nano-coalesce(d.used,0)<>r.hold_nano\n"
            "    UNION ALL\n    SELECT 'hourly_'||v.kind"
        ),
    ),
)


def _patch(signature: str, before: str, after: str) -> None:
    """Replace one fragment of an existing function, keeping its attributes and privileges."""
    bind = op.get_bind()
    source = bind.exec_driver_sql(
        "SELECT pg_get_functiondef(%s::regprocedure)", (signature,)
    ).scalar_one()
    if source.count(before) != 1:
        raise RuntimeError(f"{signature} does not have the expected definition")
    bind.exec_driver_sql(source.replace(before, after), execution_options={"no_parameters": True})


def upgrade() -> None:
    for sql in (TABLES, CONTROL, FACTS, _views(leases=True), LEASE_VIEW):
        op.get_bind().exec_driver_sql(sql, execution_options={"no_parameters": True})
    for signature, before, after in PATCHES:
        _patch(signature, before, after)


# A rollback never discards financial state or silently changes a failure policy.
DOWNGRADE = r"""
ALTER TABLE client_leases NO FORCE ROW LEVEL SECURITY;
ALTER TABLE event_inbox NO FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_plans NO FORCE ROW LEVEL SECURITY;
ALTER TABLE budget_nodes NO FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    IF EXISTS (SELECT FROM client_leases) OR EXISTS (
        SELECT FROM event_inbox
        WHERE kind IN ('lease_debit', 'lease_returned', 'unenforced_call')) THEN
        RAISE EXCEPTION 'cannot downgrade: client leases or offline calls exist';
    ELSIF EXISTS (SELECT FROM budget_nodes WHERE failure_policy <> 'fail_closed')
          OR EXISTS (SELECT FROM customer_plans WHERE failure ->> 'policy' <> 'fail_closed') THEN
        RAISE EXCEPTION 'cannot downgrade: failure policies are configured';
    END IF;
END $$;
ALTER TABLE event_inbox FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_plans FORCE ROW LEVEL SECURITY;
ALTER TABLE budget_nodes FORCE ROW LEVEL SECURITY;
DROP FUNCTION ug_post_offline_facts(uuid, integer), ug_report_spool_copy(uuid, text, text),
    ug_apply_lease_return(uuid, event_inbox, timestamptz),
    ug_apply_offline_call(uuid, event_inbox, timestamptz),
    ug_unadmitted_chain(uuid, jsonb, timestamptz),
    ug_renew_client_lease(uuid, uuid, text, bytea, uuid),
    ug_grant_client_lease(uuid, uuid, bytea, jsonb, text, bytea, uuid),
    ug_client_lease_grace(), ug_client_lease_expiry(uuid, jsonb, timestamptz, integer),
    ug_set_failure_policy(uuid, uuid, text, boolean, bigint, integer, integer),
    ug_failure_policy(uuid, jsonb, uuid);
DROP TYPE ug_lease_step, ug_client_lease;
DROP VIEW client_lease_status;
-- views
DROP TABLE client_leases;
DROP INDEX event_inbox_offline_pending;
ALTER TABLE event_inbox DROP CONSTRAINT event_inbox_kind_check;
ALTER TABLE event_inbox ADD CONSTRAINT event_inbox_kind_check
    CHECK (kind IN ('attempt_intent', 'attempt_finished', 'reservation_abandoned',
                    'reservation_settled', 'reservation_released'));
ALTER TABLE reservation_transitions DROP CONSTRAINT reservation_transitions_cause_kind_check;
ALTER TABLE reservation_transitions ADD CONSTRAINT reservation_transitions_cause_kind_check
    CHECK (cause_kind IN ('admit', 'topup', 'extend', 'deadline', 'settle', 'provisional',
                          'resolve', 'orphan'));
ALTER TABLE reservations
    DROP CONSTRAINT reservations_client_lease_debit,
    DROP COLUMN kind, DROP COLUMN client_lease_id, DROP COLUMN client_lease_seq,
    DROP COLUMN client_lease_nano,
    DROP CONSTRAINT reservations_release_proof_check,
    ADD CONSTRAINT reservations_release_proof_check
        CHECK (release_proof IN ('no_dispatch_intent'));
DROP TRIGGER budget_failure_policy ON budget_nodes;
DROP FUNCTION ug_apply_plan_failure_policy(uuid, uuid, jsonb);
ALTER TABLE customer_plans DROP COLUMN failure;
DROP FUNCTION ug_inherit_failure_policy();
ALTER TABLE budget_nodes DROP COLUMN client_lease_max_percent,
    DROP COLUMN client_lease_ttl_seconds, DROP COLUMN client_lease_amount_nano,
    DROP COLUMN fail_open_acknowledged, DROP COLUMN failure_policy;
"""


def downgrade() -> None:
    for signature, before, after in reversed(PATCHES):
        _patch(signature, after, before)
    head, tail = DOWNGRADE.split("-- views\n")
    for sql in (head, _views(leases=False), tail):
        op.get_bind().exec_driver_sql(sql, execution_options={"no_parameters": True})
