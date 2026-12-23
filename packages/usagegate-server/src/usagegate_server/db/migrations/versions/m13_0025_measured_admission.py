from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

# Admission from a measurement: the server computes the bound (ARCHITECTURE §4.2).
#
#   UGPRV  the bound was computed with prices that are no longer active. Nothing was reserved; the
#          caller computes it again. The check runs inside the admitting transaction, so a cache in
#          any API process can be stale without a reservation ever being made at other prices than
#          the ones it records.

SQL = r"""
ALTER TABLE reservations ADD COLUMN bound_basis jsonb NULL;

-- The rates each bound was computed from. They contain an organization's own prices.
CREATE TABLE cost_envelopes (
    org_id      uuid NOT NULL REFERENCES orgs,
    envelope_id text NOT NULL,
    envelope    jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org_id, envelope_id)
);
CREATE TRIGGER cost_envelopes_append_only BEFORE UPDATE OR DELETE ON cost_envelopes
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER cost_envelopes_no_truncate BEFORE TRUNCATE ON cost_envelopes
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();
ALTER TABLE cost_envelopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE cost_envelopes FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant ON cost_envelopes
    USING (org_id = current_setting('usagegate.org_id')::uuid);

-- Which activation of each catalog layer is in force: "<builtin>.<organization>".
CREATE FUNCTION ug_price_revision(p_org uuid) RETURNS text LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    RETURN (SELECT coalesce(max(h.version), 0) FROM admin_history h
            WHERE h.org_id = p_org AND h.resource = 'active' AND h.target = 'builtin')
        || '.' ||
           (SELECT coalesce(max(h.version), 0) FROM admin_history h
            WHERE h.org_id = p_org AND h.resource = 'active' AND h.target = 'organization');
END $$;

-- ug_admit for a bound that this server computed. A replay answers with the stored bound, also
-- if prices changed since (an archived request has none left, and holds nothing).
CREATE FUNCTION ug_admit_measured(
    p_org uuid, p_reservation_id uuid, p_logical_call_id uuid, p_fingerprint bytea, p_tags jsonb,
    p_bound bigint, p_quality text, p_provider text, p_api text, p_model text,
    p_lease_seconds integer, p_subtree uuid, p_holder text, p_require_verified boolean,
    p_prices text, p_basis jsonb)
RETURNS TABLE (reservation_id uuid, decision text, state text, hold_nano bigint,
               deadline timestamptz, denied_node uuid, denied_reason text, replay boolean,
               bound_nano bigint, bound_quality text)
LANGUAGE plpgsql
SET lock_timeout = '100ms'
AS $$
DECLARE
    d ug_decision;
    v_bound bigint;
    v_quality text;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF NOT EXISTS (SELECT FROM reservations r WHERE r.org_id = p_org
                   AND r.reservation_id = p_reservation_id) THEN
        IF ug_price_revision(p_org) <> p_prices THEN
            RAISE EXCEPTION 'prices changed while the bound was computed' USING ERRCODE = 'UGPRV';
        END IF;
        IF p_require_verified AND p_quality <> 'verified' THEN
            RAISE EXCEPTION 'the caller requires a VERIFIED bound, got %', p_quality
                USING ERRCODE = 'UGSTR';
        END IF;
    END IF;
    PERFORM set_config('usagegate.bound_basis', p_basis::text, true);
    d := ug_admit(p_org, p_reservation_id, p_logical_call_id, p_fingerprint, p_tags, p_bound,
                  p_quality, p_provider, p_api, p_model, p_lease_seconds, p_subtree, p_holder);
    PERFORM set_config('usagegate.bound_basis', '', true);
    SELECT r.bound_nano, r.bound_quality INTO v_bound, v_quality FROM reservations r
    WHERE r.org_id = p_org AND r.reservation_id = p_reservation_id;
    RETURN QUERY SELECT d.reservation_id, d.decision, d.state, d.hold_nano, d.deadline,
                        d.denied_node, d.denied_reason, d.replay,
                        coalesce(v_bound, p_bound), coalesce(v_quality, p_quality);
END $$;

REVOKE EXECUTE ON FUNCTION
    ug_price_revision(uuid),
    ug_admit_measured(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer,
                      uuid, text, boolean, text, jsonb)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    ug_price_revision(uuid),
    ug_admit_measured(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer,
                      uuid, text, boolean, text, jsonb)
TO usagegate_app;
GRANT SELECT, INSERT ON cost_envelopes TO usagegate_app;
"""

_ADMIT = (
    "ug_admit_core(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text, text, integer, "
    "uuid, text)"
)
_OFFLINE = "ug_apply_offline_call(uuid, event_inbox, timestamptz)"
_BASIS = "nullif(current_setting('usagegate.bound_basis', true), '')::jsonb"
# Every reservation is inserted by one of these two functions.
PATCHES = (
    (
        _ADMIT,
        "tags, chain, deadline, created_at)",
        "tags, chain, deadline, created_at, bound_basis)",
    ),
    (
        _ADMIT,
        "p_tags, v_chain, v_deadline, v_now)",
        f"p_tags, v_chain, v_deadline, v_now,\n            {_BASIS})",
    ),
    (
        _OFFLINE,
        "client_lease_id, client_lease_seq, client_lease_nano)",
        "client_lease_id, client_lease_seq, client_lease_nano, bound_basis)",
    ),
    (
        _OFFLINE,
        "CASE WHEN v_id IS NOT NULL THEN v_covered END)",
        (
            "CASE WHEN v_id IS NOT NULL THEN v_covered END,\n"
            "            CASE WHEN v_call ? 'measurement' THEN jsonb_build_object(\n"
            "                'measurement', v_call -> 'measurement',\n"
            "                'envelope_id', v_call -> 'envelope_id') END)"
        ),
    ),
)


def _patch(signature: str, before: str, after: str) -> None:
    """Replace one fragment of an existing function, keeping its attributes and privileges."""
    bind = op.get_bind()
    source = bind.exec_driver_sql(
        "SELECT pg_get_functiondef(%s::regprocedure)", (signature,)
    ).scalar_one()
    if source.count(before) != 1:
        raise RuntimeError(f"{signature} does not have the expected definition: {before[:60]}")
    bind.exec_driver_sql(source.replace(before, after), execution_options={"no_parameters": True})


def upgrade() -> None:
    op.get_bind().exec_driver_sql(SQL, execution_options={"no_parameters": True})
    for signature, before, after in PATCHES:
        _patch(signature, before, after)


# What a bound was computed from is recorded nowhere else: a rollback must not forget it.
def downgrade() -> None:
    op.execute("""
        ALTER TABLE cost_envelopes NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE reservations NO FORCE ROW LEVEL SECURITY;
        DO $$ BEGIN
            IF EXISTS (SELECT FROM cost_envelopes)
               OR EXISTS (SELECT FROM reservations WHERE bound_basis IS NOT NULL) THEN
                RAISE EXCEPTION 'cannot downgrade: bounds were computed from measurements';
            END IF;
        END $$;
        ALTER TABLE reservations FORCE ROW LEVEL SECURITY;
        DROP FUNCTION ug_admit_measured(uuid, uuid, uuid, bytea, jsonb, bigint, text, text, text,
                                        text, integer, uuid, text, boolean, text, jsonb);
        DROP FUNCTION ug_price_revision(uuid);
        DROP TABLE cost_envelopes;
    """)
    for signature, before, after in reversed(PATCHES):
        _patch(signature, after, before)
    op.execute("ALTER TABLE reservations DROP COLUMN bound_basis")
