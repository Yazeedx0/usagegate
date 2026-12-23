from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

# Retention without losing replay protection (ADR-0024, FINANCIAL_INVARIANTS I2/I4, DATA_MODEL §5).
#
# Moving a finished request out of the hot tables leaves three things behind:
#   request_tombstones / inbox_tombstones  its identity, fingerprint and decision, forever
#   archived_spend                         its share of every counter and hourly rollup, forever
#   request_archive                        everything else, by month, until it is dropped
# The ledger is never touched. Unresolved money (held, uncertain, partial, provisional, unpriced or
# quarantined) is never archived, whatever its age.

TABLES = r"""
CREATE TABLE retention_policies (
    org_id        uuid PRIMARY KEY REFERENCES orgs (org_id),
    enabled       boolean NOT NULL DEFAULT false,
    inbox_days    integer NOT NULL DEFAULT 90 CHECK (inbox_days BETWEEN 30 AND 36500),
    request_days  integer NOT NULL DEFAULT 400 CHECK (request_days BETWEEN 90 AND 36500),
    archive_days  integer NULL CHECK (archive_days <= 36500),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CHECK (request_days >= inbox_days),
    CHECK (archive_days > request_days)
);
COMMENT ON COLUMN retention_policies.archive_days IS 'NULL keeps archived detail forever';

CREATE TABLE retention_log (
    org_id    uuid NOT NULL REFERENCES orgs (org_id),
    entry_id  bigint GENERATED ALWAYS AS IDENTITY,
    at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor     text NOT NULL DEFAULT session_user,
    action    text NOT NULL CHECK (action IN ('policy', 'archive_requests', 'archive_facts',
                                              'drop_archive', 'restore')),
    detail    jsonb NOT NULL,
    PRIMARY KEY (org_id, entry_id)
);

CREATE TABLE request_tombstones (
    org_id          uuid NOT NULL REFERENCES orgs (org_id),
    reservation_id  uuid NOT NULL,
    fingerprint     bytea NOT NULL CHECK (length(fingerprint) = 32),
    state           text NOT NULL CHECK (state IN ('DENIED', 'RELEASED', 'SETTLED_EXACT',
                                                   'SETTLED_RESOLVED')),
    hold_nano       bigint NOT NULL,
    denied_node     uuid NULL,
    denied_reason   text NULL,
    charged_nano    bigint NOT NULL,
    created_at      timestamptz NOT NULL,
    archived_at     timestamptz NOT NULL,
    client_lease_id uuid NULL,
    nodes           uuid[] NOT NULL,  -- the budgets of its chain: who may still speak about it
    PRIMARY KEY (org_id, reservation_id)
);
CREATE INDEX request_tombstones_by_lease ON request_tombstones (org_id, client_lease_id)
    WHERE client_lease_id IS NOT NULL;

CREATE TABLE inbox_tombstones (
    org_id        uuid NOT NULL REFERENCES orgs (org_id),
    event_id      uuid NOT NULL,
    instance_id   text NOT NULL,
    local_seq     bigint NOT NULL,
    payload_hash  bytea NOT NULL CHECK (length(payload_hash) = 32),
    PRIMARY KEY (org_id, event_id),
    UNIQUE (org_id, instance_id, local_seq)
);

CREATE TABLE request_archive (
    org_id          uuid NOT NULL REFERENCES orgs (org_id),
    reservation_id  uuid NOT NULL,
    created_at      timestamptz NOT NULL,
    archived_at     timestamptz NOT NULL,
    detail          jsonb NOT NULL,
    digest          bytea NOT NULL CHECK (length(digest) = 32),
    PRIMARY KEY (org_id, reservation_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE TABLE archived_spend (
    org_id        uuid NOT NULL REFERENCES orgs (org_id),
    node_id       uuid NOT NULL,
    scope_key     text NOT NULL,
    window_id     text NOT NULL,
    bucket        timestamptz NOT NULL,
    provider      text NOT NULL,
    model         text NOT NULL,
    certain_nano  bigint NOT NULL CHECK (certain_nano >= 0),
    PRIMARY KEY (org_id, node_id, scope_key, window_id, bucket, provider, model)
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['retention_policies', 'retention_log', 'request_tombstones',
                             'inbox_tombstones', 'request_archive', 'archived_spend']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (org_id = current_setting(''usagegate.org_id'')::uuid) '
            'WITH CHECK (org_id = current_setting(''usagegate.org_id'')::uuid)', t);
        EXECUTE format('GRANT SELECT ON %I TO usagegate_app', t);
    END LOOP;
END $$;
-- The owner drops a month only after seeing that no organization has rows in it.
CREATE POLICY owner_cross_org_read ON request_archive FOR SELECT TO usagegate_owner USING (true);
CREATE TRIGGER retention_log_append_only BEFORE UPDATE OR DELETE ON retention_log
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER retention_log_no_truncate BEFORE TRUNCATE ON retention_log
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- Append-only history may leave its table only into the archive: the tombstone comes first.
CREATE FUNCTION ug_refuse_unarchived_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND EXISTS (SELECT FROM request_tombstones t WHERE t.org_id = OLD.org_id
                                    AND t.reservation_id = OLD.reservation_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '% on append-only table %', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE OR REPLACE TRIGGER reservation_transitions_append_only
    BEFORE UPDATE OR DELETE ON reservation_transitions
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_unarchived_delete();
CREATE OR REPLACE TRIGGER client_evidence_append_only BEFORE UPDATE OR DELETE ON client_evidence
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_unarchived_delete();

-- I4: an archived id is never used again. AFTER, so that it also sees a tombstone committed while
-- this insert waited for the archival of the same id.
CREATE FUNCTION ug_refuse_archived_id() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM request_tombstones t WHERE t.org_id = NEW.org_id
               AND t.reservation_id = NEW.reservation_id) THEN
        RAISE EXCEPTION 'reservation % is archived', NEW.reservation_id USING ERRCODE = 'UGSTA';
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER reservations_not_archived AFTER INSERT ON reservations
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_archived_id();
"""

