import asyncio
import json
import secrets
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path

import httpx
import psycopg
import pytest
from builders import USD, admission
from builders import settlement_facts as facts
from conftest import Tenant
from pg_harness import Cluster, Database, create_database

from usagegate_core.admission import new_reservation_id
from usagegate_core.spool import Shipper, Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.api import create_app
from usagegate_server.auth import Authenticator, Scope, issue_key
from usagegate_server.db.poster import audit, process
from usagegate_server.worker import worker


@pytest.fixture(scope="module")
def database(cluster: Cluster) -> Database:
    # The repair log deliberately prevents downgrading this database.
    return create_database(cluster)


@pytest.fixture
async def http(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> AsyncIterator[httpx.AsyncClient]:
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
    app = create_app(store, Authenticator(pool, pepper))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as client:
        yield client


@pytest.mark.anyio
@pytest.mark.invariant("I2", "I3", "L1", "L2", "L3", "M5", "M9", "L5", "R5")
async def test_crash_replay(
    tmp_path: Path, tenant: Tenant, pool: Pool, store: AdmissionStore, http: httpx.AsyncClient
) -> None:
    node = tenant.node(USD)
    child = tenant.node(USD, parent=node)
    rid = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    path = tmp_path / "crash.db"
    script = """
import json,os,sys
from pathlib import Path
from usagegate_core.spool import Spool
from usagegate_core.events import Fact
s=Spool(Path(sys.argv[1]))
a,b,c=[Fact.from_json_dict(f) for f in json.load(sys.stdin)]
s.track(a.reservation_id)
s.append(a)
s.append(b,c)
os._exit(19)
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(path)],
        input=json.dumps([f.to_json_dict() for f in facts(rid)]),
        text=True,
        check=False,
    )
    assert result.returncode == 19
    spool = Spool(path, adopt=True)
    # O6 committed but the client dies before deleting its local rows.
    assert (await http.post("/v1/ingest", content=spool.batch()[1])).status_code == 200
    spool.close()
    spool = Spool(path, adopt=True)
    assert await Shipper(spool, http).once() == 3
    assert spool.batch()[0] == 0
    spool.close()
    assert len(tenant.query("SELECT * FROM event_inbox")) == 3
    assert Tenant(tenant.database).query("SELECT * FROM event_inbox") == []
    # Disconnect with the entire poster transaction still open.
    conn = psycopg.connect(tenant.database.app_dsn)
    conn.execute("SELECT ug_process_batch(%s,10,'settle')", (tenant.org_id,))
    conn.close()
    assert tenant.counter(node)["held_nano"] == USD
    assert not tenant.query("SELECT * FROM journal")
    assert await process(pool, tenant.org_id) == 3
    assert await process(pool, tenant.org_id) == 0
    spent = tenant.counter(node)["spent_nano"]
    assert spent > 0
    assert tenant.counter(child)["spent_nano"] == spent
    assert [row["certain_nano"] for row in tenant.query("SELECT * FROM spend_hourly")] == [
        spent
    ] * 2
    assert await audit(pool, tenant.org_id) == []
    [journal] = tenant.query("SELECT * FROM journal")
    assert journal["evidence_class"] == "E1"
    assert journal["reason"]
    assert tenant.query("SELECT sum(amount_nano) AS total FROM postings") == [{"total": 0}]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        tenant.execute("DELETE FROM postings")
    tenant.execute("UPDATE budget_counters SET spent_nano=0")
    with psycopg.connect(tenant.database.owner_dsn, autocommit=True) as owner:
        owner.execute("SELECT set_config('usagegate.org_id',%s,false)", (str(tenant.org_id),))
        owner.execute("UPDATE spend_hourly SET certain_nano=0")
        assert len(await audit(pool, tenant.org_id)) == 4
        owner.execute("SELECT ug_set_admission_paused(%s,true)", (tenant.org_id,))
        owner.execute("SELECT ug_repair(%s,'incident 7')", (tenant.org_id,))
    assert await audit(pool, tenant.org_id) == []
    assert tenant.counter(node)["spent_nano"] == spent
    assert len(tenant.query("SELECT * FROM repair_log")) == 1


@pytest.mark.anyio
@pytest.mark.invariant("R3", "R6", "I2")
async def test_orphan_and_validation(tenant: Tenant, pool: Pool, http: httpx.AsyncClient) -> None:
    node = tenant.node(USD)
    batch = [f.to_json_dict() for f in facts(new_reservation_id())]
    assert (
        await http.post("/v1/ingest", json=batch, headers={"Authorization": ""})
    ).status_code == 401
    assert (await http.post("/v1/ingest", json=[{}])).status_code == 422
    assert (await http.post("/v1/ingest", json=batch[1:])).status_code == 409
    assert (await http.post("/v1/ingest", json=batch)).status_code == 200
    batch[-1]["attempts"] = 2
    assert (await http.post("/v1/ingest", json=batch)).status_code == 409
    await worker(pool, 10, once=True)
    assert tenant.counter(node)["spent_nano"] > 0
    assert "orphan" in tenant.query("SELECT flags FROM reservations")[0]["flags"]
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.anyio
@pytest.mark.invariant("R4", "M6")
async def test_adoption_proof(
    tenant: Tenant, pool: Pool, store: AdmissionStore, http: httpx.AsyncClient, tmp_path: Path
) -> None:
    node = tenant.node(USD)
    rid = new_reservation_id()
    path = tmp_path / "owner.db"
    spool = Spool(path)
    spool.track(rid)
    await store.admit(tenant.org_id, admission(USD, reservation_id=rid))
    with pytest.raises(BlockingIOError):
        Spool(path, adopt=True)
    spool.close()
    spool = Spool(path, adopt=True)
    with pytest.raises(RuntimeError):
        spool.append(*facts(rid))
    await Shipper(spool, http).once()
    spool.close()
    await process(pool, tenant.org_id)
    assert tenant.counter(node)["unallocated"] == USD
    assert tenant.query("SELECT state FROM reservations") == [{"state": "RELEASED"}]


@pytest.mark.anyio
@pytest.mark.invariant("R4", "R8", "R9")
async def test_unknown_price_and_invalid_release(
    tenant: Tenant, store: AdmissionStore, pool: Pool, http: httpx.AsyncClient
) -> None:
    node = tenant.node(2 * USD)
    rid = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    other = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    batch = [f.to_json_dict() for f in facts(rid)]
    batch[1]["usage"].update(model="missing-price", model_requested="missing-price")
    batch.append(replace(facts(other)[-1], local_seq=4, attempts=0).to_json_dict())
    assert (await http.post("/v1/ingest", json=batch)).status_code == 200
    await process(pool, tenant.org_id)
    assert tenant.counter(node)["uncertain_nano"] == USD
    assert tenant.counter(node)["held_nano"] == USD
    assert not tenant.query("SELECT * FROM postings")
    assert tenant.query("SELECT reservation_id FROM unpriced_suspense") == [{"reservation_id": rid}]
    assert {r["kind"] for r in tenant.query("SELECT kind FROM alert_outbox")} == {
        "unpriced_usage",
        "quarantine",
    }
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.anyio
@pytest.mark.parametrize("checkpoint", ["O5", "O6", "O7"])
async def test_spool_loss(
    checkpoint: str,
    tmp_path: Path,
    tenant: Tenant,
    store: AdmissionStore,
    pool: Pool,
    http: httpx.AsyncClient,
) -> None:
    node = tenant.node(USD)
    rid = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    path = tmp_path / "lost.db"
    spool = Spool(path)
    spool.append(*facts(rid))
    if checkpoint != "O5":
        await Shipper(spool, http).once()
    if checkpoint == "O7":
        await process(pool, tenant.org_id)
    spool.close()
    path.unlink()
    if checkpoint == "O5":
        tenant.execute("UPDATE reservations SET deadline=ug_now()-interval '1 minute'")
    await process(pool, tenant.org_id)
    if checkpoint == "O5":
        assert tenant.counter(node)["uncertain_nano"] == USD
        assert not tenant.query("SELECT * FROM postings")
    else:
        assert tenant.counter(node)["spent_nano"] > 0
        assert len(tenant.query("SELECT * FROM journal")) == 1
    assert await audit(pool, tenant.org_id) == []


def test_corrupt_spool_and_capacity(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    spool = Spool(path, limit=1)
    with pytest.raises(OSError, match="full"):
        spool.append(facts(new_reservation_id())[0])
    assert spool.batch()[0] == 0
    spool.limit = 1 << 30
    spool.append(*facts(new_reservation_id()))
    with spool.db:
        spool.db.execute("DELETE FROM queue WHERE seq=2")
    spool.close()
    with pytest.raises(OSError, match="gap"):
        Spool(path, adopt=True)


@pytest.mark.anyio
async def test_shipper_retries(tmp_path: Path) -> None:
    path = tmp_path / "backoff.db"
    spool = Spool(path)
    spool.append(*facts(new_reservation_id()))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.content)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "1"})
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"instance_id": spool.instance, "local_seq": 3})

    async with httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        shipper = Shipper(spool, client)
        with pytest.raises(OSError, match="429"):
            await shipper.once()
        assert shipper.retry_after == 1
        assert spool.batch()[0] == 3
        task = asyncio.create_task(shipper.run())
        try:
            async with asyncio.timeout(5):
                while spool.batch()[0]:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert len(calls) == 3
    spool.close()


@pytest.mark.anyio
@pytest.mark.parametrize("wake", [Shipper.hurry, Shipper.server_answered])
async def test_shipper_ends_a_long_backoff_early(
    tmp_path: Path, wake: Callable[[Shipper], None]
) -> None:
    """After a long outage the backlog is not left waiting for up to a minute."""
    spool = Spool(tmp_path / "early.db")
    spool.append(*facts(new_reservation_id()))
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"instance_id": spool.instance, "local_seq": 3})

    async with httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        shipper = Shipper(spool, client)
        shipper.EARLY_RETRY_MS = 0  # type: ignore[misc]
        shipper._delay_ms = 3_600_000  # as after many failures; far beyond the test's timeout
        task = asyncio.create_task(shipper.run())
        try:
            async with asyncio.timeout(5):
                while not shipper.failing:
                    await asyncio.sleep(0)
                wake(shipper)
                while spool.batch()[0]:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert calls == 2
    spool.close()


@pytest.mark.anyio
async def test_an_answer_does_not_shorten_a_fresh_failure(tmp_path: Path) -> None:
    """Admissions can work while ingestion fails: answers must not cause a retry storm."""
    spool = Spool(tmp_path / "storm.db")
    async with httpx.AsyncClient(base_url="https://example.invalid") as client:
        shipper = Shipper(spool, client)
        shipper.failing = True
        shipper._tried_ns = time.monotonic_ns()
        shipper.server_answered()
        assert not shipper._woken.is_set()
        shipper._tried_ns -= Shipper.EARLY_RETRY_MS * 1_000_000
        shipper.server_answered()
        assert shipper._woken.is_set()
    spool.close()


@pytest.mark.anyio
@pytest.mark.invariant("L2", "R4", "R6")
async def test_poison_isolation_and_balance_constraint(
    tenant: Tenant, store: AdmissionStore, pool: Pool, http: httpx.AsyncClient
) -> None:
    tenant.node(2 * USD)
    first = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    second = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    # Simulate a damaged legacy row that predates HTTP validation.
    tenant.execute(
        """INSERT INTO event_inbox(org_id,event_id,instance_id,received_at,local_seq,
        sequence,reservation_id,kind,attempt_no,payload,payload_hash)
        VALUES(%s,gen_random_uuid(),'old',ug_now()-interval '1 hour',1,1,%s,
        'attempt_intent',1,'{"intent_id":"bad"}',%s)""",
        tenant.org_id,
        first,
        bytes(32),
    )
    response = await http.post("/v1/ingest", json=[f.to_json_dict() for f in facts(second)])
    assert response.status_code == 200
    await process(pool, tenant.org_id)
    await process(pool, tenant.org_id)
    assert tenant.query("SELECT state FROM reservations WHERE reservation_id=%s", first) == [
        {"state": "HELD"}
    ]
    assert tenant.query("SELECT state FROM reservations WHERE reservation_id=%s", second) == [
        {"state": "SETTLED_EXACT"}
    ]
    assert len(tenant.query("SELECT * FROM event_inbox WHERE quarantined_reason IS NOT NULL")) == 1
    with psycopg.connect(tenant.database.owner_dsn) as conn:
        conn.execute("SELECT set_config('usagegate.org_id',%s,true)", (str(tenant.org_id),))
        conn.execute("""INSERT INTO postings(org_id,journal_id,leg,account_id,amount_nano)
                SELECT org_id,journal_id,3,account_id,1 FROM postings LIMIT 1""")
        with pytest.raises(psycopg.DatabaseError, match="not balanced"):
            conn.commit()
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.anyio
@pytest.mark.invariant("I2", "I3", "R6")
async def test_concurrent_replay_and_scope(
    tenant: Tenant, store: AdmissionStore, pool: Pool
) -> None:
    root = tenant.node(5 * USD)
    team = tenant.node(3 * USD, parent=root, selector={"team": "one"})
    outside = (await store.admit(tenant.org_id, admission(USD))).reservation_id
    rid = (await store.admit(tenant.org_id, admission(USD, tags={"team": "one"}))).reservation_id
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}), subtree=team)
    app = create_app(store, Authenticator(pool, pepper))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as client:
        rejected = await client.post("/v1/ingest", json=[facts(outside)[0].to_json_dict()])
        assert rejected.status_code == 403
        assert not tenant.query("SELECT * FROM spool_instances")
        batch = [f.to_json_dict() for f in facts(rid)]
        replies = await asyncio.gather(*(client.post("/v1/ingest", json=batch) for _ in range(4)))
        assert all(response.status_code == 200 for response in replies)
        assert len(tenant.query("SELECT * FROM event_inbox")) == 3
        # Deliver one fact at a time to exercise independent posting transactions.
        for _ in range(3):
            await process(pool, tenant.org_id, 1)
        spent = tenant.counter(root)["spent_nano"]
        assert spent > 0
        conflict = batch[1]
        conflict.update(event_id=str(new_reservation_id()), local_seq=4, sequence=4)
        conflict["usage"]["occurred_at"] = "2026-12-20T00:00:01+00:00"
        assert (await client.post("/v1/ingest", json=[conflict])).status_code == 200
        await process(pool, tenant.org_id)
    assert tenant.counter(root)["spent_nano"] == spent
    assert len(tenant.query("SELECT * FROM journal")) == 1
    assert tenant.query("SELECT quarantined_reason AS why FROM event_inbox WHERE local_seq=4") == [
        {"why": "conflicting_settlement"}
    ]
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.anyio
async def test_discover_backlogs_while_another_owner_is_live(
    tmp_path: Path, http: httpx.AsyncClient
) -> None:
    live = Spool.create(tmp_path)
    old = Spool.create(tmp_path)
    old.append(*facts(new_reservation_id()))
    old.close()
    [recovered] = list(Spool.adopt_available(tmp_path))
    assert recovered.instance == old.instance
    async with asyncio.timeout(10):
        await Shipper(recovered, http).run()
    recovered.close()
    assert not list(Spool.adopt_available(tmp_path))
    live.close()


def test_adopted_and_drained_spools_are_retired(tmp_path: Path) -> None:
    """Regression (M6/B5): drained spools were never deleted, so every crash or restart left
    a file behind and each adoption rescanned all of them."""
    spool = Spool.create(tmp_path)
    rid = new_reservation_id()
    spool.track(rid)  # admitted, never dispatched: an open obligation
    assert not spool.retire()  # own spool with an open call is kept
    spool.close()

    adopted = list(Spool.adopt_available(tmp_path))  # successor process
    assert len(adopted) == 1
    (only,) = adopted
    end, _ = only.batch()
    assert end > 0  # the release fact for the waiting reservation
    assert not only.retire()  # unacknowledged facts keep the file
    only.acknowledge(end)
    assert only.retire()
    assert list(tmp_path.iterdir()) == []

    empty = Spool.create(tmp_path)
    path = empty.path
    assert empty.retire()  # nothing recorded, nothing open
    assert list(tmp_path.iterdir()) == []

    # An adopter that listed the file just before it was retired neither fails loudly nor
    # leaves a recreated lock file behind.
    with pytest.raises(FileNotFoundError):
        Spool(path, adopt=True)
    assert list(tmp_path.iterdir()) == []


def test_spool_requests_full_fsync(tmp_path: Path) -> None:
    """FAILURE_SEMANTICS §1/S6: on Apple platforms plain fsync() does not reach stable storage;
    the spool must ask SQLite for F_FULLFSYNC (a no-op elsewhere)."""
    spool = Spool.create(tmp_path)
    try:
        assert spool.db.execute("PRAGMA fullfsync").fetchone() == (1,)
        assert spool.db.execute("PRAGMA checkpoint_fullfsync").fetchone() == (1,)
        assert spool.db.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL
    finally:
        spool.close()


async def _finished_calls(store: AdmissionStore, pool: Pool, tenant: Tenant, calls: int) -> None:
    tenant.node(USD * 100)
    pepper = secrets.token_bytes(32)
    key = await issue_key(pool, pepper, tenant.org_id, frozenset({Scope.INGEST}))
    limit = asyncio.Semaphore(4)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store, Authenticator(pool, pepper))),
        base_url="http://api",
        headers={"Authorization": f"Bearer {key.token}"},
    ) as client:

        async def call() -> None:
            async with limit:
                rid = (await store.admit(tenant.org_id, admission(1_000_000))).reservation_id
                batch = [f.to_json_dict() for f in facts(rid, instance=rid.hex)]
                assert (await client.post("/v1/ingest", json=batch)).status_code == 200

        await asyncio.gather(*(call() for _ in range(calls)))


@pytest.mark.anyio
async def test_a_new_organization_is_posted_without_searching_all_its_rows(
    database: Database, pool: Pool, store: AdmissionStore
) -> None:
    """The statistics know the older organizations but not this one. If the plans depended on
    that, its first burst would cost n^2 row reads and end in statement timeouts (0022)."""
    for _ in range(4):
        older = Tenant(database)
        await _finished_calls(store, pool, older, 20)
        while await process(pool, older.org_id):
            pass
    with psycopg.connect(database.admin_dsn, autocommit=True) as conn:
        conn.execute("ANALYZE")

    tenant = Tenant(database)
    await _finished_calls(store, pool, tenant, 400)
    async with pool.connection() as session:  # one session, as in the worker
        for _ in range(6):
            async with session.transaction():
                posted = await session.execute(
                    "SELECT ug_post_pending(%s,200) AS n", (tenant.org_id,)
                )
                assert await posted.fetchone() == {"n": 200}
                await session.execute("SET CONSTRAINTS ALL IMMEDIATE")  # checks made at commit
                counters = await session.execute(
                    "SELECT sum(idx_tup_fetch)::bigint AS n FROM pg_stat_xact_user_tables"
                )
                reads = await counters.fetchone()
    assert reads is not None
    assert reads["n"] < 1200 * 40, "about 20 row reads per fact, whatever the tenant's size"
