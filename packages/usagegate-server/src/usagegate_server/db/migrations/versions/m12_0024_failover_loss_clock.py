from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

# Whether an orphan was lost with a failover was decided by comparing the application's clock
# (occurred_at) with the database's (topology events). An application clock more than 120 s ahead
# put every lost admission after the failover, and the loss went unreported. A fact cannot have
# occurred after the database received it, so received_at limits what a fast clock can claim.
_SIGNATURE = "ug_reservation_durability()"
_BEFORE = "min((i.payload->>'occurred_at')::timestamptz)"
_AFTER = "min(least((i.payload->>'occurred_at')::timestamptz, i.received_at))"


def _patch(before: str, after: str) -> None:
    """Replace one fragment: migrations 0020 and 0021 changed this function in the same way."""
    bind = op.get_bind()
    source = bind.exec_driver_sql(
        "SELECT pg_get_functiondef(%s::regprocedure)", (_SIGNATURE,)
    ).scalar_one()
    if source.count(before) != 1:
        raise RuntimeError(f"{_SIGNATURE} does not have the expected definition")
    bind.exec_driver_sql(source.replace(before, after), execution_options={"no_parameters": True})


def upgrade() -> None:
    _patch(_BEFORE, _AFTER)


def downgrade() -> None:
    _patch(_AFTER, _BEFORE)
