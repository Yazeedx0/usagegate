import asyncio
import random
import secrets
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
from builders import USD, admission, topup
from conftest import Tenant
from pg_harness import Cluster, Database, create_database

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.db.bootstrap import APP_ROLE
from usagegate_server.db.errors import ReservationNotFoundError
from usagegate_server.db.migrate import downgrade, upgrade
from usagegate_server.db.pool import PoolSettings, create_pool

PGBOUNCER_IMAGE = "edoburu/pgbouncer:v1.24.1-p1"


class TestRoles:
    def test_application_role_cannot_bypass_row_level_security(self, database: Database) -> None:
        with psycopg.connect(database.admin_dsn) as conn:
            row = conn.execute(
                "SELECT rolsuper, rolbypassrls, rolcreaterole FROM pg_roles WHERE rolname = %s",
                (APP_ROLE,),
            ).fetchone()
            owned = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'usagegate' AND tableowner = %s",
                (APP_ROLE,),
            ).fetchone()
            forced = conn.execute(
                "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'usagegate' AND c.relkind = 'r' "
                "AND c.relname <> 'alembic_version' "
                "AND c.relname <> 'restore_events' "
                "AND c.relname <> 'ug_test_clock'"
            ).fetchone()
        assert row == (False, False, False)
        assert owned == (0,)
        assert forced == (True,)
        # Deployment-wide restore audit metadata has no tenant rows and is owner-only.
        with psycopg.connect(database.admin_dsn) as conn:
            privilege = conn.execute(
                "SELECT has_table_privilege(%s, 'usagegate.restore_events', 'SELECT')",
                (APP_ROLE,),
            ).fetchone()
        assert privilege == (False,)

    def test_credentials_are_reachable_only_through_auth_lookup(self, database: Database) -> None:
        a, b = Tenant(database), Tenant(database)
        with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO usagegate.api_credentials (org_id, key_id, verifier, scopes) "
                "VALUES (%s, %s, %s, '{admit}')",
                (b.org_id, secrets.token_hex(8), secrets.token_bytes(32)),
            )
        assert a.query("SELECT key_id FROM api_credentials") == []
        assert len(b.query("SELECT key_id FROM api_credentials")) == 1

    def test_admission_role_uses_read_committed_by_default(self, database: Database) -> None:
        with psycopg.connect(database.app_dsn) as conn:
            assert conn.execute("SHOW transaction_isolation").fetchone() == ("read committed",)

    def test_production_clock_is_now(self, cluster: Cluster) -> None:
        fresh = create_database(cluster)
        with psycopg.connect(fresh.owner_dsn) as conn:
            body = conn.execute("SELECT prosrc FROM pg_proc WHERE proname = 'ug_now'").fetchone()
        assert body is not None
        assert body[0].strip() == "SELECT now()"

    def test_migrations_downgrade_and_reapply_on_a_clean_database(self, cluster: Cluster) -> None:
        fresh = create_database(cluster)
        downgrade(fresh.owner_dsn, "base")
        with psycopg.connect(fresh.owner_dsn) as conn:
            left = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'usagegate' "
                "AND tablename <> 'alembic_version'"
            ).fetchone()
        assert left == (0,)
        upgrade(fresh.owner_dsn)
        Tenant(fresh).node(USD)


