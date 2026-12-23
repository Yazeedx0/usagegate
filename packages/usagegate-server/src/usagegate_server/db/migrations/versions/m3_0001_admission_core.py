from alembic import op

# M3 — admission core (ADR-0012, ADR-0015, ADR-0018).
#
# Concurrency design, in one place:
# * Isolation: READ COMMITTED. Every capacity decision is made on counter rows locked with
#   SELECT ... FOR UPDATE, which in READ COMMITTED returns the latest committed row version
#   (re-checked after waiting), and every counter mutation happens under that lock. Locks are
#   held until commit, so the check and the increment are atomic for the whole chain.
# * Lock order (no avoidable deadlocks): reservation rows first, then counter rows in the single
#   canonical order (node_id, scope_key, window_id). Admission, top-up and the sweeper all use it.
#   The sweeper takes reservation rows with SKIP LOCKED, so it never waits on a reservation.
# * One round trip: each operation is one function call in one implicit transaction, so hot
#   counter locks are held for execution time only, never across client network round trips.
# * Idempotency (I1): the reservation row is the idempotency record (I4). A concurrent duplicate
#   waits on the primary-key index entry, then sees the committed row and replays it.
#
# Custom SQLSTATEs (mapped by usagegate_server.db.errors):
#   UGARG invalid argument        UGIDC idempotency conflict      UGSTR strict needs VERIFIED
#   UGNOB no budget node/chain    UGNTF reservation not found     UGSTA wrong reservation state
#   UGSUB outside credential subtree

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE = r"""
CREATE TABLE orgs (
    org_id      uuid PRIMARY KEY,
    name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 256),
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_credentials (
    org_id        uuid NOT NULL REFERENCES orgs (org_id),
    key_id        text NOT NULL UNIQUE CHECK (key_id ~ '^[a-z0-9]{16,32}$'),
    verifier      bytea NOT NULL CHECK (length(verifier) = 32),
    scopes        text[] NOT NULL CHECK (scopes <@ ARRAY['admit', 'ingest', 'read', 'admin']
                                         AND cardinality(scopes) > 0),
    node_subtree  uuid NULL,
    expires_at    timestamptz NULL,
    revoked_at    timestamptz NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, key_id)
);

-- SCD2-versioned configuration (DATA_MODEL §2.2). M3 writes version 1 only; versioned updates,
-- with limit changes effective for the next admission, are milestone M9.
CREATE TABLE budget_nodes (
    org_id          uuid NOT NULL REFERENCES orgs (org_id),
    node_id         uuid NOT NULL,
    version         integer NOT NULL CHECK (version >= 1),
    parent_id       uuid NULL,
    name            text NOT NULL CHECK (length(name) BETWEEN 1 AND 256),
    selector        jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(selector) = 'object'),
    limit_nano      bigint NOT NULL CHECK (limit_nano BETWEEN 0 AND 1000000000000000000),
    window_kind     text NOT NULL CHECK (window_kind IN ('lifetime', 'fixed', 'day', 'week',
                                                         'month')),
    window_tz       text NOT NULL DEFAULT 'UTC',
    window_seconds  bigint NULL CHECK (window_seconds > 0),
    window_anchor   timestamptz NULL,
    strict          boolean NOT NULL DEFAULT false,
    valid_from      timestamptz NOT NULL DEFAULT now(),
    valid_to        timestamptz NULL,
    PRIMARY KEY (org_id, node_id, version),
    CHECK ((window_kind = 'fixed') = (window_seconds IS NOT NULL AND window_anchor IS NOT NULL)),
    CHECK (parent_id IS DISTINCT FROM node_id)
);
CREATE UNIQUE INDEX budget_nodes_current ON budget_nodes (org_id, node_id) WHERE valid_to IS NULL;

-- One row per (node, template scope, window). Holds and charges attach to the window in which
-- the call was admitted. fillfactor leaves room for HOT updates of these hot rows.
CREATE TABLE budget_counters (
    org_id          uuid NOT NULL REFERENCES orgs (org_id),
    node_id         uuid NOT NULL,
    scope_key       text NOT NULL DEFAULT '',
    window_id       text NOT NULL,
    window_start    timestamptz NULL,
    window_end      timestamptz NULL,
    limit_nano      bigint NOT NULL CHECK (limit_nano BETWEEN 0 AND 1000000000000000000),
    held_nano       bigint NOT NULL DEFAULT 0 CHECK (held_nano >= 0),
    uncertain_nano  bigint NOT NULL DEFAULT 0 CHECK (uncertain_nano >= 0),
    spent_nano      bigint NOT NULL DEFAULT 0 CHECK (spent_nano >= 0),
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, node_id, scope_key, window_id)
) WITH (fillfactor = 70);

CREATE TABLE reservations (
    org_id           uuid NOT NULL REFERENCES orgs (org_id),
    reservation_id   uuid NOT NULL,
    logical_call_id  uuid NOT NULL,
    fingerprint      bytea NOT NULL CHECK (length(fingerprint) = 32),
    state            text NOT NULL CHECK (state IN ('HELD', 'DENIED', 'SETTLED_EXACT', 'PARTIAL',
                                                    'RELEASED', 'UNCERTAIN', 'PROVISIONAL',
                                                    'SETTLED_RESOLVED')),
    bound_nano       bigint NOT NULL CHECK (bound_nano BETWEEN 1 AND 1000000000000000000),
    hold_nano        bigint NOT NULL CHECK (hold_nano >= 0),
    bound_quality    text NOT NULL CHECK (bound_quality IN ('verified', 'provisional', 'partial')),
    provider         text NOT NULL,
    api              text NOT NULL,
    model_requested  text NOT NULL,
    tags             jsonb NOT NULL,
    chain            jsonb NOT NULL,
    denied_node      uuid NULL,
    denied_reason    text NULL,
    deadline         timestamptz NULL,
    created_at       timestamptz NOT NULL,
    terminal_at      timestamptz NULL,
    flags            text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (org_id, reservation_id),
    CHECK ((state = 'HELD') = (deadline IS NOT NULL)),
    CHECK ((state = 'DENIED') = (denied_node IS NOT NULL))
) WITH (fillfactor = 90);
CREATE INDEX reservations_due ON reservations (org_id, deadline) WHERE state = 'HELD';
CREATE INDEX reservations_due_global ON reservations (deadline) WHERE state = 'HELD';

-- Attempt rows are the durable server-side identity of a provider attempt. The SDK's local
-- fsync'd dispatch intent (P2) and provider integrations are implemented in M6; M3 owns the
-- schema and its tenant/idempotency constraints, not provider dispatch or settlement.
CREATE TABLE attempts (
    org_id              uuid NOT NULL,
    reservation_id      uuid NOT NULL,
    attempt_no          integer NOT NULL CHECK (attempt_no >= 1),
    intent_id           uuid NOT NULL,
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz NULL,
    outcome             text NULL CHECK (outcome IN ('not_dispatched', 'exact', 'lower_bound',
                                                     'uncertain', 'rejected_unbilled')),
    http_status         integer NULL CHECK (http_status BETWEEN 100 AND 599),
    provider_request_id text NULL,
    error_class         text NULL,
    usage               jsonb NULL,
    proof               jsonb NULL,
    PRIMARY KEY (org_id, reservation_id, attempt_no),
    UNIQUE (org_id, intent_id),
    FOREIGN KEY (org_id, reservation_id)
        REFERENCES reservations (org_id, reservation_id),
    CHECK ((finished_at IS NULL) = (outcome IS NULL))
);

CREATE TABLE reservation_topups (
    org_id          uuid NOT NULL,
    reservation_id  uuid NOT NULL,
    topup_id        uuid NOT NULL,
    fingerprint     bytea NOT NULL CHECK (length(fingerprint) = 32),
    amount_nano     bigint NOT NULL CHECK (amount_nano BETWEEN 1 AND 1000000000000000000),
    decision        text NOT NULL CHECK (decision IN ('admitted', 'denied')),
    denied_node     uuid NULL,
    created_at      timestamptz NOT NULL,
    PRIMARY KEY (org_id, reservation_id, topup_id),
    FOREIGN KEY (org_id, reservation_id) REFERENCES reservations (org_id, reservation_id),
    CHECK ((decision = 'denied') = (denied_node IS NOT NULL))
);

-- Append-only (R1): no UPDATE/DELETE grants, and a trigger that refuses them for everyone.
CREATE TABLE reservation_transitions (
    org_id          uuid NOT NULL,
    reservation_id  uuid NOT NULL,
    seq             integer NOT NULL CHECK (seq >= 1),
    from_state      text NULL,
    to_state        text NOT NULL,
    cause_kind      text NOT NULL CHECK (cause_kind IN ('admit', 'topup', 'extend', 'deadline')),
    cause_id        text NULL,
    at              timestamptz NOT NULL,
    detail          jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (org_id, reservation_id, seq),
    FOREIGN KEY (org_id, reservation_id) REFERENCES reservations (org_id, reservation_id)
);

CREATE FUNCTION ug_refuse_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% on append-only table %', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER reservation_transitions_append_only
    BEFORE UPDATE OR DELETE ON reservation_transitions
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER reservation_transitions_no_truncate
    BEFORE TRUNCATE ON reservation_transitions
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- The application role can update operational reservation fields, but it cannot invent a state
-- transition outside the M3 state machine. Later milestones replace this guard as they add the
-- settlement transitions; every such change still has to append a transition row.
CREATE FUNCTION ug_reservation_state_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state = NEW.state THEN
        RETURN NEW;
    END IF;
    IF OLD.state = 'HELD' AND NEW.state IN ('DENIED', 'UNCERTAIN') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'illegal reservation transition % -> %', OLD.state, NEW.state
        USING ERRCODE = 'UGSTA';
END $$;
CREATE TRIGGER reservations_state_guard
    BEFORE UPDATE OF state ON reservations
    FOR EACH ROW EXECUTE FUNCTION ug_reservation_state_guard();

-- ---------------------------------------------------------------- tenant isolation (ADR-0015)
-- The org context is transaction-local (set_config(..., true)). Outside such a transaction the
-- setting is absent or '', and both make the cast fail: unscoped queries error, never leak.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['orgs', 'api_credentials', 'budget_nodes', 'budget_counters',
                             'reservations', 'attempts', 'reservation_topups',
                             'reservation_transitions']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (org_id = current_setting(''usagegate.org_id'')::uuid) '
            'WITH CHECK (org_id = current_setting(''usagegate.org_id'')::uuid)', t);
    END LOOP;
END $$;
-- The two narrow cross-org reads (auth_lookup, the sweeper's org listing) run as the owner.
CREATE POLICY owner_cross_org_read ON api_credentials FOR SELECT TO usagegate_owner USING (true);
CREATE POLICY owner_cross_org_read ON reservations FOR SELECT TO usagegate_owner USING (true);

-- ---------------------------------------------------------------- time and windows
-- Production clock. Tests replace this function in their own database only; a test asserts a
-- freshly migrated database defines it as now() (TESTING_STRATEGY §2).
CREATE FUNCTION ug_now() RETURNS timestamptz LANGUAGE sql STABLE AS $$ SELECT now() $$;

-- Window of `at` for a node (ARCHITECTURE §4.1): calendar windows in the node's IANA zone,
-- fixed-length windows from an anchor, or one lifetime window.
CREATE FUNCTION ug_window(kind text, tz text, seconds bigint, anchor timestamptz, at timestamptz,
                          OUT window_id text, OUT window_start timestamptz,
                          OUT window_end timestamptz)
LANGUAGE plpgsql STABLE AS $$
DECLARE
    local_start timestamp;
    n numeric;
BEGIN
    IF kind = 'lifetime' THEN
        window_id := 'lifetime';
        RETURN;
    ELSIF kind = 'fixed' THEN
        n := floor(extract(epoch FROM at - anchor) / seconds);
        window_start := anchor + make_interval(secs => n * seconds);
        window_end := window_start + make_interval(secs => seconds);
        window_id := 'fixed:' || n::text;
        RETURN;
    END IF;
    local_start := date_trunc(kind, at AT TIME ZONE tz);
    window_start := local_start AT TIME ZONE tz;
    window_end := (local_start + ('1 ' || kind)::interval) AT TIME ZONE tz;
    window_id := kind || ':' || CASE kind
        WHEN 'day' THEN to_char(local_start, 'YYYY-MM-DD')
        WHEN 'week' THEN to_char(local_start, 'IYYY-"W"IW')
        ELSE to_char(local_start, 'YYYY-MM') END;
END $$;

-- ---------------------------------------------------------------- configuration (minimal)
CREATE FUNCTION ug_create_node(p_org uuid, p_node uuid, p_parent uuid, p_name text,
                               p_selector jsonb, p_limit bigint, p_window_kind text,
                               p_window_tz text, p_window_seconds bigint,
                               p_window_anchor timestamptz, p_strict boolean)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_parent IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM budget_nodes
        WHERE org_id = p_org AND node_id = p_parent AND valid_to IS NULL) THEN
        RAISE EXCEPTION 'parent node % does not exist', p_parent USING ERRCODE = 'UGARG';
    END IF;
    IF EXISTS (SELECT 1 FROM jsonb_each(p_selector) e WHERE jsonb_typeof(e.value) <> 'string') THEN
        RAISE EXCEPTION 'selector values must be strings' USING ERRCODE = 'UGARG';
    END IF;
    PERFORM now() AT TIME ZONE p_window_tz;  -- rejects unknown time zones
    INSERT INTO budget_nodes (org_id, node_id, version, parent_id, name, selector, limit_nano,
                              window_kind, window_tz, window_seconds, window_anchor, strict,
                              valid_from)
    VALUES (p_org, p_node, 1, p_parent, p_name, p_selector, p_limit, p_window_kind, p_window_tz,
            p_window_seconds, p_window_anchor, p_strict, ug_now());
END $$;

-- ---------------------------------------------------------------- chain resolution
-- Nodes whose selector matches the tags ('*' matches any present value), plus all ancestors:
-- a child can never bypass an ancestor. Templated nodes ('*') get one counter scope per value.
CREATE FUNCTION ug_resolve_chain(p_org uuid, p_tags jsonb, p_at timestamptz)
RETURNS TABLE (node_id uuid, scope_key text, matched boolean, strict boolean, limit_nano bigint,
               window_id text, window_start timestamptz, window_end timestamptz)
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
           -- Canonical JSON of the template tag values (unambiguous whatever the values hold);
           -- NULL when a template ancestor's tag is missing, which admission rejects.
           CASE
               WHEN EXISTS (SELECT 1 FROM jsonb_each_text(n.selector) s (k, v)
                            WHERE s.v = '*' AND NOT p_tags ? s.k) THEN NULL
               ELSE coalesce((SELECT jsonb_object_agg(s.k, p_tags ->> s.k)::text
                              FROM jsonb_each_text(n.selector) s (k, v) WHERE s.v = '*'), '')
           END AS scope_key,
           bool_or(w.matched), n.strict, n.limit_nano, win.window_id, win.window_start,
           win.window_end
    FROM walk w
    JOIN current_nodes n ON n.node_id = w.node_id
    CROSS JOIN LATERAL ug_window(n.window_kind, n.window_tz, n.window_seconds, n.window_anchor,
                                 p_at) win
    GROUP BY n.node_id, n.selector, n.strict, n.limit_nano, win.window_id, win.window_start,
             win.window_end
$$;

-- ---------------------------------------------------------------- admission
CREATE TYPE ug_decision AS (
    reservation_id  uuid,
    decision        text,
    state           text,
    hold_nano       bigint,
    deadline        timestamptz,
    denied_node     uuid,
    denied_reason   text,
    replay          boolean
);

CREATE FUNCTION ug_replay(r reservations, p_fingerprint bytea) RETURNS ug_decision
LANGUAGE plpgsql STABLE AS $$
BEGIN
    IF r.fingerprint <> p_fingerprint THEN
        RAISE EXCEPTION 'reservation % was admitted with different parameters', r.reservation_id
            USING ERRCODE = 'UGIDC';
    END IF;
    RETURN ROW(r.reservation_id,
               CASE WHEN r.state = 'DENIED' THEN 'denied' ELSE 'admitted' END,
               r.state, r.hold_nano, r.deadline, r.denied_node, r.denied_reason, true
              )::ug_decision;
END $$;

CREATE FUNCTION ug_in_scope(p_org uuid, p_subtree uuid, p_chain jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT p_subtree IS NULL OR (
        p_chain @> jsonb_build_array(jsonb_build_object('node_id', p_subtree))
        AND NOT EXISTS (
        WITH RECURSIVE above (node_id) AS (
            SELECT p_subtree
            UNION
            SELECT n.parent_id FROM above
            JOIN budget_nodes n ON n.org_id = p_org AND n.node_id = above.node_id
                                AND n.valid_to IS NULL
            WHERE n.parent_id IS NOT NULL
        ), below (node_id) AS (
            SELECT p_subtree
            UNION
            SELECT n.node_id FROM below
            JOIN budget_nodes n ON n.org_id = p_org AND n.parent_id = below.node_id
                                AND n.valid_to IS NULL
        )
        SELECT 1 FROM jsonb_to_recordset(p_chain) AS m(node_id uuid)
        WHERE m.node_id NOT IN (SELECT node_id FROM above UNION SELECT node_id FROM below)
        )
    )
$$;

CREATE FUNCTION ug_admit(p_org uuid, p_reservation_id uuid, p_logical_call_id uuid,
                         p_fingerprint bytea, p_tags jsonb, p_bound bigint, p_quality text,
                         p_provider text, p_api text, p_model text, p_lease_seconds integer,
                         p_subtree uuid)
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
    v_matched uuid[];
    v_any_strict boolean;

    v_chain jsonb;
    v_inserted uuid;
    v_denied uuid;
    v_locked integer := 0;
    v_deadline timestamptz;
    c record;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_bound IS NULL OR p_bound < 1 OR p_bound > 1000000000000000000
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 1 AND 3600
       OR p_tags IS NULL OR jsonb_typeof(p_tags) <> 'object'
       OR p_quality IS NULL OR p_quality NOT IN ('verified', 'provisional', 'partial') THEN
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

    SELECT array_agg(ch.node_id ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.scope_key ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_id ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_start ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.window_end ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.limit_nano ORDER BY ch.node_id, ch.scope_key, ch.window_id),
           array_agg(ch.node_id) FILTER (WHERE ch.matched),
           bool_or(ch.strict)
    INTO v_nodes, v_scopes, v_windows, v_starts, v_ends, v_limits, v_matched, v_any_strict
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
    -- A subtree-scoped credential may admit only calls governed by its subtree: every matched
    -- node is inside the subtree or on the path above it, and at least one is inside it.
    SELECT jsonb_agg(jsonb_build_object('node_id', k.n, 'scope_key', k.s, 'window_id', k.w)
                     ORDER BY k.n, k.s, k.w)
    INTO v_chain FROM unnest(v_nodes, v_scopes, v_windows) AS k (n, s, w);
    IF NOT ug_in_scope(p_org, p_subtree, v_chain) THEN
        RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
    END IF;
    v_deadline := v_now + make_interval(secs => p_lease_seconds);

    INSERT INTO reservations (org_id, reservation_id, logical_call_id, fingerprint, state,
                              bound_nano, hold_nano, bound_quality, provider, api,
                              model_requested, tags, chain, deadline, created_at)
    VALUES (p_org, p_reservation_id, p_logical_call_id, p_fingerprint, 'HELD', p_bound, p_bound,
            p_quality, p_provider, p_api, p_model, p_tags, v_chain, v_deadline, v_now)
    ON CONFLICT (org_id, reservation_id) DO NOTHING
    RETURNING reservation_id INTO v_inserted;
    IF v_inserted IS NULL THEN
        -- A concurrent identical id committed first (we waited on its index entry).
        SELECT * INTO v_existing FROM reservations
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
        IF NOT ug_in_scope(p_org, p_subtree, v_existing.chain) THEN
            RAISE EXCEPTION 'outside credential subtree' USING ERRCODE = 'UGSUB';
        END IF;
        RETURN ug_replay(v_existing, p_fingerprint);
    END IF;

    -- Counter rows for windows not seen before; concurrent creators converge on one row.
    INSERT INTO budget_counters (org_id, node_id, scope_key, window_id, window_start, window_end,
                                 limit_nano)
    SELECT p_org, k.n, k.s, k.w, k.ws, k.we, k.l
    FROM unnest(v_nodes, v_scopes, v_windows, v_starts, v_ends, v_limits)
         AS k (n, s, w, ws, we, l)
    ORDER BY k.n, k.s, k.w
    ON CONFLICT (org_id, node_id, scope_key, window_id) DO NOTHING;

    -- Lock in the canonical order and check every node before changing any (no partial holds).
    FOR c IN
        SELECT bc.node_id, bc.limit_nano, bc.held_nano, bc.uncertain_nano, bc.spent_nano
        FROM budget_counters bc
        JOIN unnest(v_nodes, v_scopes, v_windows) AS k (n, s, w)
          ON bc.org_id = p_org AND bc.node_id = k.n AND bc.scope_key = k.s AND bc.window_id = k.w
        ORDER BY bc.node_id, bc.scope_key, bc.window_id
        FOR UPDATE OF bc
    LOOP
        v_locked := v_locked + 1;
        IF v_denied IS NULL AND c.spent_nano::numeric + c.held_nano + c.uncertain_nano + p_bound
                                > c.limit_nano THEN
            v_denied := c.node_id;
        END IF;
    END LOOP;
    IF v_locked <> cardinality(v_nodes) THEN
        RAISE EXCEPTION 'locked % counters for a chain of %', v_locked, cardinality(v_nodes);
    END IF;

    IF v_denied IS NOT NULL THEN
        UPDATE reservations SET state = 'DENIED', hold_nano = 0, deadline = NULL,
                                denied_node = v_denied, denied_reason = 'insufficient_capacity',
                                terminal_at = v_now
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
        INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                             cause_kind, at, detail)
        VALUES (p_org, p_reservation_id, 1, NULL, 'DENIED', 'admit', v_now,
                jsonb_build_object('bound_nano', p_bound, 'denied_node', v_denied));
        RETURN ROW(p_reservation_id, 'denied', 'DENIED', 0::bigint, NULL::timestamptz, v_denied,
                   'insufficient_capacity', false)::ug_decision;
    END IF;

    UPDATE budget_counters bc SET held_nano = bc.held_nano + p_bound
    FROM unnest(v_nodes, v_scopes, v_windows) AS k (n, s, w)
    WHERE bc.org_id = p_org AND bc.node_id = k.n AND bc.scope_key = k.s AND bc.window_id = k.w;
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, at, detail)
    VALUES (p_org, p_reservation_id, 1, NULL, 'HELD', 'admit', v_now,
            jsonb_build_object('bound_nano', p_bound));
    RETURN ROW(p_reservation_id, 'admitted', 'HELD', p_bound, v_deadline, NULL::uuid, NULL::text,
               false)::ug_decision;
END $$;

CREATE FUNCTION ug_next_seq(p_org uuid, p_reservation_id uuid) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT coalesce(max(seq), 0) + 1 FROM reservation_transitions
    WHERE org_id = p_org AND reservation_id = p_reservation_id
$$;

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
    v_denied uuid;
    v_locked integer := 0;
    v_chain_len integer;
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
                   CASE WHEN v_top.decision = 'denied' THEN 'insufficient_capacity' END,
                   true)::ug_decision;
    END IF;
    IF v_res.state <> 'HELD' OR v_res.deadline <= v_now THEN
        RAISE EXCEPTION 'reservation % is % (deadline %); top-ups need an active hold',
            p_reservation_id, v_res.state, v_res.deadline USING ERRCODE = 'UGSTA';
    END IF;

    v_chain_len := jsonb_array_length(v_res.chain);
    FOR c IN
        SELECT bc.node_id, bc.limit_nano, bc.held_nano, bc.uncertain_nano, bc.spent_nano
        FROM budget_counters bc
        JOIN jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text, window_id text)
          ON bc.org_id = p_org AND bc.node_id = k.node_id AND bc.scope_key = k.scope_key
         AND bc.window_id = k.window_id
        ORDER BY bc.node_id, bc.scope_key, bc.window_id
        FOR UPDATE OF bc
    LOOP
        v_locked := v_locked + 1;
        IF v_denied IS NULL AND c.spent_nano::numeric + c.held_nano + c.uncertain_nano + p_amount
                                > c.limit_nano THEN
            v_denied := c.node_id;
        END IF;
    END LOOP;
    IF v_locked <> v_chain_len THEN
        RAISE EXCEPTION 'locked % counters for a chain of %', v_locked, v_chain_len;
    END IF;

    IF v_denied IS NOT NULL THEN
        INSERT INTO reservation_topups (org_id, reservation_id, topup_id, fingerprint, amount_nano,
                                        decision, denied_node, created_at)
        VALUES (p_org, p_reservation_id, p_topup_id, p_fingerprint, p_amount, 'denied', v_denied,
                v_now);
        RETURN ROW(p_reservation_id, 'denied', 'HELD', v_res.hold_nano, v_res.deadline, v_denied,
                   'insufficient_capacity', false)::ug_decision;
    END IF;

    UPDATE budget_counters bc SET held_nano = bc.held_nano + p_amount
    FROM jsonb_to_recordset(v_res.chain) AS k (node_id uuid, scope_key text, window_id text)
    WHERE bc.org_id = p_org AND bc.node_id = k.node_id AND bc.scope_key = k.scope_key
      AND bc.window_id = k.window_id;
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

CREATE FUNCTION ug_extend(p_org uuid, p_reservation_id uuid, p_seconds integer,
                          p_subtree uuid DEFAULT NULL)
RETURNS ug_decision
LANGUAGE plpgsql
SET lock_timeout = '100ms'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_res reservations;
    v_deadline timestamptz;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_seconds IS NULL OR p_seconds NOT BETWEEN 1 AND 3600 THEN
        RAISE EXCEPTION 'extension out of range' USING ERRCODE = 'UGARG';
    END IF;
    SELECT * INTO v_res FROM reservations
    WHERE org_id = p_org AND reservation_id = p_reservation_id FOR UPDATE;
    IF NOT FOUND OR NOT ug_in_scope(p_org, p_subtree, v_res.chain) THEN
        RAISE EXCEPTION 'reservation % not found', p_reservation_id USING ERRCODE = 'UGNTF';
    END IF;
    -- A passed deadline is final: the sweeper moves the hold to uncertain (R2), never back.
    IF v_res.state <> 'HELD' OR v_res.deadline <= v_now THEN
        RAISE EXCEPTION 'reservation % is % (deadline %); only active holds can be extended',
            p_reservation_id, v_res.state, v_res.deadline USING ERRCODE = 'UGSTA';
    END IF;
    v_deadline := greatest(v_res.deadline, v_now + make_interval(secs => p_seconds));
    IF v_deadline > v_res.deadline THEN
        UPDATE reservations SET deadline = v_deadline
        WHERE org_id = p_org AND reservation_id = p_reservation_id;
        INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                             cause_kind, at, detail)
        VALUES (p_org, p_reservation_id, ug_next_seq(p_org, p_reservation_id), 'HELD', 'HELD',
                'extend', v_now, jsonb_build_object('deadline', v_deadline));
    END IF;
    RETURN ROW(p_reservation_id, 'admitted', 'HELD', v_res.hold_nano, v_deadline, NULL::uuid,
               NULL::text, false)::ug_decision;
END $$;

-- Sweeper (R2): HELD past its deadline -> UNCERTAIN. Capacity moves from held to uncertain; it
-- is never released by time alone. Counter deltas for the whole batch are applied under locks
-- taken in the canonical order, so the sweeper cannot deadlock with admissions or top-ups.
CREATE FUNCTION ug_sweep(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql
SET lock_timeout = '1s'
AS $$
DECLARE
    v_now timestamptz := ug_now();
    v_ids uuid[];
    v_count integer;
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

    PERFORM 1 FROM budget_counters bc
    JOIN (SELECT DISTINCT k.node_id, k.scope_key, k.window_id
          FROM reservations r,
               jsonb_to_recordset(r.chain) AS k (node_id uuid, scope_key text, window_id text)
          WHERE r.org_id = p_org AND r.reservation_id = ANY (v_ids)) k
      ON bc.org_id = p_org AND bc.node_id = k.node_id AND bc.scope_key = k.scope_key
     AND bc.window_id = k.window_id
    ORDER BY bc.node_id, bc.scope_key, bc.window_id
    FOR UPDATE OF bc;

    UPDATE budget_counters bc
    SET held_nano = bc.held_nano - d.delta, uncertain_nano = bc.uncertain_nano + d.delta
    FROM (SELECT k.node_id, k.scope_key, k.window_id, sum(r.hold_nano)::bigint AS delta
          FROM reservations r,
               jsonb_to_recordset(r.chain) AS k (node_id uuid, scope_key text, window_id text)
          WHERE r.org_id = p_org AND r.reservation_id = ANY (v_ids)
          GROUP BY k.node_id, k.scope_key, k.window_id) d
    WHERE bc.org_id = p_org AND bc.node_id = d.node_id AND bc.scope_key = d.scope_key
      AND bc.window_id = d.window_id;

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

-- ---------------------------------------------------------------- cross-org, owner-defined
-- API-key lookup happens before the org is known (DATA_MODEL §3): the only cross-org read of
-- credentials, returning nothing but what verification needs.
CREATE FUNCTION auth_lookup(p_key_id text)
RETURNS TABLE (org_id uuid, verifier bytea, scopes text[], node_subtree uuid,
               expires_at timestamptz, revoked_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
    SELECT c.org_id, c.verifier, c.scopes, c.node_subtree, c.expires_at, c.revoked_at
    FROM api_credentials c WHERE c.key_id = p_key_id
$$;

-- Orgs that have expired holds (ids only), so the sweeper can open one org-scoped transaction
-- per org.
CREATE FUNCTION ug_orgs_with_expired_holds(p_limit integer) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
    SELECT DISTINCT r.org_id FROM reservations r
    WHERE r.state = 'HELD' AND r.deadline <= ug_now()
    LIMIT p_limit
$$;

-- Credential changes notify every API process (D18): LISTEN usagegate_credentials.
CREATE FUNCTION ug_notify_credential() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('usagegate_credentials', coalesce(NEW.key_id, OLD.key_id));
    RETURN NULL;
END $$;
CREATE TRIGGER api_credentials_changed
    AFTER INSERT OR UPDATE OR DELETE ON api_credentials
    FOR EACH ROW EXECUTE FUNCTION ug_notify_credential();

-- ---------------------------------------------------------------- privileges
REVOKE ALL ON ALL TABLES IN SCHEMA usagegate FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT SELECT ON orgs TO usagegate_app;
GRANT SELECT, INSERT ON budget_nodes TO usagegate_app;
GRANT SELECT, INSERT, UPDATE ON budget_counters, reservations TO usagegate_app;
GRANT SELECT, INSERT, UPDATE ON attempts TO usagegate_app;
GRANT SELECT, INSERT ON reservation_topups, reservation_transitions TO usagegate_app;
GRANT SELECT, INSERT ON api_credentials TO usagegate_app;
GRANT UPDATE (revoked_at) ON api_credentials TO usagegate_app;
GRANT EXECUTE ON FUNCTION
    ug_now(), ug_window(text, text, bigint, timestamptz, timestamptz),
    ug_create_node(uuid, uuid, uuid, text, jsonb, bigint, text, text, bigint, timestamptz,
                   boolean),
    ug_resolve_chain(uuid, jsonb, timestamptz), ug_replay(reservations, bytea),
    ug_in_scope(uuid, uuid, jsonb),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid),
    ug_next_seq(uuid, uuid), ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid),
    ug_extend(uuid, uuid, integer, uuid), ug_sweep(uuid, integer), auth_lookup(text),
    ug_orgs_with_expired_holds(integer)
TO usagegate_app;
"""

DOWNGRADE = r"""
DROP FUNCTION IF EXISTS ug_orgs_with_expired_holds(integer), auth_lookup(text),
    ug_sweep(uuid, integer), ug_extend(uuid, uuid, integer, uuid),
    ug_top_up(uuid, uuid, uuid, bytea, bigint, uuid), ug_next_seq(uuid, uuid),
    ug_in_scope(uuid, uuid, jsonb),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid),
    ug_replay(reservations, bytea), ug_resolve_chain(uuid, jsonb, timestamptz),
    ug_create_node(uuid, uuid, uuid, text, jsonb, bigint, text, text, bigint, timestamptz,
                   boolean),
    ug_window(text, text, bigint, timestamptz, timestamptz), ug_now();
DROP TYPE IF EXISTS ug_decision;
DROP TABLE IF EXISTS reservation_transitions, reservation_topups, attempts, reservations,
    budget_counters, budget_nodes, api_credentials, orgs;
DROP FUNCTION IF EXISTS ug_refuse_mutation(), ug_reservation_state_guard(),
    ug_notify_credential();
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
