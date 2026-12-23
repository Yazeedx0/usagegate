from alembic import op

# Full-stack integration: bootstrap setup, request search, ledger labels, worker health.


revision = "0017"
down_revision = "0016"


def upgrade() -> None:
    op.execute(r"""
    -- One-time first administrator setup, only callable through the bootstrap-token endpoint.
    -- Keeps RLS bound to the organization and serializes concurrent bootstrap attempts.
    CREATE FUNCTION ug_setup_initial_admin(
        p_org uuid, p_login text, p_salt bytea, p_digest bytea, p_create_name text
    ) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = usagegate, pg_temp AS $$
    DECLARE
        v_login text := btrim(coalesce(p_login, ''));
        v_name text := btrim(coalesce(p_create_name, ''));
    BEGIN
        IF length(v_login) NOT BETWEEN 1 AND 128 OR length(p_salt) <> 16
           OR length(p_digest) NOT BETWEEN 16 AND 128 THEN
            RAISE EXCEPTION 'invalid bootstrap input' USING ERRCODE = 'UGARG';
        END IF;
        PERFORM set_config('usagegate.org_id', p_org::text, true);
        PERFORM pg_advisory_xact_lock(hashtextextended(p_org::text, 0));
        IF EXISTS (SELECT 1 FROM console_users WHERE org_id = p_org) THEN
            RETURN 'initialized';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM orgs WHERE org_id = p_org) THEN
            IF length(v_name) NOT BETWEEN 1 AND 256 THEN
                RETURN 'unknown_org';
            END IF;
            INSERT INTO orgs(org_id, name) VALUES (p_org, v_name);
        END IF;
        INSERT INTO console_users(org_id, login, salt, digest, role)
        VALUES (p_org, v_login, p_salt, p_digest, 'admin');
        INSERT INTO admin_history(org_id, actor, resource, target, version, reason, configuration)
        VALUES (p_org, 'bootstrap', 'user', v_login, 1, 'Initial administrator',
                '{"role":"admin"}');
        RETURN 'created';
    END $$;
    REVOKE ALL ON FUNCTION ug_setup_initial_admin(uuid, text, bytea, bytea, text) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_setup_initial_admin(uuid, text, bytea, bytea, text)
        TO usagegate_app;

    -- Worker heartbeats are tenant-visible operational telemetry.
    CREATE TABLE worker_heartbeats (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        worker text NOT NULL CHECK (length(worker) BETWEEN 1 AND 96),
        kind text NOT NULL CHECK (length(kind) BETWEEN 1 AND 64),
        at timestamptz NOT NULL DEFAULT now(),
        detail jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(detail) = 'object'),
        PRIMARY KEY (org_id, worker)
    );
    ALTER TABLE worker_heartbeats ENABLE ROW LEVEL SECURITY;
    ALTER TABLE worker_heartbeats FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON worker_heartbeats
        USING (org_id = current_setting('usagegate.org_id')::uuid)
        WITH CHECK (org_id = current_setting('usagegate.org_id')::uuid);
    GRANT SELECT, INSERT, UPDATE ON worker_heartbeats TO usagegate_app;

    -- Structured request explorer filters and time ordering.
    CREATE INDEX reservations_state_time ON reservations (org_id, state, created_at DESC);
    CREATE INDEX reservations_provider_time ON reservations (org_id, provider, created_at DESC);
    CREATE INDEX reservations_model_time ON reservations (org_id, model_requested, created_at DESC);

    -- Extended operational status. Every value is derived from recorded state; signals the
    -- server cannot observe (network latency, spool depth, lock waits) are not fabricated here.
    CREATE OR REPLACE VIEW operating_status WITH (security_invoker = true) AS
    SELECT d.mode, d.strict_ok, d.assumptions,
           (SELECT count(*) FROM active_holds) AS active_reservations,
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
              WHERE terminal_at >= now() - interval '1 minute') AS settlements_last_minute,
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
           now() AS db_time
      FROM ug_durability() d
      CROSS JOIN admission_metrics m;
    GRANT SELECT ON operating_status TO usagegate_app;

    REVOKE ALL ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_setup_initial_admin(uuid, text, bytea, bytea, text)
        TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute(r"""
    DROP VIEW operating_status;
    CREATE VIEW operating_status WITH (security_invoker = true) AS
    SELECT mode, strict_ok, assumptions,
           (SELECT count(*) FROM active_holds) AS active_reservations,
           (SELECT count(*) FROM event_inbox WHERE posted_at IS NULL) AS backlog,
           (SELECT extract(epoch FROM now() - min(received_at))::bigint FROM event_inbox
              WHERE posted_at IS NULL) AS oldest_pending_seconds,
           (SELECT count(*) FROM event_inbox WHERE posted_at >= now() - interval '1 minute')
              AS facts_posted_last_minute,
           (SELECT max(last_seen) FROM spool_instances) AS last_spool_contact,
           (SELECT coalesce(sum(escrow_nano), 0) FROM budget_counters) AS escrow_nano,
           (SELECT count(*) FROM counter_findings) AS audit_findings
      FROM ug_durability();
    DROP INDEX reservations_model_time, reservations_provider_time, reservations_state_time;
    DROP TABLE worker_heartbeats;
    DROP FUNCTION ug_setup_initial_admin(uuid, text, bytea, bytea, text);
    """)
