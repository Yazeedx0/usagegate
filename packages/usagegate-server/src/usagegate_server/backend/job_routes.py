from uuid import UUID

from fastapi import APIRouter, Query

from usagegate_server.backend.auth_routes import Context
from usagegate_server.backend.contracts import Job
from usagegate_server.backend.jobs import Pull, State, mark, submit
from usagegate_server.backend.operations import Channel, Destination, Redrive, configure
from usagegate_server.backend.service import exact
from usagegate_server.db import alerts
from usagegate_server.db.jobs import channels, inspect
from usagegate_server.db.management import Row, history
from usagegate_server.management.models import Change

router = APIRouter(prefix="/v1", tags=["Operations"])


@router.post("/billing/imports", status_code=202)
async def billing(ctx: Context, body: Pull) -> UUID:
    return await submit(ctx, body)


@router.post("/pricing/sync", status_code=202)
async def pricing(ctx: Context) -> UUID:
    return await submit(ctx, None)


@router.get("/jobs/{identifier}", response_model=Job)
async def status(ctx: Context, identifier: UUID) -> Row:
    async with ctx.transaction(admin=True) as (c, _):
        return dict(exact(await inspect(c, identifier)))


@router.put("/alerts/{identifier}")
async def update_alert(ctx: Context, identifier: UUID, body: State) -> int:
    return await mark(ctx, identifier, body)


@router.put("/notifications/channels")
async def configure_channel(ctx: Context, body: Channel) -> int:
    return await configure(ctx, body)


@router.get("/notifications/channels", response_model=list[Destination])
async def list_channels(ctx: Context) -> list[Row]:
    async with ctx.transaction(admin=True) as (c, _):
        return await channels(c)


@router.get("/notifications/diagnostics")
async def notification_diagnostics(ctx: Context) -> Row:
    async with ctx.transaction(admin=True) as (c, _):
        return await alerts.diagnostics(c)


@router.get("/notifications/deliveries")
async def notification_deliveries(
    ctx: Context,
    alert: UUID | None = None,
    channel: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[Row]:
    async with ctx.transaction(admin=True) as (c, _):
        return await alerts.history(c, alert_id=alert, channel=channel, limit=limit)


@router.post("/notifications/alerts/{identifier}/redrive")
async def redrive_alert(ctx: Context, identifier: UUID, body: Redrive) -> dict[str, str]:
    async with ctx.transaction(admin=True) as (c, user):
        redrive_id = await alerts.request_redrive(
            c,
            ctx.org,
            actor=user.login,
            alert_id=identifier,
            channel=body.channel,
            reason=body.reason,
        )
        await history(
            c,
            ctx.org,
            user.login,
            "redrive",
            str(redrive_id),
            body=Change(version=0, reason=body.reason),
            data={"alert": str(identifier), "channel": body.channel},
        )
        return {"redrive_id": str(redrive_id)}
