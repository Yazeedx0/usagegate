import asyncio
import json
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from builders import USD, admission, settlement_facts
from conftest import Tenant
from psycopg import sql
from psycopg.types.json import Jsonb

from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Principal, Scope, issue_key
from usagegate_server.db.poster import process
from usagegate_server.db.sessions import password_hash
from usagegate_server.ingest import ingest

# Every operation of the published contract is called with identifiers that belong to somebody
# else: without credentials, as an administrator of another organization, and with credentials
# limited to a sibling subtree. The list comes from the OpenAPI document, so a new endpoint is
# covered as soon as it exists.

pytestmark = pytest.mark.anyio
PEPPER = b"p" * 32
SAMPLE = "01954b00-0000-7777-8888-010203040506"
DOCS = Path(__file__).resolve().parents[3] / "docs/frontend"
MARK = "belongs-to-the-victim"
PUBLIC = {
    "GET /healthz",
    "GET /readyz",
    "GET /v1/auth/challenge",
    "GET /dashboard",
    "GET /dashboard/style.css",
}
# The server-rendered pages take form fields instead of JSON.
FORMS = {
    "/dashboard": {"org": SAMPLE, "login": "victim", "password": "wrong"},
    "/dashboard/{org}/preview": {
        "node": SAMPLE, "operation": "reduce", "percent": 10, "reason": "test", "threshold": 1,
    },
    "/dashboard/{org}/approve/{identifier}": {},
    "/dashboard/{org}/logout": {},
    "/dashboard/{org}/ask": {"node": SAMPLE, "days": 7, "q": "Which model cost most?"},
}  # fmt: skip
QUERIES = {"/dashboard/{org}/export/spend.csv": "node=" + SAMPLE + "&days=7"}
# These end the caller's own session or replace its password, so they are called last.
LAST = {"POST /v1/auth/logout", "PUT /v1/auth/password", "POST /dashboard/{org}/logout"}


@dataclass
class Operation:
    method: str
    path: str
    body: Any
    query: str = ""

    @property
    def name(self) -> str:
        return f"{self.method} {self.path}"


def operations() -> list[Operation]:
    document = json.loads((DOCS / "openapi.json").read_text())
    examples = json.loads((DOCS / "examples/operations.json").read_text())
    found = []
    for path, methods in document["paths"].items():
        for method, operation in methods.items():
            example = examples.get(operation["operationId"], {})
            query = QUERIES.get(path) or example.get("url", "").partition("?")[2]
            found.append(Operation(method.upper(), path, example.get("body"), query))
    return sorted(found, key=lambda o: (o.name in LAST, o.name))