# The rows are in request_archive by then: ug_refuse_unarchived_delete() refuses any other delete.
MOVE_TRANSITIONS = "DELETE FROM reservation_transitions t"  # ug: allow[UG011] ADR-0024: archival

FUNCTIONS = r"""
-- ---------------------------------------------------------------- partitions
-- Archive partitions hold one UTC month each. Creation is idempotent and safe to run at any time.
CREATE FUNCTION ug_ensure_archive_partition(p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SET timezone = 'UTC' AS $$
DECLARE
    v_from timestamptz := date_trunc('month', p_at);
    v_name text := 'request_archive_' || to_char(v_from, 'YYYYMM');
BEGIN
    IF to_regclass('usagegate.' || v_name) IS NOT NULL THEN
        RETURN false;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('request_archive', 5));
    IF to_regclass('usagegate.' || v_name) IS NOT NULL THEN
        RETURN false;
    END IF;
    EXECUTE format('CREATE TABLE usagegate.%I PARTITION OF usagegate.request_archive '
                   'FOR VALUES FROM (%L) TO (%L)', v_name, v_from, v_from + interval '1 month');
    -- A partition is only reached through its parent; nobody gets rights on it directly.
    EXECUTE format('ALTER TABLE usagegate.%I ENABLE ROW LEVEL SECURITY', v_name);
    EXECUTE format('ALTER TABLE usagegate.%I FORCE ROW LEVEL SECURITY', v_name);
    EXECUTE format('CREATE POLICY tenant_isolation ON usagegate.%I '
                   'USING (org_id = current_setting(''usagegate.org_id'')::uuid) '
                   'WITH CHECK (org_id = current_setting(''usagegate.org_id'')::uuid)', v_name);
    EXECUTE format('CREATE POLICY owner_cross_org_read ON usagegate.%I FOR SELECT '
                   'TO usagegate_owner USING (true)', v_name);
    RETURN true;
END $$;

-- ---------------------------------------------------------------- policy
CREATE FUNCTION ug_set_retention(p_org uuid, p_enabled boolean, p_inbox integer,
                                 p_requests integer, p_archive integer, p_actor text,
                                 p_reason text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF coalesce(btrim(p_reason), '') = '' OR coalesce(btrim(p_actor), '') = '' THEN
        RAISE EXCEPTION 'an actor and a reason are required' USING ERRCODE = 'UGARG';
    END IF;
    INSERT INTO retention_policies (org_id, enabled, inbox_days, request_days, archive_days,
                                    updated_at)
    VALUES (p_org, p_enabled, p_inbox, p_requests, p_archive, ug_now())
    ON CONFLICT (org_id) DO UPDATE SET enabled = excluded.enabled,
        inbox_days = excluded.inbox_days, request_days = excluded.request_days,
        archive_days = excluded.archive_days, updated_at = excluded.updated_at;
    INSERT INTO retention_log (org_id, actor, action, detail)
    VALUES (p_org, p_actor, 'policy', jsonb_build_object('enabled', p_enabled,
        'inbox_days', p_inbox, 'request_days', p_requests, 'archive_days', p_archive,
        'reason', p_reason));
END $$;

-- ---------------------------------------------------------------- eligibility
-- Why each request older than the cutoff stays: NULL means it can be archived. A lease waits for
-- its calls and a call for its lease, so the balance check of an open lease stays complete.
CREATE FUNCTION ug_retention_block(r reservations, p_before timestamptz) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT CASE
        WHEN r.state NOT IN ('DENIED', 'RELEASED', 'SETTLED_EXACT', 'SETTLED_RESOLVED')
            OR r.uncertain_nano <> 0 OR r.provisional_nano <> 0 THEN 'unresolved'
        WHEN r.created_at >= p_before OR r.terminal_at >= p_before THEN 'recent'
        WHEN EXISTS (SELECT FROM attempts a WHERE a.org_id = r.org_id
                     AND a.reservation_id = r.reservation_id AND a.unpriced_code IS NOT NULL)
            THEN 'unpriced'
        WHEN EXISTS (SELECT FROM event_inbox e WHERE e.org_id = r.org_id
                     AND e.reservation_id = r.reservation_id
                     AND (e.posted_at IS NULL OR e.posted_at >= p_before)) THEN 'recent'
        WHEN EXISTS (SELECT FROM event_inbox e WHERE e.org_id = r.org_id
                     AND e.reservation_id = r.reservation_id
                     AND e.quarantined_reason IS NOT NULL) THEN 'quarantined'
        WHEN r.kind = 'client_lease' AND EXISTS (
            SELECT FROM reservations c WHERE c.org_id = r.org_id
                AND c.client_lease_id = r.reservation_id
                AND (c.state NOT IN ('RELEASED', 'SETTLED_EXACT', 'SETTLED_RESOLVED')
                     OR c.terminal_at >= p_before)) THEN 'open_lease'
        WHEN r.client_lease_id IS NOT NULL AND EXISTS (
            SELECT FROM client_leases l WHERE l.org_id = r.org_id
                AND l.lease_id = r.client_lease_id) THEN 'open_lease'
        -- L3/M5: the ledger and the request must agree before one of them leaves.
        WHEN r.charged_nano <> (SELECT coalesce(sum(p.amount_nano), 0) FROM postings p
            JOIN ledger_accounts a ON a.org_id = p.org_id AND a.account_id = p.account_id
            WHERE p.org_id = r.org_id AND p.reservation_id = r.reservation_id
                AND a.kind = 'budget_spend') THEN 'ledger_mismatch'
    END $$;

-- The dry run. It reads the same rule as the archival and changes nothing.
CREATE FUNCTION ug_retention_plan(p_org uuid)
RETURNS TABLE (item text, count bigint, oldest timestamptz) LANGUAGE plpgsql STABLE AS $$
DECLARE
    p retention_policies;
    v_now timestamptz := ug_now();
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    SELECT * INTO p FROM retention_policies WHERE org_id = p_org;
    IF NOT FOUND THEN
        p := ROW(p_org, false, 90, 400, NULL, v_now)::retention_policies;
    END IF;
    RETURN QUERY
    SELECT 'requests:' || coalesce(b.reason, 'archivable'), count(*), min(r.created_at)
    FROM reservations r CROSS JOIN LATERAL (SELECT ug_retention_block(
        r, v_now - make_interval(days => p.request_days)) AS reason) b
    WHERE r.org_id = p_org AND r.created_at < v_now - make_interval(days => p.request_days)
    GROUP BY 1
    UNION ALL
    SELECT 'facts:archivable', count(*), min(e.received_at) FROM event_inbox e
    WHERE e.org_id = p_org AND e.posted_at < v_now - make_interval(days => p.inbox_days)
        AND ug_fact_finished(e, v_now - make_interval(days => p.inbox_days))
    HAVING count(*) > 0
    UNION ALL
    SELECT 'archive:droppable', count(*), min(a.created_at) FROM request_archive a
    WHERE a.org_id = p_org AND a.created_at < v_now - make_interval(days => p.archive_days)
    HAVING count(*) > 0;
END $$;

-- ---------------------------------------------------------------- archival
-- Exact copies: jsonb keeps bigint, bytea (as hex) and microseconds without loss.
CREATE FUNCTION ug_request_detail(r reservations) RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'reservation', to_jsonb(r),
        'attempts', (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.attempt_no) FROM attempts a
            WHERE a.org_id = r.org_id AND a.reservation_id = r.reservation_id),
        'topups', (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.topup_id) FROM reservation_topups t
            WHERE t.org_id = r.org_id AND t.reservation_id = r.reservation_id),
        'transitions', (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.seq)
            FROM reservation_transitions t
            WHERE t.org_id = r.org_id AND t.reservation_id = r.reservation_id),
        'evidence', (SELECT jsonb_agg(to_jsonb(c) ORDER BY c.evidence_id) FROM client_evidence c
            WHERE c.org_id = r.org_id AND c.reservation_id = r.reservation_id),
        'lease', (SELECT to_jsonb(l) FROM client_leases l
            WHERE l.org_id = r.org_id AND l.lease_id = r.reservation_id),
        'facts', (SELECT jsonb_agg(to_jsonb(e) ORDER BY e.sequence, e.event_id)
            FROM event_inbox e
            WHERE e.org_id = r.org_id AND e.reservation_id = r.reservation_id))
$$;

-- Add (+1) or take back (-1) a request's share of the totals the audit expects.
CREATE FUNCTION ug_archive_spend(r reservations, p_sign integer) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF r.charged_nano = 0 THEN
        RETURN;
    END IF;
    IF p_sign = 1 THEN
        INSERT INTO archived_spend
        SELECT r.org_id, k.node_id, k.scope_key, k.window_id,
               date_trunc('hour', r.created_at, 'UTC'), r.provider, r.model_requested,
               r.charged_nano
        FROM jsonb_to_recordset(r.chain) AS k (node_id uuid, scope_key text, window_id text)
        ORDER BY 2, 3, 4
        ON CONFLICT (org_id, node_id, scope_key, window_id, bucket, provider, model)
            DO UPDATE SET certain_nano = archived_spend.certain_nano + excluded.certain_nano;
    ELSE
        UPDATE archived_spend s SET certain_nano = s.certain_nano - r.charged_nano
        FROM jsonb_to_recordset(r.chain) AS k (node_id uuid, scope_key text, window_id text)
        WHERE s.org_id = r.org_id AND s.node_id = k.node_id AND s.scope_key = k.scope_key
            AND s.window_id = k.window_id AND s.provider = r.provider
            AND s.model = r.model_requested
            AND s.bucket = date_trunc('hour', r.created_at, 'UTC');
        DELETE FROM archived_spend s WHERE s.org_id = r.org_id AND s.certain_nano = 0;
    END IF;
END $$;

-- One bounded batch, atomic: either a request is in the hot tables or it is in the archive.
-- Lock order: requests, then the spool rows that ingestion locks before it looks for tombstones.
CREATE FUNCTION ug_archive_requests(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    p retention_policies;
    r reservations;
    v_now timestamptz := ug_now();
    v_before timestamptz;
    v_detail jsonb;
    v_count integer := 0;
    v_charged numeric := 0;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    SELECT * INTO p FROM retention_policies WHERE org_id = p_org AND enabled;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'retention is not enabled for %', p_org USING ERRCODE = 'UGARG';
    ELSIF p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    v_before := v_now - make_interval(days => p.request_days);
    FOR r IN SELECT x.* FROM reservations x WHERE x.org_id = p_org AND x.created_at < v_before
        AND ug_retention_block(x, v_before) IS NULL
        ORDER BY x.created_at, x.reservation_id LIMIT p_limit FOR UPDATE SKIP LOCKED
    LOOP
        PERFORM FROM spool_instances s WHERE s.org_id = p_org AND s.instance_id IN (
            SELECT e.instance_id FROM event_inbox e WHERE e.org_id = p_org
                AND e.reservation_id = r.reservation_id)
            ORDER BY s.instance_id FOR UPDATE;
        -- The row was locked after it was chosen: a fact may have arrived in between.
        CONTINUE WHEN ug_retention_block(r, v_before) IS NOT NULL;
        PERFORM ug_ensure_archive_partition(r.created_at);
        v_detail := ug_request_detail(r);
        INSERT INTO request_archive VALUES (p_org, r.reservation_id, r.created_at, v_now, v_detail,
            sha256(convert_to(v_detail::text, 'UTF8')));
        INSERT INTO request_tombstones VALUES (p_org, r.reservation_id, r.fingerprint, r.state,
            r.hold_nano, r.denied_node, r.denied_reason, r.charged_nano, r.created_at, v_now,
            r.client_lease_id, ARRAY(SELECT DISTINCT (k ->> 'node_id')::uuid
                                     FROM jsonb_array_elements(r.chain) k));
        PERFORM ug_archive_spend(r, 1);
        INSERT INTO inbox_tombstones
            SELECT e.org_id, e.event_id, e.instance_id, e.local_seq, e.payload_hash
            FROM event_inbox e WHERE e.org_id = p_org AND e.reservation_id = r.reservation_id;
        DELETE FROM event_inbox e WHERE e.org_id = p_org AND e.reservation_id = r.reservation_id;
        DELETE FROM attempts a WHERE a.org_id = p_org AND a.reservation_id = r.reservation_id;
        DELETE FROM reservation_topups t WHERE t.org_id = p_org
            AND t.reservation_id = r.reservation_id;
        {MOVE_TRANSITIONS} WHERE t.org_id = p_org
            AND t.reservation_id = r.reservation_id;
        DELETE FROM client_evidence c WHERE c.org_id = p_org
            AND c.reservation_id = r.reservation_id;
        DELETE FROM client_leases l WHERE l.org_id = p_org AND l.lease_id = r.reservation_id;
        DELETE FROM reservations x WHERE x.org_id = p_org AND x.reservation_id = r.reservation_id;
        v_count := v_count + 1;
        v_charged := v_charged + r.charged_nano;
    END LOOP;
    IF v_count > 0 THEN
        INSERT INTO retention_log (org_id, action, detail)
        VALUES (p_org, 'archive_requests', jsonb_build_object('before', v_before,
            'requests', v_count, 'charged_nano', v_charged::text));
    END IF;
    RETURN v_count;
END $$;

-- Facts of a finished request that is still in the hot tables. Its attempts keep the usage and the
-- price; the tombstone keeps the identity of the fact.
CREATE FUNCTION ug_fact_finished(e event_inbox, p_before timestamptz) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT e.quarantined_reason IS NULL AND EXISTS (
        SELECT FROM reservations r WHERE r.org_id = e.org_id
            AND r.reservation_id = e.reservation_id AND r.terminal_at < p_before
            AND ug_retention_block(r, p_before) IS NULL)
$$;

CREATE FUNCTION ug_archive_facts(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    p retention_policies;
    v_before timestamptz;
    v_ids uuid[];
    v_count integer;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    SELECT * INTO p FROM retention_policies WHERE org_id = p_org AND enabled;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'retention is not enabled for %', p_org USING ERRCODE = 'UGARG';
    ELSIF p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    v_before := ug_now() - make_interval(days => p.inbox_days);
    SELECT array_agg(x.event_id) INTO v_ids FROM (
        SELECT e.event_id FROM event_inbox e WHERE e.org_id = p_org AND e.posted_at < v_before
            AND ug_fact_finished(e, v_before)
        ORDER BY e.received_at, e.event_id LIMIT p_limit) x;
    IF v_ids IS NULL THEN
        RETURN 0;
    END IF;
    PERFORM FROM spool_instances s WHERE s.org_id = p_org AND s.instance_id IN (
        SELECT e.instance_id FROM event_inbox e WHERE e.org_id = p_org AND e.event_id = ANY (v_ids))
        ORDER BY s.instance_id FOR UPDATE;
    WITH gone AS (DELETE FROM event_inbox e WHERE e.org_id = p_org AND e.event_id = ANY (v_ids)
                  RETURNING e.org_id, e.event_id, e.instance_id, e.local_seq, e.payload_hash)
    INSERT INTO inbox_tombstones SELECT * FROM gone;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    INSERT INTO retention_log (org_id, action, detail)
    VALUES (p_org, 'archive_facts', jsonb_build_object('before', v_before, 'facts', v_count));
    RETURN v_count;
END $$;

-- The only step that destroys detail. It needs an explicit archive_days, never touches identities,
-- totals or the ledger, and records the digests of what it removed.
CREATE FUNCTION ug_drop_archive(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    p retention_policies;
    v_before timestamptz;
    v_count integer;
    v_digest text;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    SELECT * INTO p FROM retention_policies WHERE org_id = p_org AND enabled;
    IF NOT FOUND OR p.archive_days IS NULL THEN
        RETURN 0;
    ELSIF p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    v_before := ug_now() - make_interval(days => p.archive_days);
    WITH old AS (
        SELECT a.reservation_id, a.created_at FROM request_archive a
        WHERE a.org_id = p_org AND a.created_at < v_before
        ORDER BY a.created_at, a.reservation_id LIMIT p_limit
    ), gone AS (
        DELETE FROM request_archive a USING old WHERE a.org_id = p_org
            AND a.reservation_id = old.reservation_id AND a.created_at = old.created_at
        RETURNING a.reservation_id, a.digest)
    SELECT count(*), encode(sha256(coalesce(string_agg(g.digest, ''::bytea
                                                       ORDER BY g.reservation_id), '')), 'hex')
    INTO v_count, v_digest FROM gone g;
    IF v_count > 0 THEN
        INSERT INTO retention_log (org_id, action, detail)
        VALUES (p_org, 'drop_archive', jsonb_build_object('before', v_before,
            'requests', v_count, 'digest', v_digest));
    END IF;
    RETURN v_count;
END $$;

-- Months that ended and hold no row of any organization.
CREATE FUNCTION ug_drop_empty_archive_partitions() RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    v_name text;
    v_used boolean;
    v_count integer := 0;
BEGIN
    FOR v_name IN SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'usagegate.request_archive'::regclass
            AND c.relname < 'request_archive_' || to_char(ug_now() AT TIME ZONE 'UTC', 'YYYYMM')
        ORDER BY c.relname
    LOOP
        EXECUTE format('LOCK TABLE usagegate.request_archive, usagegate.%I '
                       'IN ACCESS EXCLUSIVE MODE', v_name);
        EXECUTE format('SELECT EXISTS (SELECT FROM usagegate.%I)', v_name) INTO v_used;
        IF NOT v_used THEN
            EXECUTE format('DROP TABLE usagegate.%I', v_name);
            v_count := v_count + 1;
        END IF;
    END LOOP;
    RETURN v_count;
END $$;

-- ---------------------------------------------------------------- restore
-- Bring archived requests back, exactly as they were. Used when new evidence about one arrives
-- (ingest), by operators, and for a lease together with its calls. Never destructive, so the
-- application may call it. Returns how many came back; an id whose detail was dropped stays a
-- tombstone, and the trigger on event_inbox quarantines its late facts.
CREATE FUNCTION ug_restore_requests(p_org uuid, p_ids uuid[], p_reason text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
DECLARE
    a request_archive;
    r reservations;
    v_ids uuid[];
    v_count integer := 0;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    -- A hot lease needs all of its calls (LS1).
    SELECT coalesce(array_agg(DISTINCT i), '{}') INTO v_ids FROM (
        SELECT unnest(p_ids) AS i UNION ALL
        SELECT t.reservation_id FROM request_tombstones t
        WHERE t.org_id = p_org AND t.client_lease_id = ANY (p_ids)) x;
    FOR a IN SELECT x.* FROM request_archive x
        JOIN request_tombstones t ON t.org_id = x.org_id AND t.reservation_id = x.reservation_id
            AND t.created_at = x.created_at
        WHERE x.org_id = p_org AND x.reservation_id = ANY (v_ids)
        ORDER BY x.reservation_id FOR UPDATE OF t
    LOOP
        IF a.digest <> sha256(convert_to(a.detail::text, 'UTF8')) THEN
            RAISE EXCEPTION 'the archive of % is damaged', a.reservation_id
                USING ERRCODE = 'data_corrupted';
        END IF;
        r := jsonb_populate_record(NULL::reservations, a.detail -> 'reservation');
        DELETE FROM request_tombstones t WHERE t.org_id = p_org
            AND t.reservation_id = a.reservation_id;
        INSERT INTO reservations SELECT (r).*;
        INSERT INTO attempts SELECT * FROM jsonb_populate_recordset(NULL::attempts,
            coalesce(nullif(a.detail -> 'attempts', 'null'), '[]'));
        INSERT INTO reservation_topups SELECT * FROM jsonb_populate_recordset(
            NULL::reservation_topups, coalesce(nullif(a.detail -> 'topups', 'null'), '[]'));
        INSERT INTO reservation_transitions SELECT * FROM jsonb_populate_recordset(
            NULL::reservation_transitions,
            coalesce(nullif(a.detail -> 'transitions', 'null'), '[]'));
        INSERT INTO client_evidence SELECT * FROM jsonb_populate_recordset(
            NULL::client_evidence, coalesce(nullif(a.detail -> 'evidence', 'null'), '[]'));
        IF jsonb_typeof(a.detail -> 'lease') = 'object' THEN
            INSERT INTO client_leases
            SELECT * FROM jsonb_populate_record(NULL::client_leases, a.detail -> 'lease');
        END IF;
        INSERT INTO event_inbox SELECT * FROM jsonb_populate_recordset(
            NULL::event_inbox, coalesce(nullif(a.detail -> 'facts', 'null'), '[]'));
        DELETE FROM inbox_tombstones i USING event_inbox e
        WHERE e.org_id = p_org AND e.reservation_id = a.reservation_id
            AND i.org_id = p_org AND i.event_id = e.event_id;
        PERFORM ug_archive_spend(r, -1);
        DELETE FROM request_archive x WHERE x.org_id = p_org
            AND x.reservation_id = a.reservation_id AND x.created_at = a.created_at;
        v_count := v_count + 1;
    END LOOP;
    IF v_count > 0 THEN
        INSERT INTO retention_log (org_id, action, detail)
        VALUES (p_org, 'restore', jsonb_build_object('requests', v_count, 'reason', p_reason));
    END IF;
    RETURN v_count;
END $$;
"""

