from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    op.execute("""
    CREATE TABLE alert_delivery(org_id uuid,alert_id uuid,channel text,attempt int,
      sent boolean,at_time timestamptz default now(),retry_at timestamptz,
      PRIMARY KEY(org_id,alert_id,channel,attempt),
      FOREIGN KEY(org_id,alert_id) REFERENCES alert_outbox);
    ALTER TABLE alert_delivery ENABLE ROW LEVEL SECURITY;
    ALTER TABLE alert_delivery FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant ON alert_delivery USING(org_id=current_setting('usagegate.org_id')::uuid);
    GRANT SELECT,INSERT ON alert_delivery TO usagegate_app;
    GRANT INSERT,UPDATE(delivered_at) ON alert_outbox TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE alert_delivery NO FORCE ROW LEVEL SECURITY;
    DO $$ BEGIN
        IF EXISTS (SELECT FROM alert_delivery) THEN
            RAISE EXCEPTION 'cannot downgrade: alert_delivery contains records';
        END IF;
    END $$;
    """)
    op.execute("""REVOKE INSERT,UPDATE(delivered_at) ON alert_outbox FROM usagegate_app;
     DROP TABLE alert_delivery""")
