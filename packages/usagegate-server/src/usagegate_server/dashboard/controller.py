from dataclasses import dataclass
from uuid import UUID

from usagegate_server.admission import Pool
from usagegate_server.dashboard import agent, analytics
from usagegate_server.db import sessions
from usagegate_server.db.management import Row, tenant


@dataclass(frozen=True)
class Console:
    pool: Pool
    org: UUID
    token: str

    async def page(self, *, page: str, node: UUID | None, days: int, q: str) -> Row:
        async with tenant(self.pool, self.org) as c:
            user = await sessions.authenticate(c, self.org, self.token)
            result = await analytics.view(c, page=page, node=node, days=days, q=q)
        if page == "agent" and q and result["node"]:
            result["answer"] = agent.explain(await agent.Scripted().interpret(q), result)
        return dict(result, user=user)

    async def propose(self, action: agent.Action, csrf: str) -> Row:
        async with tenant(self.pool, self.org) as c:
            user = await sessions.authenticate(c, self.org, self.token, csrf)
            proposal = await agent.preview(c, user, action)
        return {"proposal": proposal, "user": user}

    async def confirm(self, identifier: UUID, csrf: str) -> None:
        async with tenant(self.pool, self.org) as c:
            user = await sessions.authenticate(c, self.org, self.token, csrf)
            await agent.approve(c, user, identifier)

    async def sign_out(self, csrf: str) -> None:
        async with tenant(self.pool, self.org) as c:
            await sessions.authenticate(c, self.org, self.token, csrf)
            await sessions.logout(c, self.token)

    async def investigate(
        self,
        *,
        interpreter: agent.Interpreter | None,
        question: str,
        csrf: str,
        node: UUID,
        days: int,
    ) -> Row:
        async with tenant(self.pool, self.org) as c:
            await sessions.authenticate(c, self.org, self.token, csrf)
            context = await analytics.view(c, page="agent", node=node, days=days, q="")
        intent = await (interpreter or agent.Scripted()).interpret(question)
        async with tenant(self.pool, self.org) as c:
            user = await sessions.authenticate(c, self.org, self.token, csrf)
        return dict(
            context, user=user, answer=agent.explain(intent, context), live=bool(interpreter)
        )
