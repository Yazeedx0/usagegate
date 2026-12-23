from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from usagegate_server.backend.access import Access
from usagegate_server.backend.models import Page, Period, Report
from usagegate_server.dashboard.agent import Action, approve, preview
from usagegate_server.db import access, reports
from usagegate_server.db.management import (
    ManagementError,
    Row,
    browse,
    change_budget,
    current,
    history,
)
from usagegate_server.db.sessions import Session
from usagegate_server.management.models import Budget, Change


def exact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: str(v) if k.endswith("_nano") and isinstance(v, int) else exact(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [exact(x) for x in value]
    if isinstance(value, int) and abs(value) > 2**53 - 1:
        return str(value)
    return value


async def overview(ctx: Access, b: Period) -> Row:
    async with ctx.transaction(scoped=True) as (c, user):
        await access.authorize_node(c, user, b.node)
        prior = b.model_copy(update={"end": b.start, "start": b.start - (b.end - b.start)})
        return {
            "as_of": datetime.now(UTC),
            "current": await reports.totals(c, b),
            "previous": await reports.totals(c, prior),
            "capacity": exact(await reports.capacity(c, b.node)) if b.node else None,
        }


async def analytics(ctx: Access, b: Period) -> Report:
    async with ctx.transaction(scoped=True) as (c, user):
        await access.authorize_node(c, user, b.node)
        return await reports.grouped(c, b)


async def request_detail(ctx: Access, rid: UUID) -> Row:
    async with ctx.transaction(scoped=True) as (c, user):
        return dict(exact(await reports.detail(c, rid, user.subtree)))


async def records(ctx: Access, resource: str, *, q: str, limit: int, offset: int) -> Page:
    async with ctx.transaction(
        scoped=resource in {"budgets", "counters", "analytics", "requests"}
    ) as (c, user):
        if user.role != "admin" and resource not in {
            "budgets",
            "health",
            "holds",
            "uncertain",
            "counters",
            "analytics",
        }:
            raise ManagementError(403, "Administrator required")
        rows = await browse(c, resource, subtree=user.subtree, q=q, limit=limit + 1, offset=offset)
        return Page(items=exact(rows[:limit]), offset=offset, more=len(rows) > limit)


async def bulk(ctx: Access, changes: dict[UUID, Budget]) -> dict[UUID, int]:
    async with ctx.transaction(admin=True, scoped=True) as (c, user):
        result = {}
        for node in sorted(changes):
            await access.authorize_node(c, user, node)
            result[node] = await change_budget(
                c, ctx.org, "user:" + user.login, node, changes[node]
            )
        return result


async def propose(ctx: Access, b: Action) -> Row:
    async with ctx.transaction(admin=True) as (c, user):
        return dict(exact(await preview(c, Session(ctx.org, user.login, user.csrf), b)))


async def decision(ctx: Access, identifier: UUID, operation: str = "read") -> Row:
    async with ctx.transaction(admin=True) as (c, user):
        session = Session(ctx.org, user.login, user.csrf)
        row = await current(c, "proposal", str(identifier))
        if not row or row["configuration"]["actor"] != session.actor:
            raise ManagementError(404, "Unknown proposal")
        proposal = row["configuration"]
        status = await current(c, "approval", str(identifier))
        expired = datetime.now(UTC) >= datetime.fromisoformat(proposal["expires"])
        state = (
            status["configuration"].get("state", "approved")
            if status
            else "expired"
            if expired
            else "pending"
        )
        if operation != "read" and state != "pending":
            raise ManagementError(409, "Proposal no longer pending")
        if operation == "approve":
            await approve(c, session, identifier)
            state = "approved"
        elif operation == "reject":
            await history(
                c,
                ctx.org,
                session.actor,
                "approval",
                str(identifier),
                body=Change(version=0, reason="Rejected"),
                data={"state": "rejected"},
            )
            state = "rejected"
        return {"state": state, "proposal": exact(proposal)}


async def dimensions(ctx: Access, b: Period) -> list[Row]:
    async with ctx.transaction(scoped=True) as (c, user):
        await access.authorize_node(c, user, b.node)
        return await reports.costs(c, b)


async def search_requests(
    ctx: Access,
    *,
    q: str,
    start: datetime | None,
    end: datetime | None,
    states: list[str],
    provider: str | None,
    model: str | None,
    node: UUID | None,
    project: str | None,
    customer: str | None,
    agent: str | None,
    feature: str | None,
    credential: str | None,
    sort: str,
    order: str,
    limit: int,
    offset: int,
    cursor: str = "",
) -> Page:
    if order not in ("asc", "desc"):
        raise ManagementError(422, "Order must be asc or desc")
    allowed = {
        "HELD",
        "DENIED",
        "SETTLED_EXACT",
        "PARTIAL",
        "RELEASED",
        "UNCERTAIN",
        "PROVISIONAL",
        "SETTLED_RESOLVED",
    }
    normalized = sorted({s.strip() for item in states for s in item.split(",") if s.strip()})
    if any(state not in allowed for state in normalized):
        raise ManagementError(422, "Unknown reservation state")
    async with ctx.transaction(admin=True, scoped=True) as (c, user):
        await access.authorize_node(c, user, node)
        items, more, next_cursor = await reports.search_requests(
            c,
            subtree=user.subtree,
            q=q,
            start=start,
            end=end,
            states=normalized,
            provider=provider,
            model=model,
            node=node,
            project=project,
            customer=customer,
            agent=agent,
            feature=feature,
            credential=credential,
            sort=sort,
            order=order,  # type: ignore[arg-type]
            limit=limit,
            offset=offset,
            cursor=cursor,
        )
        return Page(
            items=[exact(item) for item in items],
            offset=offset,
            more=more,
            next_cursor=next_cursor,
        )
