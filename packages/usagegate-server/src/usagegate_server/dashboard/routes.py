import secrets
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Form, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from usagegate_server.admission import Pool
from usagegate_server.dashboard.agent import Action
from usagegate_server.dashboard.analytics import PAGES, usd
from usagegate_server.dashboard.controller import Console
from usagegate_server.db.management import ManagementError, Row
from usagegate_server.db.sessions import sign_in

ROOT = Path(__file__).parent
ENV = Environment(loader=FileSystemLoader(ROOT), autoescape=True)
ENV.filters["usd"] = usd
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'self';"
    " form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}
COOKIE = "__Host-usagegate"
LOGIN = "__Host-start"


def render(**context: object) -> HTMLResponse:
    return HTMLResponse(
        ENV.get_template("console.html").render(pages=PAGES, **context), headers=HEADERS
    )


def register(app: FastAPI, pool: Pool) -> None:
    app.state.interpreters = {}

    def console(request: Request, org: UUID) -> Console:
        return Console(pool, org, request.cookies.get(COOKIE, ""))

    @app.get("/dashboard/style.css")
    def style() -> FileResponse:
        return FileResponse(ROOT / "style.css")

    @app.get("/dashboard")
    def login() -> HTMLResponse:
        token = secrets.token_urlsafe(32)
        response = render(start=token)
        response.set_cookie(
            LOGIN, token, secure=True, httponly=True, samesite="strict", max_age=600
        )
        return response

    @app.post("/dashboard")
    async def enter(
        *,
        request: Request,
        org: Annotated[UUID, Form()],
        login: Annotated[str, Form()],
        password: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
    ) -> RedirectResponse:
        if not csrf or not secrets.compare_digest(
            request.cookies.get(LOGIN, "").encode(), csrf.encode()
        ):
            raise ManagementError(403, "Invalid login token")
        token = await sign_in(pool, org, login, password)
        response = RedirectResponse(f"/dashboard/{org}/overview", 303)
        response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict")
        response.delete_cookie(LOGIN, secure=True)
        return response

    @app.get("/dashboard/{org}/{page}")
    async def show(
        *,
        request: Request,
        org: UUID,
        page: str,
        node: UUID | None = None,
        days: Annotated[int, Query(ge=1, le=90)] = 30,
        q: Annotated[str, Query(max_length=400)] = "",
    ) -> HTMLResponse:
        context = await console(request, org).page(page=page, node=node, days=days, q=q)
        return render(**context)

    @app.post("/dashboard/{org}/preview")
    async def preview(
        request: Request,
        org: UUID,
        csrf: Annotated[str, Form()],
        node: Annotated[UUID, Form()],
        *,
        operation: Annotated[Literal["increase", "reduce", "pause", "resume", "threshold"], Form()],
        percent: Annotated[int, Form(ge=1, le=100)],
        reason: Annotated[str, Form(min_length=1, max_length=400)],
    ) -> HTMLResponse:
        data: Row = {"node": node, "operation": operation, "percent": percent, "reason": reason}
        return render(**await console(request, org).propose(Action.model_validate(data), csrf))

    @app.post("/dashboard/{org}/approve/{identifier}")
    async def approve(
        request: Request, org: UUID, identifier: UUID, csrf: Annotated[str, Form()]
    ) -> RedirectResponse:
        await console(request, org).confirm(identifier, csrf)
        return RedirectResponse(f"/dashboard/{org}/audit", 303)

    @app.post("/dashboard/{org}/logout")
    async def logout(request: Request, org: UUID, csrf: Annotated[str, Form()]) -> RedirectResponse:
        await console(request, org).sign_out(csrf)
        response = RedirectResponse("/dashboard", 303)
        response.delete_cookie(COOKIE, secure=True)
        return response

    @app.post("/dashboard/{org}/ask")
    async def ask(
        *,
        request: Request,
        org: UUID,
        node: Annotated[UUID, Form()],
        days: Annotated[int, Form(ge=1, le=90)],
        q: Annotated[str, Form(max_length=400)],
        csrf: Annotated[str, Form()],
    ) -> HTMLResponse:
        result = await console(request, org).investigate(
            interpreter=app.state.interpreters.get(org), question=q, csrf=csrf, node=node, days=days
        )
        return render(**result)

    @app.get("/dashboard/{org}/export/spend.csv")
    async def export(
        request: Request, org: UUID, node: UUID, days: Annotated[int, Query(ge=1, le=90)]
    ) -> Response:
        data = await console(request, org).page(page="overview", node=node, days=days, q="")
        rows = [f"{bucket},{amount}" for bucket, amount in data["series"].items()]
        return Response(
            "bucket_utc,confirmed_nano\r\n" + "\r\n".join(rows) + "\r\n",
            media_type="text/csv",
            headers=HEADERS,
        )
