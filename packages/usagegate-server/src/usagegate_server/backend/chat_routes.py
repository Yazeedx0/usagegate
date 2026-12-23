from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from usagegate_server.backend.agent import Question, investigate
from usagegate_server.backend.auth_routes import Context
from usagegate_server.backend.contracts import Turn
from usagegate_server.db import conversations
from usagegate_server.db.management import ManagementError, Row

router = APIRouter(prefix="/v1/agent", tags=["Investigations"])


@router.post(
    "/conversations/{conversation}",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def ask(ctx: Context, conversation: UUID, b: Question, request: Request) -> StreamingResponse:
    async with ctx.transaction(admin=True):
        planner = request.app.state.planners.get(ctx.org)
    if not planner:
        raise ManagementError(503, "No metered planner configured")
    return StreamingResponse(
        investigate(ctx, conversation, b, planner),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/conversations/{conversation}", response_model=list[Turn])
async def history(ctx: Context, conversation: UUID) -> list[Row]:
    async with ctx.transaction(admin=True) as (c, user):
        return await conversations.turns(c, user, conversation)


@router.delete("/turns/{turn}", status_code=204)
async def cancel(ctx: Context, turn: UUID) -> None:
    async with ctx.transaction(admin=True) as (c, user):
        await conversations.finish(c, user, turn, None)
