import secrets
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from builders import USD, admission
from conftest import Tenant

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator
from usagegate_server.backend.agent import Plan, Step
from usagegate_server.backend.operations import Channel
from usagegate_server.dashboard.agent import Action, approve, preview
from usagegate_server.db import alerts, customers
from usagegate_server.db.management import current, history
from usagegate_server.db.management import tenant as transaction
from usagegate_server.db.sessions import Session, password_hash
from usagegate_server.management.models import CustomerChange, Policy
from usagegate_server.management.models import Plan as PlanModel

# Notification diagnostics/recovery and expanded agent investigations/proposals.


PEPPER = b"n" * 32


class InvestigationFixture:
    async def plan(self, _questions: list[str]) -> Plan:
        return Plan(
            language="en",
            steps=[
                Step(tool="notifications"),
                Step(tool="estimates"),
                Step(tool="reconciliation"),
            ],
        )


async def login_admin(client: httpx.AsyncClient, tenant: Tenant) -> None:
    salt = secrets.token_bytes(16)
    with psycopg.connect(tenant.database.admin_dsn) as conn:
        conn.execute(
            """insert into usagegate.console_users(org_id,login,salt,digest)
            values(%s,'admin',%s,%s)""",
            (tenant.org_id, salt, password_hash("local-password", salt)),
        )
    nonce = (await client.get("/v1/auth/challenge")).json()["csrf"]
    response = await client.post(
        "/v1/auth/login",
        headers={"X-CSRF-Token": nonce},
        json={
            "organization": str(tenant.org_id),
            "login": "admin",
            "password": "local-password",
        },
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf"]


@pytest.mark.anyio
async def test_notification_diagnostics_redrive_and_automatic_recovery(  # noqa: PLR0915
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    node = tenant.node(10 * USD)
    await store.admit(tenant.org_id, admission(9 * USD))
    async with transaction(pool, tenant.org_id) as c:
        await history(
            c,
            tenant.org_id,
            "test",
            "Policy",
            str(node),
            body=Policy(version=0, reason="test", threshold=80),
        )
        await history(
            c,
            tenant.org_id,
            "test",
            "channel",
            "ops",
            body=Channel(version=0, reason="test", enabled=True, target="ops"),
        )
        await history(
            c,
            tenant.org_id,
            "test",
            "channel",
            "auto",
            body=Channel(version=0, reason="test", enabled=True, target="auto"),
        )
    await alerts.evaluate(pool, tenant.org_id)
    alert_id = tenant.query("select alert_id from alert_outbox limit 1")[0]["alert_id"]
    request = httpx.Request("POST", "https://example.invalid/hook")
    response = httpx.Response(503, request=request)

    async def failing(_: bytes) -> None:
        raise httpx.HTTPStatusError("unavailable", request=request, response=response)

    assert await alerts.deliver(pool, tenant.org_id, "ops", failing) is True
    async with transaction(pool, tenant.org_id) as c:
        diagnostics = await alerts.diagnostics(c)
        assert diagnostics["totals"]["failed_attempts"] == 1
        channel = next(x for x in diagnostics["channels"] if x["target"] == "ops")
        assert channel["delivery"]["failed"] == 1
        assert channel["delivery"]["last_error"] == "http_5xx"
        assert channel["delivery"]["last_status_code"] == 503
        rows = await alerts.history(c, channel="ops")
        assert rows[0]["attempt"] == 1
        assert rows[0]["error_kind"] == "http_5xx"
        assert rows[0]["status_code"] == 503
        redrive_id = await alerts.request_redrive(
            c,
            tenant.org_id,
            actor="admin",
            alert_id=alert_id,
            channel="ops",
            reason="Manual retry",
        )
        assert redrive_id is not None

    async def success(_: bytes) -> None:
        return None

    # Manual redrive bypasses the exponential backoff immediately.
    assert await alerts.deliver(pool, tenant.org_id, "ops", success) is True
    async with transaction(pool, tenant.org_id) as c:
        rows = await alerts.history(c, channel="ops")
        assert [(r["attempt"], r["sent"]) for r in rows] == [(2, True), (1, False)]
        diagnostics = await alerts.diagnostics(c)
        assert (
            next(x for x in diagnostics["channels"] if x["target"] == "ops")["delivery"][
                "delivered"
            ]
            == 1
        )
    # Terminal failure records are automatically recovered after cooldown.
    with psycopg.connect(tenant.database.owner_dsn) as conn:
        conn.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(tenant.org_id),))
        for attempt in range(1, 9):
            conn.execute(
                """insert into alert_delivery
                (org_id,alert_id,channel,attempt,sent,at_time,retry_at,error_kind)
                values(%s,%s,'auto',%s,false,now()-interval '2 hours',
                now()-interval '1 hour','http_5xx')""",
                (tenant.org_id, alert_id, attempt),
            )
    assert await alerts.recover_terminal(pool, tenant.org_id, cooldown_seconds=0) == 1
    async with transaction(pool, tenant.org_id) as c:
        assert (await alerts.diagnostics(c))["totals"]["pending_redrives"] == 1
    assert await alerts.deliver(pool, tenant.org_id, "auto", success) is True
    async with transaction(pool, tenant.org_id) as c:
        rows = await alerts.history(c, channel="auto")
        assert rows[0]["attempt"] == 9
        assert rows[0]["sent"]
        assert (await alerts.diagnostics(c))["totals"]["pending_redrives"] == 0

    # Authenticated browser endpoints expose the diagnostics, history and redrive.
    app = create_app(store, Authenticator(pool, PEPPER))
    app.state.planners[tenant.org_id] = InvestigationFixture()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api"
    ) as client:
        await login_admin(client, tenant)
        diag = (await client.get("/v1/notifications/diagnostics")).json()
        assert diag["totals"]["failed_attempts"] >= 1
        deliveries = (await client.get("/v1/notifications/deliveries?channel=auto")).json()
        assert deliveries[0]["attempt"] == 9
        # New failed delivery for route-driven redrive.
        async with transaction(pool, tenant.org_id) as c:
            await history(
                c,
                tenant.org_id,
                "test",
                "channel",
                "manual",
                body=Channel(version=0, reason="test", enabled=True, target="manual"),
            )
        assert await alerts.deliver(pool, tenant.org_id, "manual", failing) is True
        redriven = await client.post(
            f"/v1/notifications/alerts/{alert_id}/redrive",
            json={"channel": "manual", "reason": "Operator inspected the failure"},
        )
        assert redriven.status_code == 200
        assert "redrive_id" in redriven.json()
        # Expanded agent tools execute through the authenticated SSE endpoint.
        conversation = uuid4()
        period = {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-02T00:00:00Z",
            "node": str(node),
        }
        answer = await client.post(
            f"/v1/agent/conversations/{conversation}",
            json={"question": "What failed and what evidence exists?", "period": period},
        )
        assert answer.status_code == 200
        assert answer.text.count("event: result") == 3
        assert "notifications" in answer.text
        assert "estimates" in answer.text
        assert "reconciliation" in answer.text


