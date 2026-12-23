import secrets

import httpx
import pytest
from builders import USD
from conftest import Tenant
from pg_harness import Cluster, Database, create_database

from usagegate_server import cli
from usagegate_server.admission import Pool
from usagegate_server.api import ConfigurationError, app_from_env
from usagegate_server.auth import Scope, issue_key

PEPPER = secrets.token_bytes(32)


def env(database_url: str = "postgresql://app@db/usagegate", **overrides: str) -> dict[str, str]:
    return {
        "USAGEGATE_DATABASE_URL": database_url,
        "USAGEGATE_LISTEN_DATABASE_URL": database_url,
        "USAGEGATE_API_KEY_PEPPER": PEPPER.hex(),
        **overrides,
    }


@pytest.mark.parametrize(
    "name",
    ["USAGEGATE_DATABASE_URL", "USAGEGATE_LISTEN_DATABASE_URL", "USAGEGATE_API_KEY_PEPPER"],
)
def test_required_settings_are_enforced(name: str) -> None:
    with pytest.raises(ConfigurationError, match=name):
        app_from_env(env(**{name: ""}))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"USAGEGATE_API_KEY_PEPPER": "not-hex"}, "hex-encoded"),
        ({"USAGEGATE_API_KEY_PEPPER": secrets.token_bytes(16).hex()}, "at least 32 bytes"),
        ({"USAGEGATE_POOL_MAX_SIZE": "many"}, "must be an integer"),
        ({"USAGEGATE_PGBOUNCER": "maybe"}, "must be a boolean"),
    ],
)
def test_invalid_settings_are_rejected(overrides: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        app_from_env(env(**overrides))


def test_serve_reports_configuration_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: the CLI module once imported a missing symbol, breaking every subcommand.
    monkeypatch.delenv("USAGEGATE_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit, match="USAGEGATE_DATABASE_URL is required"):
        cli.main(["serve"])


@pytest.mark.anyio
async def test_an_unmigrated_database_is_named_as_the_cause(cluster: Cluster) -> None:
    # Regression: the pool's topology check failed first, so startup ended in a pool timeout.
    database = create_database(cluster, migrate=False)
    app = app_from_env(env(database.app_dsn))
    with pytest.raises(ConfigurationError, match=r"schema revision is none.*migrate"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.anyio
async def test_lifespan_opens_pool_and_serves_admissions(
    database: Database, tenant: Tenant, pool: Pool
) -> None:
    tenant.node(2 * USD)
    issued = await issue_key(pool, PEPPER, tenant.org_id, frozenset({Scope.READ}))
    app = app_from_env(env(database.app_dsn, USAGEGATE_POOL_MIN_SIZE="1"))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as http:
            response = await http.get(
                "/v1/admissions/00000000-0000-0000-0000-000000000000",
                headers={"Authorization": f"Bearer {issued.token}"},
            )
    assert response.status_code == 404
