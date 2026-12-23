import uuid

import psycopg
import pytest
from builders import USD, admission
from conftest import Tenant
from pg_harness import Cluster, Database, create_database
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.migrate import downgrade, upgrade


@pytest.fixture(scope="module")
def database(cluster: Cluster) -> Database:
    # The rollback test commits each successful downgrade before a later one refuses.
    return create_database(cluster)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["direct", "escrow", "late", "writeoff"])
@pytest.mark.invariant("R9", "R6", "R3")
async def test_post_batch(tenant: Tenant, pool: Pool, mode: str) -> None:
    node = tenant.node(100 * USD)
    if mode == "escrow":
        tenant.configure(node, 100 * USD, escrow=(10 * USD, 0, 60))
    store = AdmissionStore(pool, escrow_holder="worker", escrow_slots=1)
    rid = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    if mode in ("late", "writeoff"):
        tenant.execute("UPDATE reservations SET deadline = ug_now() - interval '1 day'")
        tenant.query("SELECT ug_sweep(%s,10)", tenant.org_id)
        tenant.execute("UPDATE reservations SET uncertain_at = ug_now() - interval '4 days'")
        tenant.query("SELECT ug_process_batch(%s,10,'provisional')", tenant.org_id)
        assert tenant.counter(node)["provisional_nano"] == USD
        if mode == "writeoff":
            with psycopg.connect(tenant.database.owner_dsn) as conn:
                conn.execute(
                    "SELECT ug_resolve_reservation(%s,%s,'operator_writeoff','case 42')",
                    (tenant.org_id, rid),
                )
            assert tenant.counter(node)["spent_nano"] == 0
    for seq, kind, payload in [
        (1, "attempt_finished", {"intent_id": str(uuid.uuid4()), "outcome": "exact"}),
        (2, "reservation_settled", {"attempts": 1}),
    ]:
        tenant.execute(
            """INSERT INTO event_inbox (org_id,event_id,received_at,instance_id,local_seq,
            sequence,reservation_id,kind,attempt_no,payload,payload_hash,priced)
            VALUES (%s,gen_random_uuid(),ug_now(),'test',%s,%s,%s,%s,1,%s,%s,%s)""",
            tenant.org_id,
            seq,
            seq,
            rid,
            kind,
            Jsonb(payload),
            bytes(32),
            Jsonb({"status": "priced", "settled_nano": 42, "record": {"exact_total": "42"}}),
        )
    for count in (2, 0):
        assert tenant.query("SELECT ug_process_batch(%s,10,'settle') AS n", tenant.org_id) == [
            {"n": count}
        ]
    assert tenant.audit() == []
    if mode == "escrow":
        assert tenant.counter(node)["spent_nano"] == 0
        tenant.query("SELECT ug_compact(%s,10)", tenant.org_id)
    assert tenant.counter(node)["spent_nano"] == 42
    assert tenant.query(
        "SELECT amount_nano FROM postings WHERE attempt_no IS NOT NULL ORDER BY 1"
    ) == [{"amount_nano": -42}, {"amount_nano": 42}]
    assert tenant.audit() == []
    assert tenant.query("SELECT certain_nano, provisional_nano FROM spend_hourly") == [
        {"certain_nano": 42, "provisional_nano": 0}
    ]
    if mode == "direct":
        with pytest.raises(DBAPIError, match="cannot downgrade: event_inbox"):
            downgrade(tenant.database.owner_dsn, "0002")
        assert tenant.counter(node)["spent_nano"] == 42


def test_upgrade_preserves_uncertain_exposure(cluster: Cluster) -> None:
    db = create_database(cluster, migrate=False)
    upgrade(db.owner_dsn, "0002")
    tenant = Tenant(db)
    node = tenant.node(USD)
    tenant.query(
        "SELECT ug_admit(%s, %s, %s, %s, '{}', %s, 'provisional', 'p', 'a', 'm', 60, NULL)",
        tenant.org_id,
        uuid.uuid4(),
        uuid.uuid4(),
        bytes(32),
        USD,
    )
    tenant.execute("UPDATE reservations SET deadline = ug_now() - interval '1 day'")
    tenant.query("SELECT ug_sweep(%s,10)", tenant.org_id)
    assert tenant.counter(node)["uncertain_nano"] == USD
    upgrade(db.owner_dsn)
    assert tenant.query(
        "SELECT uncertain_nano, uncertain_at IS NOT NULL AS started FROM reservations"
    ) == [{"uncertain_nano": USD, "started": True}]
    assert tenant.audit() == []
    downgrade(db.owner_dsn, "0002")
    assert tenant.counter(node)["uncertain_nano"] == USD
    upgrade(db.owner_dsn)
    assert tenant.audit() == []


@pytest.mark.anyio
async def test_partial_batch_then_late_overdraft(tenant: Tenant, store: AdmissionStore) -> None:
    node = tenant.node(2 * USD)
    attempts = [
        ((await store.admit(tenant.org_id, admission(USD))).reservation_id, uuid.uuid4())
        for _ in range(2)
    ]
    for seq, outcome, amount in [(1, "lower_bound", 20), (3, "exact", USD + 5)]:
        for index, (rid, intent) in enumerate(attempts):
            tenant.execute(
                """INSERT INTO event_inbox (org_id,event_id,received_at,instance_id,local_seq,
                sequence,reservation_id,kind,attempt_no,payload,payload_hash,priced)
                VALUES (%s,gen_random_uuid(),ug_now(),'batch',%s,%s,%s,'attempt_finished',
                        1,%s,%s,%s)""",
                tenant.org_id,
                index * 3 + seq,
                seq,
                rid,
                Jsonb({"intent_id": str(intent), "outcome": outcome}),
                bytes(32),
                Jsonb({"status": "priced", "settled_nano": amount, "record": {}}),
            )
            if seq == 1:
                tenant.execute(
                    """INSERT INTO event_inbox (org_id,event_id,received_at,instance_id,local_seq,
                    sequence,reservation_id,kind,payload,payload_hash)
                    VALUES (%s,gen_random_uuid(),ug_now(),'batch',%s,2,%s,'reservation_settled',
                            '{"attempts":1}',%s)""",
                    tenant.org_id,
                    index * 3 + 2,
                    rid,
                    bytes(32),
                )
        tenant.query("SELECT ug_process_batch(%s,10,'settle')", tenant.org_id)
        counter = tenant.counter(node)
        assert counter["spent_nano"] == 2 * amount
        assert counter["uncertain_nano"] == 2 * max(USD - amount, 0)
        assert tenant.audit() == []
    assert (
        tenant.query("SELECT state, overdraft_nano FROM reservations")
        == [{"state": "SETTLED_EXACT", "overdraft_nano": 5}] * 2
    )
    assert tenant.query("SELECT sum(amount_nano) AS total FROM postings") == [{"total": 0}]
