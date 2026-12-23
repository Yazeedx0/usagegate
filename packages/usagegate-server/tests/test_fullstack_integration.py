import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from builders import USD, admission, settlement_facts
from conftest import Tenant, set_clock
from synthetic_contract import install_contract

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Principal, Scope
from usagegate_server.db.poster import heartbeat, process
from usagegate_server.db.sessions import password_hash
from usagegate_server.ingest import ingest

# Regression tests for full-stack integration contracts and new endpoints.


PEPPER = b"i" * 32


@pytest.mark.anyio
async def test_bootstrap_first_administrator_with_token(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    org = uuid4()
    token = "b" * 40
    app = create_app(store, Authenticator(pool, PEPPER), bootstrap_token=token)
    body = {
        "organization": str(org),
        "organization_name": "Bootstrap Org",
        "login": "owner",
        "password": "example-password-123",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        assert (await client.post("/v1/setup/administrator", json=body)).status_code == 403
        assert (
            await client.post(
                "/v1/setup/administrator", json=body, headers={"X-Bootstrap-Token": "wrong"}
            )
        ).status_code == 403
        not_ascii = {b"X-Bootstrap-Token": "wröng".encode("latin-1")}
        assert (
            await client.post("/v1/setup/administrator", json=body, headers=not_ascii)
        ).status_code == 403
        unknown = {
            "organization": str(uuid4()),
            "login": "other-owner",
            "password": "example-password-123",
        }
        assert (
            await client.post(
                "/v1/setup/administrator",
                json=unknown,
                headers={"X-Bootstrap-Token": token},
            )
        ).status_code == 404
        created = await client.post(
            "/v1/setup/administrator", json=body, headers={"X-Bootstrap-Token": token}
        )
        assert created.status_code == 200
        assert created.json()["login"] == "owner"
        # Second attempt cannot replace or add another first administrator.
        assert (
            await client.post(
                "/v1/setup/administrator", json=body, headers={"X-Bootstrap-Token": token}
            )
        ).status_code == 409
        with psycopg.connect(tenant.database.admin_dsn) as conn:
            row = conn.execute(
                "select count(*) from usagegate.console_users where org_id=%s and role='admin'",
                (org,),
            ).fetchone()
            assert row == (1,)
            history = conn.execute(
                "select resource,reason from usagegate.admin_history where org_id=%s", (org,)
            ).fetchone()
            assert history == ("user", "Initial administrator")
        # The newly created administrator can sign in through the session contract.
        challenge = (await client.get("/v1/auth/challenge")).json()["csrf"]
        login = await client.post(
            "/v1/auth/login",
            headers={"X-CSRF-Token": challenge},
            json={"organization": str(org), "login": "owner", "password": body["password"]},
        )
        assert login.status_code == 200
        assert login.json()["role"] == "admin"
    disabled = create_app(store, Authenticator(pool, PEPPER))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=disabled), base_url="https://test"
    ) as client:
        assert (
            await client.post(
                "/v1/setup/administrator", json=body, headers={"X-Bootstrap-Token": token}
            )
        ).status_code == 403


