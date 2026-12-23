import uuid
from dataclasses import dataclass
from typing import Any, Final

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

# SQL for durability modes, attestations and topology (FAILURE_SEMANTICS §5, ADR-0020).
# The decisions themselves are made in the database (ug_durability() in every admitting
# transaction); these functions read and record, for the API worker's topology view and the
# operator CLI.

_SNAPSHOT: Final = """
SELECT pg_is_in_recovery() AS in_recovery,
       (SELECT system_identifier FROM pg_control_system()) AS system_identifier,
       CASE WHEN pg_is_in_recovery() THEN NULL
            ELSE ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::integer
       END AS timeline_id,
       d.mode, d.strict_ok, d.assumptions
FROM ug_durability() d
"""
_RECORD: Final = "SELECT ug_record_topology(%(detail)s) AS new"
_ATTEST: Final = "SELECT usagegate.ug_attest(%s, %s, %s, %s)"
_MODE: Final = "SELECT mode, strict_ok FROM usagegate.ug_durability()"
_FAILOVER_LOSS: Final = "SELECT * FROM usagegate.ug_failover_loss(%s)"


class StandbyConnectionError(psycopg.OperationalError):
    """The connection reached a server in recovery (S5): it must never serve admissions."""


class StalePrimaryError(psycopg.OperationalError):
    """The connection reached a primary on an older timeline than one already seen."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    system_identifier: int
    timeline_id: int
    durability_mode: str
    strict_ok: bool
    assumptions: tuple[str, ...]

    @property
    def identity(self) -> tuple[int, int]:
        return (self.system_identifier, self.timeline_id)


async def snapshot(conn: AsyncConnection[dict[str, Any]]) -> Snapshot:
    """Identity and durability of the server behind ``conn``; refuses a standby (S5)."""
    cursor = await conn.execute(_SNAPSHOT)
    row = await cursor.fetchone()
    if row is None or row["in_recovery"]:
        raise StandbyConnectionError("connected to a server in recovery; refusing it (S5)")
    return Snapshot(
        system_identifier=row["system_identifier"],
        timeline_id=row["timeline_id"],
        durability_mode=row["mode"],
        strict_ok=row["strict_ok"],
        assumptions=tuple(row["assumptions"]),
    )


async def record_topology(
    conn: AsyncConnection[dict[str, Any]], previous: tuple[int, int] | None
) -> bool:
    """Record the server's (cluster, timeline) in ``db_topology_events``; True if it is new."""
    detail = {"previous": list(previous) if previous else None}
    cursor = await conn.execute(_RECORD, {"detail": Jsonb(detail)})
    row = await cursor.fetchone()
    return bool(row and row["new"])


def attest(
    owner_dsn: str, assumption: str, *, attested: bool, evidence: str, actor: str
) -> tuple[str, bool]:
    """Append an operator attestation (schema owner only); returns the resulting
    (mode, strict allowed) as this session sees it. The newest row per assumption decides;
    nothing is overwritten, so who claimed what, and when, stays auditable."""
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(_ATTEST, (assumption, attested, evidence, actor))
        row = conn.execute(_MODE).fetchone()
    if row is None:
        raise RuntimeError("ug_durability() returned no row")
    return row[0], row[1]


def failover_loss(dsn: str, org_id: uuid.UUID) -> list[dict[str, Any]]:
    """Reservations of ``org_id`` flagged failover_loss (the measured D), oldest first."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        return conn.execute(_FAILOVER_LOSS, (org_id,)).fetchall()


def spool_gaps(dsn: str, org_id: uuid.UUID) -> list[dict[str, Any]]:
    """Ranges of facts that the database acknowledged and then lost, oldest first."""
    with (
        psycopg.connect(dsn, row_factory=dict_row) as conn,
        conn.transaction(),
    ):
        conn.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(org_id),))
        return conn.execute(
            "SELECT * FROM usagegate.spool_gaps WHERE org_id=%s ORDER BY detected_at,instance_id",
            (org_id,),
        ).fetchall()
