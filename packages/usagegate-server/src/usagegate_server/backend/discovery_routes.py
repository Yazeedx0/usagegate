from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response

from usagegate_server.backend.auth_routes import Context
from usagegate_server.backend.models import SavedView, SavedViewInput, SavedViewPage, SearchResult
from usagegate_server.db import console, discovery

# Organization-scoped discovery and per-user saved console views.


router = APIRouter(prefix="/v1", tags=["Console discovery"])


@router.get("/search", response_model=list[SearchResult])
async def search_resources(
    ctx: Context,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=30)] = 12,
) -> list[SearchResult]:
    async with ctx.transaction(scoped=True) as (c, user):
        return await discovery.search(c, user, q, limit)


@router.get("/views", response_model=list[SavedView])
async def list_views(ctx: Context, page: SavedViewPage | None = None) -> list[SavedView]:
    async with ctx.transaction(scoped=True) as (c, user):
        return await console.saved_views(c, user.login, page)


@router.put("/views/{identifier}", response_model=SavedView)
async def put_view(ctx: Context, identifier: UUID, body: SavedViewInput) -> SavedView:
    async with ctx.transaction(scoped=True) as (c, user):
        return await console.save_view(c, user.login, identifier, body)


@router.delete("/views/{identifier}", status_code=204)
async def remove_view(
    ctx: Context, identifier: UUID, version: Annotated[int, Query(ge=1)]
) -> Response:
    async with ctx.transaction(scoped=True) as (c, user):
        await console.delete_view(c, user.login, identifier, version)
    return Response(status_code=204)
