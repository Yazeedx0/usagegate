import asyncio
import contextlib
import logging
import os
import re
import secrets
import socket
import uuid
import zlib
from base64 import b64encode
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Final

import psycopg
from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.types import ASGIApp, Message, Receive, Send
from starlette.types import Scope as Scope_

from usagegate_core.admission import (
    MAX_BOUND_NANO,
    MAX_LEASE_SECONDS,
    MAX_MEASUREMENTS,
    AdmissionError,
    AdmissionRequest,
    AdmissionResult,
    BoundQuality,
    MeasuredRequest,
    TopUpRequest,
    normalize_tags,
)
from usagegate_core.bounds import CostEnvelope
from usagegate_core.client_leases import FailurePolicy, LeaseRequest, LeaseSecret
from usagegate_core.measurement import (
    MEASUREMENT_VERSION,
    MeasurementError,
    MeasurementVersionError,
    RequestMeasurement,
)
from usagegate_core.report import REPORT_VERSION
from usagegate_server import __version__
from usagegate_server.admission import DEFAULT_COMMIT_TIMEOUT_S, AdmissionStore, LeaseView, Pool
from usagegate_server.auth import (
    AuthenticationError,
    Authenticator,
    AuthorizationError,
    Principal,
    Scope,
)
from usagegate_server.backend import planners
from usagegate_server.backend import routes as backend_routes
from usagegate_server.dashboard import routes as dashboard_routes
from usagegate_server.db.errors import (
    AdmissionPausedError,
    AdmissionStoreError,
    IdempotencyConflictError,
    OutcomeUnknownError,
    OverloadedError,
    RequestRejectedError,
    ReservationNotFoundError,
    SubtreeViolationError,
    TransientStoreError,
)
from usagegate_server.db.fairness import Work
from usagegate_server.db.inbox import ConflictError
from usagegate_server.db.migrate import (
    SchemaMismatchError,
    ensure_current,
    ensure_current_before_pool,
)
from usagegate_server.db.pool import PoolSettings, create_pool, writable_conninfo
from usagegate_server.ingest import BatchSizeError, ingest, read_batch
from usagegate_server.management import routes as management_routes
from usagegate_server.metrics import CONTENT_TYPE, ApiMetrics
from usagegate_server.pricing import UnboundedError
from usagegate_server.topology import Topology

# Admission API (FAILURE_SEMANTICS §3.1). A budget denial is a successful response with
# decision="denied"; HTTP errors are reserved for requests that were not decided.
#
# Status mapping:
#   401 bad/expired/revoked key   403 missing scope, outside the key's subtree, or admission
#                                     paused for the organization by an operator
#   404 unknown reservation, or an org_id in the body/path that is not the key's org
#   409 idempotency conflict      422 invalid request (incl. strict node without VERIFIED bound,
#                                     or without a D = 0 durability mode: durability_unverified)
#   503 contention / unavailable / outcome_unknown / commit_unconfirmed (S4) / failover (stale
#       database view), with Retry-After; retry with the SAME id.

RETRY_AFTER_S = "1"
MAX_ENVELOPE_LIFETIME: Final = timedelta(hours=24)
MIN_BOOTSTRAP_TOKEN = 32
PRODUCTION_PEPPER_HEX_MIN = 64
PRODUCTION_DB_PASSWORD_MIN = 16
_log = logging.getLogger("usagegate.api")


class AdmissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation_id: uuid.UUID
    logical_call_id: uuid.UUID
    tags: dict[str, str] = Field(default_factory=dict)
    provider: str
    api: str
    model: str
    lease_seconds: int = Field(ge=1, le=MAX_LEASE_SECONDS)
    customer: str | None = Field(default=None, min_length=1, max_length=128)
    org_id: uuid.UUID | None = None

    measurements: list[dict[str, Any]] | None = Field(
        default=None, min_length=1, max_length=MAX_MEASUREMENTS
    )
    """Sizes and price-relevant parameters of the provider request (contract version 1), or of
    each request of a provider batch. The server computes the bound. Send either this or an own
    bound."""
    require_verified: bool = False
    """With ``measurements``: refuse the call unless the bound is VERIFIED."""
    envelope: bool = False
    """With one measurement: return the rates too, for admission from client leases."""

    bound_nano: int | None = Field(default=None, ge=1, le=MAX_BOUND_NANO)
    bound_quality: BoundQuality | None = None

    @model_validator(mode="after")
    def _one_bound(self) -> "AdmissionBody":
        own = (self.bound_nano is not None, self.bound_quality is not None)
        if self.measurements is None:
            if not all(own):
                raise ValueError("send measurements, or bound_nano with bound_quality")
            if self.require_verified or self.envelope:
                raise ValueError("require_verified and envelope belong to measurements")
        elif any(own):
            raise ValueError("a measured request has no bound of its own")
        elif self.envelope and len(self.measurements) > 1:
            raise ValueError("ask for the rates of one request at a time")
        return self


class QuoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    api: str
    model: str
    measurement: dict[str, Any]


class TopUpBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topup_id: uuid.UUID
    amount_nano: int = Field(ge=1, le=MAX_BOUND_NANO)


class ExtendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seconds: int = Field(ge=1, le=MAX_LEASE_SECONDS)


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tags: dict[str, str] = Field(default_factory=dict)
    customer: str | None = Field(default=None, min_length=1, max_length=128)


class PolicyOut(BaseModel):
    policy: FailurePolicy
    strict: bool
    suspended: bool
    lease_amount_nano: int | None
    lease_ttl_seconds: int | None
    selector_keys: list[str]
    prices: str
    """Changes when other prices become active: envelopes from before are then outdated."""


class LeaseBody(PolicyBody):
    lease_id: uuid.UUID
    holder_instance_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    verifier: str = Field(pattern=r"^[0-9a-f]{64}$")


class RenewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holder_instance_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    secret: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


class LeaseOut(BaseModel):
    lease_id: uuid.UUID
    state: str
    amount_nano: int
    lifetime_ms: int
    expires_at: datetime
    strict: bool
    selector_keys: list[str]
    replay: bool


class DecisionOut(BaseModel):
    reservation_id: uuid.UUID
    decision: str
    state: str
    hold_nano: int
    deadline: datetime | None
    denied_node: uuid.UUID | None
    denied_reason: str | None
    replay: bool


class RatesOut(BaseModel):
    """The rates behind a bound, and how long they may be used without asking again."""

    prices: str
    envelope: dict[str, Any]
    envelope_lifetime_ms: int


class BoundOut(BaseModel):
    bound_nano: int
    bound_quality: BoundQuality
    reasons: list[str]
    rates: RatesOut | None


class MeasuredDecisionOut(DecisionOut, BoundOut):
    """A decision on a bound that the server computed."""


class QuoteOut(BoundOut):
    model: str
    """The catalog's name for the requested model."""
    input_tokens: int
    output_tokens: int


class _ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retry: bool = False,
        reasons: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry = retry
        self.reasons = reasons


def _out(result: AdmissionResult) -> DecisionOut:
    return DecisionOut(
        reservation_id=result.reservation_id,
        decision=result.decision.value,
        state=result.state,
        hold_nano=result.hold_nano,
        deadline=result.deadline,
        denied_node=result.denied_node,
        denied_reason=result.denied_reason,
        replay=result.replay,
    )


def _measured_out(result: AdmissionResult, *, rates: bool) -> MeasuredDecisionOut:
    assert result.bound_nano is not None  # noqa: S101 - set for every measured admission
    assert result.bound_quality is not None  # noqa: S101
    assert result.envelope is not None  # noqa: S101
    assert result.prices is not None  # noqa: S101
    return MeasuredDecisionOut(
        **_out(result).model_dump(),
        bound_nano=result.bound_nano,
        bound_quality=result.bound_quality,
        reasons=list(result.reasons),
        rates=_rates_out(result.envelope, result.prices) if rates else None,
    )


