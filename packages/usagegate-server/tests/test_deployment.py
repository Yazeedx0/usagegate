import hashlib
import json
import secrets
import stat
import uuid
from base64 import b64encode
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from builders import USD
from conftest import Tenant
from pg_harness import Cluster, create_database

from usagegate_server.admission import AdmissionStore
from usagegate_server.api import _console_headers, create_app
from usagegate_server.auth import Authenticator
from usagegate_server.db import reports
from usagegate_server.db.management import ManagementError
from usagegate_server.db.migrate import (
    SchemaMismatchError,
    ensure_current,
    head_revision,
    schema_revision,
    schema_state,
    upgrade,
)
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.demo_traffic import run as run_traffic
from usagegate_server.headless import HeadlessConfig, HeadlessInitError, initialize

# M11.5 deployment primitives: migration gate, headless init, demo traffic and SPA serving.


def _fresh(cluster: Cluster, revision: str | None = None) -> Any:
    database = create_database(cluster, migrate=False)
    upgrade(database.owner_dsn, revision or "head")
    return database


def test_migrations_are_locked_idempotent_and_current(cluster: Cluster) -> None:
    database = _fresh(cluster)
    expected = head_revision()
    upgrade(database.owner_dsn)
    upgrade(database.owner_dsn)
    assert schema_state(database.owner_dsn)["state"] == "current"
    assert schema_state(database.owner_dsn)["applied"] == [expected]


@pytest.mark.anyio
async def test_serving_refuses_incompatible_schema_and_readyz_fails_closed(
    cluster: Cluster,
) -> None:
    database = _fresh(cluster, "0018")
    pool = create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=2))
    await pool.open(wait=True)
    try:
        assert await schema_revision(pool) == []
        with pytest.raises(SchemaMismatchError):
            await ensure_current(pool)
        with pytest.raises(ManagementError, match="schema revision"):
            await reports.ready(pool)
        upgrade(database.owner_dsn)
        assert await schema_revision(pool) == [head_revision()]
        await ensure_current(pool)
        await reports.ready(pool)
    finally:
        await pool.close()


def test_headless_initialization_is_idempotent_and_secret_safe(
    cluster: Cluster, tmp_path: Path
) -> None:
    database = _fresh(cluster)
    org = "11111111-1111-7111-8111-111111111111"
    project = "22222222-2222-7222-8222-222222222222"
    key_file = tmp_path / "secrets" / "api-key"
    pepper = secrets.token_bytes(32)
    config = HeadlessConfig(
        org_id=uuid.UUID(org),
        org_name="Acme",
        admin_login="admin",
        admin_password="correct horse battery staple",
        project_id=uuid.UUID(project),
        project_name="Tutor",
        project_selector={"project": "ai-tutor"},
        project_limit_nano=10 * USD,
        root_limit_nano=100 * USD,
        service_key_file=key_file,
        pepper=pepper,
    )
    first = initialize(database.owner_dsn, config)
    assert first["created"]["organization"] is True
    assert first["created"]["administrator"] is True
    assert first["created"]["project_budget"] is True
    assert first["created"]["service_key"] is True
    assert first["service_key_file"] == str(key_file)
    token = key_file.read_text()
    assert token.startswith("ugk_")
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert token not in json.dumps(first)
    second = initialize(database.owner_dsn, config)
    assert not second["created"]
    assert second["existing"]["organization"] is True
    assert second["existing"]["administrator"] is True
    assert second["existing"]["service_key"] is True
    assert key_file.read_text() == token
    with psycopg.connect(database.owner_dsn) as conn:
        conn.execute("select set_config('usagegate.org_id', %s, false)", (org,))
        counts = conn.execute(
            """select (select count(*) from usagegate.orgs where org_id=%s),
               (select count(*) from usagegate.console_users where org_id=%s),
               (select count(*) from usagegate.budget_nodes where org_id=%s),
               (select count(*) from usagegate.api_credentials where org_id=%s)""",
            (org, org, org, org),
        ).fetchone()
    assert counts == (1, 1, 2, 1)


def test_headless_config_rejects_weak_or_float_money() -> None:
    base = {
        "USAGEGATE_HEADLESS_ORG_ID": "11111111-1111-7111-8111-111111111111",
        "USAGEGATE_HEADLESS_ORG_NAME": "Acme",
        "USAGEGATE_HEADLESS_ADMIN_LOGIN": "admin",
        "USAGEGATE_HEADLESS_ADMIN_PASSWORD": "correct horse battery staple",
        "USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO": "10000000000",
    }
    config = HeadlessConfig.from_env(base)
    assert config.project_limit_nano == 10 * USD
    with pytest.raises(HeadlessInitError):
        HeadlessConfig.from_env({**base, "USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO": "10.5"})
    with pytest.raises(HeadlessInitError):
        HeadlessConfig.from_env({**base, "USAGEGATE_HEADLESS_ADMIN_PASSWORD": "short"})
    with pytest.raises(HeadlessInitError):
        HeadlessConfig.from_env({**base, "USAGEGATE_HEADLESS_ORG_ID": "not-a-uuid"})


@pytest.mark.anyio
async def test_demo_traffic_enforces_budget_and_reconciles_ledger(
    tenant: Tenant, pool: Any
) -> None:
    summary = await run_traffic(
        pool,
        org_id=tenant.org_id,
        requests=25,
        budget_nano=3 * USD,
        bound_nano=USD,
        concurrency=8,
    )
    assert summary["allowed"] == 3
    assert summary["denied"] == 22
    assert summary["financial_audit_differences"] == 0
    counter = summary["counter"]
    assert counter is not None
    assert counter["held_nano"] == 0
    assert 0 < counter["spent_nano"] <= 3 * USD
    assert summary["total_seconds"] >= summary["admitted_in_seconds"]


@pytest.mark.anyio
async def test_built_console_is_served_without_catching_api_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>UsageGate console</html>")
    (dist / "assets" / "app.js").write_text("console.log('ok')")
    monkeypatch.setenv("USAGEGATE_FRONTEND_DIST", str(dist))
    pool = create_pool(PoolSettings(conninfo="postgresql://localhost/test"))
    app = create_app(AdmissionStore(pool), Authenticator(pool, secrets.token_bytes(32)))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "UsageGate console" in root.text
        policy = root.headers["content-security-policy"]
        assert "script-src 'self';" in policy  # no inline script in this page, so no exception
        assert "frame-ancestors 'none'" in policy
        assert root.headers["x-content-type-options"] == "nosniff"
        nested = await client.get("/requests/abc")
        assert nested.status_code == 200
        assert nested.headers["content-security-policy"] == policy
        asset = await client.get("/assets/app.js")
        assert asset.headers["x-content-type-options"] == "nosniff"
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        missing_asset = await client.get("/assets/missing.js")
        assert missing_asset.status_code == 404
        api_missing = await client.get("/v1/does-not-exist")
        assert api_missing.status_code == 404


def test_the_console_policy_allows_only_its_own_inline_script() -> None:
    script = "document.title = 'x'"
    policy = _console_headers(f"<head><script>{script}</script></head>")["Content-Security-Policy"]
    digest = b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'self' 'sha256-{digest}';" in policy
    assert "'unsafe-inline'" not in policy.split("style-src")[0]
