import asyncio
import logging
import uuid

import psycopg

from usagegate_server.admission import Pool
from usagegate_server.db.alerts import evaluate
from usagegate_server.db.migrate import ensure_current
from usagegate_server.db.poster import audit, heartbeat, organizations, process
from usagegate_server.worker_health import SETTLEMENT_STALE_S, Progress

_log = logging.getLogger(__name__)


async def worker(
    pool: Pool,
    limit: int,
    *,
    once: bool = False,
    audit_only: bool = False,
    progress: Progress | None = None,
) -> int:
    await ensure_current(pool)
    progress = progress or Progress("settlement", SETTLEMENT_STALE_S)
    next_scan = 0.0
    last_beat: dict[object, float] = {}
    while True:
        now = asyncio.get_running_loop().time()
        should_scan = now >= next_scan
        if should_scan:
            next_scan = now + 30
        count = 0
        orgs = await organizations(pool)
        if not orgs:
            progress.succeeded()
        for org in orgs:
            try:
                if last_beat.get(org, 0.0) + 10.0 <= now:
                    await heartbeat(pool, org, "settlement", "settlement", {"limit": limit})
                    last_beat[org] = now
                if audit_only:
                    done = await _audit(pool, org)
                else:
                    done = await _settle(pool, org, limit, alerts=once or should_scan)
            except psycopg.Error:
                if once or audit_only:
                    raise
                _log.exception("settlement pass failed for %s", org)
                progress.failed()
            else:
                count += done
                progress.succeeded(done)
        if once or audit_only:
            return count
        if not count:
            await asyncio.sleep(0.5)


async def _settle(pool: Pool, org: uuid.UUID, limit: int, *, alerts: bool) -> int:
    done = await process(pool, org, limit)
    if alerts:
        await evaluate(pool, org)
    return done


async def _audit(pool: Pool, org: uuid.UUID) -> int:
    differences = await audit(pool, org)
    if differences:
        _log.error("financial audit failed for %s: %s", org, differences)
    return len(differences)