@dataclass
class Owner:
    """An organization with something behind every kind of identifier."""

    tenant: Tenant
    ids: dict[str, str] = field(default_factory=dict)

    async def fill(self, pool: Pool, store: AdmissionStore) -> None:
        org = self.tenant.org_id
        node = self.tenant.node(100 * USD, selector={"team": MARK}, name=MARK)
        request = admission(USD, tags={"team": MARK}, provider="google", model="gemini-2.5-flash")
        await store.admit(org, request)
        rid = request.reservation_id
        owner = Principal(org, "k", frozenset({Scope.INGEST}), None)
        facts = settlement_facts(rid, at=datetime.now(UTC), instance=MARK)
        body = json.dumps([fact.to_json_dict() for fact in facts]).encode()
        await ingest(pool, owner, body)
        while await process(pool, org):
            pass
        held = admission(USD, tags={"team": MARK}, lease_seconds=3600)
        await store.admit(org, held)
        key = await issue_key(pool, PEPPER, org, frozenset({Scope.ADMIN}))
        plan, view, conversation, job, alert = (uuid4() for _ in range(5))
        self.tenant.execute(
            "INSERT INTO customer_plans(org_id,plan_id,version,name,day_limit_nano) "
            "VALUES (%s,%s,1,%s,1)",
            org, plan, MARK,
        )  # fmt: skip
        self.tenant.execute(
            "INSERT INTO customers(org_id,external_id,plan_id) VALUES (%s,'victim-customer',%s)",
            org, plan,
        )  # fmt: skip
        self.tenant.execute(
            "INSERT INTO alert_outbox(org_id,alert_id,dedup_key,kind,payload,created_at) "
            "VALUES (%s,%s,'k','quarantine',%s,now())",
            org, alert, Jsonb({"note": MARK}),
        )  # fmt: skip
        async with callers(store, pool, self.tenant, login="victim") as (console, _, _):
            saved = await console.put(
                f"/v1/views/{view}",
                json={"name": MARK, "page": "requests", "query": {}, "version": 0},
            )
            proposal = await console.post(
                "/v1/agent/proposals",
                json={"node": str(node), "operation": "reduce", "percent": 20, "reason": MARK},
            )
        assert (saved.status_code, proposal.status_code) == (200, 200), proposal.text
        self.ids = {
            "node": str(node),
            "rid": str(rid),
            "held": str(held.reservation_id),
            "plan": str(plan),
            "customer": "victim-customer",
            "key": key.key_id,
            "org": str(org),
            "alert": str(alert),
            "view": str(view),
            "conversation": str(conversation),
            "job": str(job),
            "proposal": next(v for k, v in proposal.json().items() if k in ("id", "identifier")),
        }

    def rows(self) -> dict[str, list[Any]]:
        """Everything stored for the organization, read past row-level security."""
        with psycopg.connect(self.tenant.database.admin_dsn) as conn:
            tables = conn.execute(
                "SELECT c.table_name FROM information_schema.columns c JOIN information_schema"
                ".tables t USING (table_schema,table_name) WHERE c.table_schema='usagegate' "
                "AND c.column_name='org_id' AND t.table_type='BASE TABLE' ORDER BY 1"
            ).fetchall()
            return {
                name: conn.execute(
                    sql.SQL("SELECT to_jsonb(t) FROM usagegate.{} t WHERE org_id=%s ORDER BY 1")
                    .format(sql.Identifier(name)),
                    (self.tenant.org_id,),
                ).fetchall()
                for (name,) in tables
            }  # fmt: skip


def add_user(tenant: Tenant, login: str, subtree: UUID | None = None) -> None:
    salt = secrets.token_bytes(16)
    with psycopg.connect(tenant.database.admin_dsn) as conn:
        conn.execute(
            "INSERT INTO usagegate.console_users(org_id,login,salt,digest,subtree) "
            "VALUES (%s,%s,%s,%s,%s)",
            (tenant.org_id, login, salt, password_hash("local-password", salt), subtree),
        )


