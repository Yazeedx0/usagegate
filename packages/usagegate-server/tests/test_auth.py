import asyncio
import secrets
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from conftest import Tenant
from pg_harness import Database

from usagegate_server.admission import Pool
from usagegate_server.auth import (
    AuthenticationError,
    Authenticator,
    AuthorizationError,
    Scope,
    issue_key,
    revoke_key,
)

pytestmark = pytest.mark.anyio
PEPPER = secrets.token_bytes(32)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def listening(pool: Pool, database: Database) -> AsyncIterator[Authenticator]:
    auth = Authenticator(pool, PEPPER)
    task = asyncio.create_task(auth.listen(database.app_dsn, reconnect_delay_s=0.05))
    for _ in range(200):
        if auth.listening:
            break
        await asyncio.sleep(0.01)
    assert auth.listening
    yield auth
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_valid_key_yields_the_credential_org(tenant: Tenant, pool: Pool) -> None:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
    principal = await Authenticator(pool, PEPPER).authenticate(key.token, Scope.ADMIT)
    assert (principal.org_id, principal.key_id) == (tenant.org_id, key.key_id)
    stored = tenant.query("SELECT verifier FROM api_credentials")
    assert key.token.split("_")[-1].encode() not in bytes(stored[0]["verifier"])


@pytest.mark.parametrize(
    "token",
    ["", "ugk_x", "Bearer abc", f"ugk_{'a' * 16}_{'b' * 42}", f"ugk_{'A' * 16}_{'b' * 43}"],
)
async def test_malformed_keys_are_rejected_without_lookup(pool: Pool, token: str) -> None:
    with pytest.raises(AuthenticationError, match="malformed"):
        await Authenticator(pool, PEPPER).authenticate(token, Scope.ADMIT)


async def test_unknown_and_wrong_secrets_are_rejected(tenant: Tenant, pool: Pool) -> None:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
    auth = Authenticator(pool, PEPPER)
    forged = key.token[:-1] + ("A" if key.token[-1] != "A" else "B")
    with pytest.raises(AuthenticationError, match="invalid"):
        await auth.authenticate(forged, Scope.ADMIT)
    with pytest.raises(AuthenticationError, match="unknown"):
        await auth.authenticate(f"ugk_{secrets.token_hex(8)}_{'x' * 43}", Scope.ADMIT)
    other_pepper = Authenticator(pool, secrets.token_bytes(32))
    with pytest.raises(AuthenticationError, match="invalid"):
        await other_pepper.authenticate(key.token, Scope.ADMIT)


async def test_scopes_are_enforced(tenant: Tenant, pool: Pool) -> None:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.READ}))
    with pytest.raises(AuthorizationError):
        await Authenticator(pool, PEPPER).authenticate(key.token, Scope.ADMIT)


async def test_expiry_is_checked_on_every_request_even_when_cached(
    tenant: Tenant, pool: Pool
) -> None:
    now = datetime.now(UTC)
    key = await issue_key(
        pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}), expires_at=now + timedelta(hours=1)
    )
    wall = {"now": now}
    auth = Authenticator(pool, PEPPER, wall_clock=lambda: wall["now"])
    await auth.authenticate(key.token, Scope.ADMIT)  # cached now
    wall["now"] = now + timedelta(hours=1)
    with pytest.raises(AuthenticationError, match="expired"):
        await auth.authenticate(key.token, Scope.ADMIT)


async def test_without_notifications_stale_acceptance_is_bounded_by_the_ttl(
    tenant: Tenant, pool: Pool
) -> None:
    clock = FakeClock()
    auth = Authenticator(pool, PEPPER, clock=clock)  # no listener: notifications are lost
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
    await auth.authenticate(key.token, Scope.ADMIT)
    assert await revoke_key(pool, tenant.org_id, key.key_id)
    clock.now += 29.9
    await auth.authenticate(key.token, Scope.ADMIT)  # stale, within the documented 30 s bound
    clock.now += 0.1
    with pytest.raises(AuthenticationError, match="revoked"):
        await auth.authenticate(key.token, Scope.ADMIT)


async def test_revocation_reaches_a_listening_process_quickly(
    database: Database, pool: Pool, listening: Authenticator
) -> None:
    latencies: list[float] = []
    for _ in range(20):
        tenant = Tenant(database)
        key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
        await listening.authenticate(key.token, Scope.ADMIT)
        started = time.monotonic()
        assert await revoke_key(pool, tenant.org_id, key.key_id)
        while True:
            try:
                await listening.authenticate(key.token, Scope.ADMIT)
            except AuthenticationError:
                break
            assert time.monotonic() - started < 1.0, "revocation not observed within 1 s"
            await asyncio.sleep(0.002)
        latencies.append(time.monotonic() - started)
    print(  # noqa: T201
        f"revocation latency ms: p50={statistics.median(latencies) * 1000:.1f} "
        f"max={max(latencies) * 1000:.1f}"
    )


async def test_listener_reconnect_flushes_the_cache(
    tenant: Tenant, pool: Pool, database: Database, listening: Authenticator
) -> None:
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
    await listening.authenticate(key.token, Scope.ADMIT)
    assert listening._cache
    with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE query LIKE 'LISTEN usagegate_credentials%%'"
        )
    for _ in range(200):
        if not listening._cache and listening.listening:
            break
        await asyncio.sleep(0.01)
    assert not listening._cache
    assert listening.listening


async def test_a_replica_that_misses_the_notification_stops_after_the_ttl(
    tenant: Tenant, pool: Pool, listening: Authenticator
) -> None:
    """Two processes have the key cached: one hears of the revocation, the other never does."""
    clock = FakeClock()
    deaf = Authenticator(pool, PEPPER, clock=clock)
    key = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.ADMIT}))
    for replica in (listening, deaf):
        await replica.authenticate(key.token, Scope.ADMIT)
    assert await revoke_key(pool, tenant.org_id, key.key_id)
    async with asyncio.timeout(5):
        while key.key_id in listening._cache:
            await asyncio.sleep(0.002)
    with pytest.raises(AuthenticationError, match="revoked"):
        await listening.authenticate(key.token, Scope.ADMIT)
    await deaf.authenticate(key.token, Scope.ADMIT)  # the documented exposure
    clock.now += 30
    with pytest.raises(AuthenticationError, match="revoked"):
        await deaf.authenticate(key.token, Scope.ADMIT)


async def test_revocation_is_scoped_to_the_org(database: Database, pool: Pool) -> None:
    a, b = Tenant(database), Tenant(database)
    key = await issue_key(pool, PEPPER, a.org_id, frozenset({Scope.ADMIT}))
    assert not await revoke_key(pool, b.org_id, key.key_id)
    await Authenticator(pool, PEPPER).authenticate(key.token, Scope.ADMIT)
