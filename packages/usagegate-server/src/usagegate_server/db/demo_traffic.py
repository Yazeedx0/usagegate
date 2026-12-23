import uuid
from typing import Any

from psycopg.types.json import Jsonb

from usagegate_server.admission import Pool
from usagegate_server.db.management import tenant

# Database unit of work for the deterministic demo traffic tool.


async def create_traffic_node(
    pool: Pool, org_id: uuid.UUID, node_id: uuid.UUID, run_id: str, budget_nano: int
) -> None:
    async with tenant(pool, org_id) as conn:
        await conn.execute(
            "SELECT ug_create_node(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                org_id,
                node_id,
                None,
                f"Demo traffic {run_id[:8]}",
                Jsonb({"demo_traffic": run_id}),
                budget_nano,
                "lifetime",
                "UTC",
                None,
                None,
                False,
            ),
        )


async def node_counter(pool: Pool, org_id: uuid.UUID, node_id: uuid.UUID) -> dict[str, Any] | None:
    async with tenant(pool, org_id) as conn:
        cursor = await conn.execute(
            """SELECT limit_nano, held_nano, uncertain_nano, spent_nano
            FROM budget_counters WHERE node_id=%s AND scope_key='' AND window_id='lifetime'""",
            (node_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None
