from alembic import op

# Apply a newly priced, previously unposted exact attempt through the M5 ledger.


revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.execute("""
    CREATE FUNCTION ug_recover_price(rid uuid,eid uuid,recorded jsonb) RETURNS void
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
    REVOKE ALL ON FUNCTION ug_recover_price FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_recover_price TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION ug_recover_price")
