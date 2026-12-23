from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.execute("""
    CREATE TABLE console_users(org_id uuid REFERENCES orgs, login text, salt bytea NOT NULL,
      digest bytea NOT NULL, enabled boolean DEFAULT true, PRIMARY KEY(org_id,login));
    CREATE TABLE console_sessions(org_id uuid, login text, id bytea, user_salt bytea NOT NULL,
      csrf text NOT NULL,
      issued timestamptz DEFAULT now(), seen timestamptz DEFAULT now(),
      PRIMARY KEY(org_id,id), FOREIGN KEY(org_id,login) REFERENCES console_users);
    CREATE TABLE login_attempts(org_id uuid REFERENCES orgs, login text,
      at_time timestamptz DEFAULT now());
    CREATE INDEX ON login_attempts(org_id,login,at_time);
    CREATE FUNCTION revoke_sessions() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=usagegate,pg_temp AS $$
    BEGIN
      DELETE FROM console_sessions WHERE org_id=OLD.org_id AND login=OLD.login;
      RETURN OLD;
    END $$;
    CREATE TRIGGER rotate AFTER UPDATE ON console_users FOR EACH ROW
      EXECUTE FUNCTION revoke_sessions();
    GRANT SELECT ON console_users TO usagegate_app;
    GRANT SELECT,INSERT,DELETE,UPDATE ON console_sessions TO usagegate_app;
    GRANT SELECT,INSERT ON login_attempts TO usagegate_app;
    """)
    for table in ("console_users", "console_sessions", "login_attempts"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY tenant ON {table}
          USING(org_id=current_setting('usagegate.org_id')::uuid)""")


def downgrade() -> None:
    op.execute("""
    ALTER TABLE console_users NO FORCE ROW LEVEL SECURITY;
    DO $$ BEGIN
        IF EXISTS (SELECT FROM console_users) THEN
            RAISE EXCEPTION 'cannot downgrade: console_users contains records';
        END IF;
    END $$;
    """)
    op.execute(
        "DROP TABLE console_sessions,login_attempts,console_users; DROP FUNCTION revoke_sessions"
    )
