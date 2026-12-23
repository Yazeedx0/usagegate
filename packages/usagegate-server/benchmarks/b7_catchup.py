import argparse
import asyncio
import secrets
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx
import uvicorn
from builders import settlement_facts as facts
from conftest import Tenant
from pg_harness import create_database, start_cluster

from usagegate_core.admission import new_reservation_id
from usagegate_core.spool import Shipper, Spool
from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.db.pool import PoolSettings, create_pool


async def measure(tenant: Tenant, spool: Spool, calls: int) -> None:
    pool = create_pool(PoolSettings(conninfo=tenant.database.app_dsn))
    await pool.open(wait=True)
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
    app = create_app(AdmissionStore(pool), Authenticator(pool, pepper))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("API failed to start")
                await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                trust_env=False,
                headers={"Authorization": f"Bearer {key.token}"},
                timeout=60,
            ) as http:
                shipper = Shipper(spool, http)
                start = monotonic()
                while await shipper.once():
                    pass
                seconds = monotonic() - start
            if tenant.query("SELECT count(*) AS n FROM event_inbox") != [{"n": calls * 3}]:
                raise RuntimeError("incomplete delivery")
            print(calls * 3, "events", seconds, "seconds", calls * 3 / seconds, "events/s")
        finally:
            server.should_exit = True
            await task
            await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--calls", type=int, default=10000)
    args = parser.parse_args()
    cluster = start_cluster()
    try:
        tenant = Tenant(create_database(cluster))
        with TemporaryDirectory() as path:
            spool = Spool(Path(path) / "backlog.db")
            try:
                for _ in range(args.calls):
                    spool.append(*facts(new_reservation_id()))
                asyncio.run(measure(tenant, spool, args.calls))
            finally:
                spool.close()
    finally:
        cluster.stop()


if __name__ == "__main__":
    main()