def _rates_out(envelope: CostEnvelope, revision: str) -> RatesOut:
    lifetime = MAX_ENVELOPE_LIFETIME
    if envelope.valid_until is not None:
        lifetime = min(lifetime, envelope.valid_until - datetime.now(UTC))
    return RatesOut(
        prices=_price_token(revision),
        envelope=envelope.to_json_dict(),
        envelope_lifetime_ms=max(0, lifetime // timedelta(milliseconds=1)),
    )


def _price_token(revision: str) -> str:
    """Prices also change with the catalogs that a server release ships."""
    return f"{revision}-{__version__}"


def _lease_out(lease: LeaseView) -> LeaseOut:
    return LeaseOut(
        lease_id=lease.lease_id,
        state=lease.state,
        amount_nano=lease.amount_nano,
        lifetime_ms=lease.lifetime_ms,
        expires_at=lease.expires_at,
        strict=lease.strict,
        selector_keys=list(lease.selector_keys),
        replay=lease.replay,
    )


def _translate(error: Exception) -> _ApiError:
    if isinstance(error, SubtreeViolationError | AdmissionPausedError):
        return _ApiError(403, error.code, str(error))
    if isinstance(error, ReservationNotFoundError):
        return _ApiError(404, error.code, "reservation not found")
    if isinstance(error, IdempotencyConflictError):
        return _ApiError(409, error.code, str(error))
    if isinstance(error, RequestRejectedError):
        reasons = error.reasons if isinstance(error, UnboundedError) else ()
        return _ApiError(422, error.code, str(error), reasons=reasons)
    if isinstance(error, AdmissionError | MeasurementError):
        newer = isinstance(error, MeasurementVersionError)
        return _ApiError(422, "unsupported_contract" if newer else "invalid_request", str(error))
    if isinstance(error, TransientStoreError | OutcomeUnknownError):
        status = 429 if isinstance(error, OverloadedError) else 503
        return _ApiError(status, error.code, str(error), retry=True)
    raise error


def create_app(  # noqa: PLR0915 - route registration is intentionally explicit
    store: AdmissionStore,
    authenticator: Authenticator,
    *,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]] | None = None,
    bootstrap_token: str | None = None,
    metrics: bool = False,
) -> FastAPI:
    app = FastAPI(title="UsageGate admission API", version="1", lifespan=lifespan)
    app.state.metrics_enabled = metrics
    measured = ApiMetrics()
    app.add_middleware(_Contracts)

    @app.exception_handler(_ApiError)
    async def api_error(_request: Request, error: _ApiError) -> JSONResponse:
        headers = {"Retry-After": RETRY_AFTER_S} if error.retry else None
        body: dict[str, Any] = {"code": error.code, "message": str(error)}
        if error.reasons:
            body["reasons"] = list(error.reasons)
        return JSONResponse({"error": body}, status_code=error.status, headers=headers)

    def requires(scope: Scope | None) -> Any:
        async def principal(authorization: Annotated[str, Header()] = "") -> Principal:
            token = authorization.removeprefix("Bearer ").strip()
            try:
                return await authenticator.authenticate(token, scope)
            except AuthenticationError as error:
                raise _ApiError(401, "unauthenticated", str(error)) from error
            except AuthorizationError as error:
                raise _ApiError(403, "forbidden", str(error)) from error
            except ConnectionError as error:
                raise _ApiError(503, "unavailable", str(error), retry=True) from error

        return Depends(principal)

    admitter = requires(Scope.ADMIT)
    reader = requires(Scope.READ)
    _register_ingest(app, store, requires(Scope.INGEST), measured)
    _register_leases(app, store, admitter)

    @app.post("/v1/admissions")
    async def admit(
        body: AdmissionBody, who: Principal = admitter
    ) -> MeasuredDecisionOut | DecisionOut:
        if body.org_id is not None and body.org_id != who.org_id:
            raise _ApiError(404, "not_found", "not found")  # never reveal other orgs
        started = perf_counter()
        try:
            answer = await _admit(store, who, body)
        except Exception as error:
            measured.admission("error", perf_counter() - started)
            raise _translate(error) from error
        outcome = "denied" if answer.denied_node else "admitted"
        measured.admission(outcome, perf_counter() - started)
        return answer

    @app.post("/v1/quotes")
    async def quote(body: QuoteBody, who: Principal = admitter) -> QuoteOut:
        """The bound that an admission of this request would reserve now. Reserves nothing, and
        no guarded call needs it."""
        try:
            measurement = RequestMeasurement.from_json_dict(
                body.measurement, provider=body.provider, api=body.api, model=body.model
            )
            prices, envelope, bound = await store.quote(who.org_id, measurement)
        except Exception as error:
            raise _translate(error) from error
        return QuoteOut(
            bound_nano=bound.hold_nano,
            bound_quality=bound.quality,
            reasons=list(bound.reasons),
            rates=_rates_out(envelope, prices.revision),
            model=envelope.canonical_model,
            input_tokens=bound.input_tokens,
            output_tokens=bound.output_tokens,
        )

    @app.post("/v1/admissions/{reservation_id}/topups")
    async def top_up(
        reservation_id: uuid.UUID, body: TopUpBody, who: Principal = admitter
    ) -> DecisionOut:
        try:
            request = TopUpRequest(
                reservation_id=reservation_id, topup_id=body.topup_id, amount_nano=body.amount_nano
            )
            return _out(await store.top_up(who.org_id, request, subtree=who.subtree))
        except Exception as error:
            raise _translate(error) from error

    @app.post("/v1/admissions/{reservation_id}/extend")
    async def extend(
        reservation_id: uuid.UUID, body: ExtendBody, who: Principal = admitter
    ) -> DecisionOut:
        try:
            return _out(
                await store.extend(who.org_id, reservation_id, body.seconds, subtree=who.subtree)
            )
        except Exception as error:
            raise _translate(error) from error

    @app.get("/v1/admissions/{reservation_id}")
    async def get(reservation_id: uuid.UUID, who: Principal = reader) -> dict[str, Any]:
        try:
            view = await store.get(who.org_id, reservation_id, subtree=who.subtree)
        except Exception as error:
            raise _translate(error) from error
        if view is None:
            raise _ApiError(404, "reservation_not_found", "reservation not found")
        return {
            "reservation_id": str(view.reservation_id),
            "state": view.state,
            "bound_nano": view.bound_nano,
            "hold_nano": view.hold_nano,
            "bound_quality": view.bound_quality,
            "deadline": view.deadline.isoformat() if view.deadline else None,
            "denied_node": str(view.denied_node) if view.denied_node else None,
            "chain": [
                {"node_id": str(c.node_id), "scope_key": c.scope_key, "window_id": c.window_id}
                for c in view.chain
            ],
        }

    @app.get("/v1/durability")
    async def durability(_who: Principal = reader) -> dict[str, Any]:
        """Deployment durability report (FAILURE_SEMANTICS §4.6, §5.1): the mode admissions
        currently run under and which of S1-S7 are verified by the server or attested by the
        operator. Strict guarantees hold only under all of them."""
        try:
            return await store.durability_report()
        except Exception as error:
            raise _translate(error) from error

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint() -> PlainTextResponse:
        if not app.state.metrics_enabled:
            raise _ApiError(404, "not_found", "not found")
        stats = store.pool.get_stats()
        idle = stats.get("pool_available", 0)
        connections = {
            "idle": idle,
            "in_use": stats.get("pool_size", 0) - idle,
            "waiting": stats.get("requests_waiting", 0)
            + sum(store.pool.gate.waiting(work) for work in Work),
        }
        return PlainTextResponse(measured.render(connections), media_type=CONTENT_TYPE)

    dashboard_routes.register(app, store.pool)
    management_routes.register(
        app,
        store.pool,
        authenticator,
        backend_routes.configure(app, store.pool, requires(None), bootstrap_token=bootstrap_token),
    )
    _register_frontend(app)
    return app


