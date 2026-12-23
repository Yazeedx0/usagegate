from typing import Any, Final
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from usagegate_core.bounds import CostEnvelope
from usagegate_server.db.errors import classify
from usagegate_server.db.fairness import FairPool, Work

_ACTIVE: Final = """SELECT target, version, configuration->>'fingerprint' AS fingerprint
    FROM current_settings WHERE org_id = %(org)s AND resource = 'active'"""
_SNAPSHOT: Final = """SELECT configuration->>'snapshot' AS snapshot FROM current_settings
    WHERE org_id = %(org)s AND resource = 'active' AND target = %(layer)s
      AND configuration->>'fingerprint' = %(fingerprint)s"""
_STORE: Final = """INSERT INTO cost_envelopes (org_id, envelope_id, envelope)
    VALUES (%(org)s, %(id)s, %(envelope)s) ON CONFLICT DO NOTHING"""


async def active(pool: FairPool, org: UUID) -> dict[str, dict[str, Any]]:
    """The version and fingerprint of each activated catalog layer."""
    return {row["target"]: row for row in await _run(pool, org, _ACTIVE)}


async def snapshot(pool: FairPool, org: UUID, layer: str, fingerprint: str) -> str | None:
    """An activated catalog, or ``None`` if another one is active by now."""
    rows = await _run(pool, org, _SNAPSHOT, layer=layer, fingerprint=fingerprint)
    return rows[0]["snapshot"] if rows else None


async def store_envelope(pool: FairPool, org: UUID, envelope: CostEnvelope) -> None:
    content = Jsonb(envelope.to_json_dict())
    await _run(pool, org, _STORE, id=envelope.envelope_id, envelope=content)


async def _run(pool: FairPool, org: UUID, statement: str, **params: object) -> list[dict[str, Any]]:
    try:
        async with pool.borrow(Work.ADMISSION, org) as conn, conn.transaction():
            await conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org),))
            cursor = await conn.execute(statement, {"org": org, **params})
            return await cursor.fetchall() if cursor.description else []
    except (psycopg.Error, PoolTimeout) as error:
        raise classify(error, sent=False) from error
