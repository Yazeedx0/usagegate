import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
import pytest
from pg_harness import (
    Cluster,
    Database,
    PostgresUnavailableError,
    create_database,
    install_test_clock,
    start_cluster,
)
from psycopg.types.json import Jsonb

from usagegate_core.spool import Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.pool import PoolSettings, create_pool


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def close_spools(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close the spools of the SDK processes that a test plays. Crashed ones never close theirs."""
    spools: list[Spool] = []
    create = Spool.__init__

    def remember(self: Spool, *args: Any, **settings: Any) -> None:
        create(self, *args, **settings)
        spools.append(self)

    monkeypatch.setattr(Spool, "__init__", remember)
    yield
    for spool in spools:
        spool.close()


@pytest.fixture(scope="session")
def cluster() -> Iterator[Cluster]:
    try:
        running = start_cluster()
    except PostgresUnavailableError as error:
        if os.environ.get("USAGEGATE_REQUIRE_POSTGRES") == "1":
            pytest.fail(f"PostgreSQL required but unavailable: {error}")
        pytest.skip(f"PostgreSQL unavailable: {error}")
    yield running
    running.stop()


@pytest.fixture(scope="session")
def database(cluster: Cluster) -> Database:
    db = create_database(cluster)
    install_test_clock(db)
    return db


@contextmanager
def attested(database: Database, *assumptions: str) -> Iterator[None]:
    """Operator attestations (deployment-wide) for the duration of a test, then revoked."""

    def write(value: bool) -> None:
        with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
            # Fixture writes must not wait for a synchronous standby a test made unreachable.
            conn.execute("SET synchronous_commit = local")
            for assumption in assumptions:
                conn.execute(
                    "SELECT usagegate.ug_attest(%s, %s, %s, %s)",
                    (assumption, value, "test fixture", "pytest"),
                )

    write(value=True)
    try:
        yield
    finally:
        write(value=False)


@dataclass
class Tenant:
    """One organization with a budget tree, created through the production functions."""

    database: Database
    org_id: uuid.UUID = field(default_factory=uuid.uuid4)

    def __post_init__(self) -> None:
        with psycopg.connect(self.database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO usagegate.orgs (org_id, name) VALUES (%s, %s)",
                (self.org_id, f"org-{self.org_id.hex[:8]}"),
            )

    def node(
        self,
        limit_nano: int,
        *,
        parent: uuid.UUID | None = None,
        selector: dict[str, str] | None = None,
        window: str = "lifetime",
        tz: str = "UTC",
        seconds: int | None = None,
        anchor: datetime | None = None,
        strict: bool = False,
        name: str = "node",
    ) -> uuid.UUID:
        node_id = uuid.uuid4()
        with psycopg.connect(self.database.app_dsn, autocommit=True) as conn:
            conn.execute(
                "SELECT ug_create_node(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    self.org_id,
                    node_id,
                    parent,
                    name,
                    Jsonb(selector or {}),
                    limit_nano,
                    window,
                    tz,
                    seconds,
                    anchor,
                    strict,
                ),
            )
        return node_id

    def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """Read persisted state as the application role inside this org's context."""
        with psycopg.connect(self.database.app_dsn, row_factory=psycopg.rows.dict_row) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(self.org_id),))
            return conn.execute(sql, params).fetchall()

    def execute(self, sql: str, *params: Any) -> None:
        """Execute a non-returning statement inside this org's transaction-local context."""
        with psycopg.connect(self.database.app_dsn) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(self.org_id),))
            conn.execute(sql, params)

    def configure(
        self,
        node_id: uuid.UUID,
        limit_nano: int,
        *,
        escrow: tuple[int, int, int] | None = None,
        suspended: bool = False,
    ) -> int:
        """New configuration version: ``escrow`` is (grant, exact threshold, idle seconds)."""
        grant, threshold, idle = escrow if escrow else (None, None, None)
        with psycopg.connect(self.database.app_dsn, autocommit=True) as conn:
            row = conn.execute(
                "SELECT ug_configure_node(%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    self.org_id,
                    node_id,
                    limit_nano,
                    "on" if escrow else "off",
                    grant,
                    threshold,
                    idle,
                    suspended,
                ),
            ).fetchone()
        assert row is not None
        version: int = row[0]
        return version

    def leases(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM escrow_leases ORDER BY granted_at, lease_id")

    def audit(self) -> list[dict[str, Any]]:
        """Every balance recomputed from its sources; an empty list means exact agreement."""
        return self.query("SELECT * FROM ug_escrow_audit(%s)", self.org_id)

    def counter(self, node_id: uuid.UUID, window_id: str = "lifetime") -> dict[str, Any]:
        rows = self.query(
            "SELECT *, limit_nano - spent_nano - uncertain_nano - held_nano AS unallocated "
            "FROM budget_counters WHERE node_id = %s AND scope_key = '' AND window_id = %s",
            node_id,
            window_id,
        )
        assert len(rows) == 1
        return rows[0]

    def counters(self) -> dict[uuid.UUID, dict[str, Any]]:
        rows = self.query(
            "SELECT node_id, scope_key, window_id, limit_nano, held_nano, uncertain_nano, "
            "spent_nano FROM budget_counters ORDER BY node_id, scope_key, window_id"
        )
        return {row["node_id"]: row for row in rows if row["scope_key"] == ""}


def set_clock(database: Database, at: datetime | None) -> None:
    with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM ug_test_clock")
        if at is not None:
            conn.execute("INSERT INTO ug_test_clock (at) VALUES (%s)", (at,))


@pytest.fixture
def tenant(database: Database) -> Tenant:
    return Tenant(database)


@pytest.fixture
async def pool(database: Database) -> AsyncIterator[Pool]:
    # Burst tests queue up to 1,000 requests on 40 connections; they check financial outcomes,
    # not latency, so a slow CI runner must not turn queueing into pool timeouts.
    created = create_pool(
        PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=40, acquire_timeout_s=60)
    )
    await created.open(wait=True)
    yield created
    await created.close()


@pytest.fixture
def store(pool: Pool) -> AdmissionStore:
    return AdmissionStore(pool)