async def _admit(
    store: AdmissionStore, who: Principal, body: AdmissionBody
) -> MeasuredDecisionOut | DecisionOut:
    if body.measurements is not None:
        measured = MeasuredRequest(
            reservation_id=body.reservation_id,
            logical_call_id=body.logical_call_id,
            tags=body.tags,
            measurements=tuple(
                RequestMeasurement.from_json_dict(
                    item, provider=body.provider, api=body.api, model=body.model
                )
                for item in body.measurements
            ),
            require_verified=body.require_verified,
            lease_seconds=body.lease_seconds,
            customer=body.customer,
        )
        result = await store.admit_measured(
            who.org_id, measured, subtree=who.subtree, credential=who.key_id
        )
        return _measured_out(result, rates=body.envelope)
    assert body.bound_nano is not None  # noqa: S101 - established by the body's validator
    assert body.bound_quality is not None  # noqa: S101
    request = AdmissionRequest(
        reservation_id=body.reservation_id,
        logical_call_id=body.logical_call_id,
        tags=body.tags,
        bound_nano=body.bound_nano,
        bound_quality=body.bound_quality,
        provider=body.provider,
        api=body.api,
        model=body.model,
        lease_seconds=body.lease_seconds,
        customer=body.customer,
    )
    return _out(await store.admit(who.org_id, request, subtree=who.subtree, credential=who.key_id))


