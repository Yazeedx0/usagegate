from alembic import op

# Granular scopes, delivery diagnostics/recovery, E2 evidence records and late recovery.


revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    op.execute(r"""
    ALTER TABLE api_credentials DROP CONSTRAINT api_credentials_scopes_check;
    ALTER TABLE api_credentials ADD CONSTRAINT api_credentials_scopes_check CHECK (
        scopes <@ ARRAY['admit','ingest','read','admin','budget_admin','customer_admin',
                        'pricing_admin','reconciliation_admin','credential_admin',
                        'notification_admin','agent_admin','operations_admin']
        AND cardinality(scopes)>0);

    ALTER TABLE alert_delivery ADD COLUMN error_kind text,
        ADD COLUMN status_code integer CHECK(status_code BETWEEN 100 AND 599);

    CREATE TABLE alert_redrive (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        redrive_id uuid NOT NULL DEFAULT gen_random_uuid(),
        alert_id uuid NOT NULL,
        channel text NOT NULL,
        requested_at timestamptz NOT NULL DEFAULT now(),
        consumed_at timestamptz NULL,
        actor text NOT NULL,
        reason text NOT NULL CHECK(trim(reason)<>''),
        PRIMARY KEY(org_id,redrive_id),
        FOREIGN KEY(org_id,alert_id) REFERENCES alert_outbox(org_id,alert_id)
    );
    CREATE INDEX alert_redrive_pending ON alert_redrive(org_id,alert_id,channel,requested_at)
        WHERE consumed_at IS NULL;
    ALTER TABLE alert_redrive ENABLE ROW LEVEL SECURITY;
    ALTER TABLE alert_redrive FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON alert_redrive
        USING(org_id=current_setting('usagegate.org_id')::uuid)
        WITH CHECK(org_id=current_setting('usagegate.org_id')::uuid);
    GRANT SELECT,INSERT,UPDATE ON alert_redrive TO usagegate_app;

    CREATE TABLE client_evidence (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        evidence_id uuid NOT NULL,
        reservation_id uuid NOT NULL,
        attempt_no integer NULL CHECK(attempt_no>=1),
        evidence_class text NOT NULL DEFAULT 'E2' CHECK(evidence_class='E2'),
        kind text NOT NULL CHECK(kind IN ('client_estimate')),
        amount_nano bigint NOT NULL CHECK(amount_nano BETWEEN 0 AND 1000000000000000000),
        usage jsonb NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(usage)='object'),
        source text NOT NULL CHECK(length(source) BETWEEN 1 AND 100),
        observed_at timestamptz NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        actor text NOT NULL,
        reason text NOT NULL CHECK(trim(reason)<>''),
        PRIMARY KEY(org_id,evidence_id),
        FOREIGN KEY(org_id,reservation_id) REFERENCES reservations(org_id,reservation_id),
        CHECK(attempt_no IS NULL OR attempt_no>=1)
    );
    CREATE INDEX client_evidence_reservation
        ON client_evidence(org_id,reservation_id,recorded_at);
    ALTER TABLE client_evidence ENABLE ROW LEVEL SECURITY;
    ALTER TABLE client_evidence FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON client_evidence
        USING(org_id=current_setting('usagegate.org_id')::uuid)
        WITH CHECK(org_id=current_setting('usagegate.org_id')::uuid);
    CREATE TRIGGER client_evidence_append_only BEFORE UPDATE OR DELETE ON client_evidence
        FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
    GRANT SELECT,INSERT ON client_evidence TO usagegate_app;

    -- Recovery of previously unpriced E1 usage remains possible after an operator resolution;
    -- the state guard and ug_reservation_apply post the linked correction as usual.
    CREATE OR REPLACE FUNCTION ug_recover_price(rid uuid,eid uuid,recorded jsonb) RETURNS void
      LANGUAGE plpgsql SECURITY DEFINER SET search_path=usagegate,pg_temp AS $$
    DECLARE org uuid:=current_setting('usagegate.org_id')::uuid;
            ts timestamptz:=ug_now();
            result ug_apply_out;
    BEGIN
      PERFORM 1 FROM reservations WHERE org_id=org AND reservation_id=rid
        AND state IN ('UNCERTAIN','PARTIAL','PROVISIONAL','SETTLED_RESOLVED') FOR UPDATE;
      IF NOT FOUND THEN RAISE EXCEPTION 'reservation not unresolved'; END IF;
      UPDATE attempts a SET outcome='exact',pricing=recorded,
          charged_nano=(recorded->>'settled_nanos')::bigint,unpriced_code=null
        FROM event_inbox e WHERE a.org_id=org AND a.reservation_id=rid
        AND e.org_id=org AND e.reservation_id=rid AND e.event_id=eid
        AND e.payload->>'outcome'='exact' AND e.payload->'usage'=a.usage
        AND e.posted_at IS NOT NULL AND e.quarantined_reason IS NULL
        AND a.outcome_event_id=eid AND a.unpriced_code IS NOT NULL
        AND a.outcome='uncertain' AND a.charged_nano=0 AND a.posted_nano=0;
      IF NOT FOUND THEN RAISE EXCEPTION 'no recoverable attempt'; END IF;
      result:=ug_reservation_apply(org,rid,ts,'settle',NULL,false,NULL,
          jsonb_build_object('repriced_event',eid));
      PERFORM ug_apply_parts(org,result.parts,result.rollups,ts);
    END $$;
    REVOKE ALL ON FUNCTION ug_recover_price FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_recover_price TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute(r"""
    CREATE OR REPLACE FUNCTION ug_recover_price(rid uuid,eid uuid,recorded jsonb) RETURNS void
      LANGUAGE plpgsql SECURITY DEFINER SET search_path=usagegate,pg_temp AS $$
    DECLARE org uuid:=current_setting('usagegate.org_id')::uuid;
            ts timestamptz:=ug_now();
            result ug_apply_out;
    BEGIN
      PERFORM 1 FROM reservations WHERE org_id=org AND reservation_id=rid
        AND state IN ('UNCERTAIN','PARTIAL','PROVISIONAL') FOR UPDATE;
      IF NOT FOUND THEN RAISE EXCEPTION 'reservation not unresolved'; END IF;
      UPDATE attempts a SET outcome='exact',pricing=recorded,
          charged_nano=(recorded->>'settled_nanos')::bigint,unpriced_code=null
        FROM event_inbox e WHERE a.org_id=org AND a.reservation_id=rid
        AND e.org_id=org AND e.reservation_id=rid AND e.event_id=eid
        AND e.payload->>'outcome'='exact' AND e.payload->'usage'=a.usage
        AND e.posted_at IS NOT NULL AND e.quarantined_reason IS NULL
        AND a.outcome_event_id=eid AND a.unpriced_code IS NOT NULL
        AND a.outcome='uncertain' AND a.charged_nano=0 AND a.posted_nano=0;
      IF NOT FOUND THEN RAISE EXCEPTION 'no recoverable attempt'; END IF;
      result:=ug_reservation_apply(org,rid,ts,'settle',NULL,false,NULL,
          jsonb_build_object('repriced_event',eid));
      PERFORM ug_apply_parts(org,result.parts,result.rollups,ts);
    END $$;
    DROP TABLE client_evidence;
    DROP TABLE alert_redrive;
    ALTER TABLE alert_delivery DROP COLUMN status_code,DROP COLUMN error_kind;
    ALTER TABLE api_credentials DROP CONSTRAINT api_credentials_scopes_check;
    ALTER TABLE api_credentials ADD CONSTRAINT api_credentials_scopes_check CHECK (
        scopes <@ ARRAY['admit','ingest','read','admin'] AND cardinality(scopes)>0);
    """)
