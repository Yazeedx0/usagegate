import secrets
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest

from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator
from usagegate_server.backend.access import Access
from usagegate_server.backend.agent import Plan, Step
from usagegate_server.backend.events import updates
from usagegate_server.db.sessions import password_hash


class Fixture:
    async def plan(self, questions: list[str]) -> Plan:
        assert questions[-1] == "ليش ارتفعت الفاتورة؟"
        return Plan(language="ar", steps=[Step(tool="compare"), Step(tool="retry")])


@pytest.mark.anyio
async def test_independent_client(tenant: Any, pool: Any, store: Any) -> None:
    node = tenant.node(10**18)
    salt = secrets.token_bytes(16)
    with psycopg.connect(tenant.database.admin_dsn) as conn:
        conn.execute(
            """insert into usagegate.console_users(org_id,login,salt,digest)
          values(%s,'admin',%s,%s)""",
            (tenant.org_id, salt, password_hash("local", salt)),
        )
    app = create_app(store, Authenticator(pool, secrets.token_bytes(32)))
    app.state.planners[tenant.org_id] = Fixture()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        nonce = (await client.get("/v1/auth/challenge")).json()["csrf"]
        auth = await client.post(
            "/v1/auth/login",
            headers={"X-CSRF-Token": nonce},
            json={"organization": str(tenant.org_id), "login": "admin", "password": "local"},
        )
        assert auth.status_code == 200
        assert (await client.post("/v1/pricing/sync")).status_code == 403
        client.headers["X-CSRF-Token"] = auth.json()["csrf"]
        assert (await client.get("/v1/capabilities")).status_code == 200
        assert (await client.get("/v1/manage/health")).status_code == 200
        issued = await client.post(
            "/v1/manage/credentials",
            json={"version": 0, "reason": "test", "scopes": ["read"]},
        )
        assert issued.status_code == 200
        assert issued.json()["token"].startswith("ugk_")
        assert "token" not in (await client.get("/v1/manage/credentials")).text
        period = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z", "node": str(node)}
        channel = {"target": "ops", "version": 0, "reason": "Test", "enabled": True}
        url = "/v1/notifications/channels"
        assert (await client.put(url, json=channel)).status_code == 200
        assert (await client.put(url, json=channel)).status_code == 409
        assert (await client.get(url)).json() == [{"target": "ops", "enabled": True, "version": 1}]
        assert (await client.put(url, json=dict(channel, target="../ops"))).status_code == 422
        assert (await client.post("/v1/analytics/dimensions", json=period)).json() == []
        overview = (await client.post("/v1/analytics/overview", json=period)).json()
        assert overview["capacity"][0]["limit_nano"] == str(10**18)
        conversation = "/v1/agent/conversations/" + str(uuid4())
        result = await client.post(
            conversation, json={"period": period, "question": "ليش ارتفعت الفاتورة؟"}
        )
        assert result.text.count("event: result") == 2
        assert len((await client.get(conversation)).json()) == 1
        proposal = await client.post(
            "/v1/agent/proposals",
            json={"node": str(node), "operation": "pause", "percent": 1, "reason": "test"},
        )
        path = "/v1/agent/proposals/" + proposal.json()["id"]
        assert (await client.post(path + "/reject")).status_code == 200
        assert (await client.post(path + "/approve")).status_code == 409
        ctx = Access(pool, tenant.org_id, client.cookies["__Host-ug-api"].split(".")[1], None)
        stream = updates(ctx, "")
        first = await anext(stream)
        assert "invalidate" in first
        await stream.aclose()
        replay = updates(ctx, first.splitlines()[0].split()[1])
        assert "heartbeat" in await anext(replay)
        await replay.aclose()
        await check_scoped_viewer(client, tenant, node, period)


async def check_scoped_viewer(
    client: httpx.AsyncClient, tenant: Any, node: Any, period: dict[str, str]
) -> None:
    tenant.node(123, name="Sibling")
    child = tenant.node(100, parent=node, name="Child")
    viewer = {
        "login": "limited",
        "role": "viewer",
        "subtree": str(node),
        "version": 0,
        "password": "example limited viewer",
        "reason": "test",
    }
    assert (await client.put("/v1/auth/users", json=viewer)).status_code == 200
    assert (await client.post("/v1/auth/logout")).status_code == 204
    assert (await client.get("/v1/auth/me")).status_code == 401

    client.headers["X-CSRF-Token"] = (await client.get("/v1/auth/challenge")).json()["csrf"]
    limited = await client.post(
        "/v1/auth/login",
        json={
            "organization": str(tenant.org_id),
            "login": "limited",
            "password": viewer["password"],
        },
    )
    client.headers["X-CSRF-Token"] = limited.json()["csrf"]
    rows = (await client.get("/v1/records/budgets")).json()["items"]
    assert {row["node_id"] for row in rows} == {str(node), str(child)}
    assert (await client.get("/v1/notifications/channels")).status_code == 403
    assert (await client.get("/v1/records/credentials")).status_code == 403
    assert (
        await client.post("/v1/analytics/simulate", json={"period": dict(period, node=None)})
    ).status_code == 403