READS = r"""
-- I1/I4 for an id whose request was archived: the stored decision, or a conflict.
CREATE FUNCTION ug_replay_archived(t request_tombstones, p_fingerprint bytea) RETURNS ug_decision
LANGUAGE plpgsql STABLE AS $$
BEGIN
    IF t.fingerprint <> p_fingerprint THEN
        RAISE EXCEPTION 'reservation % was admitted with different parameters', t.reservation_id
            USING ERRCODE = 'UGIDC';
    END IF;
    RETURN ROW(t.reservation_id,
               CASE WHEN t.state = 'DENIED' THEN 'denied' ELSE 'admitted' END,
               t.state, t.hold_nano, NULL, t.denied_node, t.denied_reason, true)::ug_decision;
END $$;

CREATE OR REPLACE VIEW ug_expected_hourly WITH (security_invoker=true) AS
SELECT org_id, bucket, node_id, scope_key, provider, model,
       sum(certain)::bigint AS certain_nano, sum(provisional)::bigint AS provisional_nano
FROM (
    SELECT p.org_id, p.bucket, c.node_id, c.scope_key, p.provider, p.model, p.certain,
           p.provisional
    FROM ug_posted_amounts p CROSS JOIN LATERAL jsonb_to_recordset(p.chain)
        AS c(node_id uuid, scope_key text)
    WHERE p.certain<>0 OR p.provisional<>0
    UNION ALL
    SELECT s.org_id, s.bucket, s.node_id, s.scope_key, s.provider, s.model, s.certain_nano, 0
    FROM archived_spend s
) parts GROUP BY 1,2,3,4,5,6;

-- What reports add up: requests and attempts, wherever they are stored. The archive's own columns
-- are used where it has them, so that a time range only opens the partitions of its months.
DO $$
DECLARE v_columns text;
BEGIN
    SELECT string_agg(CASE WHEN attname IN ('org_id', 'reservation_id', 'created_at')
                           THEN 'a.' ELSE 'r.' END || quote_ident(attname), ', ' ORDER BY attnum)
    INTO v_columns FROM pg_attribute
    WHERE attrelid = 'reservations'::regclass AND attnum > 0 AND NOT attisdropped;
    EXECUTE 'CREATE VIEW request_records WITH (security_invoker=true) AS '
        'SELECT * FROM reservations UNION ALL SELECT ' || v_columns || ' FROM request_archive a '
        'CROSS JOIN LATERAL jsonb_populate_record(NULL::reservations, '
        'a.detail -> ''reservation'') r';
END $$;
CREATE VIEW attempt_records WITH (security_invoker=true) AS
SELECT * FROM attempts
UNION ALL
SELECT t.* FROM request_archive a CROSS JOIN LATERAL jsonb_populate_recordset(
    NULL::attempts, CASE jsonb_typeof(a.detail -> 'attempts') WHEN 'array'
                    THEN a.detail -> 'attempts' ELSE '[]' END) t;
GRANT SELECT ON request_records, attempt_records TO usagegate_app;

REVOKE EXECUTE ON FUNCTION ug_ensure_archive_partition(timestamptz),
    ug_set_retention(uuid, boolean, integer, integer, integer, text, text),
    ug_retention_block(reservations, timestamptz), ug_retention_plan(uuid),
    ug_request_detail(reservations), ug_archive_spend(reservations, integer),
    ug_archive_requests(uuid, integer), ug_fact_finished(event_inbox, timestamptz),
    ug_archive_facts(uuid, integer), ug_drop_archive(uuid, integer),
    ug_drop_empty_archive_partitions(), ug_restore_requests(uuid, uuid[], text),
    ug_replay_archived(request_tombstones, bytea), ug_refuse_unarchived_delete(),
    ug_refuse_archived_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ug_retention_block(reservations, timestamptz), ug_retention_plan(uuid),
    ug_fact_finished(event_inbox, timestamptz), ug_restore_requests(uuid, uuid[], text),
    ug_replay_archived(request_tombstones, bytea) TO usagegate_app;
"""

