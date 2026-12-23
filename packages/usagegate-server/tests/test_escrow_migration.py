import uuid

import psycopg
import pytest
from builders import USD
from conftest import Tenant
from pg_harness import Cluster, Database, create_database
from psycopg.rows import dict_row

from usagegate_server.db.migrate import downgrade, upgrade

# Upgrade and rollback of revision 0002 with real data. A rollback never
# discards financial state: it refuses while any escrow lease, suspension or pause exists.


def fresh_at(cluster: Cluster, revision: str) -> Database:
    database = create_database(cluster, migrate=False)
    upgrade(database.owner_dsn, revision)
    return database


def m3_admit(database: Database, org: uuid.UUID, bound: int, lease: int = 600) -> None:
    """Admission through the M3 (12-argument) function signature of revision 0001."""
    with psycopg.connect(database.app_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT ug_admit(%s, %s, %s, %s, '{}', %s, 'provisional', 'p', 'a', 'm', %s, NULL)",
            (org, uuid.uuid4(), uuid.uuid4(), b"\x00" * 32, bound, lease),
        )


def revision(database: Database) -> str:
    with psycopg.connect(database.owner_dsn) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None
    found: str = row[0]
    return found


def state(database: Database) -> list[dict[str, object]]:
    with psycopg.connect(database.admin_dsn, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT node_id, scope_key, window_id, limit_nano, held_nano, uncertain_nano, "
            "spent_nano FROM usagegate.budget_counters ORDER BY 1, 2, 3"
        ).fetchall()


def test_upgrade_preserves_m3_state_and_defaults_to_direct_admission(cluster: Cluster) -> None:
    database = fresh_at(cluster, "0001")
    tenant = Tenant(database)
    tenant.node(10 * USD)
    for _ in range(3):
        m3_admit(database, tenant.org_id, USD)
    before = state(database)
    upgrade(database.owner_dsn, "0002")
    assert revision(database) == "0002"
    assert state(database) == before
    [counter] = tenant.query("SELECT * FROM budget_counters")
    assert (counter["escrow_on"], counter["escrow_nano"], counter["config_version"]) == (
        False,
        0,
        1,
    )
    assert tenant.audit() == []
    m3_admit(database, tenant.org_id, USD)  # the same call keeps working (holder defaults NULL)
    assert tenant.query("SELECT held_nano FROM budget_counters")[0]["held_nano"] == 4 * USD


def test_downgrade_is_refused_while_escrow_state_exists(cluster: Cluster) -> None:
    database = fresh_at(cluster, "0002")
    tenant = Tenant(database)
    root = tenant.node(10 * USD)
    tenant.configure(root, 10 * USD, escrow=(2 * USD, 0, 60))
    with psycopg.connect(database.app_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT ug_admit(%s, %s, %s, %s, '{}', %s, 'provisional', 'p', 'a', 'm', 60, NULL, "
            "'mig/0')",
            (tenant.org_id, uuid.uuid4(), uuid.uuid4(), b"\x00" * 32, USD),
        )
    before = state(database)
    with pytest.raises(Exception, match="escrow lease records exist"):
        downgrade(database.owner_dsn, "0001")
    assert revision(database) == "0002"
    assert state(database) == before
    assert len(tenant.leases()) == 1
    assert tenant.audit() == []


@pytest.mark.parametrize("setup", ["escrow", "suspended", "paused"])
def test_downgrade_is_refused_while_enforcement_configuration_would_be_lost(
    cluster: Cluster, setup: str
) -> None:
    database = fresh_at(cluster, "0002")
    tenant = Tenant(database)
    root = tenant.node(10 * USD)
    if setup == "escrow":
        tenant.configure(root, 10 * USD, escrow=(2 * USD, 0, 60))
    elif setup == "suspended":
        tenant.configure(root, 10 * USD, suspended=True)
    else:
        with psycopg.connect(database.app_dsn, autocommit=True) as conn:
            conn.execute("SELECT ug_set_admission_paused(%s, true)", (tenant.org_id,))
    with pytest.raises(Exception, match="escrow, suspension or pause"):
        downgrade(database.owner_dsn, "0001")
    assert revision(database) == "0002"


def test_downgrade_without_escrow_state_restores_m3_and_reapplies(cluster: Cluster) -> None:
    database = fresh_at(cluster, "0002")
    tenant = Tenant(database)
    tenant.node(10 * USD)
    m3_admit(database, tenant.org_id, 2 * USD)
    before = state(database)
    downgrade(database.owner_dsn, "0001")
    assert revision(database) == "0001"
    assert state(database) == before
    m3_admit(database, tenant.org_id, USD)  # the restored M3 function
    with psycopg.connect(database.owner_dsn) as conn:
        restored = conn.execute(
            "SELECT pronargs FROM pg_proc WHERE proname = 'ug_admit'"
        ).fetchall()
    assert restored == [(12,)]
    upgrade(database.owner_dsn, "0002")
    assert revision(database) == "0002"
    assert tenant.audit() == []
    assert tenant.query("SELECT held_nano FROM budget_counters")[0]["held_nano"] == 3 * USD