class _Contracts:
    """Names the contract versions this release reads, on every answer. An SDK that needs one
    and does not find it refuses to dispatch, instead of falling back to weaker accounting."""

    HEADER: Final = (
        b"usagegate-contracts",
        f"measurement={MEASUREMENT_VERSION}, report={REPORT_VERSION}".encode(),
    )

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope_, receive: Receive, send: Send) -> None:
        async def named(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", ()), self.HEADER]
            await send(message)

        api = scope["type"] == "http" and scope["path"].startswith("/v1/")
        await self._app(scope, receive, named if api else send)


_RESERVED_PREFIXES = (
    "v1/",
    "healthz",
    "readyz",
    "dashboard",
    "metrics",
    "docs",
    "redoc",
    "openapi.json",
)


def _console_headers(page: str) -> dict[str, str]:
    """The console may run only its own scripts and may not be framed.

    Its one inline script sets the theme before the first paint, so it is allowed by its hash.
    """
    inline = "".join(
        f" 'sha256-{b64encode(sha256(script.encode()).digest()).decode()}'"
        for script in re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
    )
    return {
        "Cache-Control": "no-cache",
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'self'{inline}; style-src 'self' 'unsafe-inline';"
            " img-src 'self' data:; font-src 'self' data:; object-src 'none'; base-uri 'none';"
            " form-action 'self'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def _register_frontend(app: FastAPI) -> None:
    """Serve the built React console when packaged in the image (no CDN/runtime build)."""
    if os.environ.get("USAGEGATE_DASHBOARD", "true").strip().lower() in _FALSE:
        return
    configured = os.environ.get("USAGEGATE_FRONTEND_DIST", "").strip()
    root = Path(configured) if configured else Path("/srv/frontend/dist")
    if not root.is_dir():
        return
    root = root.resolve()
    index = root / "index.html"
    if not index.is_file():
        return

    headers = _console_headers(index.read_text(encoding="utf-8"))

    async def frontend(path: str) -> FileResponse:
        clean = path.lstrip("/")
        if not clean or any(
            clean == prefix or clean.startswith(prefix) for prefix in _RESERVED_PREFIXES
        ):
            raise _ApiError(404, "not_found", "not found")
        candidate = (root / clean).resolve()
        if root in candidate.parents and candidate.is_file():
            found = dict(headers)
            if clean.startswith("assets/"):
                found["Cache-Control"] = "public, max-age=31536000, immutable"
            return FileResponse(candidate, headers=found)
        if "." in Path(clean).name:
            raise _ApiError(404, "not_found", "not found")
        return FileResponse(index, headers=headers)

    @app.get("/", include_in_schema=False)
    async def root_page() -> FileResponse:
        return FileResponse(index, headers=headers)

    @app.get("/{path:path}", include_in_schema=False)
    async def spa_route(path: str) -> FileResponse:
        return await frontend(path)


class ConfigurationError(ValueError):
    """The server environment is missing or has an invalid setting."""


_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


def app_from_env(environ: Mapping[str, str] = os.environ) -> FastAPI:
    """Build the admission API from environment variables.

    Required:
      ``USAGEGATE_DATABASE_URL``         application-role DSN for the connection pool
                                          (may point at a transaction-mode PgBouncer).
      ``USAGEGATE_LISTEN_DATABASE_URL``  application-role DSN for credential-invalidation
                                          ``LISTEN``. Must reach PostgreSQL directly: a
                                          transaction-mode PgBouncer does not deliver
                                          notifications, which would leave revocations
                                          trusted for up to the cache TTL.
      ``USAGEGATE_API_KEY_PEPPER``       hex-encoded HMAC pepper, at least 32 bytes.

    Optional: ``USAGEGATE_PGBOUNCER`` (bool, default false),
    ``USAGEGATE_POOL_MIN_SIZE`` (default 2), ``USAGEGATE_POOL_MAX_SIZE`` (default 20),
    ``USAGEGATE_ESCROW_HOLDER`` (this worker's escrow lease owner; default a fresh
    ``<host>:<pid>:<random>`` per process, so a restarted worker never reuses a dead one's
    leases), ``USAGEGATE_ESCROW_SLOTS`` (leases per escrowed counter, default 1),
    ``USAGEGATE_COMMIT_TIMEOUT_S`` (longest wait for an admission commit, including the
    synchronous standby; default 5). Escrow only applies to nodes an operator configured with
    escrow on (D4: off by default). The pool always targets a read-write server (S5).

    Configuration is validated here, before the server starts accepting connections; the
    pool and listener are opened by the app lifespan and closed on shutdown.
    """
    dsn = _required(environ, "USAGEGATE_DATABASE_URL")
    listen_dsn = _required(environ, "USAGEGATE_LISTEN_DATABASE_URL")
    pepper_hex = _required(environ, "USAGEGATE_API_KEY_PEPPER")
    try:
        pepper = bytes.fromhex(pepper_hex)
    except ValueError as error:
        raise ConfigurationError("USAGEGATE_API_KEY_PEPPER must be hex-encoded") from error
    _validate_production_secrets(environ, dsn, pepper_hex)
    settings = PoolSettings(
        conninfo=dsn,
        min_size=_int(environ, "USAGEGATE_POOL_MIN_SIZE", 2),
        max_size=_int(environ, "USAGEGATE_POOL_MAX_SIZE", 20),
        pgbouncer_transaction_mode=_bool(environ, "USAGEGATE_PGBOUNCER"),
    )
    topology = Topology()
    try:
        pool = create_pool(settings, configure=topology.configure)
    except ValueError as error:
        raise ConfigurationError(f"USAGEGATE_DATABASE_URL: {error}") from error
    try:
        authenticator = Authenticator(pool, pepper)
    except ValueError as error:
        raise ConfigurationError(f"USAGEGATE_API_KEY_PEPPER: {error}") from error
    holder = environ.get("USAGEGATE_ESCROW_HOLDER", "").strip() or default_escrow_holder()
    try:
        store = AdmissionStore(
            pool,
            escrow_holder=holder,
            escrow_slots=_int(environ, "USAGEGATE_ESCROW_SLOTS", 1),
            commit_timeout_s=_float(
                environ, "USAGEGATE_COMMIT_TIMEOUT_S", DEFAULT_COMMIT_TIMEOUT_S
            ),
            topology=topology,
        )
    except ValueError as error:
        raise ConfigurationError(f"escrow settings: {error}") from error

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await _open(pool, dsn)
        listener = asyncio.create_task(authenticator.listen(listen_dsn), name="credential-listener")
        try:
            async with contextlib.AsyncExitStack() as resources:
                if config := environ.get("USAGEGATE_PLANNERS"):
                    _app.state.planners = await planners.load(
                        config, pool, authenticator, resources
                    )
                yield
        finally:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener
            try:
                # Graceful shutdown returns this worker's free escrow capacity at once. If it
                # fails (or the process crashes), the reclaimer returns it after the idle time.
                await store.release_escrow()
            except AdmissionStoreError:
                _log.exception("escrow release on shutdown failed; the reclaimer will recover")
            await pool.close()

    token = environ.get("USAGEGATE_BOOTSTRAP_TOKEN", "").strip() or None
    if token is not None and len(token) < MIN_BOOTSTRAP_TOKEN:
        raise ConfigurationError("USAGEGATE_BOOTSTRAP_TOKEN must be at least 32 characters")
    return create_app(
        store,
        authenticator,
        lifespan=lifespan,
        bootstrap_token=token,
        metrics=_bool(environ, "USAGEGATE_METRICS"),
    )


_WEAK_SECRETS = frozenset(
    {
        "",
        "changeme",
        "change-me",
        "password",
        "postgres",
        "usagegate",
        "usagegate_demo",
        "secret",
        "development",
        "local-development-only",
    }
)


def _validate_production_secrets(environ: Mapping[str, str], dsn: str, pepper_hex: str) -> None:
    """Reject obvious defaults when USAGEGATE_ENV=production (non-production stays unchanged)."""
    if environ.get("USAGEGATE_ENV", "").strip().lower() not in {"production", "prod"}:
        return
    if len(pepper_hex) < PRODUCTION_PEPPER_HEX_MIN:
        raise ConfigurationError(
            "USAGEGATE_API_KEY_PEPPER must be at least 64 hex characters in production"
        )
    try:
        password = str(conninfo_to_dict(dsn).get("password") or "")
    except Exception as error:
        raise ConfigurationError(f"USAGEGATE_DATABASE_URL is invalid: {error}") from error
    if password.lower() in _WEAK_SECRETS or len(password) < PRODUCTION_DB_PASSWORD_MIN:
        raise ConfigurationError(
            "USAGEGATE_DATABASE_URL uses a weak/default password; generate a secret of at least "
            "24 random hex characters (see .env.example and `usagegate init`)"
        )


def default_escrow_holder() -> str:
    host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())[:48] or "host"
    return f"{host}:{os.getpid()}:{secrets.token_hex(4)}"


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} is required")
    return value


