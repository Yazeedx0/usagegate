import contextlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.rows import dict_row

from usagegate_server.admission import Pool

# Alembic migration runner and schema compatibility checks.
#
# The migration runner is safe for concurrent jobs: an advisory lock serializes concurrent
# ``upgrade`` calls on the same database. Serving processes call :func:`ensure_current` so a
# missing, pending or unknown schema revision fails closed instead of serving admissions with
# incompatible SQL.


_SCRIPT_LOCATION = Path(__file__).parent / "migrations"
_LOCK_KEY = "usagegate:migrations"


class SchemaMismatchError(RuntimeError):
    """The database schema is not at the revision this server image requires."""


def _config(owner_conninfo: str) -> Config:
    if not owner_conninfo.startswith(("postgresql://", "postgres://")):
        raise ValueError("expected a postgresql:// URL for the owner role")
    config = Config()
    config.set_main_option("script_location", str(_SCRIPT_LOCATION))
    url = "postgresql+psycopg://" + owner_conninfo.split("://", 1)[1]
    # ConfigParser interpolation: a literal '%' in the password must be doubled.
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def head_revision() -> str:
    """Return the single Alembic head shipped in this image."""
    config = Config()
    config.set_main_option("script_location", str(_SCRIPT_LOCATION))
    heads = ScriptDirectory.from_config(config).get_heads()
    if len(heads) != 1:
        raise SchemaMismatchError(f"expected one migration head, found {heads!r}")
    return str(heads[0])


@contextmanager
def _migration_lock(owner_conninfo: str) -> Iterator[None]:
    """Serialize migration jobs across containers sharing one PostgreSQL database."""
    with psycopg.connect(owner_conninfo, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (_LOCK_KEY,))
        try:
            yield
        finally:
            with contextlib.suppress(psycopg.Error):
                # The connection closing releases the session lock anyway.
                conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (_LOCK_KEY,))


def upgrade(owner_conninfo: str, revision: str = "head") -> None:
    """Apply migrations as the schema owner (never as the application role).

    Idempotent and concurrency-safe: Alembic re-checks the current revision under the
    PostgreSQL advisory lock, so two migrate jobs cannot race the same step.
    """
    with _migration_lock(owner_conninfo):
        command.upgrade(_config(owner_conninfo), revision)


def downgrade(owner_conninfo: str, revision: str) -> None:
    with _migration_lock(owner_conninfo):
        command.downgrade(_config(owner_conninfo), revision)


def current_revision(dsn: str) -> list[str]:
    """Read the Alembic revision(s) using a sync libpq connection."""
    with psycopg.connect(dsn) as conn:
        return _read_revision_sync(conn)


def _read_revision_sync(conn: psycopg.Connection[Any]) -> list[str]:
    row = conn.execute("SELECT to_regclass('usagegate.alembic_version')").fetchone()
    if row is None or row[0] is None:
        return []
    rows = conn.execute("SELECT version_num FROM usagegate.alembic_version ORDER BY 1").fetchall()
    return [str(row[0]) for row in rows]


async def schema_revision(pool: Pool) -> list[str]:
    """Read applied revision(s) through the application pool for readiness checks."""
    async with pool.connection() as conn:
        return await _applied(conn)


async def _applied(conn: psycopg.AsyncConnection[dict[str, Any]]) -> list[str]:
    row = await (
        await conn.execute(
            """SELECT CASE WHEN to_regclass('usagegate.alembic_version') IS NULL
            THEN false ELSE has_table_privilege(current_user,
            'usagegate.alembic_version', 'SELECT') END AS readable"""
        )
    ).fetchone()
    if row is None or not row["readable"]:
        return []
    rows = await (
        await conn.execute("SELECT version_num FROM usagegate.alembic_version ORDER BY 1")
    ).fetchall()
    return [str(item["version_num"]) for item in rows]


async def ensure_current(pool: Pool) -> None:
    """Fail closed unless the database schema is exactly the image's migration head."""
    _require_head(await schema_revision(pool))


async def ensure_current_before_pool(conninfo: str) -> None:
    """The same gate on one direct connection, for use before the pool opens.

    The pool's topology check calls a function that only a migrated database has, so on an
    unmigrated one every pool connection fails and the pool reports a timeout, not the cause.
    A database that cannot be reached is left to the pool, which retries.
    """
    try:
        conn = await psycopg.AsyncConnection.connect(
            conninfo, autocommit=True, connect_timeout=5, row_factory=dict_row
        )
    except psycopg.OperationalError:
        return
    async with conn:
        applied = await _applied(conn)
    _require_head(applied)


def _require_head(applied: list[str]) -> None:
    expected = head_revision()
    if applied != [expected]:
        found = ", ".join(applied) if applied else "none"
        raise SchemaMismatchError(
            f"database schema revision is {found}; this image requires {expected}. "
            "Run the migrate job/`usagegate-server migrate` before starting services."
        )


def schema_state(dsn: str) -> dict[str, object]:
    """Human/doctor friendly migration state without requiring an application pool."""
    expected = head_revision()
    try:
        applied = current_revision(dsn)
    except psycopg.Error as error:
        return {"expected": expected, "applied": [], "state": "unreachable", "error": str(error)}
    if applied == [expected]:
        state = "current"
    elif not applied:
        state = "missing"
    else:
        state = "pending" if expected not in applied else "divergent"
    return {"expected": expected, "applied": applied, "state": state}