ADMIT = "ug_admit(uuid,uuid,uuid,bytea,jsonb,bigint,text,text,text,text,integer,uuid,text)"
GRANT_LEASE = "ug_grant_client_lease(uuid,uuid,bytea,jsonb,text,bytea,uuid)"

# (signature, before, after), each matching exactly once; reversed by the downgrade.
PATCHES = (
    (ADMIT, "\nBEGIN\n", "\nDECLARE\n    v_archived request_tombstones;\nBEGIN\n"),
    (
        ADMIT,
        "FOR KEY SHARE;\n",
        (
            "FOR KEY SHARE;\n"
            "    IF NOT FOUND THEN\n"
            "        SELECT * INTO v_archived FROM request_tombstones\n"
            "        WHERE org_id = p_org AND reservation_id = p_reservation_id;\n"
            "        IF FOUND THEN\n"
            "            RETURN ug_replay_archived(v_archived, p_fingerprint);\n"
            "        END IF;\n"
            "    END IF;\n"
        ),
    ),
    (
        GRANT_LEASE,
        "                   true)::ug_client_lease;\n    END IF;\n",
        (
            "                   true)::ug_client_lease;\n    END IF;\n"
            "    IF EXISTS (SELECT FROM request_tombstones\n"
            "               WHERE org_id = p_org AND reservation_id = p_lease) THEN\n"
            "        RAISE EXCEPTION 'client lease % ended long ago', p_lease\n"
            "            USING ERRCODE = 'UGSTA';\n"
            "    END IF;\n"
        ),
    ),
    # A restored request keeps the durability mode it was admitted under.
    (
        "ug_reservation_durability()",
        "BEGIN\n    SELECT * INTO d FROM ug_durability();",
        (
            "BEGIN\n"
            "    IF NEW.durability_mode IS NOT NULL AND NEW.terminal_at IS NOT NULL THEN\n"
            "        RETURN NEW;\n"
            "    END IF;\n"
            "    SELECT * INTO d FROM ug_durability();"
        ),
    ),
    # Restored facts were validated before. A new fact about a request whose archived detail was
    # dropped can no longer be applied: it is kept, quarantined and alerted.
    (
        "ug_validate_inbox()",
        "BEGIN\n    IF NEW.kind='reservation_settled'",
        (
            "BEGIN\n"
            "    IF NEW.posted_at IS NOT NULL THEN RETURN NEW; END IF;\n"
            "    IF EXISTS (SELECT FROM request_tombstones t WHERE t.org_id=NEW.org_id\n"
            "               AND t.reservation_id=NEW.reservation_id) THEN\n"
            "        NEW.quarantined_reason := 'request_archived';\n"
            "    ELSIF NEW.kind='reservation_settled'"
        ),
    ),
    (
        "ug_escrow_audit(uuid)",
        "coalesce(k.spent, 0) - coalesce(l.consumed, 0) AS want_spent",
        (
            "coalesce(k.spent, 0) + coalesce(ar.certain, 0)\n"
            "                   - coalesce(l.consumed, 0) AS want_spent"
        ),
    ),
    (
        "ug_escrow_audit(uuid)",
        "        LEFT JOIN leases l USING (node_id, scope_key, window_id)\n",
        (
            "        LEFT JOIN leases l USING (node_id, scope_key, window_id)\n"
            "        LEFT JOIN (SELECT s.node_id, s.scope_key, s.window_id,\n"
            "                          sum(s.certain_nano) AS certain FROM archived_spend s\n"
            "                   WHERE s.org_id = p_org GROUP BY 1, 2, 3) ar\n"
            "            USING (node_id, scope_key, window_id)\n"
        ),
    ),
    (
        "ug_financial_audit(uuid)",
        "    UNION ALL\n    SELECT 'hourly_'||v.kind",
        (
            "    UNION ALL\n"
            "    SELECT 'archived_certain',t.reservation_id::text,l.posted,\n"
            "           t.charged_nano::numeric\n"
            "    FROM request_tombstones t CROSS JOIN LATERAL (\n"
            "        SELECT coalesce(sum(p.amount_nano) FILTER (WHERE a.kind='budget_spend'),0)\n"
            "            AS posted,\n"
            "            coalesce(sum(p.amount_nano)\n"
            "                FILTER (WHERE a.kind='provisional_charge'),0) AS provisional\n"
            "        FROM postings p JOIN ledger_accounts a\n"
            "            ON a.org_id=p.org_id AND a.account_id=p.account_id\n"
            "        WHERE p.org_id=t.org_id AND p.reservation_id=t.reservation_id) l\n"
            "    WHERE t.org_id=tenant AND (l.posted<>t.charged_nano OR l.provisional<>0)\n"
            "    UNION ALL\n    SELECT 'hourly_'||v.kind"
        ),
    ),
    (
        "ug_repair(uuid,text)",
        "coalesce(spent,0)-coalesce(consumed,0) s",
        "coalesce(spent,0)+coalesce(archived,0)-coalesce(consumed,0) s",
    ),
    (
        "ug_repair(uuid,text)",
        "LEFT JOIN leases USING(node_id,scope_key,window_id) WHERE org_id=tenant",
        (
            "LEFT JOIN leases USING(node_id,scope_key,window_id)\n"
            "            LEFT JOIN (SELECT node_id,scope_key,window_id,sum(certain_nano) archived\n"
            "                FROM archived_spend WHERE org_id=tenant GROUP BY 1,2,3) ar\n"
            "                USING(node_id,scope_key,window_id) WHERE org_id=tenant"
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
        raise RuntimeError(f"{signature} does not have the expected definition: {before[:60]}")
    bind.exec_driver_sql(source.replace(before, after), execution_options={"no_parameters": True})


def upgrade() -> None:
    functions = FUNCTIONS.replace("{MOVE_TRANSITIONS}", MOVE_TRANSITIONS)
    for sql in (TABLES, functions, READS):
        op.get_bind().exec_driver_sql(sql, execution_options={"no_parameters": True})
    for signature, before, after in PATCHES:
        _patch(signature, before, after)


# Identities of archived requests exist nowhere else: a rollback must not forget them.
DOWNGRADE = r"""
ALTER TABLE request_tombstones NO FORCE ROW LEVEL SECURITY;
ALTER TABLE inbox_tombstones NO FORCE ROW LEVEL SECURITY;
DO $$ BEGIN
    IF EXISTS (SELECT FROM request_tombstones) OR EXISTS (SELECT FROM inbox_tombstones) THEN
        RAISE EXCEPTION 'cannot downgrade: requests or facts are archived';
    END IF;
END $$;
DROP TRIGGER reservations_not_archived ON reservations;
CREATE OR REPLACE TRIGGER reservation_transitions_append_only
    BEFORE UPDATE OR DELETE ON reservation_transitions
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE OR REPLACE TRIGGER client_evidence_append_only BEFORE UPDATE OR DELETE ON client_evidence
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE OR REPLACE VIEW ug_expected_hourly WITH (security_invoker=true) AS
SELECT p.org_id,bucket,c.node_id,c.scope_key,provider,model,
       sum(certain)::bigint AS certain_nano,sum(provisional)::bigint AS provisional_nano
FROM ug_posted_amounts p CROSS JOIN LATERAL jsonb_to_recordset(p.chain)
    AS c(node_id uuid,scope_key text)
WHERE certain<>0 OR provisional<>0 GROUP BY 1,2,3,4,5,6;
DROP FUNCTION ug_replay_archived(request_tombstones, bytea),
    ug_restore_requests(uuid, uuid[], text), ug_drop_empty_archive_partitions(),
    ug_drop_archive(uuid, integer), ug_archive_facts(uuid, integer),
    ug_fact_finished(event_inbox, timestamptz), ug_archive_requests(uuid, integer),
    ug_archive_spend(reservations, integer), ug_request_detail(reservations),
    ug_retention_plan(uuid), ug_retention_block(reservations, timestamptz),
    ug_set_retention(uuid, boolean, integer, integer, integer, text, text),
    ug_ensure_archive_partition(timestamptz), ug_refuse_archived_id(),
    ug_refuse_unarchived_delete();
DROP VIEW request_records, attempt_records;
DROP TABLE archived_spend, request_archive, inbox_tombstones, request_tombstones, retention_log,
    retention_policies;
"""


def downgrade() -> None:
    for signature, before, after in reversed(PATCHES):
        _patch(signature, after, before)
    op.get_bind().exec_driver_sql(DOWNGRADE, execution_options={"no_parameters": True})
