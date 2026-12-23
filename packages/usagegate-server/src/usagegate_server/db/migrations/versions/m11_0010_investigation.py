from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.execute("""
    CREATE VIEW active_holds WITH (security_invoker=true) AS
      SELECT reservation_id,org_id,created_at,deadline,provider,model_requested,hold_nano,chain
      FROM reservations WHERE state='HELD';
    CREATE VIEW outstanding_charges WITH (security_invoker=true) AS
      SELECT reservation_id,org_id,created_at,state,provider,model_requested,uncertain_at,
        uncertain_nano,provisional_nano,charged_nano,flags
      FROM reservations WHERE state IN ('UNCERTAIN','PARTIAL','PROVISIONAL');
    CREATE VIEW counter_findings WITH (security_invoker=true) AS
      SELECT * FROM ug_financial_audit(current_setting('usagegate.org_id')::uuid);
    CREATE VIEW operating_status WITH (security_invoker=true) AS
      SELECT mode,strict_ok,assumptions,
       (SELECT count(*) FROM active_holds) AS active_reservations,
       (SELECT count(*) FROM event_inbox WHERE posted_at IS NULL) AS backlog,
       (SELECT extract(epoch from now()-min(received_at))::bigint FROM event_inbox
          WHERE posted_at IS NULL) AS oldest_pending_seconds,
       (SELECT count(*) FROM event_inbox WHERE posted_at>=now()-interval '1 minute')
          AS facts_posted_last_minute,
       (SELECT max(last_seen) FROM spool_instances) AS last_spool_contact,
       (SELECT coalesce(sum(escrow_nano),0) FROM budget_counters) AS escrow_nano,
       (SELECT count(*) FROM counter_findings) AS audit_findings
      FROM ug_durability();
    GRANT SELECT ON active_holds,outstanding_charges,counter_findings,operating_status
      TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("DROP VIEW operating_status,counter_findings,outstanding_charges,active_holds")
