from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

SQL = r"""
CREATE UNIQUE INDEX inbox_local_identity ON event_inbox(org_id,instance_id,local_seq);

-- Equal prices do not imply equal usage. Retain the first accepted exact observation
-- and quarantine a later contradictory one even when the rounded totals coincide.
CREATE FUNCTION ug_check_usage_replay() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM attempts a WHERE a.org_id=NEW.org_id
        AND a.reservation_id=NEW.reservation_id AND a.attempt_no=NEW.attempt_no
        AND a.outcome='exact' AND a.outcome_event_id<>NEW.event_id
        AND a.usage IS DISTINCT FROM NEW.payload->'usage') THEN
        NEW.quarantined_reason := 'conflicting_settlement';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_usage_replay BEFORE UPDATE OF posted_at ON event_inbox
    FOR EACH ROW WHEN (NEW.kind='attempt_finished' AND NEW.payload->>'outcome'='exact'
        AND NEW.priced->>'status'='priced' AND NEW.quarantined_reason IS NULL)
    EXECUTE FUNCTION ug_check_usage_replay();

-- Serialize repairs with in-flight admissions and top-ups. A writer already holding
-- counter locks must fail quickly if the repair is waiting for those same locks.
CREATE FUNCTION ug_guard_repair() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT pg_try_advisory_xact_lock_shared(hashtextextended(NEW.org_id::text,5))
       OR (SELECT admission_paused FROM orgs WHERE org_id=NEW.org_id) THEN
        RAISE EXCEPTION 'admission paused for repair' USING ERRCODE='UGPAU';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_repair BEFORE INSERT OR UPDATE OF hold_nano ON reservations
    FOR EACH ROW WHEN (NEW.state='HELD') EXECUTE FUNCTION ug_guard_repair();

-- Preserve the partial-index plans for the three very different batch modes.
ALTER FUNCTION ug_process_batch(uuid,integer,text) SET plan_cache_mode=force_custom_plan;

-- Unknown value is represented by the original usage and pricing error. No zero ledger leg.
CREATE VIEW unpriced_suspense WITH (security_invoker=true) AS
SELECT org_id,reservation_id,attempt_no,outcome_event_id,provider,usage,unpriced_code
FROM attempts WHERE unpriced_code IS NOT NULL;
GRANT SELECT ON unpriced_suspense TO usagegate_app;

-- Invalid evidence cannot release capacity. Keep the original fact for investigation.
CREATE FUNCTION ug_validate_inbox() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind='reservation_settled' AND (NEW.payload->>'attempts')::integer=0 THEN
        NEW.quarantined_reason := 'missing_release_proof';
    ELSIF NEW.kind='reservation_released' AND (
        NEW.payload#>>'{evidence,spool_instance_id}' IS DISTINCT FROM NEW.instance_id
        OR EXISTS (SELECT FROM event_inbox i WHERE i.org_id=NEW.org_id
              AND i.reservation_id=NEW.reservation_id
              AND i.kind IN ('attempt_intent','attempt_finished'))) THEN
        NEW.quarantined_reason := 'dispatch_evidence_conflict';
    END IF;
    IF NEW.quarantined_reason IS NOT NULL THEN NEW.posted_at := ug_now(); END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER validate_inbox BEFORE INSERT ON event_inbox
    FOR EACH ROW EXECUTE FUNCTION ug_validate_inbox();

-- Retry a failed batch one event at a time. Lock the same first eligible fact before the
-- savepoint so failures cannot quarantine another worker's event. Ledger failures propagate.
CREATE FUNCTION ug_post_pending(tenant uuid, batch_size integer) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
DECLARE
    item event_inbox;
    outcome ug_apply_out;
    reason text;
    ts timestamptz := ug_now();
BEGIN
    PERFORM set_config('usagegate.org_id',tenant::text,true);
    BEGIN
        RETURN ug_process_batch(tenant,batch_size,'settle');
    EXCEPTION WHEN data_exception OR check_violation OR SQLSTATE 'UGSTA' THEN
        SELECT i.* INTO item FROM event_inbox i
        JOIN reservations r USING(org_id,reservation_id)
        WHERE i.org_id=tenant AND i.posted_at IS NULL
          AND (i.retry_after IS NULL OR i.retry_after<=ug_now())
        ORDER BY i.received_at,i.event_id LIMIT 1 FOR UPDATE OF i,r SKIP LOCKED;
        IF NOT FOUND THEN RETURN 0; END IF;
        BEGIN
            reason := ug_apply_event(tenant,item,ts);
            IF reason IS NULL THEN
                outcome := ug_reservation_apply(tenant,item.reservation_id,
                                                ts,'settle',item.event_id);
                PERFORM ug_apply_parts(tenant,outcome.parts,outcome.rollups,ts);
            END IF;
            UPDATE event_inbox SET posted_at=ts,quarantined_reason=reason
            WHERE org_id=tenant AND event_id=item.event_id;
            RETURN 1;
        EXCEPTION WHEN data_exception OR check_violation OR SQLSTATE 'UGSTA' THEN
            UPDATE event_inbox SET posted_at=ug_now(),quarantined_reason='invalid_fact:'||SQLSTATE
            WHERE org_id=tenant AND event_id=item.event_id;
            RETURN 1;
        END;
    END;
END $$;
CREATE FUNCTION ug_worker_orgs() RETURNS SETOF uuid LANGUAGE sql SECURITY DEFINER
SET search_path = usagegate, pg_temp AS $$ SELECT org_id FROM orgs ORDER BY org_id $$;

CREATE FUNCTION ug_quarantine_alert() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = usagegate, pg_temp AS $$
BEGIN
    PERFORM ug_alert(NEW.org_id, 'quarantine', 'quarantine:' || NEW.event_id,
        jsonb_build_object('event_id',NEW.event_id,'reason',NEW.quarantined_reason));
    RETURN NEW;
END $$;
CREATE TRIGGER quarantine_alert AFTER INSERT OR UPDATE OF quarantined_reason ON event_inbox
    FOR EACH ROW WHEN (NEW.quarantined_reason IS NOT NULL) EXECUTE FUNCTION ug_quarantine_alert();

-- Reconstruct only from a closing declaration carrying the routing tags. An intent alone
-- never authorizes a zero-bound reservation. Reuse the resolver and production poster.
CREATE FUNCTION ug_prepare_orphans(tenant uuid, batch_size integer) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
DECLARE
    e event_inbox;
    usage_data jsonb;
    route jsonb;
    at_time timestamptz;
    n integer := 0;
BEGIN
    PERFORM set_config('usagegate.org_id',tenant::text,true);
    FOR e IN SELECT i.* FROM event_inbox i WHERE i.org_id=tenant AND i.posted_at IS NULL
        AND i.kind='reservation_settled'
        AND NOT EXISTS(SELECT FROM reservations r WHERE r.org_id=tenant
                       AND r.reservation_id=i.reservation_id)
        ORDER BY i.reservation_id LIMIT least(batch_size,1000) FOR UPDATE SKIP LOCKED
    LOOP
        IF n=0 THEN
            PERFORM 1 FROM budget_nodes WHERE org_id=tenant AND valid_to IS NULL
                ORDER BY node_id FOR SHARE;
        END IF;
        SELECT payload->'usage' INTO usage_data FROM event_inbox
        WHERE org_id=tenant AND reservation_id=e.reservation_id AND payload ? 'usage'
        ORDER BY sequence,event_id LIMIT 1;
        at_time := coalesce((e.payload->>'occurred_at')::timestamptz,e.received_at);
        SELECT coalesce(jsonb_agg(to_jsonb(c) ORDER BY node_id,scope_key,window_id),'[]')
        INTO route FROM ug_resolve_chain(tenant,e.payload->'tags',at_time) c
        WHERE scope_key IS NOT NULL;
        INSERT INTO reservations(org_id,reservation_id,logical_call_id,fingerprint,state,
            bound_nano,hold_nano,bound_quality,provider,api,model_requested,tags,chain,
            created_at,flags,uncertain_at)
        VALUES (tenant,e.reservation_id,e.reservation_id,e.payload_hash,'UNCERTAIN',0,0,
            'partial',coalesce(usage_data->>'provider','unknown'),
            coalesce(usage_data->>'api','unknown'),coalesce(usage_data->>'model_requested','unknown'),
            e.payload->'tags',route,at_time,ARRAY['orphan'],ug_now())
        ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN CONTINUE; END IF;
        INSERT INTO budget_counters(org_id,node_id,scope_key,window_id,window_start,
            window_end,limit_nano,config_version,suspended,escrow_on,escrow_grant_nano,
            escrow_exact_threshold_nano,escrow_idle_seconds)
        SELECT tenant,c.node_id,c.scope_key,c.window_id,c.window_start,c.window_end,
            c.limit_nano,c.version,c.suspended,c.escrow,c.escrow_grant_nano,
            c.escrow_exact_threshold_nano,c.escrow_idle_seconds
        FROM jsonb_to_recordset(route) AS c(node_id uuid,scope_key text,window_id text,
             window_start timestamptz,window_end timestamptz,limit_nano bigint,version integer,
             suspended boolean,escrow boolean,escrow_grant_nano bigint,
             escrow_exact_threshold_nano bigint,escrow_idle_seconds integer)
        ORDER BY c.node_id,c.scope_key,c.window_id
        ON CONFLICT DO NOTHING;
        INSERT INTO reservation_transitions(org_id,reservation_id,seq,to_state,cause_kind,at,detail)
        VALUES (tenant,e.reservation_id,1,'UNCERTAIN','orphan',ug_now(),'{}');
        PERFORM ug_alert(tenant,'orphan','orphan:'||e.reservation_id,
            jsonb_build_object('reservation_id',e.reservation_id));
        n := n+1;
    END LOOP;
    RETURN n;
END $$;

-- Source amounts are independent of both the rollup and counter tables.
CREATE VIEW ug_posted_amounts WITH (security_invoker=true) AS
SELECT r.org_id,r.reservation_id,r.chain,r.provider,r.model_requested AS model,
       date_trunc('hour',r.created_at,'UTC') AS bucket,
       coalesce(sum(p.amount_nano) FILTER (WHERE a.kind='budget_spend'),0) AS certain,
       coalesce(sum(p.amount_nano) FILTER (WHERE a.kind='provisional_charge'),0) AS provisional
FROM reservations r
LEFT JOIN postings p USING (org_id,reservation_id)
LEFT JOIN ledger_accounts a ON a.org_id=p.org_id AND a.account_id=p.account_id
GROUP BY r.org_id,r.reservation_id;

CREATE VIEW ug_expected_hourly WITH (security_invoker=true) AS
SELECT p.org_id,bucket,c.node_id,c.scope_key,provider,model,
       sum(certain)::bigint AS certain_nano,sum(provisional)::bigint AS provisional_nano
FROM ug_posted_amounts p CROSS JOIN LATERAL jsonb_to_recordset(p.chain)
    AS c(node_id uuid,scope_key text)
WHERE certain<>0 OR provisional<>0 GROUP BY 1,2,3,4,5,6;

CREATE FUNCTION ug_financial_audit(tenant uuid)
RETURNS TABLE(check_name text,subject text,expected numeric,actual numeric)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM set_config('usagegate.org_id',tenant::text,true);
    RETURN QUERY SELECT * FROM ug_escrow_audit(tenant)
    UNION ALL
    SELECT 'reservation_'||v.kind,p.reservation_id::text,v.want,v.got::numeric
    FROM ug_posted_amounts p JOIN reservations r USING(org_id,reservation_id)
    CROSS JOIN LATERAL (VALUES ('certain',p.certain,r.charged_nano),
                              ('provisional',p.provisional,r.provisional_nano)) v(kind,want,got)
    WHERE p.org_id=tenant AND v.want<>v.got
    UNION ALL
    SELECT 'reservation_exposure',r.reservation_id::text,v.want::numeric,r.uncertain_nano::numeric
    FROM reservations r CROSS JOIN LATERAL (SELECT CASE
        WHEN r.state IN ('UNCERTAIN','PARTIAL') THEN greatest(r.hold_nano-r.charged_nano,0)
        ELSE 0 END AS want) v
    WHERE r.org_id=tenant AND r.uncertain_nano<>v.want
    UNION ALL
    SELECT 'reservation_counter',r.reservation_id::text,1::numeric,0::numeric
    FROM reservations r CROSS JOIN LATERAL jsonb_to_recordset(r.chain)
        AS c(node_id uuid,scope_key text,window_id text)
    WHERE r.org_id=tenant AND r.state<>'DENIED' AND NOT EXISTS
        (SELECT FROM budget_counters b WHERE b.org_id=tenant AND b.node_id=c.node_id
         AND b.scope_key=c.scope_key AND b.window_id=c.window_id)
    UNION ALL
    SELECT 'hourly_'||v.kind,jsonb_build_array(bucket,node_id,scope_key,provider,model)::text,
           coalesce(v.want,0)::numeric,coalesce(v.got,0)::numeric
    FROM ug_expected_hourly h FULL JOIN spend_hourly s
        USING(org_id,bucket,node_id,scope_key,provider,model)
    CROSS JOIN LATERAL (VALUES ('certain',h.certain_nano,s.certain_nano),
        ('provisional',h.provisional_nano,s.provisional_nano)) v(kind,want,got)
    WHERE org_id=tenant AND coalesce(v.want,0)<>coalesce(v.got,0);
END $$;

CREATE TABLE repair_log(org_id uuid REFERENCES orgs, repair_id uuid DEFAULT gen_random_uuid(),
    repaired_at timestamptz NOT NULL DEFAULT now(), actor text NOT NULL DEFAULT session_user,
    reason text NOT NULL, differences jsonb NOT NULL, PRIMARY KEY(org_id,repair_id));
ALTER TABLE repair_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE repair_log FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON repair_log
    USING (org_id=current_setting('usagegate.org_id')::uuid);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON repair_log
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER immutable_truncate BEFORE TRUNCATE ON repair_log
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- Owner only, after a committed admission pause. Lock all existing keys and leases in
-- production order. A failed check leaves the pause in place for investigation.
CREATE FUNCTION ug_repair(tenant uuid, justification text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    k record;
    differences jsonb;
BEGIN
    PERFORM set_config('usagegate.org_id',tenant::text,true);
    IF coalesce(btrim(justification),'')='' OR NOT EXISTS
       (SELECT FROM orgs WHERE org_id=tenant AND admission_paused FOR UPDATE) THEN
        RAISE EXCEPTION 'pause admissions and provide a repair reason';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(tenant::text,5));
    FOR k IN SELECT node_id,scope_key,window_id FROM budget_counters WHERE org_id=tenant
        ORDER BY 1,2,3
    LOOP
        PERFORM 1 FROM escrow_leases WHERE org_id=tenant AND node_id=k.node_id
            AND scope_key=k.scope_key AND window_id=k.window_id ORDER BY lease_id FOR UPDATE;
        PERFORM 1 FROM budget_counters WHERE org_id=tenant AND node_id=k.node_id
            AND scope_key=k.scope_key AND window_id=k.window_id FOR UPDATE;
    END LOOP;
    SELECT jsonb_agg(to_jsonb(a)) INTO differences FROM ug_financial_audit(tenant) a;
    IF EXISTS(SELECT FROM ug_financial_audit(tenant) WHERE check_name LIKE 'reservation%'
              OR check_name LIKE 'lease%') THEN
        RAISE EXCEPTION 'source mismatch requires investigation';
    END IF;
    WITH direct AS (
        SELECT c.node_id,c.scope_key,c.window_id,
            sum(CASE WHEN r.state='HELD' THEN r.hold_nano-coalesce(c.lease_nano,0)
                     ELSE 0 END) held,
            sum(r.uncertain_nano) uncertain,sum(p.certain+p.provisional) spent,
            sum(p.provisional) provisional
        FROM reservations r JOIN ug_posted_amounts p USING(org_id,reservation_id)
        CROSS JOIN LATERAL jsonb_to_recordset(r.chain)
            AS c(node_id uuid,scope_key text,window_id text,lease_nano bigint)
        WHERE r.org_id=tenant GROUP BY 1,2,3
    ), leases AS (
        SELECT node_id,scope_key,window_id,sum(amount_nano) escrow,sum(consumed_nano) consumed
        FROM escrow_leases WHERE org_id=tenant GROUP BY 1,2,3
    ), totals AS (
        SELECT node_id,scope_key,window_id,coalesce(held,0)+coalesce(escrow,0) h,
            coalesce(escrow,0) e,coalesce(uncertain,0) u,coalesce(spent,0)-coalesce(consumed,0) s,
            coalesce(provisional,0) p
        FROM budget_counters LEFT JOIN direct USING(node_id,scope_key,window_id)
            LEFT JOIN leases USING(node_id,scope_key,window_id) WHERE org_id=tenant
    )
    UPDATE budget_counters b SET held_nano=t.h,escrow_nano=t.e,uncertain_nano=t.u,
        spent_nano=t.s,provisional_nano=t.p FROM totals t WHERE b.org_id=tenant
        AND (b.node_id,b.scope_key,b.window_id)=(t.node_id,t.scope_key,t.window_id);
    DELETE FROM spend_hourly WHERE org_id=tenant;
    INSERT INTO spend_hourly SELECT * FROM ug_expected_hourly WHERE org_id=tenant;
    IF EXISTS(SELECT FROM ug_financial_audit(tenant)) THEN
        RAISE EXCEPTION 'repair did not restore agreement';
    END IF;
    INSERT INTO repair_log(org_id,reason,differences)
        VALUES(tenant,justification,coalesce(differences,'[]'));
    PERFORM ug_set_admission_paused(tenant,false);
END $$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT SELECT ON ug_posted_amounts,ug_expected_hourly,repair_log TO usagegate_app;
GRANT EXECUTE ON FUNCTION ug_financial_audit(uuid),ug_prepare_orphans(uuid,integer),
    ug_worker_orgs(),ug_post_pending(uuid,integer) TO usagegate_app;
"""


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SQL, execution_options={"no_parameters": True})


def downgrade() -> None:
    op.execute("""
        ALTER TABLE repair_log NO FORCE ROW LEVEL SECURITY;
        DO $$ BEGIN
            IF EXISTS(SELECT FROM repair_log) THEN
                RAISE EXCEPTION 'cannot downgrade with repair history';
            END IF;
        END $$;
        DROP TABLE repair_log;
        ALTER FUNCTION ug_process_batch(uuid,integer,text) RESET plan_cache_mode;
        DROP TRIGGER guard_repair ON reservations;
        DROP FUNCTION ug_guard_repair;
        DROP FUNCTION ug_repair,ug_financial_audit,ug_prepare_orphans,ug_worker_orgs;
        DROP VIEW ug_expected_hourly,ug_posted_amounts;
        DROP TRIGGER check_usage_replay ON event_inbox;
        DROP FUNCTION ug_check_usage_replay;
        DROP TRIGGER validate_inbox ON event_inbox;
        DROP FUNCTION ug_validate_inbox,ug_post_pending;
        DROP VIEW unpriced_suspense;
        DROP TRIGGER quarantine_alert ON event_inbox;
        DROP FUNCTION ug_quarantine_alert;
        DROP INDEX inbox_local_identity;
    """)
