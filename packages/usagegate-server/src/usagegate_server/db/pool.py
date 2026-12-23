from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from usagegate_server.db.fairness import FairPool


@dataclass(frozen=True, slots=True, kw_only=True)
class PoolSettings:
    """Explicit, bounded connection-pool configuration.

    ``pgbouncer_transaction_mode`` disables client-side prepared statements, which a
    transaction-mode PgBouncer cannot route reliably to the same server connection.
    """

    conninfo: str
    min_size: int = 2
    max_size: int = 20
    acquire_timeout_s: float = 2.0
    max_idle_s: float = 300.0
    max_lifetime_s: float = 3_600.0
    pgbouncer_transaction_mode: bool = False
    check_on_acquire: bool = False
    """Probe each connection before use. Costs one extra round trip per operation; off by
    default because a broken connection is detected on use and every operation is idempotent."""

    def __post_init__(self) -> None:
        if not 0 < self.min_size <= self.max_size:
            raise ValueError("need 0 < min_size <= max_size")
        if self.acquire_timeout_s <= 0:
            raise ValueError("acquire_timeout_s must be positive")


Configure = Callable[[AsyncConnection[dict[str, Any]]], Awaitable[None]]


def writable_conninfo(conninfo: str) -> str:
    """S5: libpq picks only a read-write server (with a multi-host list, the current primary).

    An explicit ``target_session_attrs`` other than ``read-write`` is refused rather than
    silently overridden: an admission pool must never be pointed at a standby.
    """
    requested = conninfo_to_dict(conninfo).get("target_session_attrs")
    if requested not in (None, "read-write", "primary"):
        raise ValueError(f"target_session_attrs={requested} cannot serve admissions (S5)")
    if requested is None:
        return make_conninfo(conninfo, target_session_attrs="read-write")
    return conninfo


def create_pool(settings: PoolSettings, *, configure: Configure | None = None) -> FairPool:
    """An unopened pool of autocommit connections: every operation is one implicit transaction.

    ``configure`` runs on every new connection before first use (the topology check); if it
    raises, the pool discards the connection and reconnects.

    Autocommit matters for correctness here: each store call is a single statement whose implicit
    transaction commits before the connection returns to the pool, so no transaction, row lock or
    org context can outlive the call (and none can span a provider request).
    """
    kwargs: dict[str, Any] = {"autocommit": True, "row_factory": dict_row}
    if settings.pgbouncer_transaction_mode:
        kwargs["prepare_threshold"] = None
    return FairPool(
        writable_conninfo(settings.conninfo),
        connection_class=AsyncConnection[dict[str, Any]],
        kwargs=kwargs,
        min_size=settings.min_size,
        max_size=settings.max_size,
        timeout=settings.acquire_timeout_s,
        max_idle=settings.max_idle_s,
        max_lifetime=settings.max_lifetime_s,
        check=AsyncConnectionPool.check_connection if settings.check_on_acquire else None,
        configure=configure,
        open=False,
    )
