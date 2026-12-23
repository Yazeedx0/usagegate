import asyncio
import os
import secrets
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

# A complete local UsageGate stack for end-to-end tests, benchmarks and the budget demo:
# the real admission/ingest API (`usagegate-server serve` in a subprocess, so callers can
# fork safely), real PostgreSQL (from tests/pg_harness), and the real settlement poster.

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packages" / "usagegate-server" / "tests"))

from pg_harness import Database  # noqa: E402

from usagegate_server.auth import Scope, issue_key  # noqa: E402
from usagegate_server.db.pool import PoolSettings, create_pool  # noqa: E402
from usagegate_server.db.poster import audit, process  # noqa: E402

_WORKER_APP = "usagegate-stack-worker"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@dataclass
class LocalStack:
    database: Database
    pepper: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    url: str = ""
    api_dsn: str | None = None
    """Database address of the API process alone, e.g. a proxy that can be partitioned."""
    _server: subprocess.Popen[bytes] | None = None
    _worker: subprocess.Popen[bytes] | None = None

    def start(self, *, timeout: float = 30.0) -> str:
        """Start the API; after ``stop_api`` it returns on the same address."""
        port = int(self.url.rsplit(":", 1)[1]) if self.url else _free_port()
        env = {
            **os.environ,
            "USAGEGATE_DATABASE_URL": self.api_dsn or self.database.app_dsn,
            "USAGEGATE_LISTEN_DATABASE_URL": self.api_dsn or self.database.app_dsn,
            "USAGEGATE_API_KEY_PEPPER": self.pepper.hex(),
            "USAGEGATE_POOL_MAX_SIZE": "40",
        }
        self._server = subprocess.Popen(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "usagegate_server.cli", "serve", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        self.url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._server.poll() is not None:
                raise RuntimeError("usagegate-server exited during startup")
            try:
                httpx.get(f"{self.url}/v1/admissions/{uuid.uuid4()}", timeout=1)
            except httpx.TransportError:
                time.sleep(0.05)
            else:
                return self.url
        raise RuntimeError("usagegate-server did not start")

    def start_worker(self) -> None:
        """Run the deployed settlement worker (``usagegate-server worker``) continuously."""
        self._worker = subprocess.Popen(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "usagegate_server.cli", "worker", "--dsn",
             self.database.app_dsn],
            env={**os.environ, "PGAPPNAME": _WORKER_APP},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip

    def stop_worker(self) -> None:
        if self._worker is not None:
            self._worker.terminate()
            self._worker.wait(10)
            self._worker = None
            self._wait_for_worker_sessions()

    def _wait_for_worker_sessions(self, timeout: float = 30.0) -> None:
        """Wait until PostgreSQL has ended the stopped worker's sessions.

        A backend finishes its current statement after the client is gone. Until that commits,
        the poster skips the rows it has locked, so ``post_all`` would look idle too early.
        """
        deadline = time.monotonic() + timeout
        with psycopg.connect(self.database.admin_dsn, autocommit=True) as conn:
            while conn.execute(
                "SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND application_name = %s LIMIT 1",
                (_WORKER_APP,),
            ).fetchone():
                if time.monotonic() >= deadline:
                    raise RuntimeError("the stopped worker still has a database session")
                time.sleep(0.02)

    def stop(self) -> None:
        self.stop_worker()
        self.stop_api()

    def stop_api(self) -> None:
        if self._server is not None:
            self._server.terminate()
            self._server.wait(10)
            self._server = None

    # ------------------------------------------------------------------ tenants

    def create_org(self) -> uuid.UUID:
        org = uuid.uuid4()
        with psycopg.connect(self.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO usagegate.orgs (org_id, name) VALUES (%s, %s)",
                (org, f"org-{org.hex[:8]}"),
            )
        return org

    def create_node(
        self,
        org: uuid.UUID,
        limit_nano: int,
        *,
        parent: uuid.UUID | None = None,
        selector: dict[str, str] | None = None,
        strict: bool = False,
        name: str = "node",
    ) -> uuid.UUID:
        node = uuid.uuid4()
        with psycopg.connect(self.database.app_dsn, autocommit=True) as conn:
            conn.execute(
                "SELECT ug_create_node(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (org, node, parent, name, Jsonb(selector or {}), limit_nano, "lifetime", "UTC",
                 None, None, strict),
            )  # fmt: skip
        return node

    def set_failure_policy(
        self,
        org: uuid.UUID,
        node: uuid.UUID,
        policy: str,
        *,
        amount: int | None = None,
        ttl: int | None = None,
        percent: int | None = None,
    ) -> None:
        with psycopg.connect(self.database.app_dsn, autocommit=True) as conn:
            conn.execute(
                "SELECT ug_set_failure_policy(%s, %s, %s, %s, %s, %s, %s)",
                (org, node, policy, policy == "fail_open", amount, ttl, percent),
            )

    def issue_key(self, org: uuid.UUID, scopes: frozenset[Scope] | None = None) -> str:
        async def issue() -> str:
            pool = create_pool(PoolSettings(conninfo=self.database.app_dsn, min_size=1, max_size=2))
            await pool.open(wait=True)
            try:
                key = await issue_key(
                    pool,
                    self.pepper,
                    org,
                    scopes if scopes is not None else frozenset({Scope.ADMIT, Scope.INGEST}),
                )
            finally:
                await pool.close()
            return key.token

        return asyncio.run(issue())

    def query(self, org: uuid.UUID, sql: str, *params: Any) -> list[dict[str, Any]]:
        with psycopg.connect(self.database.app_dsn, row_factory=dict_row) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org),))
            return conn.execute(sql, params).fetchall()

    def counter(self, org: uuid.UUID, node: uuid.UUID) -> dict[str, Any]:
        rows = self.query(
            org,
            "SELECT limit_nano, held_nano, uncertain_nano, spent_nano FROM budget_counters "
            "WHERE node_id = %s AND scope_key = '' AND window_id = 'lifetime'",
            node,
        )
        if not rows:  # counters are created by the first admission that touches the node
            return {"limit_nano": None, "held_nano": 0, "uncertain_nano": 0, "spent_nano": 0}
        return rows[0]

    def post_all(self, org: uuid.UUID) -> list[dict[str, Any]]:
        """Run the settlement poster until idle; return the financial audit differences."""

        async def run() -> list[dict[str, Any]]:
            pool = create_pool(PoolSettings(conninfo=self.database.app_dsn, min_size=1, max_size=4))
            await pool.open(wait=True)
            try:
                while await process(pool, org):
                    pass
                return list(await audit(pool, org))
            finally:
                await pool.close()

        return asyncio.run(run())
