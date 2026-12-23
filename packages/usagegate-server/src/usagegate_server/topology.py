import asyncio
import logging
from typing import Any

import psycopg
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from usagegate_server.db.durability import (
    Snapshot,
    StalePrimaryError,
    record_topology,
    snapshot,
)
from usagegate_server.db.errors import FailoverPausedError

# Which PostgreSQL primary this API worker writes to (FAILURE_SEMANTICS §5; ADR-0020).
#
#   * Every new pooled connection is checked before use (the pool's ``configure`` hook): a
#     standby is refused (S5), and the cluster identity and timeline are compared with the
#     verified ones. A change, or any lost connection, marks the view stale.
#   * While stale, admissions, top-ups and extensions get 503 ``failover`` until the worker has
#     re-verified that it reaches a writable primary and recorded the (cluster, timeline) in
#     ``db_topology_events``. Verification is attempted on the next request, so the pause lasts
#     as long as the database is unreachable or read-only, not a fixed time.
#   * A connection to an OLDER timeline of a cluster this worker has already seen on a newer
#     timeline is refused: it reaches a stale primary that was not fenced (libpq's
#     ``read-write`` check cannot tell, the old primary still accepts writes). This narrows,
#     but cannot close, the split-brain window: a worker that never saw the new timeline (or a
#     restarted one) cannot know. Fencing the old primary is assumption S3.
#   * Durability (S1) is NOT decided here: ``synchronous_commit`` is a per-session setting, so
#     the admitting transaction evaluates it itself (``ug_durability()``). The mode below is for
#     reporting and for the topology record.
#
# This is process-local state protecting process-local decisions (whether to send work to the
# pool); correctness across workers rests on the database, never on this view.

_log = logging.getLogger("usagegate.topology")

Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]


class Topology:
    """This worker's verified view of the primary. Starts unverified."""

    def __init__(self) -> None:
        self._known: Snapshot | None = None
        self._newest: dict[int, int] = {}  # system identifier -> highest timeline seen
        self._stale = True
        self._reason = "not yet verified"
        self._lock = asyncio.Lock()

    @property
    def current(self) -> Snapshot | None:
        return None if self._stale else self._known

    @property
    def stale_reason(self) -> str | None:
        return self._reason if self._stale else None

    def mark_stale(self, reason: str) -> None:
        if not self._stale:
            _log.warning("database view marked stale; admissions pause", extra={"reason": reason})
        self._stale = True
        self._reason = reason

    async def configure(self, conn: AsyncConnection[dict[str, Any]]) -> None:
        """Pool ``configure`` hook: runs on every new connection before it is handed out."""
        seen = self._admit_timeline(await snapshot(conn))
        known = self._known
        if known is not None and seen.identity != known.identity:
            self.mark_stale(f"cluster/timeline changed from {known.identity} to {seen.identity}")

    def _admit_timeline(self, seen: Snapshot) -> Snapshot:
        newest = self._newest.get(seen.system_identifier, seen.timeline_id)
        if seen.timeline_id < newest:
            _log.error(
                "refusing a stale primary (older timeline)",
                extra={"seen": seen.identity, "newest_timeline": newest},
            )
            raise StalePrimaryError(
                f"server is on timeline {seen.timeline_id} but timeline {newest} of the same "
                "cluster exists: an unfenced old primary; refusing it"
            )
        self._newest[seen.system_identifier] = seen.timeline_id
        return seen

    async def ensure_verified(self, pool: Pool) -> Snapshot:
        """The verified view, re-verifying first if stale. Raises ``FailoverPausedError``."""
        known = self._known
        if not self._stale and known is not None:
            return known
        async with self._lock:
            known = self._known
            if not self._stale and known is not None:
                return known
            try:
                async with pool.connection() as conn:
                    seen = self._admit_timeline(await snapshot(conn))
                    recorded = await record_topology(conn, known.identity if known else None)
            except (psycopg.Error, PoolTimeout) as error:
                self._reason = f"re-verification failed: {type(error).__name__}"
                raise FailoverPausedError(
                    "database view is stale and could not be re-verified; retry shortly"
                ) from error
            if known is not None and seen.identity != known.identity:
                _log.warning(
                    "database topology changed",
                    extra={
                        "previous": known.identity,
                        "current": seen.identity,
                        "mode": seen.durability_mode,
                    },
                )
            if recorded:
                _log.info(
                    "recorded database topology",
                    extra={"identity": seen.identity, "mode": seen.durability_mode},
                )
            self._known = seen
            self._stale = False
            self._reason = ""
            return seen
