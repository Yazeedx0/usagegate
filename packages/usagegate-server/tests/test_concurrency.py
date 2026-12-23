import asyncio
import random
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from builders import USD, admission, topup, with_retries
from conftest import Tenant, set_clock
from pg_harness import Database
from testing.linearizability.admission import AdmissionOperation, is_linearizable

from usagegate_core.admission import AdmissionRequest, AdmissionResult, Decision
from usagegate_server.admission import AdmissionStore
from usagegate_server.db.errors import IdempotencyConflictError

pytestmark = pytest.mark.anyio


def deadlocks(database: Database) -> int:
    with psycopg.connect(database.admin_dsn) as conn:
        row = conn.execute(
            "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
        ).fetchone()
    assert row is not None
    return int(row[0])


async def run_together(
    store: AdmissionStore, org: uuid.UUID, requests: list[AdmissionRequest], stats: Counter[str]
) -> list[AdmissionResult]:
    gate = asyncio.Event()

    async def one(request: AdmissionRequest) -> AdmissionResult:
        await gate.wait()  # synchronization barrier: every task starts at the same moment
        return await with_retries(lambda: store.admit(org, request), stats)

    tasks = [asyncio.create_task(one(r)) for r in requests]
    await asyncio.sleep(0)
    gate.set()
    return await asyncio.gather(*tasks)


async def test_thousand_concurrent_one_dollar_requests_against_ten_dollars(
    tenant: Tenant, store: AdmissionStore, database: Database
) -> None:
    root = tenant.node(10 * USD)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    results = await run_together(
        store, tenant.org_id, [admission(USD) for _ in range(1_000)], stats
    )
    decisions = Counter(r.decision for r in results)
    assert decisions == {Decision.ADMITTED: 10, Decision.DENIED: 990}
    # Persisted state, not just responses: exactly $10 held, no overspend, every row durable.
    counter = tenant.counters()[root]
    assert counter["held_nano"] == 10 * USD
    states = Counter(r["state"] for r in tenant.query("SELECT state FROM reservations"))
    assert states == {"HELD": 10, "DENIED": 990}
    held = tenant.query("SELECT sum(hold_nano) AS s FROM reservations WHERE state = 'HELD'")
    assert held[0]["s"] == 10 * USD
    assert tenant.query("SELECT count(*) AS n FROM reservation_transitions")[0]["n"] == 1_000
    assert deadlocks(database) == before
    print(f"contention retries: {stats['contention_retries']}")  # noqa: T201


@pytest.mark.invariant("I1")
async def test_concurrent_duplicates_hold_once(tenant: Tenant, store: AdmissionStore) -> None:
    root = tenant.node(10 * USD)
    request = admission(3 * USD)
    results = await run_together(store, tenant.org_id, [request] * 50, Counter())
    assert {r.decision for r in results} == {Decision.ADMITTED}
    assert sum(not r.replay for r in results) == 1
    assert tenant.counters()[root]["held_nano"] == 3 * USD
    assert len(tenant.query("SELECT 1 FROM reservations")) == 1


@pytest.mark.invariant("I1")
async def test_concurrent_conflicting_parameters_admit_exactly_one_version(
    tenant: Tenant, store: AdmissionStore
) -> None:
    root = tenant.node(100 * USD)
    rid = admission(1).reservation_id
    variants = [admission(USD, reservation_id=rid), admission(2 * USD, reservation_id=rid)]
    gate = asyncio.Event()
    outcomes: list[object] = []

    async def one(request: AdmissionRequest) -> None:
        await gate.wait()
        try:
            outcomes.append(await store.admit(tenant.org_id, request))
        except IdempotencyConflictError as error:
            outcomes.append(error)

    tasks = [asyncio.create_task(one(variants[i % 2])) for i in range(40)]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    stored = tenant.query("SELECT bound_nano FROM reservations")
    assert len(stored) == 1
    winner = stored[0]["bound_nano"]
    assert tenant.counters()[root]["held_nano"] == winner
    for outcome in outcomes:
        if isinstance(outcome, AdmissionResult):
            assert outcome.hold_nano == winner  # same fingerprint as the winner
    assert sum(isinstance(o, IdempotencyConflictError) for o in outcomes) == 20


