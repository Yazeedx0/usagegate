import asyncio
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from builders import USD, admission, topup, with_retries
from conftest import Tenant, set_clock
from pg_harness import Database
from test_concurrency import deadlocks
from testing.linearizability.admission import AdmissionOperation, is_linearizable

from usagegate_core.admission import AdmissionRequest, AdmissionResult, Decision
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.errors import AdmissionStoreError

pytestmark = pytest.mark.anyio

START = datetime(2031, 3, 1, tzinfo=UTC)


def workers(pool: Pool, count: int, slots: int = 1, tag: str = "c") -> list[AdmissionStore]:
    return [
        AdmissionStore(pool, escrow_holder=f"{tag}{i}", escrow_slots=slots) for i in range(count)
    ]


async def burst(
    stores: list[AdmissionStore],
    tenant: Tenant,
    requests: list[AdmissionRequest],
    stats: Counter[str],
) -> list[AdmissionResult]:
    """Every request released at once, spread round-robin over the workers."""
    gate = asyncio.Event()

    async def one(index: int, request: AdmissionRequest) -> AdmissionResult:
        await gate.wait()
        store = stores[index % len(stores)]
        return await with_retries(lambda: store.admit(tenant.org_id, request), stats)

    tasks = [asyncio.create_task(one(i, r)) for i, r in enumerate(requests)]
    await asyncio.sleep(0)
    gate.set()
    return await asyncio.gather(*tasks)


def true_headroom(tenant: Tenant, node: object) -> int:
    """Unallocated central capacity plus every lease's free capacity: K + Σ free."""
    [row] = tenant.query(
        "SELECT bc.limit_nano - bc.spent_nano - bc.uncertain_nano - bc.held_nano "
        "+ coalesce((SELECT sum(el.free_nano) FROM escrow_leases el WHERE el.node_id = "
        "bc.node_id AND el.scope_key = bc.scope_key AND el.window_id = bc.window_id), 0) AS t "
        "FROM budget_counters bc WHERE bc.node_id = %s AND bc.scope_key = ''",
        node,
    )
    headroom: int = row["t"]
    return headroom


@pytest.mark.invariant("EL1", "EL3", "EL7", "LS1")
@pytest.mark.parametrize(
    ("grant", "threshold", "worker_count", "slots"),
    [(1, 0, 4, 1), (3, 0, 4, 2), (2, 2, 8, 1), (5, 1, 2, 4)],
)
async def test_thousand_concurrent_one_dollar_requests_against_ten_escrowed_dollars(
    tenant: Tenant,
    pool: Pool,
    database: Database,
    grant: int,
    threshold: int,
    worker_count: int,
    slots: int,
) -> None:
    root = tenant.node(10 * USD)
    project = tenant.node(1_000 * USD, parent=root, selector={"project": "p"})
    tenant.node(1_000 * USD, parent=project, selector={"customer": "*"})
    tenant.configure(root, 10 * USD, escrow=(grant * USD, threshold * USD, 600))
    stores = workers(pool, worker_count, slots)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    requests = [
        admission(USD, tags={"project": "p", "customer": f"c{i % 50}"}) for i in range(1_000)
    ]
    results = await burst(stores, tenant, requests, stats)

    assert Counter(r.decision for r in results) == {Decision.ADMITTED: 10, Decision.DENIED: 990}
    assert sum(not r.replay for r in results) == 1_000  # no request was decided twice
    states = Counter(r["state"] for r in tenant.query("SELECT state FROM reservations"))
    assert states == {"HELD": 10, "DENIED": 990}
    held = tenant.query("SELECT count(DISTINCT reservation_id) AS n FROM reservations")
    assert held[0]["n"] == 1_000
    # No overspend and nothing stranded: every escrowed dollar ended in a reservation.
    root_counter = tenant.counter(root)
    assert root_counter["held_nano"] <= 10 * USD
    assert true_headroom(tenant, root) == 0
    reserved = sum(lease["reserved_nano"] for lease in tenant.leases())
    direct = root_counter["held_nano"] - root_counter["escrow_nano"]
    assert reserved + direct == 10 * USD
    denials = tenant.query("SELECT detail FROM reservation_transitions WHERE to_state = 'DENIED'")
    assert all(d["detail"].get("stranded_free_nano", 0) == 0 for d in denials)
    assert tenant.audit() == []
    assert deadlocks(database) == before
    print(f"retries: {stats['contention_retries']}")  # noqa: T201


