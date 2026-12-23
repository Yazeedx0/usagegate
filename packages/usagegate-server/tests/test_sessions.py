import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from conftest import Tenant
from test_endpoint_isolation import PEPPER, add_user

from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator
from usagegate_server.backend import access as backend_access
from usagegate_server.db import sessions
from usagegate_server.db.sessions import password_hash

pytestmark = pytest.mark.anyio
OLD, NEW = "local-password", "another-local-password"
Client = httpx.AsyncClient


@asynccontextmanager
async def replica(store: AdmissionStore, pool: Pool) -> AsyncIterator[Client]:
    """A browser at an API process of its own: nothing is shared but the database."""
    app = create_app(store, Authenticator(pool, PEPPER))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with Client(transport=transport, base_url="https://test") as client:
        yield client


async def enter(client: Client, tenant: Tenant, password: str = OLD) -> httpx.Response:
    nonce = (await client.get("/v1/auth/challenge")).json()["csrf"]
    response = await client.post(
        "/v1/auth/login",
        headers={"X-CSRF-Token": nonce},
        json={"organization": str(tenant.org_id), "login": "admin", "password": password},
    )
    if response.status_code == 200:
        client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return response


async def me(client: Client) -> int:
    return (await client.get("/v1/auth/me")).status_code


async def change_password(client: Client) -> httpx.Response:
    return await client.put("/v1/auth/password", json={"current": OLD, "replacement": NEW})


async def add_viewer(client: Client) -> httpx.Response:
    user = {"login": "v", "role": "viewer", "password": NEW, "version": 0, "reason": "test"}
    return await client.put("/v1/auth/users", json=user)


class PausedHash:
    """The slow password hash, stopped in the middle."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = threading.Event()
        self.proceed = threading.Event()

        def slow(password: str, salt: bytes) -> bytes:
            self.started.set()
            assert self.proceed.wait(30)
            return password_hash(password, salt)

        monkeypatch.setattr(sessions, "password_hash", slow)
        monkeypatch.setattr(backend_access, "password_hash", slow)


async def test_password_change_ends_every_session_on_every_replica(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as here, replica(store, pool) as there:
        assert (await enter(here, tenant)).status_code == 200
        assert (await enter(there, tenant)).status_code == 200
        assert (await change_password(here)).status_code == 204
        assert (await me(here), await me(there)) == (401, 401)
        assert (await enter(there, tenant)).status_code == 401
        assert (await enter(there, tenant, NEW)).status_code == 200


async def test_every_login_gets_a_new_session_and_logout_ends_only_that_one(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as here, replica(store, pool) as there:
        await enter(here, tenant)
        first = here.cookies["__Host-ug-api"], here.headers["X-CSRF-Token"]
        await enter(there, tenant)
        await enter(here, tenant)
        second = here.cookies["__Host-ug-api"], here.headers["X-CSRF-Token"]
        assert first[0] != second[0]
        assert first[1] != second[1]
        assert (await here.post("/v1/auth/logout")).status_code == 204
        here.cookies.set("__Host-ug-api", second[0], domain="test")
        assert await me(here) == 401  # the old cookie is worth nothing to somebody who kept it
        assert await me(there) == 200


@pytest.mark.parametrize(
    ("idle", "age", "status"),
    [
        ("29 minutes", "1 hour", 200),
        ("31 minutes", "1 hour", 401),
        ("0", "11 hours 59 minutes", 200),
        ("0", "12 hours 1 minute", 401),
    ],
)
async def test_sessions_expire(
    tenant: Tenant, pool: Pool, store: AdmissionStore, idle: str, age: str, status: int
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as client:
        await enter(client, tenant)
        tenant.execute(
            "UPDATE console_sessions SET seen=now()-%s::interval, issued=now()-%s::interval "
            "WHERE org_id=%s",
            idle, age, tenant.org_id,
        )  # fmt: skip
        assert await me(client) == status


async def test_disabled_user_is_out_at_once(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as client:
        await enter(client, tenant)
        tenant.execute("UPDATE console_users SET enabled=false WHERE org_id=%s", tenant.org_id)
        assert await me(client) == 401
        assert (await enter(client, tenant)).status_code == 401


async def test_password_guesses_are_limited_across_replicas(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as here, replica(store, pool) as there:
        guesses = [(await enter(c, tenant, "wrong")).status_code for c in (here, there) * 3]
        assert guesses == [401] * 5 + [429]
        assert (await enter(here, tenant)).status_code == 429


@pytest.mark.parametrize("action", [change_password, add_viewer, None])
async def test_no_connection_is_held_during_the_slow_hash(
    tenant: Tenant,
    pool: Pool,
    store: AdmissionStore,
    monkeypatch: pytest.MonkeyPatch,
    action: Callable[[Client], Awaitable[Any]] | None,
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as client:
        if action:
            await enter(client, tenant)
        paused = PausedHash(monkeypatch)
        task = asyncio.ensure_future(action(client) if action else enter(client, tenant))
        assert await asyncio.to_thread(paused.started.wait, 30)
        running = pool.gate.running.total()
        paused.proceed.set()
        assert (await task).status_code < 300
        assert running == 0


async def test_password_changed_during_a_login_ends_that_login(
    tenant: Tenant, pool: Pool, store: AdmissionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_user(tenant, "admin")
    async with replica(store, pool) as client:
        paused = PausedHash(monkeypatch)
        task = asyncio.create_task(enter(client, tenant))
        assert await asyncio.to_thread(paused.started.wait, 30)
        salt = b"n" * 16
        tenant.execute(
            "UPDATE console_users SET salt=%s,digest=%s WHERE org_id=%s",
            salt, password_hash(NEW, salt), tenant.org_id,
        )  # fmt: skip
        paused.proceed.set()
        assert (await task).status_code == 401
        assert tenant.query("SELECT 1 FROM console_sessions") == []
