import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from builders import USD
from conftest import Tenant
from pg_harness import Database

from usagegate_core.admission import new_reservation_id
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key

pytestmark = pytest.mark.anyio
PEPPER = secrets.token_bytes(32)


def body(bound: int = USD, **overrides: Any) -> dict[str, Any]:
    return {
        "reservation_id": str(new_reservation_id()),
        "logical_call_id": str(uuid.uuid4()),
        "tags": {},
        "bound_nano": bound,
        "bound_quality": "provisional",
        "provider": "openai",
        "api": "chat.completions",
        "model": "gpt-5",
        "lease_seconds": 60,
        **overrides,
    }


@pytest.fixture
async def client(store: AdmissionStore, pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(store, Authenticator(pool, PEPPER))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
        yield http


async def key(pool: Pool, tenant: Tenant, *scopes: Scope, **kw: Any) -> dict[str, str]:
    issued = await issue_key(pool, PEPPER, tenant.org_id, frozenset(scopes), **kw)
    return {"Authorization": f"Bearer {issued.token}"}


async def test_admission_lifecycle_over_http(
    client: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(3 * USD)
    headers = await key(pool, tenant, Scope.ADMIT, Scope.READ)
    request = body(2 * USD)
    first = await client.post("/v1/admissions", json=request, headers=headers)
    assert first.status_code == 200
    assert first.json()["decision"] == "admitted"
    replay = await client.post("/v1/admissions", json=request, headers=headers)
    assert replay.json()["replay"] is True
    denied = await client.post("/v1/admissions", json=body(2 * USD), headers=headers)
    assert (denied.status_code, denied.json()["decision"]) == (200, "denied")
    rid = request["reservation_id"]
    topped = await client.post(
        f"/v1/admissions/{rid}/topups",
        json={"topup_id": str(new_reservation_id()), "amount_nano": USD},
        headers=headers,
    )
    assert topped.json()["hold_nano"] == 3 * USD
    extended = await client.post(
        f"/v1/admissions/{rid}/extend", json={"seconds": 600}, headers=headers
    )
    assert extended.status_code == 200
    view = await client.get(f"/v1/admissions/{rid}", headers=headers)
    assert (view.json()["state"], view.json()["hold_nano"]) == ("HELD", 3 * USD)


async def test_conflict_and_validation_statuses(
    client: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(10 * USD)
    headers = await key(pool, tenant, Scope.ADMIT)
    request = body()
    await client.post("/v1/admissions", json=request, headers=headers)
    conflict = await client.post(
        "/v1/admissions", json={**request, "bound_nano": 2}, headers=headers
    )
    assert (conflict.status_code, conflict.json()["error"]["code"]) == (409, "idempotency_conflict")
    invalid = await client.post(
        "/v1/admissions", json=body(reservation_id=str(uuid.uuid4())), headers=headers
    )
    assert invalid.status_code == 422
    unknown_field = await client.post("/v1/admissions", json={**body(), "x": 1}, headers=headers)
    assert unknown_field.status_code == 422


async def test_authentication_and_scopes(
    client: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(USD)
    assert (await client.post("/v1/admissions", json=body())).status_code == 401
    bad = {"Authorization": "Bearer ugk_nope"}
    assert (await client.post("/v1/admissions", json=body(), headers=bad)).status_code == 401
    read_only = await key(pool, tenant, Scope.READ)
    assert (await client.post("/v1/admissions", json=body(), headers=read_only)).status_code == 403


async def test_cross_tenant_requests_are_not_found(
    client: httpx.AsyncClient, database: Database, pool: Pool
) -> None:
    a, b = Tenant(database), Tenant(database)
    a.node(10 * USD)
    b.node(10 * USD)
    key_a = await key(pool, a, Scope.ADMIT, Scope.READ)
    key_b = await key(pool, b, Scope.ADMIT, Scope.READ)
    request = body()
    await client.post("/v1/admissions", json=request, headers=key_a)
    rid = request["reservation_id"]
    # Org B's key cannot see, extend or top up org A's reservation ...
    assert (await client.get(f"/v1/admissions/{rid}", headers=key_b)).status_code == 404
    assert (
        await client.post(f"/v1/admissions/{rid}/extend", json={"seconds": 5}, headers=key_b)
    ).status_code == 404
    # ... and naming org A in the body is "not found", not a hint that it exists.
    spoofed = await client.post("/v1/admissions", json=body(org_id=str(a.org_id)), headers=key_b)
    assert spoofed.status_code == 404
    assert len(b.query("SELECT 1 FROM reservations")) == 0


async def test_subtree_keys_cannot_leave_their_subtree(
    client: httpx.AsyncClient, tenant: Tenant, pool: Pool
) -> None:
    root = tenant.node(10 * USD)
    team = tenant.node(5 * USD, parent=root, selector={"team": "a"})
    headers = await key(pool, tenant, Scope.ADMIT, subtree=team)
    inside = await client.post("/v1/admissions", json=body(tags={"team": "a"}), headers=headers)
    assert inside.status_code == 200
    outside = await client.post("/v1/admissions", json=body(), headers=headers)
    assert (outside.status_code, outside.json()["error"]["code"]) == (403, "outside_subtree")


async def test_metrics_are_opt_in_and_count_decisions_and_batches(
    store: AdmissionStore, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(USD)
    headers = await key(pool, tenant, Scope.ADMIT, Scope.INGEST)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, Authenticator(pool, PEPPER))),
        base_url="http://api",
    ) as http:
        assert (await http.get("/metrics")).status_code == 404
    app = create_app(store, Authenticator(pool, PEPPER), metrics=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as http:
        for _ in range(2):
            assert (
                await http.post("/v1/admissions", json=body(USD), headers=headers)
            ).status_code == 200
        assert (await http.post("/v1/ingest", content=b"[", headers=headers)).status_code == 422
        text = (await http.get("/metrics")).text
    assert 'usagegate_admissions_total{decision="admitted"} 1\n' in text
    assert 'usagegate_admissions_total{decision="denied"} 1\n' in text
    assert 'usagegate_admission_duration_seconds_count{outcome="denied"} 1\n' in text
    assert 'usagegate_ingest_batches_total{result="invalid"} 1\n' in text
    assert 'usagegate_db_pool_connections{state="waiting"} 0\n' in text
    assert str(tenant.org_id) not in text
