from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.execute("""
    CREATE TABLE admin_history(
      org_id uuid REFERENCES orgs, resource text, target text, version bigint,
      actor text NOT NULL, reason text NOT NULL CHECK(trim(reason)<>''),
      changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
      previous jsonb, configuration jsonb NOT NULL,
      PRIMARY KEY(org_id,resource,target,version));
    ALTER TABLE admin_history ENABLE ROW LEVEL SECURITY;
    ALTER TABLE admin_history FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant ON admin_history USING(org_id=current_setting('usagegate.org_id')::uuid);
    CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON admin_history
      FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
    GRANT SELECT,INSERT ON admin_history TO usagegate_app;
    CREATE VIEW current_settings WITH (security_invoker=true) AS
      SELECT DISTINCT ON(org_id,resource,target) * FROM admin_history
      ORDER BY org_id,resource,target,version DESC;
    GRANT SELECT ON current_settings TO usagegate_app;
    GRANT UPDATE(name) ON orgs TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE admin_history NO FORCE ROW LEVEL SECURITY;
    DO $$ BEGIN
        IF EXISTS (SELECT FROM admin_history) THEN
            RAISE EXCEPTION 'cannot downgrade: admin_history contains records';
        END IF;
    END $$;
    """)
    op.execute(
        "REVOKE UPDATE(name) ON orgs FROM usagegate_app;"
        " DROP VIEW current_settings; DROP TABLE admin_history"
    )
