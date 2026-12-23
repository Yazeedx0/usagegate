from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

# A spool deletes facts once the server acknowledged them. If the database then loses that
# acknowledgement (asynchronous failover, restore of an older backup), the next batch starts after
# a gap that can never be filled. Refusing it would also refuse everything the process does from
# then on, so real spend would stay out of the ledger for good.
#
# The gap is accepted only if the database is known to have lost history since it last heard from
# that spool, and it is kept here: the facts inside it are lost, and nobody can say what they were.
# Accepting it frees no capacity: holds whose facts were lost stay until their deadline and then
# become uncertain.
UPGRADE = """
CREATE TABLE spool_gaps (
    org_id       uuid NOT NULL,
    instance_id  text NOT NULL,
    after_seq    bigint NOT NULL CHECK (after_seq >= 0),
    before_seq   bigint NOT NULL,
    cause        text NOT NULL CHECK (cause IN ('failover', 'restore')),
    last_heard   timestamptz NULL, -- NULL: the first contact itself was lost
    detected_at  timestamptz NOT NULL,
    PRIMARY KEY (org_id, instance_id, after_seq),
    FOREIGN KEY (org_id, instance_id) REFERENCES spool_instances (org_id, instance_id),
    CHECK (before_seq > after_seq + 1)
);
CREATE TRIGGER spool_gaps_append_only BEFORE UPDATE OR DELETE ON spool_gaps
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER spool_gaps_no_truncate BEFORE TRUNCATE ON spool_gaps
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();
ALTER TABLE spool_gaps ENABLE ROW LEVEL SECURITY;
ALTER TABLE spool_gaps FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON spool_gaps
    USING (org_id = current_setting('usagegate.org_id')::uuid)
    WITH CHECK (org_id = current_setting('usagegate.org_id')::uuid);
GRANT SELECT ON spool_gaps TO usagegate_app;

-- Records the gap and returns true, or returns false if nothing explains it. The caller holds the
-- row lock of the spool instance. A primary that failed may have had a faster clock than the new
-- one, hence the tolerance.
CREATE FUNCTION ug_accept_spool_gap(p_org uuid, p_instance text, p_heard timestamptz, p_next bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = usagegate, pg_temp AS $$
DECLARE
    v_cause text;
    v_acked bigint;
    v_since timestamptz := p_heard - interval '5 minutes';
BEGIN
    IF p_org IS DISTINCT FROM nullif(current_setting('usagegate.org_id', true), '')::uuid THEN
        RAISE EXCEPTION 'organization mismatch' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF EXISTS (SELECT FROM restore_events
               WHERE p_heard IS NULL OR restored_at >= v_since) THEN
        v_cause := 'restore';
    ELSIF EXISTS (SELECT FROM db_topology_events
                  WHERE (p_heard IS NULL OR at >= v_since)
                  AND event_id > (SELECT min(event_id) FROM db_topology_events)) THEN
        v_cause := 'failover';
    ELSE
        RETURN false;
    END IF;
    SELECT max_acked_seq INTO STRICT v_acked FROM spool_instances
    WHERE org_id = p_org AND instance_id = p_instance;
    INSERT INTO spool_gaps VALUES
        (p_org, p_instance, v_acked, p_next, v_cause, p_heard, ug_now());
    RETURN true;
END $$;
REVOKE EXECUTE ON FUNCTION ug_accept_spool_gap(uuid, text, timestamptz, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ug_accept_spool_gap(uuid, text, timestamptz, bigint) TO usagegate_app;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(
        """
        DROP FUNCTION ug_accept_spool_gap(uuid, text, timestamptz, bigint);
        DROP TABLE spool_gaps;
        """
    )
