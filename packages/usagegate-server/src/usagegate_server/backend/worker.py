import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from usagegate_server.admission import Pool
from usagegate_server.backend.jobs import process
from usagegate_server.backend.operations import Schedule, dispatch, tick
from usagegate_server.db.alerts import anomalies, evaluate, recover_terminal
from usagegate_server.db.migrate import ensure_current
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import heartbeat, organizations
from usagegate_server.worker_health import OPERATIONS_STALE_S, Progress, serve

# Background operations process.


async def main(health_port: int | None = None) -> None:
    progress = Progress("operations", OPERATIONS_STALE_S)
    pool = create_pool(PoolSettings(conninfo=os.environ["USAGEGATE_DATABASE_URL"]))
    await pool.open(wait=True)
    try:
        await ensure_current(pool)
        async with serve(progress, health_port):
            await _run(pool, progress)
    finally:
        await pool.close()


async def _run(pool: Pool, progress: Progress) -> None:
    next_scan = 0.0
    while True:
        scan = time.monotonic() >= next_scan
        if scan:
            next_scan = time.monotonic() + 3600
        orgs = await organizations(pool)
        if not orgs:
            progress.succeeded()
        for org in orgs:
            await evaluate(pool, org)
            if scan:
                await anomalies(pool, org)
                await recover_terminal(pool, org)
            folder = Path(os.getenv("USAGEGATE_IMPORT_ROOT", "/run/imports")) / str(org)
            config = folder / "schedule.json"
            try:
                if config.is_file():
                    await tick(pool, org, Schedule.model_validate_json(config.read_bytes()))
            except (ValueError, OSError):
                logging.getLogger(__name__).warning("Invalid schedule for %s", org)
            await heartbeat(pool, org, "operations", "operations", {})
            await process(pool, org)
            await dispatch(pool, org, folder)
            progress.succeeded()
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else None))
