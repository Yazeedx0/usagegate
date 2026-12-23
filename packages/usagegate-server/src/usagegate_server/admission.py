import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, cast

import psycopg
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from usagegate_core.admission import (
    MAX_BOUND_NANO,
    AdmissionRequest,
    AdmissionResult,
    BoundQuality,
    Decision,
    MeasuredRequest,
    TopUpRequest,
)
from usagegate_core.bounds import CostEnvelope, EnvelopeBound, bound_measurement
from usagegate_core.bounds.envelope import worst
from usagegate_core.client_leases import FailurePolicy, LeaseRequest
from usagegate_core.measurement import RequestMeasurement
from usagegate_server.db.errors import (
    AdmissionStoreError,
    CommitUnconfirmedError,
    FailoverPausedError,
    OutcomeUnknownError,
    PricesChangedError,
    StoreUnavailableError,
    StrictBoundRequiredError,
    classify,
)
from usagegate_server.db.fairness import FairPool, Work
from usagegate_server.pricing import ATTEMPTS, PriceBook, Prices, UnboundedError
from usagegate_server.topology import Topology

_log = logging.getLogger("usagegate.admission")

Pool = FairPool
# (operation, pool_wait_ns, database_transaction_ns). One function call is one query/round trip.
TimingObserver = Callable[[str, int, int], None]

_ADMIT: Final = (
    "SELECT * FROM ug_admit(%(org)s, %(rid)s, %(lcid)s, %(fp)s, %(tags)s, %(bound)s, "
    "%(quality)s, %(provider)s, %(api)s, %(model)s, %(lease)s, %(subtree)s, %(holder)s)"
)
_ADMIT_MEASURED: Final = (
    "SELECT * FROM ug_admit_measured(%(org)s, %(rid)s, %(lcid)s, %(fp)s, %(tags)s, %(bound)s, "
    "%(quality)s, %(provider)s, %(api)s, %(model)s, %(lease)s, %(subtree)s, %(holder)s, "
    "%(verified)s, %(prices)s, %(basis)s)"
)


def _attributed(admit: str) -> str:
    """The admission, with the credential that made it recorded in the same round trip."""
    return (
        "WITH decision AS MATERIALIZED ("  # noqa: S608 - only constant SQL fragments
        + admit
        + """), activity AS (
 INSERT INTO credential_activity(org_id,key_id,operation,reservation_id,elapsed_us)
 SELECT %(org)s,%(key)s,'admit',%(rid)s,
 (extract(epoch from clock_timestamp()-statement_timestamp())*1000000)::bigint
 FROM decision RETURNING 1) SELECT * FROM decision"""
    )


