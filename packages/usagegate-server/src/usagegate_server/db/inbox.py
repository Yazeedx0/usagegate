import asyncio
import logging
import uuid
from typing import Any, Final

import psycopg
from psycopg.types.json import Jsonb

from usagegate_core.events import Fact, FactKind
from usagegate_server.admission import Pool
from usagegate_server.auth import Principal
from usagegate_server.db.errors import CommitUnconfirmedError, PricesChangedError
from usagegate_server.db.fairness import Work

INGEST_COMMIT_TIMEOUT_S: Final = 30.0
"""Longest wait for one ingest batch to commit, including the synchronous standby (S4)."""
MAX_SPOOL_COPIES: Final = 32
_log = logging.getLogger("usagegate.ingest")


class ConflictError(Exception):
    pass


_INSERT = """
INSERT INTO event_inbox(org_id,event_id,received_at,instance_id,local_seq,sequence,
 reservation_id,kind,attempt_no,payload,payload_hash,priced)
SELECT %s,(payload->>'event_id')::uuid,ug_now(),%s,
 (payload->>'local_seq')::bigint,(payload->>'sequence')::bigint,
 (payload->>'reservation_id')::uuid,payload->>'kind',(payload->>'attempt_no')::integer,
 payload,decode(hash,'hex'),priced
FROM jsonb_to_recordset(%s) AS f(payload jsonb,hash text,priced jsonb)
WHERE NOT EXISTS (SELECT FROM inbox_tombstones t
 WHERE t.org_id=%s AND t.event_id=(payload->>'event_id')::uuid)
ORDER BY payload->>'event_id'
ON CONFLICT DO NOTHING
"""


async def persist(
    pool: Pool,
    who: Principal,
    facts: list[Fact],
    rows: list[dict[str, Any]],
    *,
    prices: str | None = None,
) -> dict[str, str | int]:
    """Store one batch durably and return the acknowledgement the SDK deletes facts on.

    S4: the acknowledgement is returned only for a commit confirmed by synchronous
    replication. A cancelled replication wait (WARNING) or a commit that does not finish in time
    raises ``CommitUnconfirmedError``; the SDK keeps the facts and re-sends them, and the
    re-sent batch (idempotent) is acknowledged once its own commit is replicated: it always
    writes ``spool_instances``, so its commit waits for the standby.

    ``prices`` is the revision the charges in ``rows`` were computed with. If another one is
    active by now, nothing is stored and ``PricesChangedError`` is raised.
    """
    warnings: list[str] = []

    def on_notice(diagnostic: psycopg.errors.Diagnostic) -> None:
        if diagnostic.severity_nonlocalized == "WARNING":
            warnings.append(diagnostic.message_primary or "warning")

    async with pool.borrow(Work.INGEST, who.org_id) as conn:
        conn.add_notice_handler(on_notice)
        try:
            async with asyncio.timeout(INGEST_COMMIT_TIMEOUT_S):
                ack = await _persist(conn, who, facts, rows, prices)
        except TimeoutError as error:
            await conn.cancel_safe(timeout=2.0)
            raise CommitUnconfirmedError("ingest commit not confirmed in time") from error
        finally:
            conn.remove_notice_handler(on_notice)
    if warnings:
        _log.error("ingest commit returned a warning; not acknowledged", extra={"w": warnings[0]})
        raise CommitUnconfirmedError(f"ingest commit unconfirmed: {warnings[0]}")
    return ack


