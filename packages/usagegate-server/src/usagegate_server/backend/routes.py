import csv
import hmac
import io
import os
from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Body, Depends, FastAPI, Header, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime

from usagegate_core.capabilities import builtin_capabilities
from usagegate_core.client_leases import FailurePolicy
from usagegate_server.admission import Pool
from usagegate_server.auth import Principal
from usagegate_server.backend import (
    chat_routes,
    contracts,
    discovery_routes,
    job_routes,
    service,
    simulation,
)
from usagegate_server.backend.auth_routes import COOKIE, Context, context, router
from usagegate_server.backend.events import updates
from usagegate_server.backend.models import Page, Period, Report, Setup
from usagegate_server.dashboard.agent import Action
from usagegate_server.db import initial_admin, reports
from usagegate_server.db.management import ManagementError, Row
from usagegate_server.management.models import Budget


def _setup_route(app: FastAPI, pool: Pool, bootstrap_token: str | None) -> None:
    @app.post("/v1/setup/administrator")
    async def setup_administrator(
        body: Setup,
        bootstrap: Annotated[str, Header(alias="X-Bootstrap-Token")] = "",
    ) -> dict[str, str]:
        if not bootstrap_token:
            raise ManagementError(403, "Bootstrap setup is disabled")
        if not bootstrap or not hmac.compare_digest(bootstrap.encode(), bootstrap_token.encode()):
            raise ManagementError(403, "Invalid bootstrap token")
        try:
            status = await initial_admin.setup_initial_admin(
                pool,
                body.organization,
                body.login,
                body.password.get_secret_value(),
                organization_name=body.organization_name,
            )
        except ValueError as exc:
            raise ManagementError(422, str(exc)) from exc
        if status == "initialized":
            raise ManagementError(409, "Organization already has an administrator")
        if status == "unknown_org":
            raise ManagementError(404, "Unknown organization; supply an organization name")
        return {
            "status": "created",
            "organization": str(body.organization),
            "login": body.login.strip(),
        }


def _request_export(page: Page) -> StreamingResponse:
    columns = [
        "reservation_id",
        "logical_call_id",
        "created_at",
        "state",
        "provider",
        "model_requested",
        "project",
        "customer",
        "bound_nano",
        "charged_nano",
        "uncertain_nano",
        "provisional_nano",
        "denied_node",
        "denied_reason",
    ]

    def cell(value: object) -> object:
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value if value is not None else ""

    def rows() -> Iterator[str]:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(columns)
        yield output.getvalue()
        for item in page.items:
            output.seek(0)
            output.truncate()
            writer.writerow(
                cell(
                    item.get("tags", {}).get(column)
                    if column in {"project", "customer"}
                    else item.get(column)
                )
                for column in columns
            )
            yield output.getvalue()

    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="usagegate-requests.csv"',
            "X-Export-Limit": "10000",
        },
    )