_ATTRIBUTED: Final = _attributed(_ADMIT)
_ATTRIBUTED_MEASURED: Final = _attributed(_ADMIT_MEASURED)
_TOP_UP: Final = (
    "SELECT * FROM ug_top_up(%(org)s, %(rid)s, %(tid)s, %(fp)s, %(amount)s, %(subtree)s)"
)
_EXTEND: Final = "SELECT * FROM ug_extend(%(org)s, %(rid)s, %(seconds)s, %(subtree)s)"
_POLICY: Final = (
    "SELECT *, ug_price_revision(%(org)s) AS prices "
    "FROM ug_failure_policy(%(org)s, %(tags)s, %(subtree)s)"
)
_GRANT: Final = (
    "SELECT * FROM ug_grant_client_lease(%(org)s, %(lease)s, %(fp)s, %(tags)s, %(holder)s, "
    "%(verifier)s, %(subtree)s)"
)
_RENEW: Final = (
    "SELECT * FROM ug_renew_client_lease(%(org)s, %(lease)s, %(holder)s, %(verifier)s, %(subtree)s)"
)
_SWEEP: Final = "SELECT ug_sweep(%(org)s, %(limit)s) AS swept"
_DUE_ORGS: Final = "SELECT org_id FROM ug_orgs_with_expired_holds(%(limit)s) AS t (org_id)"
_RECLAIM: Final = "SELECT ug_escrow_reclaim(%(org)s, %(limit)s) AS closed"
_IDLE_ORGS: Final = "SELECT org_id FROM ug_orgs_with_idle_leases(%(limit)s) AS t (org_id)"
_RELEASE: Final = "SELECT ug_escrow_release(%(org)s, %(prefix)s) AS closed"
_HOLDER_ORGS: Final = (
    "SELECT org_id FROM ug_orgs_with_holder_leases(%(prefix)s, %(limit)s) AS t (org_id)"
)
# A holder is "<instance>/<slot>"; release matches the "<instance>/" prefix exactly.
_HOLDER_PATTERN: Final = re.compile(r"[A-Za-z0-9._:-]{1,96}")
MAX_ESCROW_SLOTS: Final = 64
DEFAULT_COMMIT_TIMEOUT_S: Final = 5.0
"""Longest wait for an admission, top-up or extension to commit (including the wait for the
synchronous standby). Autocommit disables statement_timeout before COMMIT, so without this a
lost standby would block the request indefinitely (S4)."""
_CANCEL_TIMEOUT_S: Final = 2.0
_SCOPE: Final = "SELECT set_config('usagegate.org_id', %(org)s, true)"
_DURABILITY: Final = "SELECT mode, strict_ok, assumptions FROM ug_durability()"
_TOPOLOGY_EVENTS: Final = (
    "SELECT count(*) - 1 AS changes, max(at) AS last_at, "
    "(array_agg(timeline_id ORDER BY event_id DESC))[1] AS timeline_id FROM db_topology_events"
)
_ASSUMPTIONS_BY_API: Final = {
    "S4": "enforced",  # commit warnings and timeouts fail the operation (this module)
    "S6": "client_responsibility",  # spool storage; SDK detects network filesystems
    "S7": "checked_per_admission",  # VERIFIED bound required on strict chains (UGSTR)
}
_GET: Final = (
    "SELECT reservation_id, logical_call_id, state, bound_nano, hold_nano, bound_quality, "
    "provider, api, model_requested, tags, chain, denied_node, denied_reason, deadline, "
    "created_at, terminal_at FROM reservations "
    "WHERE org_id = %(org)s AND reservation_id = %(rid)s "
    "AND ug_in_scope(org_id, %(subtree)s, chain)"
)
_GET_ARCHIVED: Final = _GET.replace(
    "FROM reservations ",
    "FROM (SELECT r.* FROM request_archive a CROSS JOIN LATERAL "
    "jsonb_populate_record(NULL::reservations, a.detail -> 'reservation') r "
    "WHERE a.org_id = %(org)s AND a.reservation_id = %(rid)s) archived ",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChainEntry:
    node_id: uuid.UUID
    scope_key: str
    window_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ReservationView:
    reservation_id: uuid.UUID
    logical_call_id: uuid.UUID
    state: str
    bound_nano: int
    hold_nano: int
    bound_quality: str
    provider: str
    api: str
    model: str
    tags: Mapping[str, str]
    chain: tuple[ChainEntry, ...]
    denied_node: uuid.UUID | None
    denied_reason: str | None
    deadline: datetime | None
    created_at: datetime
    terminal_at: datetime | None


@dataclass(frozen=True, slots=True, kw_only=True)
class PolicyView:
    """The composed failure policy of one chain, and its lease terms under ``client_lease``."""

    policy: FailurePolicy
    strict: bool
    suspended: bool
    lease_amount_nano: int | None
    lease_ttl_seconds: int | None
    selector_keys: tuple[str, ...]
    prices: str


@dataclass(frozen=True, slots=True, kw_only=True)
class LeaseView:
    lease_id: uuid.UUID
    state: str
    amount_nano: int
    lifetime_ms: int
    expires_at: datetime
    strict: bool
    selector_keys: tuple[str, ...]
    replay: bool


def _lease(row: Mapping[str, Any]) -> LeaseView:
    return LeaseView(
        lease_id=row["lease_id"],
        state=row["state"],
        amount_nano=row["amount_nano"],
        lifetime_ms=row["lifetime_ms"],
        expires_at=row["expires_at"],
        strict=row["strict"],
        selector_keys=tuple(row["selector_keys"]),
        replay=row["replay"],
    )


def _basis(
    measurements: Sequence[RequestMeasurement],
    quotes: Sequence[tuple[Prices, CostEnvelope, EnvelopeBound]],
) -> dict[str, object]:
    """What the bound was computed from: enough to compute it again."""
    measured = [m.to_json_dict() for m in measurements]
    used = [envelope.envelope_id for _, envelope, _ in quotes]
    prices = quotes[0][0].revision
    if len(measured) == 1:
        return {"measurement": measured[0], "envelope_id": used[0], "prices": prices}
    return {"measurements": measured, "envelope_ids": used, "prices": prices}


def _result(row: Mapping[str, Any]) -> AdmissionResult:
    return AdmissionResult(
        reservation_id=row["reservation_id"],
        decision=Decision(row["decision"]),
        state=row["state"],
        hold_nano=row["hold_nano"],
        deadline=row["deadline"],
        denied_node=row["denied_node"],
        denied_reason=row["denied_reason"],
        replay=row["replay"],
    )


class AdmissionStore:
    """Durable admission operations on PostgreSQL (ARCHITECTURE §4.2, ADR-0018).

    ``org_id`` must come from the authenticated credential, never from request input
    (ADR-0015). Every method is one implicit transaction; nothing is held between calls.
    Operations keyed by an id are idempotent, so a lost connection is resolved by re-sending
    the same operation at most ``outcome_retries`` more times before reporting
    ``OutcomeUnknownError``.
    """

    def __init__(
        self,
        pool: Pool,
        *,
        outcome_retries: int = 2,
        observer: TimingObserver | None = None,
        escrow_holder: str | None = None,
        escrow_slots: int = 1,
        commit_timeout_s: float = DEFAULT_COMMIT_TIMEOUT_S,
        topology: Topology | None = None,
    ) -> None:
        """``escrow_holder`` identifies this API worker's escrow leases (ADR-0019).

        It must be unique per running worker process; leases of a crashed holder are returned
        by the reclaimer once idle. ``escrow_slots`` stripes the worker's admissions over that
        many leases per escrowed counter, trading lease-row contention for fragmentation.
        Without a holder every admission holds directly, including on escrow-enabled nodes.

        ``commit_timeout_s`` bounds client-facing writes (S4); ``topology`` pauses them while
        this worker's view of the primary is stale (FAILURE_SEMANTICS §5).
        """
        if outcome_retries < 0:
            raise ValueError("outcome_retries must be >= 0")
        if escrow_holder is not None and not _HOLDER_PATTERN.fullmatch(escrow_holder):
            raise ValueError("escrow_holder must be 1-96 characters of [A-Za-z0-9._:-]")
        if not 1 <= escrow_slots <= MAX_ESCROW_SLOTS:
            raise ValueError(f"escrow_slots must be in [1, {MAX_ESCROW_SLOTS}]")
        if commit_timeout_s <= 0:
            raise ValueError("commit_timeout_s must be positive")
        self._commit_timeout_s = commit_timeout_s
        self._topology = topology
        self._pool = pool
        self._outcome_retries = outcome_retries
        self._observer = observer
        self._escrow_holder = escrow_holder
        self._escrow_slots = escrow_slots
        self.prices = PriceBook(pool)

    @property
    def pool(self) -> Pool:
        return self._pool

    @property
    def topology(self) -> Topology | None:
        return self._topology

    async def _verified(self) -> None:
        if self._topology is not None:
            await self._topology.ensure_verified(self._pool)

    @property
    def escrow_holder(self) -> str | None:
        return self._escrow_holder

    def _holder_for(self, reservation_id: uuid.UUID) -> str | None:
        if self._escrow_holder is None:
            return None
        # Deterministic per reservation, so a re-sent admission uses the same lease row.
        return f"{self._escrow_holder}/{reservation_id.int % self._escrow_slots}"

    async def admit(
        self,
        org_id: uuid.UUID,
        request: AdmissionRequest,
        *,
        subtree: uuid.UUID | None = None,
        credential: str | None = None,
    ) -> AdmissionResult:
        params = {
            "org": org_id,
            "rid": request.reservation_id,
            "key": credential,
            "lcid": request.logical_call_id,
            "fp": request.fingerprint,
            "tags": Jsonb(dict(request.tags)),
            "bound": request.bound_nano,
            "quality": request.bound_quality.value,
            "provider": request.provider,
            "api": request.api,
            "model": request.model,
            "lease": request.lease_seconds,
            "subtree": subtree,
            "holder": self._holder_for(request.reservation_id),
        }
        await self._verified()
        return _result(
            await self._idempotent_row(
                _ATTRIBUTED if credential else _ADMIT, params, "admit", client=True
            )
        )

    async def quote(
        self, org_id: uuid.UUID, measurement: RequestMeasurement
    ) -> tuple[Prices, CostEnvelope, EnvelopeBound]:
        """What one attempt can cost at most with the organization's prices. Reserves nothing."""
        prices = await self.prices.prices(org_id)
        envelope = await self.prices.envelope(org_id, prices, measurement)
        bound = bound_measurement(envelope, measurement)
        if bound.hold_nano == 0:
            raise UnboundedError(("bound is zero: the catalog prices this request at nothing",))
        if bound.hold_nano > MAX_BOUND_NANO:
            raise UnboundedError(
                (f"bound of {bound.hold_nano} nano-USD exceeds the admissible maximum",)
            )
        return prices, envelope, bound

    async def admit_measured(
        self,
        org_id: uuid.UUID,
        request: MeasuredRequest,
        *,
        subtree: uuid.UUID | None = None,
        credential: str | None = None,
    ) -> AdmissionResult:
        """Bound the request with the organization's active prices, then reserve that bound.

        The bound is computed before the transaction, from memory, and the transaction accepts it
        only if those prices are still active. Otherwise nothing is stored and it is computed
        again.
        """
        await self._verified()
        for remaining in reversed(range(ATTEMPTS)):
            quotes = [await self.quote(org_id, m) for m in request.measurements]
            prices, envelope, _ = quotes[-1]
            if any(used != prices for used, _, _ in quotes):
                continue  # activated between two requests of a batch
            total = sum(bound.hold_nano for _, _, bound in quotes)
            if total > MAX_BOUND_NANO:
                raise UnboundedError((f"bound of {total} nano-USD exceeds the largest hold",))
            quality = worst(bound.quality for _, _, bound in quotes)
            reasons = tuple(dict.fromkeys(r for _, _, bound in quotes for r in bound.reasons))
            first = request.measurements[0]
            params = {
                "org": org_id,
                "rid": request.reservation_id,
                "key": credential,
                "lcid": request.logical_call_id,
                "fp": request.fingerprint,
                "tags": Jsonb(dict(request.tags)),
                "bound": total,
                "quality": quality.value,
                "provider": first.provider,
                "api": first.api,
                "model": first.model,
                "lease": request.lease_seconds,
                "subtree": subtree,
                "holder": self._holder_for(request.reservation_id),
                "verified": request.require_verified,
                "prices": prices.revision,
                "basis": Jsonb(_basis(request.measurements, quotes)),
            }
            try:
                row = await self._idempotent_row(
                    _ATTRIBUTED_MEASURED if credential else _ADMIT_MEASURED,
                    params,
                    "admit",
                    client=True,
                )
            except PricesChangedError:
                self.prices.forget(org_id)
                if not remaining:
                    raise
            except StrictBoundRequiredError as error:
                raise UnboundedError(reasons, str(error)) from error
            else:
                return replace(
                    _result(row),
                    bound_nano=row["bound_nano"],
                    bound_quality=BoundQuality(row["bound_quality"]),
                    reasons=reasons,
                    envelope=envelope,
                    prices=prices.revision,
                )
        raise PricesChangedError("prices kept changing while the bound was computed")

    async def top_up(
        self, org_id: uuid.UUID, request: TopUpRequest, *, subtree: uuid.UUID | None = None
    ) -> AdmissionResult:
        params = {
            "org": org_id,
            "rid": request.reservation_id,
            "tid": request.topup_id,
            "fp": request.fingerprint,
            "amount": request.amount_nano,
            "subtree": subtree,
        }
        await self._verified()
        return _result(await self._idempotent_row(_TOP_UP, params, "top_up", client=True))

    async def extend(
        self,
        org_id: uuid.UUID,
        reservation_id: uuid.UUID,
        seconds: int,
        *,
        subtree: uuid.UUID | None = None,
    ) -> AdmissionResult:
        params = {"org": org_id, "rid": reservation_id, "seconds": seconds, "subtree": subtree}
        await self._verified()
        return _result(await self._idempotent_row(_EXTEND, params, "extend", client=True))

    async def failure_policy(
        self, org_id: uuid.UUID, tags: Mapping[str, str], *, subtree: uuid.UUID | None = None
    ) -> PolicyView:
        """The policy that applies to calls with these tags when admission is unavailable."""
        params = {"org": org_id, "tags": Jsonb(dict(tags)), "subtree": subtree}
        await self._verified()
        row = await self._idempotent_row(_POLICY, params, "failure_policy", client=True)
        return PolicyView(
            policy=FailurePolicy(row["policy"]),
            strict=row["is_strict"],
            suspended=row["suspended"],
            lease_amount_nano=row["lease_amount_nano"],
            lease_ttl_seconds=row["lease_ttl_seconds"],
            selector_keys=tuple(row["selector_keys"]),
            prices=row["prices"],
        )

    async def grant_lease(
        self, org_id: uuid.UUID, request: LeaseRequest, *, subtree: uuid.UUID | None = None
    ) -> LeaseView:
        """Pre-allocate capacity to one SDK instance (ADR-0023). A refusal stores nothing."""
        params = {
            "org": org_id,
            "lease": request.lease_id,
            "fp": request.fingerprint,
            "tags": Jsonb(dict(request.tags)),
            "holder": request.holder_instance_id,
            "verifier": request.verifier,
            "subtree": subtree,
        }
        await self._verified()
        return _lease(await self._idempotent_row(_GRANT, params, "lease_grant", client=True))

    async def renew_lease(
        self,
        org_id: uuid.UUID,
        lease_id: uuid.UUID,
        *,
        holder_instance_id: str,
        verifier: bytes,
        subtree: uuid.UUID | None = None,
    ) -> LeaseView:
        """Extend a lease's time, never its capacity. Re-sending a renewal is harmless."""
        params = {
            "org": org_id,
            "lease": lease_id,
            "holder": holder_instance_id,
            "verifier": verifier,
            "subtree": subtree,
        }
        await self._verified()
        return _lease(await self._idempotent_row(_RENEW, params, "lease_renew", client=True))

    async def sweep(self, org_id: uuid.UUID, limit: int) -> int:
        row = await self._idempotent_row(_SWEEP, {"org": org_id, "limit": limit}, "sweep")
        swept: int = row["swept"]
        return swept

    async def orgs_with_expired_holds(self, limit: int) -> list[uuid.UUID]:
        return await self._org_ids(_DUE_ORGS, {"limit": limit})

    async def reclaim_idle_leases(self, org_id: uuid.UUID, limit: int) -> int:
        """Close escrow leases idle past their expiry; returns only their free capacity."""
        row = await self._idempotent_row(_RECLAIM, {"org": org_id, "limit": limit}, "reclaim")
        closed: int = row["closed"]
        return closed

    async def orgs_with_idle_leases(self, limit: int) -> list[uuid.UUID]:
        return await self._org_ids(_IDLE_ORGS, {"limit": limit})

    async def release_escrow(self, *, max_orgs: int = 1000) -> int:
        """Graceful shutdown: return the free capacity of this worker's ACTIVE leases.

        Only free capacity moves; reservations already admitted through a lease stay HELD.
        Crash recovery does not depend on this call (the reclaimer handles idle leases).
        """
        if self._escrow_holder is None:
            return 0
        prefix = f"{self._escrow_holder}/"
        total = 0
        while orgs := await self._org_ids(_HOLDER_ORGS, {"prefix": prefix, "limit": max_orgs}):
            for org_id in orgs:
                row = await self._idempotent_row(
                    _RELEASE, {"org": org_id, "prefix": prefix}, "release"
                )
                total += row["closed"]
        return total

    async def _org_ids(self, statement: str, params: Mapping[str, object]) -> list[uuid.UUID]:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(statement, params)
                return [row["org_id"] for row in await cursor.fetchall()]
        except (psycopg.Error, PoolTimeout) as error:
            raise classify(error, sent=True) from error

    async def durability_report(self) -> dict[str, Any]:
        """Durability mode of a pooled session (the mode admissions run under) and the status of
        each assumption S1-S7 (FAILURE_SEMANTICS §5.1): verified, attested, enforced, or
        ``not_established``. Strict budgets are admitted only when ``strict_allowed``."""
        try:
            async with self._pool.connection() as conn:
                mode = await (await conn.execute(_DURABILITY)).fetchone()
                events = await (await conn.execute(_TOPOLOGY_EVENTS)).fetchone()
        except (psycopg.Error, PoolTimeout) as error:
            raise self._lost(classify(error, sent=True)) from error
        if mode is None or events is None:
            raise AdmissionStoreError("durability query returned no row")
        status = {"S1": "not_established", "S2": "not_established", "S3": "not_established"}
        status |= dict(item.split(":", 1) for item in mode["assumptions"])
        status |= _ASSUMPTIONS_BY_API
        topology = self._topology
        return {
            "mode": mode["mode"],
            "strict_allowed": mode["strict_ok"],
            "assumptions": dict(sorted(status.items())),
            "topology": {
                "timeline_id": events["timeline_id"],
                "changes_recorded": max(0, events["changes"]),
                "last_recorded_at": events["last_at"].isoformat() if events["last_at"] else None,
                "this_worker_stale": topology.stale_reason if topology is not None else None,
            },
        }

    async def get(
        self, org_id: uuid.UUID, reservation_id: uuid.UUID, *, subtree: uuid.UUID | None = None
    ) -> ReservationView | None:
        try:
            async with (
                self._pool.borrow(Work.ADMISSION, org_id) as conn,
                conn.transaction(),
            ):
                await conn.execute(_SCOPE, {"org": str(org_id)})
                cursor = await conn.execute(
                    _GET, {"org": org_id, "rid": reservation_id, "subtree": subtree}
                )
                row = await cursor.fetchone()
                if row is None:
                    cursor = await conn.execute(
                        _GET_ARCHIVED, {"org": org_id, "rid": reservation_id, "subtree": subtree}
                    )
                    row = await cursor.fetchone()
        except (psycopg.Error, PoolTimeout) as error:
            raise classify(error, sent=True) from error
        if row is None:
            return None
        return ReservationView(
            reservation_id=row["reservation_id"],
            logical_call_id=row["logical_call_id"],
            state=row["state"],
            bound_nano=row["bound_nano"],
            hold_nano=row["hold_nano"],
            bound_quality=row["bound_quality"],
            provider=row["provider"],
            api=row["api"],
            model=row["model_requested"],
            tags=row["tags"],
            chain=tuple(
                ChainEntry(
                    node_id=uuid.UUID(c["node_id"]),
                    scope_key=c["scope_key"],
                    window_id=c["window_id"],
                )
                for c in row["chain"]
            ),
            denied_node=row["denied_node"],
            denied_reason=row["denied_reason"],
            deadline=row["deadline"],
            created_at=row["created_at"],
            terminal_at=row["terminal_at"],
        )

    async def _idempotent_row(
        self,
        statement: str,
        params: Mapping[str, object],
        operation: str,
        *,
        client: bool = False,
    ) -> Mapping[str, Any]:
        attempt = 0
        while True:
            try:
                return await self._one_row(statement, params, operation, client=client)
            except CommitUnconfirmedError:
                # Re-sending at once would wait on the same replication stall: answer 503 and
                # let the client retry the same id after Retry-After.
                raise
            except OutcomeUnknownError:
                if attempt >= self._outcome_retries:
                    raise
                attempt += 1
                # Re-sending the same operation id is safe: a committed first attempt is
                # replayed, an uncommitted one is redone (a concurrent duplicate serializes on
                # the reservation's primary-key entry).
                _log.warning(
                    "operation outcome unknown; re-sending",
                    extra={"operation": operation, "attempt": attempt},
                )
                await asyncio.sleep(0)

    async def _one_row(
        self,
        statement: str,
        params: Mapping[str, object],
        operation: str,
        *,
        client: bool = False,
    ) -> Mapping[str, Any]:
        started = time.perf_counter_ns()
        org = cast(uuid.UUID, params["org"])
        async with contextlib.AsyncExitStack() as turn:
            try:
                await turn.enter_async_context(
                    self._pool.gate.slot(Work.ADMISSION, org, self._pool.timeout)
                )
            except PoolTimeout as error:
                raise self._lost(classify(error, sent=False)) from error
            return await self._one_row_now(
                statement, params, operation, client=client, acquire_started=started
            )

    async def _one_row_now(
        self,
        statement: str,
        params: Mapping[str, object],
        operation: str,
        *,
        client: bool,
        acquire_started: int,
    ) -> Mapping[str, Any]:
        try:
            conn = await self._pool.getconn()
        except (psycopg.Error, PoolTimeout) as error:
            raise self._lost(classify(error, sent=False)) from error
        pool_wait_ns = time.perf_counter_ns() - acquire_started
        statement_started = time.perf_counter_ns()
        warnings: list[str] = []

        def on_notice(diagnostic: psycopg.errors.Diagnostic) -> None:
            if diagnostic.severity_nonlocalized == "WARNING":
                warnings.append(diagnostic.message_primary or "warning")

        conn.add_notice_handler(on_notice)
        try:
            if client:
                async with asyncio.timeout(self._commit_timeout_s):
                    cursor = await conn.execute(statement, params)
                    row = await cursor.fetchone()
            else:
                cursor = await conn.execute(statement, params)
                row = await cursor.fetchone()
        except TimeoutError as error:
            await _cancel(conn)
            raise CommitUnconfirmedError(
                f"{operation} not confirmed within {self._commit_timeout_s}s "
                "(synchronous replication stalled or database unresponsive)"
            ) from error
        except psycopg.Error as error:
            failure = self._lost(classify(error, sent=True))
            if isinstance(failure, FailoverPausedError):
                await conn.close()  # never hand a read-only server's session out again
            raise failure from error
        finally:
            conn.remove_notice_handler(on_notice)
            database_ns = time.perf_counter_ns() - statement_started
            if self._observer is not None:
                # Observers are for measurements only. A broken metrics callback must not turn a
                # committed admission into an application-visible failure.
                try:
                    self._observer(operation, pool_wait_ns, database_ns)
                except Exception:  # noqa: BLE001 - isolate optional telemetry from money
                    _log.exception("admission timing observer failed")
            # A connection left mid-statement (error or cancellation) is discarded by the pool;
            # a cancelled call's outcome is unknown and is resolved by re-sending the same id.
            await self._pool.putconn(conn)
        if warnings:
            # S4: the canonical case is "canceling wait for synchronous replication ...
            # committed locally but might not have been replicated". Any WARNING from a
            # financial write is treated the same way (messages may be localized); no
            # admission function emits warnings on its normal path.
            _log.error(
                "commit returned a warning; reporting the operation as unconfirmed",
                extra={"operation": operation, "warning": warnings[0]},
            )
            raise CommitUnconfirmedError(f"{operation} commit unconfirmed: {warnings[0]}")
        if row is None:
            raise AdmissionStoreError("admission function returned no row")
        return row

    def _lost(self, error: AdmissionStoreError) -> AdmissionStoreError:
        """A lost connection, or a primary that turned read-only, may mean a failover: stop
        trusting the view."""
        if self._topology is not None and isinstance(
            error, OutcomeUnknownError | StoreUnavailableError | FailoverPausedError
        ):
            self._topology.mark_stale(f"{type(error).__name__}: {error}")
        return error


async def _cancel(conn: AsyncConnection[dict[str, Any]]) -> None:
    """Ask the server to stop waiting. A backend blocked in the synchronous-replication wait does
    not read the socket, so closing the connection alone would leave it waiting with its row
    locks held. Cancelling ends the wait (the transaction stays committed locally, S4)."""
    try:
        await conn.cancel_safe(timeout=_CANCEL_TIMEOUT_S)
    except (psycopg.Error, OSError):
        _log.warning("could not cancel a timed-out statement", exc_info=True)
