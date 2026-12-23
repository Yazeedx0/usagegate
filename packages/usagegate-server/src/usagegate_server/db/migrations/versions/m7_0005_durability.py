from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

# M7: database durability modes, strict-budget enforcement of D5, S4 replay durability,
# topology (failover) records and failover_loss classification. FAILURE_SEMANTICS §4.6, §5;
# ARCHITECTURE §4.6; ADR-0020.
#
#   UGDUR  a strict node needs a durability mode with D = 0 (synchronous + S2/S3, attested
#          managed zero-loss, or attested single_node); the transaction is rolled back.

SQL = r"""
-- Operator attestations for what the server cannot observe (S2 promotion policy, S3 fencing,
-- a single-node deployment, a managed service documented as zero-loss). Append-only: the
-- latest row per assumption is in force; revocation is a new row with attested = false.
CREATE TABLE durability_attestations (
    attestation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    assumption     text NOT NULL
                   CHECK (assumption IN ('S2', 'S3', 'single_node', 'managed_zero_loss')),
    attested       boolean NOT NULL,
    evidence       text NOT NULL CHECK (length(evidence) BETWEEN 1 AND 2000),
    actor          text NOT NULL CHECK (length(actor) BETWEEN 1 AND 200),
    at             timestamptz NOT NULL
);
CREATE INDEX durability_attestations_latest
    ON durability_attestations (assumption, attestation_id DESC);
CREATE TRIGGER durability_attestations_append_only
    BEFORE UPDATE OR DELETE ON durability_attestations
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER durability_attestations_no_truncate
    BEFORE TRUNCATE ON durability_attestations
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- One row per (cluster, timeline) the API has served from. The first row is the baseline; a
-- later row is a topology change (failover/promotion, or a different cluster).
CREATE TABLE db_topology_events (
    event_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at                timestamptz NOT NULL,
    system_identifier bigint NOT NULL,
    timeline_id       integer NOT NULL CHECK (timeline_id >= 1),
    durability_mode   text NOT NULL,
    detail            jsonb NOT NULL DEFAULT '{}',
    UNIQUE (system_identifier, timeline_id)
);
CREATE TRIGGER db_topology_events_append_only
    BEFORE UPDATE OR DELETE ON db_topology_events
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER db_topology_events_no_truncate
    BEFORE TRUNCATE ON db_topology_events
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- Both tables describe the deployment, not a tenant: every tenant's admissions run under the
-- same database. RLS stays forced like on every table (no table silently escapes the policy
-- review); the policy admits every row, and privileges restrict writes: the application role
-- only reads, attestations are written by the owner (operator CLI), topology events only by
-- ug_record_topology (SECURITY DEFINER, identity read from the server).
ALTER TABLE durability_attestations ENABLE ROW LEVEL SECURITY;
ALTER TABLE durability_attestations FORCE ROW LEVEL SECURITY;
CREATE POLICY deployment_wide ON durability_attestations USING (true) WITH CHECK (true);
ALTER TABLE db_topology_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE db_topology_events FORCE ROW LEVEL SECURITY;
CREATE POLICY deployment_wide ON db_topology_events USING (true) WITH CHECK (true);

ALTER TABLE reservations
    ADD COLUMN durability_mode text NULL,
    ADD COLUMN durability_assumptions text[] NULL;

-- The durability mode of THIS transaction. synchronous_commit is a session/transaction
-- setting, so it is evaluated inside the admitting transaction, never cached by the API.
--   synchronous  S1 verified: fsync on, synchronous_commit on|remote_apply and a non-empty
--                synchronous_standby_names (remote_write does not survive a standby OS crash);
--                strict needs S2 and S3 attested. Or a managed service attested zero-loss
--                (S1-S3 attested together).
--   single_node  attested, verified fsync on, synchronous_commit not off, no streaming
--                replica connected (a replica could be promoted and lose the WAL suffix).
--   async        anything else: the failover term D has no a-priori bound; strict refused.
-- S5 holds for every writing transaction (a standby cannot commit writes).
CREATE FUNCTION ug_durability(OUT mode text, OUT strict_ok boolean, OUT assumptions text[])
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_sc text := current_setting('synchronous_commit');
    v_fsync boolean := current_setting('fsync') = 'on';
    v_att text[];
BEGIN
    SELECT coalesce(array_agg(t.assumption ORDER BY t.assumption)
                    FILTER (WHERE t.attested), '{}')
    INTO v_att
    FROM (SELECT DISTINCT ON (a.assumption) a.assumption, a.attested
          FROM durability_attestations a
          ORDER BY a.assumption, a.attestation_id DESC) t;

    IF v_fsync AND v_sc IN ('on', 'remote_apply')
       AND current_setting('synchronous_standby_names') <> '' THEN
        mode := 'synchronous';
        assumptions := ARRAY['S1:verified'];
        IF 'S2' = ANY (v_att) THEN assumptions := assumptions || 'S2:attested'::text; END IF;
        IF 'S3' = ANY (v_att) THEN assumptions := assumptions || 'S3:attested'::text; END IF;
        strict_ok := 'S2' = ANY (v_att) AND 'S3' = ANY (v_att);
    ELSIF 'managed_zero_loss' = ANY (v_att) AND v_fsync AND v_sc <> 'off' THEN
        mode := 'synchronous';
        assumptions := ARRAY['S1:attested', 'S2:attested', 'S3:attested'];
        strict_ok := true;
    ELSIF 'single_node' = ANY (v_att) AND v_fsync AND v_sc <> 'off'
          AND NOT EXISTS (SELECT FROM pg_stat_replication) THEN
        mode := 'single_node';
        assumptions := ARRAY['S1:verified', 'single_node:attested'];
        strict_ok := true;
    ELSE
        mode := 'async';
        assumptions := '{}';
        strict_ok := false;
    END IF;
    assumptions := assumptions || 'S5:verified'::text;
END $$;

-- Every reservation records the durability mode it was written under (ARCHITECTURE §4.6).
-- A HELD reservation on a strict chain is refused unless that mode makes D = 0 (D5). Only
-- VERIFIED bounds reach this point on strict chains (UGSTR is raised before), so the strict
-- lookup costs nothing for every other admission.
-- Orphans (ingested settlements without an admission) whose earliest fact precedes a
-- recorded topology change are flagged failover_loss: the admission is presumed lost with an
-- asynchronous WAL suffix. This is a reporting classification; the charge is the same.
CREATE FUNCTION ug_reservation_durability() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    d record;
    v_first timestamptz;
BEGIN
    SELECT * INTO d FROM ug_durability();
    NEW.durability_mode := d.mode;
    NEW.durability_assumptions := d.assumptions;
    IF NEW.state = 'HELD' AND NOT d.strict_ok AND NEW.bound_quality = 'verified'
       AND EXISTS (SELECT FROM jsonb_array_elements(NEW.chain) c
                   JOIN budget_nodes n ON n.org_id = NEW.org_id
                        AND n.node_id = (c->>'node_id')::uuid AND n.valid_to IS NULL
                   WHERE n.strict) THEN
        RAISE EXCEPTION 'strict budgets need durability mode synchronous (S1 with S2/S3 '
                        'attested) or single_node; this transaction runs in mode %', d.mode
            USING ERRCODE = 'UGDUR';
    END IF;
    IF 'orphan' = ANY (NEW.flags) THEN
        SELECT min((i.payload->>'occurred_at')::timestamptz) INTO v_first
        FROM event_inbox i WHERE i.org_id = NEW.org_id AND i.reservation_id = NEW.reservation_id;
        IF EXISTS (SELECT FROM db_topology_events e
                   WHERE e.event_id > (SELECT min(event_id) FROM db_topology_events)
                     AND e.at >= coalesce(v_first, NEW.created_at) - interval '120 seconds') THEN
            NEW.flags := ug_add_flag(NEW.flags, 'failover_loss');
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER reservation_durability BEFORE INSERT ON reservations
    FOR EACH ROW EXECUTE FUNCTION ug_reservation_durability();

-- S4 for replays. The admission replay used to be a pure read: a reservation committed only
-- locally (its synchronous-replication wait was cancelled, or it was written on an isolated
-- primary) would be acknowledged as HELD on the SDK's retry without ever reaching the standby.
-- Taking a row lock writes WAL (XLOG_HEAP_LOCK) and assigns an xid, so this transaction's
-- commit waits for synchronous replication of an LSN beyond the original commit: a replay is
-- acknowledged only once the original admission is replicated. Top-up and extend already lock
-- the reservation row FOR UPDATE.
ALTER FUNCTION ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text,
                        integer, uuid, text) RENAME TO ug_admit_core;
CREATE FUNCTION ug_admit(p_org uuid, p_reservation_id uuid, p_logical_call_id uuid,
                         p_fingerprint bytea, p_tags jsonb, p_bound bigint, p_quality text,
                         p_provider text, p_api text, p_model text, p_lease_seconds integer,
                         p_subtree uuid, p_holder text DEFAULT NULL)
RETURNS ug_decision
LANGUAGE plpgsql
SET lock_timeout = '100ms'
AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    PERFORM FROM reservations
    WHERE org_id = p_org AND reservation_id = p_reservation_id FOR KEY SHARE;
    RETURN ug_admit_core(p_org, p_reservation_id, p_logical_call_id, p_fingerprint, p_tags,
                         p_bound, p_quality, p_provider, p_api, p_model, p_lease_seconds,
                         p_subtree, p_holder);
END $$;

-- Records the (cluster, timeline) this connection writes to. Identity comes from the server,
-- never from the caller. Returns true when the pair was not seen before.
CREATE FUNCTION ug_record_topology(p_detail jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
DECLARE
    v_sysid bigint;
    v_tli integer;
    v_mode text;
BEGIN
    IF pg_is_in_recovery() THEN
        RAISE EXCEPTION 'connected to a standby' USING ERRCODE = 'read_only_sql_transaction';
    END IF;
    SELECT system_identifier INTO v_sysid FROM pg_control_system();
    v_tli := ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::integer;
    SELECT mode INTO v_mode FROM ug_durability();
    INSERT INTO db_topology_events (at, system_identifier, timeline_id, durability_mode, detail)
    VALUES (ug_now(), v_sysid, v_tli, v_mode, coalesce(p_detail, '{}'))
    ON CONFLICT (system_identifier, timeline_id) DO NOTHING;
    RETURN FOUND;
END $$;

-- Operator attestation (owner role only; recorded with the operator's evidence).
CREATE FUNCTION ug_attest(p_assumption text, p_attested boolean, p_evidence text, p_actor text)
RETURNS bigint LANGUAGE sql SET search_path = usagegate, pg_temp AS $$
    INSERT INTO durability_attestations (assumption, attested, evidence, actor, at)
    VALUES (p_assumption, p_attested, p_evidence, p_actor, ug_now())
    RETURNING attestation_id
$$;

-- failover_loss report for one organization: the measured D after an async-mode failover,
-- as far as the lost admissions' settlements have been ingested.
CREATE FUNCTION ug_failover_loss(p_org uuid)
RETURNS TABLE (reservation_id uuid, created_at timestamptz, state text, charged_nano bigint,
               uncertain_nano bigint, provider text, api text, model text)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    RETURN QUERY
    SELECT r.reservation_id, r.created_at, r.state, r.charged_nano, r.uncertain_nano,
           r.provider, r.api, r.model_requested
    FROM reservations r
    WHERE r.org_id = p_org AND 'failover_loss' = ANY (r.flags)
    ORDER BY r.created_at, r.reservation_id;
END $$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT SELECT ON durability_attestations, db_topology_events TO usagegate_app;
GRANT EXECUTE ON FUNCTION
    ug_durability(), ug_reservation_durability(), ug_record_topology(jsonb),
    ug_failover_loss(uuid),
    ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid, text),
    ug_admit_core(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, uuid,
                  text)
TO usagegate_app;
"""


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SQL, execution_options={"no_parameters": True})


# Downgrade keeps no financial facts it would discard: attestations and topology events are
# operational records, and the reservation columns are annotations. It refuses while a
# failover_loss classification exists, since dropping it would hide a reported discrepancy.
def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM reservations WHERE 'failover_loss' = ANY (flags)) THEN
                RAISE EXCEPTION 'cannot downgrade with failover_loss records';
            END IF;
        END $$;
        DROP FUNCTION ug_failover_loss(uuid), ug_attest(text, boolean, text, text),
            ug_record_topology(jsonb);
        DROP FUNCTION ug_admit(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text,
                               integer, uuid, text);
        ALTER FUNCTION ug_admit_core(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text,
                                     text, integer, uuid, text) RENAME TO ug_admit;
        DROP TRIGGER reservation_durability ON reservations;
        DROP FUNCTION ug_reservation_durability(), ug_durability();
        ALTER TABLE reservations DROP COLUMN durability_assumptions, DROP COLUMN durability_mode;
        DROP TABLE db_topology_events, durability_attestations;
    """)
