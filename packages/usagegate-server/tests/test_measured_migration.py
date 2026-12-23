import json
import secrets
import uuid

import psycopg
import pytest
from builders import USD, admission, settlement_facts
from conftest import Tenant
from offline import principal
from pg_harness import Cluster, Database, create_database
from psycopg.types.json import Jsonb

from usagegate_core.admission import MeasuredRequest, new_reservation_id
from usagegate_core.bounds import measure_request
from usagegate_core.events import Fact
from usagegate_core.pricing import builtin_catalog_for
from usagegate_core.pricing.engine import CatalogStack
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.inbox import _INSERT
from usagegate_server.db.migrate import downgrade, upgrade
from usagegate_server.db.pool import PoolSettings, create_pool
from usagegate_server.db.poster import process
from usagegate_server.ingest import ingest, prepare

# Revision 0025 on a database in use: what older SDKs reserved and reported before the upgrade is
# settled after it, and a rollback never forgets what a bound was computed from.

pytestmark = pytest.mark.anyio
BOUND = 2_000_000
CHARGE = 1000 * 300
"""1000 input tokens of gemini-2.5-flash at $0.30 per million."""


@pytest.fixture
def before(cluster: Cluster) -> Database:
    database = create_database(cluster, migrate=False)
    upgrade(database.owner_dsn, "0024")
    return database


def connect(database: Database) -> Pool:
    return create_pool(PoolSettings(conninfo=database.app_dsn, min_size=1, max_size=2))


async def ship(pool: Pool, tenant: Tenant, facts: tuple[Fact, ...]) -> None:
    body = json.dumps([fact.to_json_dict() for fact in facts]).encode()
    await ingest(pool, principal(tenant), body)


def reserve(tenant: Tenant, database: Database) -> uuid.UUID:
    """An admission as the server of revision 0024 makes it."""
    rid = new_reservation_id()
    with psycopg.connect(database.app_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT ug_admit(%s, %s, %s, %s, '{}', %s, 'provisional', 'google', "
            "'generate_content', 'gemini-2.5-flash', 600, NULL)",
            (tenant.org_id, rid, uuid.uuid4(), secrets.token_bytes(32), BOUND),
        )
    return rid


async def test_calls_of_older_sdks_settle_after_the_upgrade(before: Database) -> None:
    tenant = Tenant(before)
    root = tenant.node(10 * USD)
    reported, active = reserve(tenant, before), reserve(tenant, before)
    facts = list(settlement_facts(reported, instance="older"))
    rows = prepare(facts, {"google": CatalogStack(builtin_catalog_for("google"))})
    with psycopg.connect(before.app_dsn, autocommit=True) as conn:  # stored, but not applied yet
        conn.execute("SELECT set_config('usagegate.org_id', %s, false)", (str(tenant.org_id),))
        conn.execute(_INSERT, (tenant.org_id, "older", Jsonb(rows), tenant.org_id))
    assert tenant.query("SELECT DISTINCT posted_at FROM event_inbox") == [{"posted_at": None}]
    assert tenant.counter(root)["held_nano"] == 2 * BOUND

    upgrade(before.owner_dsn)
    assert tenant.counter(root)["held_nano"] == 2 * BOUND
    assert tenant.audit() == []

    async with connect(before) as pool:
        # The older SDK goes on: it ends its open call, and reserves with a bound of its own.
        await ship(pool, tenant, settlement_facts(active, instance="other"))
        later = await AdmissionStore(pool).admit(tenant.org_id, admission(BOUND))
        assert later.decision == "admitted"
        while await process(pool, tenant.org_id):
            pass
    counter = tenant.counter(root)
    assert (counter["spent_nano"], counter["held_nano"], counter["uncertain_nano"]) == (
        2 * CHARGE,
        BOUND,
        0,
    )
    assert tenant.query("SELECT count(*) AS n FROM reservations WHERE bound_basis IS NOT NULL") == [
        {"n": 0}
    ]
    assert tenant.audit() == []


async def test_rollback_keeps_older_reservations(before: Database) -> None:
    tenant = Tenant(before)
    root = tenant.node(10 * USD)
    reserve(tenant, before)
    upgrade(before.owner_dsn)
    downgrade(before.owner_dsn, "0024")
    reserve(tenant, before)  # the restored functions work
    assert tenant.counter(root)["held_nano"] == 2 * BOUND
    assert tenant.audit() == []


async def test_rollback_is_refused_once_a_bound_was_computed_here(before: Database) -> None:
    upgrade(before.owner_dsn)
    tenant = Tenant(before)
    root = tenant.node(10 * USD)
    request = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 64,
    }
    async with connect(before) as pool:
        result = await AdmissionStore(pool).admit_measured(
            tenant.org_id,
            MeasuredRequest(
                reservation_id=new_reservation_id(),
                logical_call_id=uuid.uuid4(),
                tags={},
                measurements=(measure_request("openai", "chat.completions", request),),
                require_verified=False,
                lease_seconds=60,
            ),
        )
    held = tenant.counter(root)["held_nano"]
    assert held > 0, result
    with pytest.raises(Exception, match="cannot downgrade: bounds were computed"):
        downgrade(before.owner_dsn, "0024")
    assert tenant.counter(root)["held_nano"] == held
    assert tenant.query("SELECT count(*) AS n FROM reservations WHERE bound_basis IS NOT NULL") == [
        {"n": 1}
    ]
