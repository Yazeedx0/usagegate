import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from usagegate_core.pricing import builtin_catalog, dumps_catalog
from usagegate_server.api import create_app
from usagegate_server.auth import AuthenticationError, Authenticator, Scope, issue_key, revoke_key
from usagegate_server.db.management import ManagementError
from usagegate_server.management.catalog import activate, reject
from usagegate_server.management.models import Change
from usagegate_server.management.sync import Feed, synchronize
from usagegate_server.pricing import PriceBook


@pytest.mark.anyio
async def test_competing_changes(tenant: Any, pool: Any, store: Any) -> None:
    node = tenant.node(100)
    pepper = b"a" * 32
    auth = Authenticator(pool, pepper)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, auth)),
        base_url="https://test",
        headers={"Authorization": "Bearer " + key.token},
    ) as client:
        status = await client.get("/v1/manage/health")
        assert status.json()[0]["audit_findings"] == 0
        url = f"/v1/manage/budgets/{node}"
        results = await asyncio.gather(
            *(
                client.put(url, json={"version": 1, "reason": "test", "limit_nano": n})
                for n in [2, 3]
            )
        )
        assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
        assert len((await client.get("/v1/manage/audit")).json()) == 1
        base = {"reason": "Change schedule", "version": 2}
        assert (
            await client.put(url + "/window", json=dict(base, window="fixed"))
        ).status_code == 422
        assert (await client.put(url + "/window", json=dict(base, window="week"))).json() == 3
        assert (await client.put(url + "/name", json=dict(base, version=3, name="New"))).json() == 4
        assert (await client.post(url + "/archive", json=dict(base, version=4))).json() == 5
        assert (await client.post(url + "/archive", json=dict(base, version=4))).status_code == 409
        assert "verifier" not in (await client.get("/v1/manage/credentials")).text


@pytest.mark.anyio
async def test_subtree_and_revocation(tenant: Any, pool: Any, store: Any) -> None:
    root = tenant.node(100)
    allowed = tenant.node(100, parent=root)
    denied = tenant.node(100)
    pepper = b"z" * 32
    auth = Authenticator(pool, pepper)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}), subtree=root)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, auth)),
        base_url="https://test",
        headers={"Authorization": "Bearer " + key.token},
    ) as client:
        assert (await client.get("/v1/manage/ledger")).status_code == 403
        for node, status in [(denied, 403), (allowed, 200)]:
            result = await client.put(
                f"/v1/manage/budgets/{node}",
                json={"reason": "scope", "limit_nano": 5, "version": 1},
            )
            assert result.status_code == status
        await revoke_key(pool, tenant.org_id, key.key_id)
        result = await client.put(
            f"/v1/manage/budgets/{allowed}",
            json={"reason": "scope", "limit_nano": 10, "version": 2},
        )
        assert result.status_code in (401, 403)


@pytest.mark.anyio
async def test_catalog_rollback(tenant: Any, pool: Any, tmp_path: Path) -> None:
    pepper = b"c" * 32
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    who = await Authenticator(pool, pepper).authenticate(key.token, Scope.ADMIN)
    path = tmp_path / "feed.json"
    feed = Feed(path, (), 10)
    snapshots = []
    for suffix in ["one", "two"]:
        path.write_text(dumps_catalog(replace(builtin_catalog(), version=suffix)))
        snapshots.append((await synchronize(pool, who, feed))["candidate"])
    assert (await PriceBook(pool).prices(who.org_id)).builtin is None
    for index, digest in enumerate([*snapshots, snapshots[0]]):
        await activate(pool=pool, who=who, digest=digest, b=Change(version=index, reason="test"))
    await reject(pool, who, snapshots[1], Change(version=0, reason="test"))
    with pytest.raises(ManagementError, match="Rejected"):
        await activate(pool=pool, who=who, digest=snapshots[1], b=Change(version=3, reason="test"))
    path.write_text("{}")
    assert "error" in await synchronize(pool, who, feed)
    book = PriceBook(pool)
    prices = await book.prices(who.org_id)
    assert (prices.revision, prices.builtin) == ("3.0", snapshots[0])
    assert (await book.stack(who.org_id, prices, "openai")).builtin.version == "one"


@pytest.mark.anyio
async def test_credential_rotation(tenant: Any, pool: Any, store: Any) -> None:
    pepper = b"x" * 32
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.ADMIN}))
    auth = Authenticator(pool, pepper)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, auth)),
        base_url="https://test",
        headers={"Authorization": "Bearer " + key.token},
    ) as client:
        body = {"version": 0, "reason": "test", "scopes": ["read"]}
        first = (await client.post("/v1/manage/credentials", json=body)).json()
        await auth.authenticate(first["token"], Scope.READ)
        rotated = (
            await client.post("/v1/manage/credentials", json={**body, "replaces": first["key_id"]})
        ).json()
        with pytest.raises(AuthenticationError):
            await auth.authenticate(first["token"], Scope.READ)
        await auth.authenticate(rotated["token"], Scope.READ)
        for resource in ["credentials", "audit", "settings"]:
            result = await client.get("/v1/manage/" + resource)
            assert result.status_code == 200
            assert first["token"] not in result.text
            assert rotated["token"] not in result.text