@pytest.mark.anyio
async def test_agent_management_proposals_and_approvals(  # noqa: PLR0915
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    node = tenant.node(10 * USD)
    plan_a, plan_b = uuid4(), uuid4()
    session = Session(tenant.org_id, "admin", "csrf")
    async with transaction(pool, tenant.org_id) as c:
        await customers.put_plan(
            c,
            tenant.org_id,
            "admin",
            plan_a,
            PlanModel(
                version=0,
                reason="Plan A",
                name="A",
                day_limit_nano=USD,
                week_limit_nano=None,
                month_limit_nano=None,
            ),
        )
        await customers.put_plan(
            c,
            tenant.org_id,
            "admin",
            plan_b,
            PlanModel(
                version=0,
                reason="Plan B",
                name="B",
                day_limit_nano=2 * USD,
                week_limit_nano=None,
                month_limit_nano=None,
            ),
        )
        await customers.put_customer(
            c,
            tenant.org_id,
            "admin",
            "alice",
            CustomerChange(
                version=0,
                reason="Create",
                plan=plan_a,
                timezone="UTC",
                suspended=False,
            ),
        )
    async with transaction(pool, tenant.org_id) as c:
        suspend = Action(customer="alice", operation="customer_suspend", reason="Investigate abuse")
        proposal = await preview(c, session, suspend)
        assert proposal["kind"] == "customer"
        await approve(c, session, uuid4().__class__(proposal["id"]))
        assert (await customers.detail(c, "alice"))["customer"]["status"] == "suspended"
    async with transaction(pool, tenant.org_id) as c:
        override = Action(
            customer="alice",
            operation="customer_override",
            overrides={"day": 3 * USD},
            reason="Grant individual allowance",
        )
        proposal = await preview(c, session, override)
        await approve(c, session, uuid4().__class__(proposal["id"]))
        detail = await customers.detail(c, "alice")
        assert detail["customer"]["overrides"] == {"day": 3 * USD}
    async with transaction(pool, tenant.org_id) as c:
        detail = await customers.detail(c, "alice")
        version = detail["customer"]["version"]
        transition = Action(
            customer="alice",
            operation="customer_plan",
            plan=plan_b,
            reason="Upgrade plan",
        )
        proposal = await preview(c, session, transition)
        await approve(c, session, uuid4().__class__(proposal["id"]))
        detail = await customers.detail(c, "alice")
        assert detail["customer"]["plan_id"] == str(plan_b)
        assert detail["customer"]["version"] == version + 1
    async with transaction(pool, tenant.org_id) as c:
        resume = Action(customer="alice", operation="customer_resume", reason="Resume")
        proposal = await preview(c, session, resume)
        await approve(c, session, uuid4().__class__(proposal["id"]))
        assert (await customers.detail(c, "alice"))["customer"]["status"] == "active"
    async with transaction(pool, tenant.org_id) as c:
        set_limit = Action(
            node=node, operation="set_limit", limit_nano=5 * USD, reason="Set exact ceiling"
        )
        proposal = await preview(c, session, set_limit)
        await approve(c, session, uuid4().__class__(proposal["id"]))
    assert tenant.query(
        "select limit_nano from budget_nodes where node_id=%s and valid_to is null", node
    ) == [{"limit_nano": 5 * USD}]
    await store.admit(tenant.org_id, admission(3 * USD, customer="alice"))
    async with transaction(pool, tenant.org_id) as c:
        await history(
            c,
            tenant.org_id,
            "admin",
            "Policy",
            str(node),
            body=Policy(version=0, reason="threshold", threshold=50),
        )
    await alerts.evaluate(pool, tenant.org_id)
    async with transaction(pool, tenant.org_id) as c:
        row = await (await c.execute("select alert_id from alert_outbox limit 1")).fetchone()
        assert row
        acknowledge = Action(
            alert=row["alert_id"], operation="resolve_alert", reason="Verified alert"
        )
        proposal = await preview(c, session, acknowledge)
        await approve(c, session, uuid4().__class__(proposal["id"]))
        state = await current(c, "alert_state", str(row["alert_id"]))
        assert state
        assert state["configuration"]["state"] == "resolved"