@pytest.mark.anyio
async def test_bootstrap_is_serialized_and_one_time(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    org = uuid4()
    token = "c" * 40
    app = create_app(store, Authenticator(pool, PEPPER), bootstrap_token=token)

    async def attempt(index: int) -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as c:
            response = await c.post(
                "/v1/setup/administrator",
                headers={"X-Bootstrap-Token": token},
                json={
                    "organization": str(org),
                    "organization_name": "Concurrent Org",
                    "login": f"owner-{index}",
                    "password": "concurrent-password-123",
                },
            )
            return response.status_code

    statuses = await asyncio.gather(*(attempt(i) for i in range(4)))
    assert sorted(statuses) == [200, 409, 409, 409]
    with psycopg.connect(tenant.database.admin_dsn) as conn:
        assert conn.execute(
            "select count(*) from usagegate.console_users where org_id=%s", (org,)
        ).fetchone() == (1,)
        assert conn.execute(
            "select count(*) from usagegate.admin_history where org_id=%s and resource='user'",
            (org,),
        ).fetchone() == (1,)


@pytest.mark.anyio
async def test_structured_request_search_and_permissions(  # noqa: PLR0915
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    node = tenant.node(100 * USD)
    at = datetime(2026, 3, 2, 10, tzinfo=UTC)
    set_clock(tenant.database, at)
    try:
        first = await store.admit(
            tenant.org_id,
            admission(
                USD,
                provider="openai",
                model="gpt-4.1-mini",
                tags={"project": "alpha", "customer": "acme"},
            ),
        )
        second = await store.admit(
            tenant.org_id,
            admission(
                USD,
                provider="anthropic",
                model="claude-haiku",
                tags={"project": "beta", "customer": "beta-co"},
            ),
        )
        assert (await store.admit(tenant.org_id, admission(100 * USD))).decision.value == "denied"
        # Session admin login.
        salt = secrets.token_bytes(16)
        with psycopg.connect(tenant.database.admin_dsn) as conn:
            conn.execute(
                """insert into usagegate.console_users(org_id,login,salt,digest)
                values(%s,'admin',%s,%s)""",
                (tenant.org_id, salt, password_hash("local-password", salt)),
            )
        app = create_app(store, Authenticator(pool, PEPPER))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client:
            challenge = (await client.get("/v1/auth/challenge")).json()["csrf"]
            login = await client.post(
                "/v1/auth/login",
                headers={"X-CSRF-Token": challenge},
                json={
                    "organization": str(tenant.org_id),
                    "login": "admin",
                    "password": "local-password",
                },
            )
            assert login.status_code == 200
            csrf = login.json()["csrf"]
            client.headers["X-CSRF-Token"] = csrf
            rows = await client.get(
                "/v1/requests", params={"provider": "openai", "project": "alpha"}
            )
            assert rows.status_code == 200
            assert [r["reservation_id"] for r in rows.json()["items"]] == [
                str(first.reservation_id)
            ]
            denied = await client.get("/v1/requests", params={"state": ["DENIED"]})
            assert denied.status_code == 200
            assert len(denied.json()["items"]) == 1
            # Multiple states and time window.
            both = await client.get("/v1/requests", params=[("state", "HELD"), ("state", "DENIED")])
            assert both.status_code == 200
            assert len(both.json()["items"]) == 3
            window = await client.get(
                "/v1/requests",
                params={
                    "from": (at - timedelta(minutes=1)).isoformat(),
                    "to": (at + timedelta(minutes=1)).isoformat(),
                    "customer": "acme",
                },
            )
            assert [r["reservation_id"] for r in window.json()["items"]] == [
                str(first.reservation_id)
            ]
            assert (
                await client.get("/v1/requests", params={"from": "not-a-date"})
            ).status_code == 422
            assert (await client.get("/v1/requests", params={"state": ["NOPE"]})).status_code == 422
            assert (
                await client.get("/v1/requests", params={"order": "sideways"})
            ).status_code == 422
            assert (await client.get("/v1/requests", params={"limit": 0})).status_code == 422
            # Substring query, ordering and offset pagination preserve a deterministic order.
            search = await client.get("/v1/requests", params={"q": "beta-co", "order": "asc"})
            assert search.status_code == 200
            assert [r["reservation_id"] for r in search.json()["items"]] == [
                str(second.reservation_id)
            ]
            page = await client.get(
                "/v1/requests", params={"limit": 1, "offset": 1, "order": "asc"}
            )
            assert page.status_code == 200
            assert page.json()["more"] is True
            assert len(page.json()["items"]) == 1
            exhausted = await client.get("/v1/requests", params={"limit": 1, "offset": 99})
            assert exhausted.json()["items"] == []

            first_page = await client.get("/v1/requests", params={"limit": 1})
            cursor = first_page.json()["next_cursor"]
            assert cursor
            second_page = await client.get("/v1/requests", params={"limit": 1, "cursor": cursor})
            assert second_page.status_code == 200
            assert (
                first_page.json()["items"][0]["reservation_id"]
                != second_page.json()["items"][0]["reservation_id"]
            )
            assert (
                await client.get("/v1/requests", params={"cursor": "not-a-cursor"})
            ).status_code == 422
            assert (
                await client.get("/v1/requests", params={"cursor": cursor, "sort": "charged_nano"})
            ).status_code == 422
            exported = await client.get("/v1/requests/export", params={"provider": "openai"})
            assert exported.status_code == 200
            assert exported.headers["x-export-limit"] == "10000"
            assert str(first.reservation_id) in exported.text
            assert str(second.reservation_id) not in exported.text

            found = await client.get("/v1/search", params={"q": str(first.reservation_id)})
            assert found.status_code == 200
            assert found.json()[0]["kind"] == "request"
            view_id = uuid4()
            saved = await client.put(
                f"/v1/views/{view_id}",
                json={
                    "name": "OpenAI / Alpha",
                    "page": "requests",
                    "query": {"provider": "openai", "project": "alpha"},
                    "version": 0,
                },
            )
            assert saved.status_code == 200
            assert saved.json()["version"] == 1
            views = await client.get("/v1/views", params={"page": "requests"})
            assert [item["view_id"] for item in views.json()] == [str(view_id)]
            assert (
                await client.put(
                    f"/v1/views/{view_id}",
                    json={"name": "Stale", "page": "requests", "query": {}, "version": 0},
                )
            ).status_code == 409
            assert (
                await client.delete(f"/v1/views/{view_id}", params={"version": 2})
            ).status_code == 409
            assert (
                await client.delete(f"/v1/views/{view_id}", params={"version": 1})
            ).status_code == 204
            # Issue a read-only key from the browser session and use it for scoped reads.
            issued = await client.post(
                "/v1/manage/credentials",
                json={
                    "version": 0,
                    "reason": "integration key",
                    "scopes": ["admit", "ingest", "read"],
                },
            )
            assert issued.status_code == 200
            token = issued.json()["token"]
            key_id = issued.json()["key_id"]
            attributed = await store.admit(
                tenant.org_id,
                admission(
                    USD,
                    provider="google",
                    model="gemini-2.5-flash",
                    tags={"project": "gamma", "feature": "chat-v2", "agent": "tutor"},
                ),
                credential=key_id,
            )
            by_key = await client.get(
                "/v1/requests",
                params={"credential": key_id, "feature": "chat-v2", "agent": "tutor"},
            )
            assert by_key.status_code == 200
            assert [r["reservation_id"] for r in by_key.json()["items"]] == [
                str(attributed.reservation_id)
            ]
            node_rows = await client.get(
                "/v1/requests", params={"node": str(node), "project": "gamma"}
            )
            assert node_rows.status_code == 200
            assert len(node_rows.json()["items"]) == 1
            # Rotate from browser session: old key is revoked atomically.
            rotated = await client.post(
                "/v1/manage/credentials",
                json={
                    "version": 0,
                    "reason": "rotation",
                    "scopes": ["admit", "ingest", "read"],
                    "replaces": key_id,
                },
            )
            assert rotated.status_code == 200
            assert (await client.get("/v1/records/credentials")).text.find(token) == -1
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://test",
                headers={"Authorization": "Bearer " + token},
            ) as old:
                assert (await old.post("/v1/admissions", json={})).status_code == 401
            revoke = await client.post(
                f"/v1/manage/credentials/{rotated.json()['key_id']}/revoke",
                json={"version": 0, "reason": "done"},
            )
            assert revoke.status_code == 200
    finally:
        set_clock(tenant.database, None)


@pytest.mark.anyio
async def test_ledger_labels_health_metrics_and_worker_heartbeat(
    tenant: Tenant, pool: Any, store: AdmissionStore
) -> None:
    tenant.node(10 * USD)
    at = datetime(2026, 4, 2, tzinfo=UTC)
    set_clock(tenant.database, at)
    try:
        await install_contract(store, tenant, at)
        rid = (await store.admit(tenant.org_id, admission(500000))).reservation_id
        facts = settlement_facts(rid, at=at, instance=rid.hex)
        principal = Principal(tenant.org_id, "test", frozenset({Scope.INGEST, Scope.READ}), None)
        await ingest(store.pool, principal, json.dumps([f.to_json_dict() for f in facts]).encode())
        await process(store.pool, tenant.org_id)
        await heartbeat(pool, tenant.org_id, "settlement", "settlement", {"fixture": True})
        row = tenant.query("select * from operating_status")[0]
        for key in (
            "admission_database_p50_us",
            "settlements_last_minute",
            "ingestion_lag_p95_ms",
            "escrow_utilization_percent",
            "topology_changes",
            "worker_heartbeats",
            "active_workers",
            "failed_jobs",
        ):
            assert key in row
        assert row["active_workers"] >= 1
        assert any(w["worker"] == "settlement" for w in row["worker_heartbeats"])
        salt = secrets.token_bytes(16)
        with psycopg.connect(tenant.database.admin_dsn) as conn:
            conn.execute(
                """insert into usagegate.console_users(org_id,login,salt,digest)
                values(%s,'admin',%s,%s)""",
                (tenant.org_id, salt, password_hash("local-password", salt)),
            )
        app = create_app(store, Authenticator(pool, PEPPER))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test"
        ) as client:
            challenge = (await client.get("/v1/auth/challenge")).json()["csrf"]
            login = await client.post(
                "/v1/auth/login",
                headers={"X-CSRF-Token": challenge},
                json={
                    "organization": str(tenant.org_id),
                    "login": "admin",
                    "password": "local-password",
                },
            )
            assert login.status_code == 200
            entries = await client.get("/v1/records/entries")
            assert entries.status_code == 200
            assert any(p.get("account_kind") == "budget_spend" for p in entries.json()["items"])
            detail = await client.get(f"/v1/requests/{rid}")
            assert detail.status_code == 200
            assert any(p.get("account_kind") == "budget_spend" for p in detail.json()["postings"])
            health = await client.get("/v1/records/health")
            assert health.status_code == 200
            item = health.json()["items"][0]
            assert "admission_database_p95_us" in item
            assert "worker_heartbeats" in item
    finally:
        set_clock(tenant.database, None)
