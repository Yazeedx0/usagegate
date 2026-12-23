import uuid
from typing import Any

from psycopg.types.json import Jsonb

from usagegate_server.admission import Pool
from usagegate_server.db.management import Row, tenant

MAX_LIMIT = 10000


async def process(pool: Pool, org: uuid.UUID, limit: int = 250) -> int:
    """One bounded pass. Each stage commits independently and can be retried."""
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError("invalid batch limit")
    total = 0
    async with pool.connection() as conn:
        # Offline calls first: settlement and orphan recovery need their reservations.
        offline = await conn.execute("SELECT ug_post_offline_facts(%s,%s) AS n", (org, limit))
        row = await offline.fetchone()
        if row:
            total += row["n"]
        await conn.execute("SELECT ug_prepare_orphans(%s,%s)", (org, limit))
        posted = await conn.execute("SELECT ug_post_pending(%s,%s) AS n", (org, limit))
        row = await posted.fetchone()
        if row:
            total += row["n"]
        for mode in ("deadline", "provisional"):
            cursor = await conn.execute(
                "SELECT ug_process_batch(%s,%s,%s) AS n", (org, limit, mode)
            )
            row = await cursor.fetchone()
            if row:
                total += row["n"]
        result = await conn.execute("SELECT ug_compact(%s,%s) AS n", (org, limit))
        row = await result.fetchone()
        return total + (row["n"] if row else 0)


async def audit(pool: Pool, org: uuid.UUID) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        cursor = await conn.execute("SELECT * FROM ug_financial_audit(%s)", (org,))
        return await cursor.fetchall()


async def organizations(pool: Pool) -> list[uuid.UUID]:
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT ug_worker_orgs() AS id")).fetchall()
        return [row["id"] for row in rows]


async def heartbeat(
    pool: Pool, org: uuid.UUID, worker: str, kind: str, detail: Row | None = None
) -> None:
    """Record that a background worker is alive for this tenant (operational status)."""
    async with tenant(pool, org) as c:
        await c.execute(
            """insert into worker_heartbeats(org_id, worker, kind, at, detail)
            values(%s,%s,%s,now(),%s)
            on conflict(org_id,worker) do update set
              kind=excluded.kind, at=now(), detail=excluded.detail""",
            (org, worker, kind, Jsonb(detail or {})),
        )
