from alembic import op

# Deployment metadata: schema revision visibility and restore safety anchor.


revision = "0019"
down_revision = "0018"


def upgrade() -> None:
    op.execute(r"""
    -- Serving processes must be able to check the migration head without owner privileges.
    GRANT SELECT ON alembic_version TO usagegate_app;

    -- A restore is a deployment-wide financial event. Restoring an older snapshot can rewind
    -- spent totals and reopen exhausted budgets; every restore records its manifest anchor here
    -- and leaves admissions paused until an operator completes the financial audit and resumes.
    CREATE TABLE restore_events (
        restore_id uuid PRIMARY KEY,
        backup_id text NOT NULL CHECK (length(btrim(backup_id)) > 0),
        source_revision text NULL,
        restored_at timestamptz NOT NULL DEFAULT now(),
        ledger_watermark jsonb NOT NULL DEFAULT '{}'::jsonb,
        previous_ledger_watermark jsonb NULL,
        actor text NOT NULL DEFAULT session_user,
        note text NOT NULL DEFAULT '',
        resumed_at timestamptz NULL,
        resumed_by text NULL,
        resume_note text NULL,
        CHECK (resumed_at IS NULL OR (resumed_by IS NOT NULL AND length(btrim(resumed_by)) > 0))
    );
    CREATE TRIGGER restore_events_no_delete BEFORE DELETE ON restore_events
        FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
    CREATE TRIGGER restore_events_no_truncate BEFORE TRUNCATE ON restore_events
        FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();
    """)


def downgrade() -> None:
    op.execute(r"""
    DROP TABLE restore_events;
    REVOKE SELECT ON alembic_version FROM usagegate_app;
    """)