async def test_short_history_is_linearizable(tenant: Tenant, store: AdmissionStore) -> None:
    tenant.node(4 * USD)
    requests = [admission(USD) for _ in range(12)]
    gate = asyncio.Event()
    history: list[AdmissionOperation] = []

    async def one(request: AdmissionRequest) -> None:
        await gate.wait()
        invoked = time.monotonic_ns()
        result = await with_retries(lambda: store.admit(tenant.org_id, request), Counter())
        history.append(
            AdmissionOperation(
                invoked_ns=invoked,
                completed_ns=time.monotonic_ns(),
                bound_nano=USD,
                admitted=result.decision is Decision.ADMITTED,
            )
        )

    tasks = [asyncio.create_task(one(request)) for request in requests]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert is_linearizable(history, 4 * USD)


async def test_many_independent_orgs(database: Database, store: AdmissionStore) -> None:
    tenants = [Tenant(database) for _ in range(40)]
    roots = [t.node((i % 7 + 1) * USD) for i, t in enumerate(tenants)]
    gate = asyncio.Event()
    stats: Counter[str] = Counter()

    async def one(tenant: Tenant) -> AdmissionResult:
        await gate.wait()
        return await with_retries(lambda: store.admit(tenant.org_id, admission(USD)), stats)

    tasks = [asyncio.create_task(one(t)) for t in tenants for _ in range(12)]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    for i, (tenant, root) in enumerate(zip(tenants, roots, strict=True)):
        capacity = i % 7 + 1
        assert tenant.counters()[root]["held_nano"] == capacity * USD
        held = tenant.query("SELECT count(*) AS n FROM reservations WHERE state = 'HELD'")
        assert held[0]["n"] == capacity


async def test_single_hot_org_with_many_users(tenant: Tenant, store: AdmissionStore) -> None:
    root = tenant.node(150 * USD)
    tenant.node(2 * USD, parent=root, selector={"user": "*"})
    users = [f"user-{i}" for i in range(100)]
    requests = [admission(USD, tags={"user": u}) for u in users for _ in range(3)]
    random.Random(7).shuffle(requests)  # noqa: S311 - deterministic test shuffle
    results = await run_together(store, tenant.org_id, requests, Counter())
    admitted = Counter(
        r.tags["user"]
        for r, res in zip(requests, results, strict=True)
        if res.decision is Decision.ADMITTED
    )
    assert sum(admitted.values()) == 150  # root binds first ...
    assert max(admitted.values()) <= 2  # ... and no user exceeds its own limit
    per_user = tenant.query(
        "SELECT scope_key, held_nano FROM budget_counters WHERE scope_key <> ''"
    )
    assert all(row["held_nano"] <= 2 * USD for row in per_user)
    assert tenant.counters()[root]["held_nano"] == 150 * USD


async def test_shared_parent_across_concurrent_children(
    tenant: Tenant, store: AdmissionStore, database: Database
) -> None:
    root = tenant.node(10 * USD)
    a = tenant.node(8 * USD, parent=root, selector={"team": "a"})
    b = tenant.node(8 * USD, parent=root, selector={"team": "b"})
    requests = [admission(USD, tags={"team": t}) for t in "ab" * 20]
    before = deadlocks(database)
    results = await run_together(store, tenant.org_id, requests, Counter())
    assert sum(r.decision is Decision.ADMITTED for r in results) == 10
    counters = tenant.counters()
    assert counters[root]["held_nano"] == 10 * USD
    assert counters[a]["held_nano"] + counters[b]["held_nano"] == 10 * USD
    assert counters[a]["held_nano"] <= 8 * USD
    assert counters[b]["held_nano"] <= 8 * USD
    assert deadlocks(database) == before


