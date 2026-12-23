from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

# Posting must not depend on whether ANALYZE has seen the organization yet.
#
# Every index starts with org_id. For an organization that is missing from the statistics the
# planner expects one row, so any index looks as good as the right one, and each lookup may read
# all rows of that organization: posting a burst of n facts costs n^2 until the next ANALYZE, which
# on a large table can be hours away. A generic plan is made for an average organization, not for
# the given one, and then the index that matches the whole key wins. PostgreSQL's own foreign key
# checks inside these functions follow the same setting.
#
# A session keeps a generic plan, and one made while a table was empty has the same defect. So each
# pass plans again (DISCARD PLANS, a few ms), which limits a bad choice to one small batch.
SIGNATURE = "ug_process_batch(uuid,integer,text)"
OTHERS = (
    "ug_post_pending(uuid,integer)",
    "ug_post_offline_facts(uuid,integer)",
    "ug_prepare_orphans(uuid,integer)",
    "ug_compact(uuid,integer)",
    # Deferred: they run at commit, outside the settings of the function that wrote the rows.
    "ug_check_journal_balanced()",
    "ug_check_journal_has_legs()",
)

BEFORE = """    FOR rid IN
        SELECT r.reservation_id FROM reservations r
        WHERE r.org_id = p_org AND CASE p_mode
            WHEN 'settle' THEN r.reservation_id IN (
                SELECT i.reservation_id FROM event_inbox i
                WHERE i.org_id = p_org AND i.event_id = ANY(ids))
            WHEN 'deadline' THEN r.state = 'HELD' AND r.deadline <= ts
            ELSE r.state IN ('UNCERTAIN','PARTIAL') AND r.uncertain_at <= ts -
                (SELECT make_interval(secs => uncertain_settle_after_seconds)
                 FROM orgs WHERE org_id = p_org)
        END
        ORDER BY CASE p_mode WHEN 'deadline' THEN r.deadline
                            WHEN 'provisional' THEN r.uncertain_at END, r.reservation_id
        LIMIT p_limit FOR UPDATE SKIP LOCKED
    LOOP
"""
# One query per mode, each with its own (partial) index.
AFTER = """    IF p_mode = 'settle' THEN
        SELECT array_agg(q.reservation_id ORDER BY q.reservation_id) INTO rids FROM (
            SELECT r.reservation_id FROM reservations r
            WHERE r.org_id = p_org AND r.reservation_id = ANY (ARRAY(
                SELECT DISTINCT i.reservation_id FROM event_inbox i
                WHERE i.org_id = p_org AND i.event_id = ANY(ids)))
            ORDER BY r.reservation_id LIMIT p_limit FOR UPDATE SKIP LOCKED
        ) q;
    ELSIF p_mode = 'deadline' THEN
        SELECT array_agg(q.reservation_id ORDER BY q.deadline, q.reservation_id) INTO rids FROM (
            SELECT r.reservation_id, r.deadline FROM reservations r
            WHERE r.org_id = p_org AND r.state = 'HELD' AND r.deadline <= ts
            ORDER BY r.deadline, r.reservation_id LIMIT p_limit FOR UPDATE SKIP LOCKED
        ) q;
    ELSE
        SELECT array_agg(q.reservation_id ORDER BY q.uncertain_at, q.reservation_id)
        INTO rids FROM (
            SELECT r.reservation_id, r.uncertain_at FROM reservations r
            WHERE r.org_id = p_org AND r.state IN ('UNCERTAIN','PARTIAL') AND r.uncertain_at <= ts -
                (SELECT make_interval(secs => uncertain_settle_after_seconds)
                 FROM orgs WHERE org_id = p_org)
            ORDER BY r.uncertain_at, r.reservation_id LIMIT p_limit FOR UPDATE SKIP LOCKED
        ) q;
    END IF;
    FOREACH rid IN ARRAY coalesce(rids, '{}')
    LOOP
"""
_SCOPE = "    PERFORM set_config('usagegate.org_id', p_org::text, true);\n"
PATCHES = (
    ("    rid uuid;\n", "    rid uuid;\n    rids uuid[];\n"),
    (_SCOPE, _SCOPE + "    DISCARD PLANS;\n"),
    (BEFORE, AFTER),
)


def _patch(*fragments: tuple[str, str]) -> None:
    bind = op.get_bind()
    source = bind.exec_driver_sql(
        "SELECT pg_get_functiondef(%s::regprocedure)", (SIGNATURE,)
    ).scalar_one()
    for before, after in fragments:
        if source.count(before) != 1:
            raise RuntimeError(f"{SIGNATURE} does not have the expected definition: {before[:60]}")
        source = source.replace(before, after)
    bind.exec_driver_sql(source, execution_options={"no_parameters": True})


def upgrade() -> None:
    _patch(*PATCHES)
    for signature in (SIGNATURE, *OTHERS):
        op.execute(f"ALTER FUNCTION {signature} SET plan_cache_mode = force_generic_plan")
        op.execute(f"ALTER FUNCTION {signature} SET enable_seqscan = off")


def downgrade() -> None:
    for signature in OTHERS:
        op.execute(f"ALTER FUNCTION {signature} RESET plan_cache_mode")
        op.execute(f"ALTER FUNCTION {signature} RESET enable_seqscan")
    op.execute(f"ALTER FUNCTION {SIGNATURE} RESET enable_seqscan")
    op.execute(f"ALTER FUNCTION {SIGNATURE} SET plan_cache_mode = force_custom_plan")
    _patch(*((after, before) for before, after in reversed(PATCHES)))