@pytest.mark.invariant("LS1", "EL1")
async def test_concurrent_consumption_of_one_lease(tenant: Tenant, pool: Pool) -> None:
    root = tenant.node(1_000 * USD)
    tenant.configure(root, 1_000 * USD, escrow=(500 * USD, 0, 600))
    [store] = workers(pool, 1)
    results = await burst([store], tenant, [admission(USD) for _ in range(200)], Counter())
    assert all(r.decision is Decision.ADMITTED for r in results)
    [lease] = tenant.leases()
    assert (lease["reserved_nano"], lease["free_nano"], lease["admissions"]) == (
        200 * USD,
        300 * USD,
        200,
    )
    assert tenant.audit() == []


@pytest.mark.invariant("EL1", "EL2")
async def test_concurrent_acquisition_and_refill(tenant: Tenant, pool: Pool) -> None:
    root = tenant.node(1_000 * USD)
    tenant.configure(root, 1_000 * USD, escrow=(USD, 0, 600))  # every admission refills
    stores = workers(pool, 8, slots=2)
    results = await burst(stores, tenant, [admission(USD) for _ in range(400)], Counter())
    assert all(r.decision is Decision.ADMITTED for r in results)
    leases = tenant.leases()
    counter = tenant.counter(root)
    # held = Σ lease amounts + direct holds. A first grant racing another one for the same
    # holder slot falls back to a direct hold (it never waits for that lease: lock order).
    assert sum(lease["amount_nano"] for lease in leases) == counter["escrow_nano"]
    direct = counter["held_nano"] - counter["escrow_nano"]
    reserved = sum(lease["reserved_nano"] for lease in leases)
    assert reserved + direct == 400 * USD
    # A $1 grant equals the bound, so every admission is exactly one grant, one refill or one
    # direct fallback: nothing is double counted and nothing is admitted without capacity.
    assert len(leases) + sum(lease["refills"] for lease in leases) + direct // USD == 400
    assert counter["unallocated"] == 600 * USD
    assert tenant.audit() == []


@pytest.mark.invariant("I1")
async def test_concurrent_duplicates_consume_the_lease_once(tenant: Tenant, pool: Pool) -> None:
    root = tenant.node(100 * USD)
    tenant.configure(root, 100 * USD, escrow=(10 * USD, 0, 600))
    request = admission(3 * USD)
    stores = workers(pool, 4)
    results = await burst(stores, tenant, [request] * 60, Counter())
    assert {r.decision for r in results} == {Decision.ADMITTED}
    assert sum(not r.replay for r in results) == 1
    assert sum(lease["reserved_nano"] for lease in tenant.leases()) == 3 * USD
    assert tenant.audit() == []


async def test_short_escrow_history_is_linearizable(tenant: Tenant, pool: Pool) -> None:
    root = tenant.node(4 * USD)
    tenant.configure(root, 4 * USD, escrow=(USD, 0, 600))
    stores = workers(pool, 3)
    gate = asyncio.Event()
    history: list[AdmissionOperation] = []

    async def one(index: int, request: AdmissionRequest) -> None:
        await gate.wait()
        invoked = time.monotonic_ns()
        store = stores[index % 3]
        result = await with_retries(lambda: store.admit(tenant.org_id, request), Counter())
        history.append(
            AdmissionOperation(
                invoked_ns=invoked,
                completed_ns=time.monotonic_ns(),
                bound_nano=USD,
                admitted=result.decision is Decision.ADMITTED,
            )
        )

    tasks = [asyncio.create_task(one(i, admission(USD))) for i in range(12)]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert sum(op.admitted for op in history) == 4
    assert is_linearizable(history, 4 * USD)


@pytest.mark.invariant("EL4", "EL5")
async def test_reclamation_racing_consumption_never_loses_or_creates_capacity(
    tenant: Tenant, pool: Pool, database: Database
) -> None:
    root = tenant.node(500 * USD)
    tenant.configure(root, 500 * USD, escrow=(7 * USD, 0, 1))
    stores = workers(pool, 4, slots=2)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    clock = {"t": START}
    try:
        set_clock(database, START)
        stop = asyncio.Event()

        async def reclaimer() -> None:
            while not stop.is_set():
                await with_retries(lambda: stores[0].reclaim_idle_leases(tenant.org_id, 100), stats)
                await asyncio.sleep(0)

        async def ticker() -> None:
            while not stop.is_set():
                clock["t"] += timedelta(seconds=1)
                await asyncio.to_thread(set_clock, database, clock["t"])
                await asyncio.sleep(0.005)

        background = [asyncio.create_task(reclaimer()), asyncio.create_task(ticker())]
        results = await burst(
            stores, tenant, [admission(USD, lease_seconds=3600) for _ in range(300)], stats
        )
        stop.set()
        await asyncio.gather(*background)
    finally:
        set_clock(database, None)
    admitted = sum(r.decision is Decision.ADMITTED for r in results)
    assert admitted == 300
    leases = tenant.leases()
    assert (
        sum(lease["reserved_nano"] for lease in leases)
        + (tenant.counter(root)["held_nano"] - tenant.counter(root)["escrow_nano"])
        == 300 * USD
    )
    assert true_headroom(tenant, root) == 200 * USD
    assert tenant.audit() == []
    assert deadlocks(database) == before