class TestContext:
    def test_unscoped_queries_fail_instead_of_returning_rows(self, database: Database) -> None:
        with psycopg.connect(database.app_dsn, autocommit=True) as conn:
            with pytest.raises(psycopg.errors.UndefinedObject):
                conn.execute("SELECT count(*) FROM reservations")  # never set in this session
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('usagegate.org_id', %s, true)", (str(uuid.uuid4()),)
                )
                conn.execute("SELECT count(*) FROM reservations")
            # The setting ended with the transaction: the same pooled session is unscoped again.
            with pytest.raises(psycopg.errors.InvalidTextRepresentation):
                conn.execute("SELECT count(*) FROM reservations")

    def test_rolled_back_context_does_not_survive(self, database: Database) -> None:
        with psycopg.connect(database.app_dsn, autocommit=True) as conn:
            with conn.transaction():
                org = str(uuid.uuid4())
                row = conn.execute(
                    "SELECT set_config('usagegate.org_id', %s, true)", (org,)
                ).fetchone()
                assert row == (org,)
                with pytest.raises(psycopg.errors.DivisionByZero):
                    conn.execute("SELECT 1 / 0")
            with pytest.raises(psycopg.errors.InvalidTextRepresentation):
                conn.execute("SELECT count(*) FROM budget_counters")

    def test_writes_for_another_org_are_refused(self, database: Database) -> None:
        a, b = Tenant(database), Tenant(database)
        with psycopg.connect(database.app_dsn) as conn:
            conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(a.org_id),))
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                conn.execute(
                    "INSERT INTO budget_nodes (org_id, node_id, version, name, limit_nano, "
                    "window_kind) VALUES (%s, %s, 1, 'x', 1, 'lifetime')",
                    (b.org_id, uuid.uuid4()),
                )

    @pytest.mark.anyio
    async def test_cross_tenant_operations_see_nothing(
        self, database: Database, store: AdmissionStore
    ) -> None:
        a, b = Tenant(database), Tenant(database)
        a.node(10 * USD)
        b.node(10 * USD)
        mine = await store.admit(a.org_id, admission(USD))
        assert await store.get(b.org_id, mine.reservation_id) is None
        with pytest.raises(ReservationNotFoundError):
            await store.top_up(b.org_id, topup(mine.reservation_id, USD))
        with pytest.raises(ReservationNotFoundError):
            await store.extend(b.org_id, mine.reservation_id, 60)
        # The same reservation id is a different reservation in another org.
        same_id = admission(USD, reservation_id=mine.reservation_id)
        assert (await store.admit(b.org_id, same_id)).decision is Decision.ADMITTED
        assert len(a.query("SELECT 1 FROM reservations")) == 1
        assert len(b.query("SELECT 1 FROM reservations")) == 1


async def interleaved_tenants(database: Database, store: AdmissionStore, orgs: int = 8) -> None:
    """Many orgs through a shared pool in random order; then every org sees only itself."""
    tenants = [Tenant(database) for _ in range(orgs)]
    for t in tenants:
        t.node(5 * USD)
    rng = random.Random(3)  # noqa: S311 - deterministic tenant interleaving
    plan = [t for t in tenants for _ in range(6)]
    rng.shuffle(plan)
    results = await asyncio.gather(*(store.admit(t.org_id, admission(USD)) for t in plan))
    by_org: dict[uuid.UUID, list[uuid.UUID]] = {}
    for tenant, result in zip(plan, results, strict=True):
        by_org.setdefault(tenant.org_id, []).append(result.reservation_id)
    for tenant in tenants:
        assert len(tenant.query("SELECT 1 FROM reservations")) == 6
        assert tenant.query("SELECT sum(held_nano) AS s FROM budget_counters")[0]["s"] == 5 * USD
        for other, ids in by_org.items():
            if other != tenant.org_id:
                found = await asyncio.gather(*(store.get(tenant.org_id, rid) for rid in ids))
                assert found == [None] * len(ids)


@pytest.mark.anyio
async def test_isolation_holds_on_a_single_reused_pooled_connection(database: Database) -> None:
    pool = create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=1))
    await pool.open(wait=True)
    try:
        await interleaved_tenants(database, AdmissionStore(pool))
        async with pool.connection() as conn:
            with pytest.raises(psycopg.errors.InvalidTextRepresentation):
                await conn.execute("SELECT count(*) FROM reservations")
    finally:
        await pool.close()


