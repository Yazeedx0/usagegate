import uuid
from dataclasses import dataclass
from typing import Final

import psycopg
from psycopg_pool import PoolTimeout

from usagegate_server.admission import Pool
from usagegate_server.db.errors import classify

# Operator-controlled node configuration (ADR-0019). The full management API (CRUD, audit log,
# config versioning UI) is milestone M9; M4 provides the serialized change protocol that escrow
# requires, because a limit change or escrow deactivation must take back capacity that leases
# hold free under the old configuration.

MAX_LIMIT_NANO: Final = 10**18
MAX_IDLE_SECONDS: Final = 3600

_CONFIGURE: Final = (
    "SELECT ug_configure_node(%(org)s, %(node)s, %(limit)s, %(escrow)s, %(grant)s, "
    "%(threshold)s, %(idle)s, %(suspended)s) AS version"
)
_PAUSE: Final = "SELECT ug_set_admission_paused(%(org)s, %(paused)s)"


@dataclass(frozen=True, slots=True, kw_only=True)
class EscrowSettings:
    """Explicit per-node escrow parameters. There are no defaults: D4 forbids unmeasured ones.

    ``grant_nano``: capacity moved into a worker's lease per grant or refill (at least the
    admission's bound). ``exact_threshold_nano``: a grant must leave at least this much
    unallocated central capacity; below it the counter enters near-limit (exact) mode and
    every lease returns its free capacity. ``idle_seconds``: an unused lease is reclaimed
    (free capacity returned) after this long.
    """

    grant_nano: int
    exact_threshold_nano: int
    idle_seconds: int

    def __post_init__(self) -> None:
        if not 1 <= self.grant_nano <= MAX_LIMIT_NANO:
            raise ValueError("grant_nano must be in [1, 10^18]")
        if not 0 <= self.exact_threshold_nano <= MAX_LIMIT_NANO:
            raise ValueError("exact_threshold_nano must be in [0, 10^18]")
        if not 1 <= self.idle_seconds <= MAX_IDLE_SECONDS:
            raise ValueError(f"idle_seconds must be in [1, {MAX_IDLE_SECONDS}]")


@dataclass(frozen=True, slots=True, kw_only=True)
class NodeConfiguration:
    limit_nano: int
    escrow: EscrowSettings | None = None
    suspended: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.limit_nano <= MAX_LIMIT_NANO:
            raise ValueError("limit_nano must be in [0, 10^18]")


async def configure_node(
    pool: Pool, org_id: uuid.UUID, node_id: uuid.UUID, config: NodeConfiguration
) -> int:
    """Write a new configuration version; effective for the next admission. Returns it."""
    escrow = config.escrow
    params = {
        "org": org_id,
        "node": node_id,
        "limit": config.limit_nano,
        "escrow": "on" if escrow else "off",
        "grant": escrow.grant_nano if escrow else None,
        "threshold": escrow.exact_threshold_nano if escrow else None,
        "idle": escrow.idle_seconds if escrow else None,
        "suspended": config.suspended,
    }
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(_CONFIGURE, params)
            row = await cursor.fetchone()
    except (psycopg.Error, PoolTimeout) as error:
        raise classify(error, sent=True) from error
    if row is None:
        raise RuntimeError("ug_configure_node returned no row")
    version: int = row["version"]
    return version


async def set_admission_paused(pool: Pool, org_id: uuid.UUID, *, paused: bool) -> None:
    try:
        async with pool.connection() as conn:
            await conn.execute(_PAUSE, {"org": org_id, "paused": paused})
    except (psycopg.Error, PoolTimeout) as error:
        raise classify(error, sent=True) from error