@pytest.mark.invariant("EL9", "EL10")
async def test_configuration_changes_racing_admissions_and_sweeps(
    tenant: Tenant, pool: Pool, database: Database
) -> None:
    root = tenant.node(300 * USD, window="day")
    team = tenant.node(200 * USD, parent=root, selector={"team": "a"}, window="day")
    stores = workers(pool, 3, slots=2)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    rng = random.Random(5)  # noqa: S311 - deterministic workload
    try:
        set_clock(database, START)
        gate = asyncio.Event()

        async def admitter(i: int) -> None:
            await gate.wait()
            for _ in range(20):
                store = stores[i % 3]
                request = admission(USD, tags={"team": "a"}, lease_seconds=rng.choice([1, 600]))
                await with_retries(
                    lambda r=request, s=store: s.admit(tenant.org_id, r),  # type: ignore[misc]
                    stats,
                )

        async def operator() -> None:
            await gate.wait()
            for step in range(12):
                limit = (150 + 20 * (step % 4)) * USD
                escrow = (5 * USD, USD, 600) if step % 3 else None
                await asyncio.to_thread(tenant.configure, root, limit, escrow=escrow)
                await asyncio.to_thread(
                    tenant.configure,
                    team,
                    200 * USD,
                    escrow=(3 * USD, 0, 600) if step % 2 else None,
                )
                await with_retries(lambda: stores[0].sweep(tenant.org_id, 50), stats)
                await asyncio.sleep(0.005)

        tasks = [asyncio.create_task(admitter(i)) for i in range(12)]
        tasks.append(asyncio.create_task(operator()))
        await asyncio.sleep(0)
        gate.set()
        set_clock(database, START + timedelta(seconds=2))
        await asyncio.gather(*tasks)
    finally:
        set_clock(database, None)
    assert tenant.audit() == []
    assert deadlocks(database) == before
    # Every counter copied the configuration of its node's current version.
    versions = tenant.query(
        "SELECT bc.config_version = n.version AS current FROM budget_counters bc "
        "JOIN budget_nodes n ON n.node_id = bc.node_id AND n.valid_to IS NULL"
    )
    assert all(row["current"] for row in versions)


async def test_mixed_escrow_workload_never_deadlocks(
    tenant: Tenant, pool: Pool, database: Database
) -> None:
    root = tenant.node(1_000 * USD)
    project = tenant.node(600 * USD, parent=root, selector={"project": "p"})
    tenant.configure(root, 1_000 * USD, escrow=(4 * USD, 2 * USD, 1))
    tenant.configure(project, 600 * USD, escrow=(3 * USD, 0, 1))
    tenant.node(300 * USD, parent=project, selector={"team": "*"})
    stores = workers(pool, 4, slots=2)
    before = deadlocks(database)
    stats: Counter[str] = Counter()
    rng = random.Random(17)  # noqa: S311 - deterministic workload
    try:
        set_clock(database, START)
        seeds = [
            await stores[0].admit(
                tenant.org_id,
                admission(USD, tags={"project": "p", "team": t}, lease_seconds=1),
            )
            for t in "abcd" * 3
        ]
        set_clock(database, START + timedelta(seconds=2))
        gate = asyncio.Event()
        operations: list[Callable[[AdmissionStore], Awaitable[object]]] = [
            lambda s: s.admit(
                tenant.org_id,
                admission(
                    USD, tags={"project": "p", "team": rng.choice("abcd")}, lease_seconds=600
                ),
            ),
            lambda s: s.top_up(tenant.org_id, topup(rng.choice(seeds).reservation_id, USD)),
            lambda s: s.sweep(tenant.org_id, 10),
            lambda s: s.reclaim_idle_leases(tenant.org_id, 10),
        ]

        async def run(i: int) -> None:
            await gate.wait()
            for _ in range(25):
                operation = rng.choices(operations, weights=[60, 15, 10, 15])[0]
                try:
                    await with_retries(
                        lambda op=operation: op(stores[i % 4]),  # type: ignore[misc]
                        stats,
                    )
                except AdmissionStoreError as error:  # swept holds reject top-ups
                    stats[type(error).__name__] += 1

        tasks = [asyncio.create_task(run(i)) for i in range(24)]
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(*tasks)
        assert await stores[1].release_escrow() >= 0
    finally:
        set_clock(database, None)
    assert deadlocks(database) == before
    assert tenant.audit() == []
    for node in (root, project):
        counter = tenant.counter(node)
        assert counter["held_nano"] + counter["uncertain_nano"] <= counter["limit_nano"]