def _int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise ConfigurationError(f"{name} must be an integer") from error


def _float(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as error:
        raise ConfigurationError(f"{name} must be a number") from error


async def _open(pool: Pool, dsn: str) -> None:
    try:
        await ensure_current_before_pool(writable_conninfo(dsn))
        await pool.open(wait=True)
        await ensure_current(pool)
    except SchemaMismatchError as error:
        await pool.close()
        raise ConfigurationError(str(error)) from error


def _bool(environ: Mapping[str, str], name: str) -> bool:
    raw = environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigurationError(f"{name} must be a boolean")


def _register_leases(app: FastAPI, store: AdmissionStore, admitter: Any) -> None:
    """Failure policies and client leases (ADR-0023). A lease that cannot be granted now is 422
    ``lease_capacity``: not a budget decision about any call, which is still admitted singly."""

    @app.post("/v1/failure-policy")
    async def failure_policy(body: PolicyBody, who: Principal = admitter) -> PolicyOut:
        try:
            tags = normalize_tags(body.tags, body.customer)
            view = await store.failure_policy(who.org_id, tags, subtree=who.subtree)
        except Exception as error:
            raise _translate(error) from error
        return PolicyOut(
            policy=view.policy,
            strict=view.strict,
            suspended=view.suspended,
            lease_amount_nano=view.lease_amount_nano,
            lease_ttl_seconds=view.lease_ttl_seconds,
            selector_keys=list(view.selector_keys),
            prices=_price_token(view.prices),
        )

    @app.post("/v1/client-leases")
    async def grant_client_lease(body: LeaseBody, who: Principal = admitter) -> LeaseOut:
        try:
            request = LeaseRequest(
                lease_id=body.lease_id,
                tags=body.tags,
                customer=body.customer,
                holder_instance_id=body.holder_instance_id,
                verifier=bytes.fromhex(body.verifier),
            )
            return _lease_out(await store.grant_lease(who.org_id, request, subtree=who.subtree))
        except Exception as error:
            raise _translate(error) from error

    @app.post("/v1/client-leases/{lease_id}/renew")
    async def renew_client_lease(
        lease_id: uuid.UUID, body: RenewBody, who: Principal = admitter
    ) -> LeaseOut:
        try:
            return _lease_out(
                await store.renew_lease(
                    who.org_id,
                    lease_id,
                    holder_instance_id=body.holder_instance_id,
                    verifier=LeaseSecret(bytes.fromhex(body.secret)).verifier,
                    subtree=who.subtree,
                )
            )
        except Exception as error:
            raise _translate(error) from error


def _register_ingest(
    app: FastAPI, store: AdmissionStore, ingester: Any, measured: ApiMetrics
) -> None:
    concurrency = 4
    active: dict[uuid.UUID, int] = {}

    @app.post("/v1/ingest")
    async def receive(request: Request, who: Principal = ingester) -> dict[str, str | int]:
        try:
            answer = await accept(request, who)
        except _ApiError as error:
            measured.ingest_failed(error.status)
            raise
        measured.ingest["ok"] += 1
        return answer

    async def accept(request: Request, who: Principal) -> dict[str, str | int]:
        org = who.org_id
        if active.get(org, 0) >= concurrency:
            raise _ApiError(429, "overloaded", "too many concurrent batches", retry=True)
        active[org] = active.get(org, 0) + 1
        try:
            return await ingest(store.pool, who, await read_batch(request), book=store.prices)
        except BatchSizeError as exc:
            raise _ApiError(413, "too_large", "batch exceeds size limit") from exc
        except (
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
            zlib.error,
            psycopg.DataError,
        ) as exc:
            raise _ApiError(422, "invalid_batch", "invalid fact batch") from exc
        except PermissionError as exc:
            raise _ApiError(403, "forbidden", "outside credential scope") from exc
        except ConflictError as exc:
            raise _ApiError(409, "conflict", "event identity conflict or sequence gap") from exc
        except AdmissionStoreError as exc:
            raise _translate(exc) from exc
        except (psycopg.Error, PoolTimeout) as exc:
            raise _ApiError(503, "unavailable", "ingest unavailable", retry=True) from exc
        finally:
            active[org] -= 1
            if not active[org]:
                del active[org]
