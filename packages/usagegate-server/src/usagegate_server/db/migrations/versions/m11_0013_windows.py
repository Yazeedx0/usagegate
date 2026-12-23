from alembic import op

# A first counter racing a window edit must be resolved again from scratch.


revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    op.execute("""
    CREATE FUNCTION ug_check_window_version() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF EXISTS (SELECT FROM budget_nodes a JOIN budget_nodes b USING(org_id,node_id)
        WHERE a.org_id=NEW.org_id AND a.node_id=NEW.node_id AND a.version=OLD.config_version
          AND b.version=NEW.config_version AND
          (a.window_kind,a.window_tz,a.window_seconds,a.window_anchor) IS DISTINCT FROM
          (b.window_kind,b.window_tz,b.window_seconds,b.window_anchor)) THEN
        RAISE EXCEPTION 'retry admission after window change' USING ERRCODE='40001';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER ug_check_window BEFORE UPDATE OF config_version ON budget_counters
    FOR EACH ROW WHEN (OLD.config_version IS DISTINCT FROM NEW.config_version)
    EXECUTE FUNCTION ug_check_window_version();
    """)


def downgrade() -> None:
    op.execute("""
    DROP TRIGGER ug_check_window ON budget_counters;
    DROP FUNCTION ug_check_window_version();
    """)