def configure(
    app: FastAPI,
    pool: Pool,
    programmatic: Any,
    *,
    bootstrap_token: str | None = None,
) -> Any:
    app.state.backend_pool = pool
    app.state.planners = {}
    app.include_router(chat_routes.router)
    app.include_router(job_routes.router)
    app.include_router(discovery_routes.router)
    app.include_router(router(pool))
    origins = os.getenv("USAGEGATE_FRONTEND_ORIGINS", "").split(",")
    if any("*" in o for o in origins):
        raise ValueError("Explicit origins required")
    if origins[0]:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Content-Type", "X-CSRF-Token", "Last-Event-ID"],
        )

    async def administrator(request: Request) -> Principal:
        if request.headers.get("authorization"):
            who: Principal = await programmatic.dependency(request.headers["authorization"])
            return who
        ctx = context(request, request.cookies.get(COOKIE), request.headers.get("X-CSRF-Token", ""))
        return await ctx.principal()

    _setup_route(app, pool, bootstrap_token)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/readyz")
    async def ready() -> dict[str, str]:
        await reports.ready(pool)
        return {"status": "ready"}

    @app.get("/v1/capabilities", response_model=contracts.Capabilities)
    async def capabilities(ctx: Context) -> Row:
        async with ctx.transaction(scoped=True) as (_, user):
            return {
                "role": user.role,
                "providers": [asdict(item) for item in builtin_capabilities()],
                "failure_policies": [policy.value for policy in FailurePolicy],
                "client_lease": True,
                "metered_model": ctx.org in app.state.planners,
                "unavailable": [
                    "spool_depth",
                    "cache_savings_without_baseline",
                    "verified_root_cause",
                ],
                "billing": ["openai", "anthropic", "google_export", "csv", "bigquery", "aws"],
            }

    @app.post("/v1/analytics/overview", response_model=contracts.Overview)
    async def overview(ctx: Context, b: Period) -> Row:
        return await service.overview(ctx, b)

    @app.post("/v1/analytics/spending")
    async def spending(ctx: Context, b: Period) -> Report:
        return await service.analytics(ctx, b)

    @app.post("/v1/analytics/export", response_class=Response)
    async def export(ctx: Context, b: Period) -> Response:
        report = await service.analytics(ctx, b)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["group", "confirmed_nano", "provisional_nano", "units"])
        for point in report.points:
            label = point.label or ""
            if label.lstrip().startswith(("=", "+", "-", "@")):
                label = "'" + label
            writer.writerow([label, point.confirmed_nano, point.provisional_nano, point.units])
        return Response(output.getvalue(), media_type="text/csv")

    @app.get("/v1/requests")
    async def search_requests(  # noqa: PLR0917 - FastAPI query signature mirrors the documented URL parameters
        ctx: Context,
        q: str = Query("", max_length=400),
        from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
        to: AwareDatetime | None = None,
        state: Annotated[list[str] | None, Query()] = None,
        provider: str | None = Query(None, max_length=100),
        model: str | None = Query(None, max_length=256),
        node: UUID | None = None,
        project: str | None = Query(None, max_length=256),
        customer: str | None = Query(None, max_length=256),
        agent: str | None = Query(None, max_length=256),
        feature: str | None = Query(None, max_length=256),
        credential: str | None = Query(None, max_length=64),
        sort: Literal[
            "created_at", "charged_nano", "bound_nano", "provider", "model_requested", "state"
        ] = "created_at",
        order: Literal["asc", "desc"] = "desc",
        cursor: Annotated[str, Query(max_length=2048)] = "",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Page:
        start: datetime | None = from_
        end: datetime | None = to
        return await service.search_requests(
            ctx,
            q=q,
            start=start,
            end=end,
            states=state or [],
            provider=provider or None,
            model=model or None,
            node=node,
            project=project or None,
            customer=customer or None,
            agent=agent or None,
            feature=feature or None,
            credential=credential or None,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
            cursor=cursor,
        )

    @app.get("/v1/requests/export", response_class=StreamingResponse)
    async def export_requests(  # noqa: PLR0917 - mirrors request explorer filters
        ctx: Context,
        q: str = Query("", max_length=400),
        from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
        to: AwareDatetime | None = None,
        state: Annotated[list[str] | None, Query()] = None,
        provider: str | None = Query(None, max_length=100),
        model: str | None = Query(None, max_length=256),
        node: UUID | None = None,
        project: str | None = Query(None, max_length=256),
        customer: str | None = Query(None, max_length=256),
        agent: str | None = Query(None, max_length=256),
        feature: str | None = Query(None, max_length=256),
        credential: str | None = Query(None, max_length=64),
    ) -> StreamingResponse:
        page = await service.search_requests(
            ctx,
            q=q,
            start=from_,
            end=to,
            states=state or [],
            provider=provider,
            model=model,
            node=node,
            project=project,
            customer=customer,
            agent=agent,
            feature=feature,
            credential=credential,
            sort="created_at",
            order="desc",
            limit=10_000,
            offset=0,
        )
        return _request_export(page)

    @app.get("/v1/requests/{rid}", response_model=contracts.Detail)
    async def details(ctx: Context, rid: UUID) -> Row:
        return await service.request_detail(ctx, rid)

    @app.get("/v1/records/{resource}")
    async def records(
        ctx: Context,
        resource: str,
        q: str = "",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> Page:
        return await service.records(ctx, resource, q=q, limit=limit, offset=offset)

    @app.put("/v1/budgets/bulk")
    async def bulk(
        ctx: Context, changes: Annotated[dict[UUID, Budget], Body(min_length=1, max_length=100)]
    ) -> dict[UUID, int]:
        return await service.bulk(ctx, changes)

    @app.post("/v1/agent/proposals", response_model=contracts.Proposal)
    async def propose(ctx: Context, b: Action) -> Row:
        return await service.propose(ctx, b)

    @app.get("/v1/agent/proposals/{identifier}", response_model=contracts.Decision)
    async def proposal(ctx: Context, identifier: UUID) -> Row:
        return await service.decision(ctx, identifier)

    @app.post("/v1/agent/proposals/{identifier}/approve", response_model=contracts.Decision)
    async def confirm(ctx: Context, identifier: UUID) -> Row:
        return await service.decision(ctx, identifier, "approve")

    @app.post("/v1/agent/proposals/{identifier}/reject", response_model=contracts.Decision)
    async def reject(ctx: Context, identifier: UUID) -> Row:
        return await service.decision(ctx, identifier, "reject")

    @app.get(
        "/v1/events",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def events(
        ctx: Context, last_event_id: Annotated[str, Header()] = ""
    ) -> StreamingResponse:
        async with ctx.transaction():
            pass
        return StreamingResponse(
            updates(ctx, last_event_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/analytics/dimensions", response_model=list[contracts.Cost])
    async def dimensions(ctx: Context, b: Period) -> list[Row]:
        return await service.dimensions(ctx, b)

    @app.post("/v1/analytics/simulate")
    async def simulate(ctx: Context, b: simulation.Scenario) -> simulation.Estimate:
        return await simulation.simulate(ctx, b)

    return Depends(administrator)
