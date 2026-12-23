import os
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg

from usagegate_server.db.bootstrap import APP_ROLE, OWNER_ROLE, RolePasswords, bootstrap
from usagegate_server.db.migrate import upgrade

# Real-PostgreSQL test harness: no SQLite, no mocked transactions.
#
# Source of the server, in order:
#   USAGEGATE_TEST_ADMIN_DSN   an existing superuser DSN (CI service container), or
#   Docker                      a throwaway postgres:<USAGEGATE_TEST_PG_VERSION> container.
# USAGEGATE_REQUIRE_POSTGRES=1 turns "PostgreSQL unavailable" into a failure instead of a skip.


DEFAULT_VERSION = "17"
_READY_TIMEOUT_S = 60.0


class PostgresUnavailableError(RuntimeError):
    pass


def _passwords() -> RolePasswords:
    return RolePasswords(owner=secrets.token_hex(16), app=secrets.token_hex(16))


@dataclass
class Cluster:
    admin_dsn: str
    container: str | None = None
    version: str = ""
    # Roles are cluster-global: every test database shares one set of role passwords.
    passwords: RolePasswords = field(default_factory=_passwords, repr=False)

    def stop(self) -> None:
        if self.container:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True, check=False)  # noqa: S603, S607


@dataclass
class Database:
    name: str
    admin_dsn: str
    owner_dsn: str
    app_dsn: str
    passwords: RolePasswords = field(repr=False)


def _with(
    dsn: str, *, user: str | None = None, password: str | None = None, db: str | None = None
) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "localhost"
    netloc = (
        f"{quote(user or parts.username or '')}:{quote(password or parts.password or '')}@{host}"
    )
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, f"/{db}" if db else parts.path, parts.query, ""))


def _wait_ready(dsn: str) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while True:
        try:
            with psycopg.connect(dsn, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
                return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)


def start_cluster() -> Cluster:
    existing = os.environ.get("USAGEGATE_TEST_ADMIN_DSN")
    if existing:
        _wait_ready(existing)
        return Cluster(admin_dsn=existing, version="external")
    if shutil.which("docker") is None:
        raise PostgresUnavailableError("docker not found and USAGEGATE_TEST_ADMIN_DSN unset")
    version = os.environ.get("USAGEGATE_TEST_PG_VERSION", DEFAULT_VERSION)
    password = secrets.token_hex(16)
    name = f"usagegate-test-pg{version}-{secrets.token_hex(4)}"
    started = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            f"POSTGRES_PASSWORD={password}",
            "-p",
            "127.0.0.1::5432",
            f"postgres:{version}-alpine",
            "-c",
            "max_connections=400",
            "-c",
            "shared_buffers=256MB",
            "-c",
            "fsync=on",
            "-c",
            "synchronous_commit=on",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        raise PostgresUnavailableError(f"docker run failed: {started.stderr.strip()}")
    port = (
        subprocess.run(  # noqa: S603
            ["docker", "port", name, "5432/tcp"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .rsplit(":", 1)[1]
    )
    dsn = f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres"
    try:
        _wait_ready(dsn)
    except Exception:
        Cluster(dsn, name).stop()
        raise
    return Cluster(admin_dsn=dsn, container=name, version=version)


def create_database(cluster: Cluster, *, migrate: bool = True) -> Database:
    name = f"ug_{secrets.token_hex(6)}"
    with psycopg.connect(cluster.admin_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    passwords = cluster.passwords
    admin_dsn = _with(cluster.admin_dsn, db=name)
    bootstrap(admin_dsn, name, passwords)
    database = Database(
        name=name,
        admin_dsn=admin_dsn,
        owner_dsn=_with(cluster.admin_dsn, user=OWNER_ROLE, password=passwords.owner, db=name),
        app_dsn=_with(cluster.admin_dsn, user=APP_ROLE, password=passwords.app, db=name),
        passwords=passwords,
    )
    if migrate:
        upgrade(database.owner_dsn)
    return database


TEST_CLOCK_SQL = """
CREATE TABLE ug_test_clock (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    at timestamptz NOT NULL
);
GRANT SELECT ON ug_test_clock TO usagegate_app;
CREATE OR REPLACE FUNCTION ug_now() RETURNS timestamptz LANGUAGE sql STABLE AS $$
    SELECT coalesce((SELECT at FROM ug_test_clock), now())
$$;
"""


def install_test_clock(database: Database) -> None:
    """Replace ug_now() in this test database only (the production definition is asserted)."""
    with psycopg.connect(database.owner_dsn, autocommit=True) as conn:
        conn.execute(TEST_CLOCK_SQL)