async def test_concurrent_window_creation_and_rollover(
    tenant: Tenant, store: AdmissionStore
) -> None:
    root = tenant.node(5 * USD, window="day", tz="UTC")
    day = datetime(2027, 5, 1, 23, 59, 59, tzinfo=UTC)
    try:
        set_clock(tenant.database, day)
        first = await run_together(
            store, tenant.org_id, [admission(USD) for _ in range(20)], Counter()
        )
        set_clock(tenant.database, day + timedelta(seconds=2))
        second = await run_together(
            store, tenant.org_id, [admission(USD) for _ in range(20)], Counter()
        )
    finally:
        set_clock(tenant.database, None)
    assert sum(r.decision is Decision.ADMITTED for r in first) == 5
    assert sum(r.decision is Decision.ADMITTED for r in second) == 5
    rows = tenant.query(
        "SELECT window_id, held_nano FROM budget_counters WHERE node_id = %s ORDER BY 1", root
    )
    assert [(r["window_id"], r["held_nano"]) for r in rows] == [
        ("day:2027-05-01", 5 * USD),
        ("day:2027-05-02", 5 * USD),
    ]


async def test_mixed_admits_top_ups_and_sweeps_never_deadlock(
    tenant: Tenant, store: AdmissionStore, database: Database
) -> None:
    root = tenant.node(1_000 * USD)
    teams = [tenant.node(400 * USD, parent=root, selector={"team": t}) for t in "abcd"]
    start = datetime(2027, 6, 1, tzinfo=UTC)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    rng = random.Random(11)  # noqa: S311 - deterministic workload, not a secret
    try:
        set_clock(tenant.database, start)
        seeds = [
            await store.admit(tenant.org_id, admission(USD, tags={"team": t}, lease_seconds=1))
            for t in "abcd" * 5
        ]
        set_clock(tenant.database, start + timedelta(seconds=1))
        gate = asyncio.Event()

        async def worker(_i: int) -> None:
            await gate.wait()
            for _ in range(25):
                choice = rng.random()
                if choice < 0.6:
                    tags = {"team": rng.choice("abcd")}
                    await with_retries(
                        lambda tags=tags: store.admit(  # type: ignore[misc]
                            tenant.org_id, admission(USD, tags=tags, lease_seconds=600)
                        ),
                        stats,
                    )
                elif choice < 0.9:
                    target = rng.choice(seeds).reservation_id
                    request = topup(target, USD)
                    try:
                        await with_retries(lambda r=request: store.top_up(tenant.org_id, r), stats)  # type: ignore[misc]
                    except Exception as error:  # noqa: BLE001 - swept holds reject top-ups
                        stats[type(error).__name__] += 1
                else:
                    await with_retries(lambda: store.sweep(tenant.org_id, 10), stats)

        tasks = [asyncio.create_task(worker(i)) for i in range(30)]
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(*tasks)
    finally:
        set_clock(tenant.database, None)
    assert deadlocks(database) == before
    # Conservation: every counter equals the sum of its reservations' holds per state.
    audit = tenant.query(
        """
        SELECT bc.node_id,
               bc.held_nano = coalesce(
                   sum(r.hold_nano) FILTER (WHERE r.state = 'HELD'), 0) AS held_ok,
               bc.uncertain_nano = coalesce(
                   sum(r.hold_nano) FILTER (WHERE r.state = 'UNCERTAIN'), 0) AS uncertain_ok
        FROM budget_counters bc
        LEFT JOIN reservations r ON r.chain @> jsonb_build_array(jsonb_build_object(
            'node_id', bc.node_id, 'scope_key', bc.scope_key, 'window_id', bc.window_id))
        GROUP BY bc.node_id, bc.held_nano, bc.uncertain_nano
        """
    )
    assert {row["node_id"] for row in audit} == {root, *teams}
    assert all(row["held_ok"] and row["uncertain_ok"] for row in audit)
