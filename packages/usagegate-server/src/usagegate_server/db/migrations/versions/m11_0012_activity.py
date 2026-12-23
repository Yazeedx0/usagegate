from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.execute("""
    ALTER TABLE credential_activity ADD COLUMN elapsed_us bigint;
    CREATE INDEX activity_time ON credential_activity(org_id,at_time);
    CREATE VIEW admission_metrics WITH(security_invoker=true) AS
      SELECT count(*) admissions_last_minute,
       percentile_disc(0.5) within group(order by elapsed_us) as database_p50_us,
       percentile_disc(0.95) within group(order by elapsed_us) as database_p95_us,
       percentile_disc(0.99) within group(order by elapsed_us) as database_p99_us
       FROM credential_activity WHERE operation='admit' AND at_time>=now()-interval '1 minute';
    GRANT SELECT ON admission_metrics TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE credential_activity NO FORCE ROW LEVEL SECURITY;
    DO $$ BEGIN IF EXISTS(SELECT FROM credential_activity WHERE elapsed_us IS NOT NULL)
      THEN RAISE EXCEPTION 'cannot downgrade: credential_activity contains timings';
      END IF; END $$;
    ALTER TABLE credential_activity FORCE ROW LEVEL SECURITY;
    DROP VIEW admission_metrics;
    DROP INDEX activity_time;
    ALTER TABLE credential_activity DROP COLUMN elapsed_us;
    """)
