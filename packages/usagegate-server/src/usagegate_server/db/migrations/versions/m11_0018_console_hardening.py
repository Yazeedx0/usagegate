from alembic import op

# Console hardening: per-user saved views and request keyset indexes.


revision = "0018"
down_revision = "0017"


def upgrade() -> None:
    op.execute(r"""
    CREATE TABLE console_saved_views (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        login text NOT NULL,
        view_id uuid NOT NULL,
        page text NOT NULL CHECK (page IN (
            'requests', 'analytics', 'budgets', 'customers', 'ledger',
            'reconciliation', 'credentials', 'alerts', 'audit'
        )),
        name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 80),
        query jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(query) = 'object'),
        version integer NOT NULL DEFAULT 1 CHECK (version > 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (org_id, login, view_id),
        FOREIGN KEY (org_id, login) REFERENCES console_users(org_id, login)
    );
    ALTER TABLE console_saved_views ENABLE ROW LEVEL SECURITY;
    ALTER TABLE console_saved_views FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON console_saved_views
        USING (org_id = current_setting('usagegate.org_id')::uuid)
        WITH CHECK (org_id = current_setting('usagegate.org_id')::uuid);
    GRANT SELECT, INSERT, UPDATE, DELETE ON console_saved_views TO usagegate_app;

    -- The reservation UUID is a deterministic tie-breaker for stable keyset pagination.
    CREATE INDEX reservations_request_keyset
        ON reservations (org_id, created_at DESC, reservation_id DESC);
    CREATE INDEX reservations_charge_keyset
        ON reservations (org_id, charged_nano DESC, created_at DESC, reservation_id DESC);
    CREATE INDEX reservations_bound_keyset
        ON reservations (org_id, bound_nano DESC, created_at DESC, reservation_id DESC);
    """)


def downgrade() -> None:
    op.execute(r"""
    DROP INDEX reservations_bound_keyset;
    DROP INDEX reservations_charge_keyset;
    DROP INDEX reservations_request_keyset;
    DROP TABLE console_saved_views;
    """)
