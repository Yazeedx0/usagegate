import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.security import APIKeyCookie

from usagegate_server.admission import Pool
from usagegate_server.backend.access import Access
from usagegate_server.backend.contracts import Member
from usagegate_server.backend.models import BrowserSession, Identity, Login, Password, User
from usagegate_server.db import access
from usagegate_server.db.management import ManagementError
from usagegate_server.db.sessions import sign_in

COOKIE = "__Host-ug-api"
CHALLENGE = "__Host-ug-login"
COOKIE_AUTH = APIKeyCookie(name=COOKIE, auto_error=False)
CSRF = Annotated[str, Header(alias="X-CSRF-Token")]


def context(
    request: Request, session: Annotated[str | None, Depends(COOKIE_AUTH)], csrf: CSRF = ""
) -> Access:
    org, _, token = (session or "").partition(".")
    try:
        identifier = UUID(org)
    except ValueError as exc:
        raise ManagementError(401, "Login required") from exc
    return Access(
        request.app.state.backend_pool, identifier, token, None if request.method == "GET" else csrf
    )


Context = Annotated[Access, Depends(context)]


def set_cookie(response: Response, key: str, value: str, ttl: int) -> None:
    response.set_cookie(key, value, max_age=ttl, secure=True, httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"


def router(pool: Pool) -> APIRouter:
    api = APIRouter(prefix="/v1/auth", tags=["Session"])

    @api.get("/challenge")
    async def challenge(response: Response) -> dict[str, str]:
        nonce = secrets.token_urlsafe(32)
        set_cookie(response, CHALLENGE, nonce, 600)
        return {"csrf": nonce}

    @api.post("/login")
    async def login(body: Login, request: Request, response: Response, csrf: CSRF) -> Identity:
        if not csrf or not secrets.compare_digest(
            request.cookies.get(CHALLENGE, "").encode(), csrf.encode()
        ):
            raise ManagementError(403, "Invalid login token")
        token = await sign_in(pool, body.organization, body.login, body.password.get_secret_value())
        set_cookie(response, COOKIE, f"{body.organization}.{token}", 43200)
        response.delete_cookie(CHALLENGE, secure=True)
        return await me(Access(pool, body.organization, token, None))

    @api.get("/me")
    async def me(ctx: Context) -> Identity:
        async with ctx.transaction(scoped=True) as (_, user):
            return user

    @api.post("/logout", status_code=204)
    async def logout(ctx: Context, response: Response) -> None:
        async with ctx.transaction(scoped=True) as (c, user):
            await access.revoke(c, user, user.session)
        response.delete_cookie(COOKIE, secure=True)

    @api.get("/sessions")
    async def sessions(ctx: Context) -> list[BrowserSession]:
        async with ctx.transaction(scoped=True) as (c, user):
            return await access.sessions(c, user)

    @api.delete("/sessions/{identifier}", status_code=204)
    async def revoke(ctx: Context, identifier: UUID) -> None:
        async with ctx.transaction(scoped=True) as (c, user):
            await access.revoke(c, user, identifier)

    @api.put("/password", status_code=204)
    async def password(ctx: Context, b: Password) -> None:
        await ctx.password(b)

    @api.put("/users")
    async def save(ctx: Context, b: User) -> int:
        return await ctx.save(b)

    @api.get("/users", response_model=list[Member])
    async def users(ctx: Context) -> list[dict[str, object]]:
        async with ctx.transaction(admin=True) as (c, _):
            return await access.users(c)

    return api
