from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    op.execute("""
    ALTER TABLE console_users ADD COLUMN role text NOT NULL DEFAULT 'admin'
      CHECK(role IN ('admin','viewer')), ADD COLUMN subtree uuid;
    ALTER TABLE console_sessions ADD COLUMN public_id uuid DEFAULT gen_random_uuid() UNIQUE;
    GRANT INSERT,UPDATE ON console_users TO usagegate_app;
    CREATE TABLE service_jobs(org_id uuid REFERENCES orgs, id uuid DEFAULT gen_random_uuid(),
      kind text NOT NULL, actor text NOT NULL, args jsonb NOT NULL,
      status text DEFAULT 'pending',attempts integer DEFAULT 0,
      updated timestamptz DEFAULT now(),available timestamptz DEFAULT now(),
      result jsonb, PRIMARY KEY(org_id,id));
    CREATE INDEX job_due ON service_jobs(org_id,available) WHERE status IN ('pending','running');
    CREATE TABLE discussions(org_id uuid REFERENCES orgs,login text,conversation uuid,
      turn uuid DEFAULT gen_random_uuid(),created timestamptz DEFAULT now(),
      question text,answer jsonb,cancelled boolean DEFAULT false,
      PRIMARY KEY(org_id,login,conversation,turn));
    CREATE INDEX conversation_time ON discussions(org_id,login,conversation,created);
    CREATE TABLE credential_activity(org_id uuid REFERENCES orgs,key_id text,
      at_time timestamptz DEFAULT clock_timestamp(),operation text,reservation_id uuid);
    CREATE INDEX credential_calls ON credential_activity(org_id,reservation_id);
    CREATE INDEX hourly_node_time ON spend_hourly(org_id,node_id,bucket);
    CREATE INDEX request_time ON reservations(org_id,created_at);
    GRANT SELECT,INSERT,UPDATE ON service_jobs,discussions TO usagegate_app;
    GRANT SELECT,INSERT ON credential_activity TO usagegate_app;
    """)
    for table in ("service_jobs", "discussions", "credential_activity"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY tenant ON {table}
          USING(org_id=current_setting('usagegate.org_id')::uuid)""")


def downgrade() -> None:
    op.execute("""
    ALTER TABLE console_users NO FORCE ROW LEVEL SECURITY;
    ALTER TABLE service_jobs NO FORCE ROW LEVEL SECURITY;
    ALTER TABLE discussions NO FORCE ROW LEVEL SECURITY;
    ALTER TABLE credential_activity NO FORCE ROW LEVEL SECURITY;
    DO $$ BEGIN
      IF EXISTS(SELECT FROM console_users WHERE role<>'admin' OR subtree IS NOT NULL)
      OR EXISTS(SELECT FROM service_jobs) OR EXISTS(SELECT FROM discussions)
      OR EXISTS(SELECT FROM credential_activity) THEN
        RAISE EXCEPTION 'cannot downgrade: backend data exists';
      END IF;
    END $$;
    ALTER TABLE console_users FORCE ROW LEVEL SECURITY;
    DROP INDEX hourly_node_time,request_time;
    DROP TABLE service_jobs,discussions,credential_activity;
    REVOKE INSERT,UPDATE ON console_users FROM usagegate_app;
    ALTER TABLE console_sessions DROP COLUMN public_id;
    ALTER TABLE console_users DROP COLUMN role,DROP COLUMN subtree;
    """)