@pytest.fixture(scope="module")
def pgbouncer(database: Database, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """PgBouncer in transaction mode with ONE server connection shared by every client."""
    if shutil.which("docker") is None:
        pytest.skip("docker is required for the PgBouncer suite")
    target = urlsplit(database.app_dsn)
    host = target.hostname
    if host in ("127.0.0.1", "localhost"):
        host = "host.docker.internal"
    config: Path = tmp_path_factory.mktemp("pgbouncer")
    (config / "userlist.txt").write_text(f'"{target.username}" "{target.password}"\n')
    (config / "pgbouncer.ini").write_text(
        "[databases]\n"
        f"{database.name} = host={host} port={target.port} dbname={database.name} pool_size=1\n"
        "[pgbouncer]\n"
        "listen_addr = 0.0.0.0\nlisten_port = 6432\n"
        "auth_type = scram-sha-256\nauth_file = /etc/pgbouncer/userlist.txt\n"
        "pool_mode = transaction\nmax_client_conn = 200\n"
        "ignore_startup_parameters = extra_float_digits\n"
    )
    # tmp_path directories are 0700; the image's non-root user must be able to read them
    # (Docker Desktop hides this, Linux CI runners do not).
    config.chmod(0o755)
    for path in config.iterdir():
        path.chmod(0o644)
    name = f"usagegate-test-pgbouncer-{secrets.token_hex(4)}"
    started = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--add-host",
            "host.docker.internal:host-gateway",
            "-p",
            "127.0.0.1::6432",
            "-v",
            f"{config}:/etc/pgbouncer:ro",
            "--entrypoint",
            "pgbouncer",
            PGBOUNCER_IMAGE,
            "/etc/pgbouncer/pgbouncer.ini",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        pytest.fail(f"pgbouncer failed to start: {started.stderr}")
    published = subprocess.run(  # noqa: S603
        ["docker", "port", name, "6432/tcp"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if published.returncode != 0:
        logs = subprocess.run(  # noqa: S603
            ["docker", "logs", name],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)  # noqa: S603, S607
        pytest.fail(f"pgbouncer exited: {logs.stdout}{logs.stderr}")
    port = published.stdout.strip().splitlines()[0].rsplit(":", 1)[1]
    dsn = (
        f"postgresql://{target.username}:{target.password}@127.0.0.1:{port}/{database.name}"
        "?sslmode=disable"
    )
    try:
        for _ in range(100):
            try:
                with psycopg.connect(dsn, connect_timeout=2, prepare_threshold=None) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.OperationalError:
                subprocess.run(["sleep", "0.1"], check=False)  # noqa: S607
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)  # noqa: S603, S607


@pytest.mark.anyio
async def test_isolation_through_pgbouncer_transaction_mode(
    database: Database, pgbouncer: str
) -> None:
    pool = create_pool(
        PoolSettings(conninfo=pgbouncer, min_size=4, max_size=20, pgbouncer_transaction_mode=True)
    )
    await pool.open(wait=True)
    try:
        await interleaved_tenants(database, AdmissionStore(pool))
    finally:
        await pool.close()
    # Every client shares the single server connection: a client that never set the context
    # must fail, even right after another client's scoped transaction ran on that connection.
    with (
        psycopg.connect(pgbouncer, autocommit=True, prepare_threshold=None) as conn,
        pytest.raises(psycopg.errors.InvalidTextRepresentation),
    ):
        conn.execute("SELECT count(*) FROM reservations")


@pytest.mark.anyio
async def test_escrow_through_pgbouncer_transaction_mode(
    database: Database, pgbouncer: str
) -> None:
    pool = create_pool(
        PoolSettings(conninfo=pgbouncer, min_size=4, max_size=20, pgbouncer_transaction_mode=True)
    )
    await pool.open(wait=True)
    tenants = [Tenant(database), Tenant(database)]
    roots = []
    for tenant in tenants:
        root = tenant.node(30 * USD)
        tenant.configure(root, 30 * USD, escrow=(4 * USD, 0, 60))
        roots.append(root)
    stores = [AdmissionStore(pool, escrow_holder=f"pgb{i}", escrow_slots=2) for i in range(3)]
    try:
        # Every client shares one server connection; leases, counters and the transaction-local
        # org context must never cross tenants however the statements interleave.
        requests = [(tenants[i % 2], admission(USD)) for i in range(80)]
        random.Random(3).shuffle(requests)  # noqa: S311 - deterministic interleaving
        results = await asyncio.gather(
            *(
                stores[i % 3].admit(tenant.org_id, request)
                for i, (tenant, request) in enumerate(requests)
            )
        )
        assert sum(r.decision is Decision.ADMITTED for r in results) == 60
        assert await stores[0].release_escrow() >= 0
    finally:
        await pool.close()
    for tenant, root in zip(tenants, roots, strict=True):
        assert {lease["org_id"] for lease in tenant.leases()} == {tenant.org_id}
        assert tenant.counter(root)["held_nano"] <= 30 * USD
        assert len(tenant.query("SELECT 1 FROM reservations WHERE state = 'HELD'")) == 30
        assert tenant.audit() == []