def filled(operation: Operation, victim: dict[str, str]) -> tuple[str, Any]:
    """The example request with the victim's identifiers in every place an identifier goes."""
    by_name = {
        "node": "node", "reservation_id": "held", "rid": "rid", "plan": "plan",
        "customer": "customer", "key": "key", "org": "org", "lease_id": "rid",
        "conversation": "conversation", "turn": "conversation", "target": "node",
        "confirm_reservation": "rid", "topup_id": "rid",
    }  # fmt: skip
    path = operation.path
    for name, kind in by_name.items():
        path = path.replace("{" + name + "}", victim[kind])
    path = path.replace("{digest}", "sha256:" + "a" * 64)
    path = path.replace("{resource}", "budgets").replace("{page}", "overview")
    identifier = "alert" if "alert" in path else "view" if "views" in path else "job"
    if "projects" in path:
        identifier = "node"
    if "proposals" in path or "approve" in path:
        identifier = "proposal"
    path = path.replace("{identifier}", victim[identifier])

    def fill(value: Any, key: str = "node") -> Any:
        if isinstance(value, dict):
            return {victim["node"] if k == SAMPLE else k: fill(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [fill(item, key) for item in value]
        return victim[by_name.get(key, "node")] if value == SAMPLE else value

    query = operation.query.replace(SAMPLE, victim["node" if "node=" in operation.query else "rid"])
    return path + ("?" + query if query else ""), fill(operation.body)


async def send(
    client: httpx.AsyncClient, operation: Operation, victim: dict[str, str]
) -> httpx.Response | None:
    path, body = filled(operation, victim)
    try:
        # The event stream does not end. It is entered, and must not say anything.
        async with asyncio.timeout(2 if operation.path == "/v1/events" else 30):
            if operation.method == "POST" and operation.path in FORMS:
                form = Operation("POST", operation.path, FORMS[operation.path])
                csrf = {"csrf": client.headers.get("X-CSRF-Token", "")}
                return await client.post(path, data=csrf | filled(form, victim)[1])
            return await client.request(operation.method, path, json=body)
    except TimeoutError:
        assert operation.path == "/v1/events"
        return None


async def sign_in_to_pages(client: httpx.AsyncClient, org: UUID, login: str) -> str:
    def token(page: httpx.Response) -> str:
        found = re.search(r'name="?csrf"? value="?([^" >]+)', page.text)
        assert found, page.text[:500]
        return found[1]

    form = {"org": str(org), "login": login, "password": "local-password"}
    form["csrf"] = token(await client.get("/dashboard"))
    assert (await client.post("/dashboard", data=form)).status_code == 303
    return token(await client.get(f"/dashboard/{org}/overview"))


@asynccontextmanager
async def callers(
    store: AdmissionStore,
    pool: Pool,
    tenant: Tenant,
    subtree: UUID | None = None,
    *,
    login: str = "caller",
) -> AsyncIterator[list[httpx.AsyncClient]]:
    """The same person signed in to the console, with a key that has every scope, and signed in to
    the server-rendered pages."""
    app = create_app(store, Authenticator(pool, PEPPER))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    add_user(tenant, login, subtree)
    # Every scope, so that nothing is refused before the tenant and subtree checks.
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset(Scope), subtree=subtree)
    async with (
        httpx.AsyncClient(transport=transport, base_url="https://test") as console,
        httpx.AsyncClient(
            transport=transport,
            base_url="https://test",
            headers={"Authorization": "Bearer " + key.token},
        ) as program,
        httpx.AsyncClient(transport=transport, base_url="https://test") as pages,
    ):
        nonce = (await console.get("/v1/auth/challenge")).json()["csrf"]
        entered = await console.post(
            "/v1/auth/login",
            headers={"X-CSRF-Token": nonce},
            json={
                "organization": str(tenant.org_id),
                "login": login,
                "password": "local-password",
            },
        )
        assert entered.status_code == 200, entered.text
        console.headers["X-CSRF-Token"] = entered.json()["csrf"]
        if subtree is not None:  # these pages do not admit users limited to a subtree
            with pytest.raises(AssertionError, match="Session expired"):
                await sign_in_to_pages(pages, tenant.org_id, login)
            yield [console, program]
            return
        pages.headers["X-CSRF-Token"] = await sign_in_to_pages(pages, tenant.org_id, login)
        yield [console, program, pages]


async def test_every_operation_requires_credentials(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    victim = Owner(tenant)
    await victim.fill(pool, store)
    before = victim.rows()
    app = create_app(store, Authenticator(pool, PEPPER))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    answered = {}
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        for operation in operations():
            response = await send(client, operation, victim.ids)
            assert response is not None
            assert MARK not in response.text, operation.name
            if response.status_code not in (401, 403):
                answered[operation.name] = response.status_code
    # Requests without a field or header that every caller must send are refused before the
    # session is looked at. That is no answer about anybody's data.
    incomplete = {name for name, status in answered.items() if status == 422}
    assert incomplete <= {"POST /v1/auth/login", "GET /dashboard/{org}/export/spend.csv"} | {
        name for name in answered if name.startswith("POST /dashboard")
    }
    assert answered == dict.fromkeys(PUBLIC, 200) | dict.fromkeys(incomplete, 422)
    assert victim.rows() == before


async def test_no_operation_reaches_another_organization(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    victim = Owner(tenant)
    await victim.fill(pool, store)
    other = Tenant(tenant.database)
    other.node(USD)
    before = victim.rows()
    called = 0
    async with callers(store, pool, other) as clients:
        for operation in operations():
            for client in clients:
                response = await send(client, operation, victim.ids)
                called += 1
                if response is not None:
                    assert response.status_code != 500, (operation.name, response.text)
                    assert MARK not in response.text, operation.name
                assert victim.rows() == before, operation.name
    assert called == 3 * len(operations())


async def test_no_operation_leaves_the_subtree(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    victim = Owner(tenant)
    await victim.fill(pool, store)
    mine = tenant.node(USD, selector={"team": "mine"})

    def protected() -> list[str]:
        """Rows about the sibling subtree, and organization-wide settings."""
        named = {victim.ids[k] for k in ("node", "rid", "held", "plan", "alert")} | {MARK}
        return [
            name + json.dumps(row, sort_keys=True)
            for name, rows in victim.rows().items()
            for row in rows
            if any(value in json.dumps(row) for value in named)
        ]

    before = protected()
    assert before
    async with callers(store, pool, tenant, mine) as clients:
        for operation in operations():
            for client in clients:
                response = await send(client, operation, victim.ids)
                if response is not None:
                    assert response.status_code != 500, (operation.name, response.text)
                    assert MARK not in response.text, operation.name
                assert protected() == before, operation.name
        # The same credentials do work inside their own subtree.
        changed = await clients[1].put(
            f"/v1/manage/budgets/{mine}", json={"reason": "own", "limit_nano": 5, "version": 1}
        )
        assert changed.status_code == 200


async def test_the_same_requests_work_for_the_owner(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    """Guards the tests above: a refusal means nothing if the request was invalid anyway."""
    victim = Owner(tenant)
    await victim.fill(pool, store)
    invalid = {}
    async with callers(store, pool, tenant) as clients:
        for operation in operations():
            responses = [await send(client, operation, victim.ids) for client in clients]
            statuses = [r.status_code for r in responses if r is not None]
            if None not in responses and all(status in (401, 403, 422) for status in statuses):
                invalid[operation.name] = [r.text[:150] for r in responses if r is not None]
    # These are refused for everybody, for a reason that has nothing to do with the caller.
    assert set(invalid) == {
        "POST /dashboard",  # wrong password
        "POST /v1/auth/login",
        "PUT /v1/auth/password",
        "POST /dashboard/{org}/approve/{identifier}",  # only by who proposed it
        "POST /v1/setup/administrator",  # not enabled
        "POST /v1/failure-policy",  # no customer was named
        "POST /v1/manage/catalog/stage",  # the example is not a real catalog
        "POST /v1/manage/reconciliation/combined",  # the example accounts are not mapped
    }, invalid


@pytest.mark.parametrize("token", ["", "forged"])
async def test_no_browser_session_changes_anything_without_its_form_token(
    tenant: Tenant, pool: Pool, store: AdmissionStore, token: str
) -> None:
    """Another website can make a browser send the cookie, but it cannot know the token."""
    victim = Owner(tenant)
    await victim.fill(pool, store)
    async with callers(store, pool, tenant) as (console, _, pages):
        before = victim.rows()
        called = 0
        answered = set()
        for client in (console, pages):
            client.headers["X-CSRF-Token"] = token
            for operation in operations():
                if operation.method == "GET":
                    continue
                response = await send(client, operation, victim.ids)
                assert response is not None
                if response.status_code not in (401, 403):
                    answered.add((operation.name, response.status_code))
                called += 1
        assert victim.rows() == before
        assert called > 40
        # The pages refuse a form without any token as incomplete.
        assert all("dashboard" in name and status == 422 for name, status in answered), answered
        assert not (token and answered), answered