async def _require_scope(
    conn: psycopg.AsyncConnection[dict[str, Any]],
    org: uuid.UUID,
    subtree: uuid.UUID,
    facts: list[Fact],
) -> None:
    """Every fact must concern a reservation inside the credential's subtree.

    Offline calls have no reservation until the poster creates it, in this batch or for facts
    of an earlier one. They are judged by what decides their chain: the lease for a debit, the
    tags for an unenforced call.
    """
    ids = {f.reservation_id for f in facts}
    leases = {f.reservation_id: f.lease_id for f in facts if f.kind is FactKind.LEASE_DEBIT}
    unenforced = {
        f.reservation_id: dict(f.tags or ()) for f in facts if f.kind is FactKind.UNENFORCED_CALL
    }
    earlier = await conn.execute(
        """SELECT reservation_id,(payload->>'lease_id')::uuid AS lease_id,payload->'tags' AS tags
        FROM event_inbox WHERE org_id=%s AND reservation_id=ANY(%s)
        AND kind IN ('lease_debit','unenforced_call')""",
        (org, list(ids)),
    )
    for row in await earlier.fetchall():
        if row["lease_id"] is not None:
            leases.setdefault(row["reservation_id"], row["lease_id"])
        else:
            unenforced.setdefault(row["reservation_id"], row["tags"])
    returned = {f.reservation_id for f in facts if f.kind is FactKind.LEASE_RETURNED}
    needed = {leases.get(rid, rid) for rid in ids - unenforced.keys()}
    cursor = await conn.execute(
        """SELECT reservation_id,ug_in_scope(org_id,%(subtree)s,chain) AS allowed FROM reservations
        WHERE org_id=%(org)s AND reservation_id=ANY(%(ids)s)
        UNION ALL
        SELECT reservation_id,ug_in_scope(org_id,%(subtree)s,(SELECT coalesce(jsonb_agg(
            jsonb_build_object('node_id',n)),'[]') FROM unnest(nodes) n))
        FROM request_tombstones WHERE org_id=%(org)s AND reservation_id=ANY(%(ids)s)""",
        {"subtree": subtree, "org": org, "ids": list(needed)},
    )
    found = {row["reservation_id"]: row["allowed"] for row in await cursor.fetchall()}
    # A return for a lease that was never granted has no effect, so it may refer to nothing.
    if not all(found.values()) or needed - found.keys() - returned:
        raise PermissionError
    try:
        for tags in {tuple(sorted(tags.items())) for tags in unenforced.values()}:
            await conn.execute(
                "SELECT ug_failure_policy(%s,%s,%s)", (org, Jsonb(dict(tags)), subtree)
            )
    except psycopg.Error as error:
        if error.sqlstate in {"UGSUB", "UGNOB"}:
            raise PermissionError from error
        raise


async def _identity(
    conn: psycopg.AsyncConnection[dict[str, Any]], org: uuid.UUID, facts: list[Fact]
) -> str:
    """The instance under which this batch is stored: normally the one it names.

    A spool file that was copied while in use (VM snapshot, cloned volume) continues in two
    processes, and both number their next facts alike. Refusing the second one would leave its
    provider calls out of the ledger for good, so its facts are kept under a separate copy
    identity. That identity is not the holder of any lease and its spool proves nothing about
    dispatch (S6), so its debits are counted in full and its releases free no capacity.
    """
    instance = facts[0].instance_id
    for copy in range(MAX_SPOOL_COPIES):
        name = instance if copy == 0 else f"{instance[:80]}:copy-{copy}"
        # Serializes batches of the copies: the numbers read next cannot be taken meanwhile.
        await conn.execute(
            """INSERT INTO spool_instances VALUES (%s,%s,ug_now(),ug_now(),0)
            ON CONFLICT (org_id,instance_id) DO UPDATE SET last_seen=ug_now()""",
            (org, name),
        )
        taken = await conn.execute(
            """SELECT 1 FROM event_inbox i
            JOIN unnest(%s::bigint[],%s::uuid[]) f(local_seq,event_id) USING (local_seq)
            WHERE i.org_id=%s AND i.instance_id=%s AND i.event_id<>f.event_id
            UNION ALL
            SELECT 1 FROM inbox_tombstones i
            JOIN unnest(%s::bigint[],%s::uuid[]) f(local_seq,event_id) USING (local_seq)
            WHERE i.org_id=%s AND i.instance_id=%s AND i.event_id<>f.event_id LIMIT 1""",
            ([f.local_seq for f in facts], [f.event_id for f in facts], org, name) * 2,
        )
        if await taken.fetchone() is None:
            if copy:
                await conn.execute("SELECT ug_report_spool_copy(%s,%s,%s)", (org, instance, name))
                _log.error("spool %s is in use by more than one process", instance)
            return name
    raise ConflictError


async def _restore(
    conn: psycopg.AsyncConnection[dict[str, Any]], org: uuid.UUID, facts: list[Fact]
) -> None:
    """Bring archived requests back when something new is said about them (ADR-0024).

    A repeated delivery of a fact that was archived with its request changes nothing. If the
    archived detail was dropped, the new fact is stored quarantined, with an alert.
    """
    cursor = await conn.execute(
        """SELECT DISTINCT f.reservation_id FROM unnest(%s::uuid[],%s::uuid[])
            f(event_id,reservation_id)
        JOIN request_tombstones t ON t.org_id=%s AND t.reservation_id=f.reservation_id
        WHERE NOT EXISTS (SELECT FROM inbox_tombstones i
            WHERE i.org_id=%s AND i.event_id=f.event_id)""",
        ([f.event_id for f in facts], [f.reservation_id for f in facts], org, org),
    )
    archived = [row["reservation_id"] for row in await cursor.fetchall()]
    if archived:
        await conn.execute(
            "SELECT ug_restore_requests(%s,%s,'a new fact arrived')", (org, archived)
        )


# Generic plans: an organization that is missing from the statistics would otherwise be searched
# row by row (migration 0022).
_SETTINGS: Final = """SELECT set_config('usagegate.org_id',%s,true),
    set_config('synchronous_commit','on',true),
    set_config('plan_cache_mode','force_generic_plan',true),
    ug_price_revision(%s) AS prices"""


async def _persist(
    conn: psycopg.AsyncConnection[dict[str, Any]],
    who: Principal,
    facts: list[Fact],
    rows: list[dict[str, Any]],
    prices: str | None,
) -> dict[str, str | int]:
    instance = facts[0].instance_id
    org = who.org_id
    end = facts[-1].local_seq
    async with conn.transaction():
        settings = await conn.execute(_SETTINGS, (str(org), org))
        active = await settings.fetchone()
        if prices is not None and (active is None or active["prices"] != prices):
            raise PricesChangedError("prices changed while the batch was priced")
        if who.subtree is not None:
            await _require_scope(conn, org, who.subtree, facts)
        heard = await conn.execute(
            "SELECT last_seen FROM spool_instances WHERE org_id=%s AND instance_id=%s",
            (org, instance),
        )
        before = await heard.fetchone()
        stored_as = await _identity(conn, org, facts)
        cursor = await conn.execute(
            "SELECT max_acked_seq FROM spool_instances WHERE org_id=%s AND instance_id=%s",
            (org, stored_as),
        )
        prior = await cursor.fetchone()
        if prior is None:
            raise ConflictError
        # A copy starts at the number where the files diverged, and copies can overtake each other:
        # only the original's numbering is evidence of completeness.
        if stored_as == instance and facts[0].local_seq > prior["max_acked_seq"] + 1:
            # The spool deleted what was acknowledged. If this database lost the acknowledgement
            # (failover, restore), the missing facts never come back (migration 0023).
            last_heard = None if before is None else before["last_seen"]
            accepted = await conn.execute(
                "SELECT ug_accept_spool_gap(%s,%s,%s,%s) AS ok",
                (org, instance, last_heard, facts[0].local_seq),
            )
            row = await accepted.fetchone()
            if row is None or not row["ok"]:
                raise ConflictError
            _log.error(
                "spool %s: facts %s to %s were acknowledged and then lost by the database",
                instance,
                prior["max_acked_seq"] + 1,
                facts[0].local_seq - 1,
            )
        await _restore(conn, org, facts)
        result = await conn.execute(_INSERT, (org, stored_as, Jsonb(rows), org))
        if result.rowcount != len(rows):
            stored = await conn.execute(
                """SELECT event_id,payload_hash FROM event_inbox
                WHERE org_id=%(org)s AND event_id=ANY(%(ids)s)
                UNION ALL
                SELECT event_id,payload_hash FROM inbox_tombstones
                WHERE org_id=%(org)s AND event_id=ANY(%(ids)s)""",
                {"org": org, "ids": [f.event_id for f in facts]},
            )
            hashes = {r["event_id"]: r["payload_hash"] for r in await stored.fetchall()}
            if any(hashes.get(f.event_id) != f.payload_hash() for f in facts):
                raise ConflictError
        await conn.execute(
            """UPDATE spool_instances SET max_acked_seq=greatest(max_acked_seq,%s)
            WHERE org_id=%s AND instance_id=%s""",
            (end, org, stored_as),
        )
    return {"instance_id": instance, "local_seq": end}
