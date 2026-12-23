import asyncio
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from builders import USD, admission, with_retries
from conftest import Tenant, set_clock
from offline import CALL_COST, Caller
from pg_harness import Database
from test_customers import create_plan, management_client

from usagegate_core.admission import AdmissionError, Decision
from usagegate_core.spool import Spool
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.poster import audit

pytestmark = pytest.mark.anyio
# 2026-01-31 23:30 in Amman (UTC+3): the last half hour of a local day, week-day and month, while
# it is still 20:30 UTC.
LATE = datetime(2026, 1, 31, 20, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clock(database: Database) -> Iterator[None]:
    set_clock(database, LATE)
    yield
    set_clock(database, None)


def windows(tenant: Tenant) -> dict[tuple[str, str], tuple[int, int, int]]:
    rows = tenant.query(
        "SELECT n.window_kind,c.window_start,c.held_nano,c.uncertain_nano,c.spent_nano "
        "FROM budget_counters c JOIN budget_nodes n USING (org_id,node_id) "
        "WHERE n.valid_to IS NULL AND n.selector ? 'customer'"
    )
    return {
        (row["window_kind"], row["window_start"].astimezone(UTC).isoformat()): (
            row["held_nano"],
            row["uncertain_nano"],
            row["spent_nano"],
        )
        for row in rows
    }


@pytest.mark.invariant("R6", "M5")
@pytest.mark.parametrize("uncertain_first", [False, True])
async def test_a_late_settlement_charges_the_window_of_its_admission(
    tenant: Tenant, pool: Pool, store: AdmissionStore, tmp_path: Path, uncertain_first: bool
) -> None:
    admin, http = await management_client(tenant, pool, store)
    async with http:
        plan = uuid4()
        await create_plan(admin, plan, timezone="Asia/Amman")
        await admin.put_customer(
            "c1", {"version": 0, "reason": "new", "plan": str(plan), "suspended": False}
        )
    caller = Caller(tenant, store, Spool.create(tmp_path))
    old = await caller.call(customer="c1")
    caller.dispatched(old.reservation_id)
    # One hour later it is the next day and month in Amman, but not in UTC.
    set_clock(tenant.database, LATE + timedelta(hours=1))
    new = await caller.call(customer="c1")
    first, second = "2026-01-30T21:00:00+00:00", "2026-01-31T21:00:00+00:00"
    month = "2025-12-31T21:00:00+00:00"
    held = (USD, 0, 0)
    assert windows(tenant)["day", first] == windows(tenant)["day", second] == held
    assert windows(tenant)["month", month] == windows(tenant)["month", second] == held
    assert windows(tenant)["week", "2026-01-25T21:00:00+00:00"] == (2 * USD, 0, 0)
    if uncertain_first:
        await caller.ship()
        set_clock(tenant.database, LATE + timedelta(hours=2))
        await caller.posted()
        assert windows(tenant)["day", first] == (0, USD, 0)
    caller.settle(old.reservation_id)
    await caller.ship()
    set_clock(tenant.database, LATE + timedelta(days=9))
    tenant.execute("UPDATE reservations SET deadline=ug_now()+interval '1 day' WHERE state='HELD'")
    await caller.posted()
    after = windows(tenant)
    assert after["day", first] == after["month", month] == (0, 0, CALL_COST)
    assert after["day", second] == after["month", second]
    # The other call never reported. Past its deadline it is uncertain and 72 hours later a
    # provisional charge, also of its own window; with a longer deadline it is still held.
    assert after["day", second] == ((0, 0, USD) if uncertain_first else (USD, 0, 0))
    assert not {start for _, start in after} & {"2026-02-08T21:00:00+00:00"}
    assert await audit(pool, tenant.org_id) == []
    assert new.reservation_id != old.reservation_id


async def test_concurrent_plan_changes_never_admit_beyond_the_highest_limit(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    """Admissions race with plan and override changes. Every decision used one whole version."""
    admin, http = await management_client(tenant, pool, store)
    stats: Counter[str] = Counter()
    limits = [3, 9, 5, 12, 4]
    async with http:
        plan = uuid4()
        await create_plan(admin, plan, day=limits[0] * USD, week=100 * USD, month=100 * USD)
        await admin.put_customer(
            "c1", {"version": 0, "reason": "new", "plan": str(plan), "suspended": False}
        )

        async def change() -> None:
            for version, limit in enumerate(limits[1:], start=1):
                await create_plan(
                    admin,
                    plan,
                    day=limit * USD,
                    week=100 * USD,
                    month=100 * USD,
                    version=version,
                )
                await asyncio.sleep(0)

        async def admit(index: int) -> Any:
            request = admission(USD, customer="c1", tags={"n": str(index)}, lease_seconds=3600)
            return await with_retries(lambda: store.admit(tenant.org_id, request), stats)

        results, _ = await asyncio.gather(asyncio.gather(*(admit(i) for i in range(60))), change())
    admitted = sum(result.decision is Decision.ADMITTED for result in results)
    assert min(limits) <= admitted <= max(limits)
    [day] = [value for (kind, _), value in windows(tenant).items() if kind == "day"]
    assert day == (admitted * USD, 0, 0)
    # The last version, 4 USD, now decides. What was admitted earlier stays counted.
    final = await store.admit(tenant.org_id, admission(USD, customer="c1"))
    assert (final.decision is Decision.ADMITTED) == (admitted < limits[-1])
    [row] = tenant.query(
        "SELECT limit_nano FROM budget_nodes WHERE valid_to IS NULL AND window_kind='day'"
    )
    assert row["limit_nano"] == limits[-1] * USD
    assert await audit(pool, tenant.org_id) == []


@pytest.mark.parametrize("tightest", ["day", "week", "month", "project", "organization"])
async def test_the_tightest_overlapping_limit_decides(
    tenant: Tenant, pool: Pool, store: AdmissionStore, tightest: str
) -> None:
    def limit(name: str) -> int:
        return (2 if name == tightest else 50) * USD

    root = tenant.node(limit("organization"))
    project = tenant.node(limit("project"), parent=root, selector={"project": "p"})
    admin, http = await management_client(tenant, pool, store)
    async with http:
        plan = uuid4()
        # The plan is generous. The override of this one customer is what counts.
        await create_plan(admin, plan, parent=project, day=99 * USD, week=99 * USD, month=99 * USD)
        await admin.put_customer(
            "c1",
            {
                "version": 0,
                "reason": "new",
                "plan": str(plan),
                "overrides": {name: limit(name) for name in ("day", "week", "month")},
                "suspended": False,
            },
        )
    requests = [admission(USD, customer="c1", tags={"project": "p"}) for _ in range(3)]
    decisions = [await store.admit(tenant.org_id, request) for request in requests]
    assert [d.decision for d in decisions] == [Decision.ADMITTED] * 2 + [Decision.DENIED]
    denied = tenant.query(
        "SELECT window_kind,selector FROM budget_nodes WHERE node_id=%s AND valid_to IS NULL",
        decisions[2].denied_node,
    )
    if tightest in ("day", "week", "month"):
        assert denied == [{"window_kind": tightest, "selector": {"customer": "c1"}}]
    else:
        assert decisions[2].denied_node == (project if tightest == "project" else root)
    # The denial left nothing behind in any of the five budgets.
    assert {row["held_nano"] for row in tenant.query("SELECT held_nano FROM budget_counters")} == {
        2 * USD
    }


async def test_a_customer_is_never_taken_from_ordinary_tags() -> None:
    """Without the trusted field a caller cannot choose another customer's budget."""
    with pytest.raises(AdmissionError):
        admission(USD, customer="c1", tags={"customer": "c2"})


@pytest.mark.invariant("M2", "M3")
async def test_amounts_beyond_double_precision_stay_exact(
    tenant: Tenant, pool: Pool, store: AdmissionStore
) -> None:
    """2^53 + 1 is the first integer a double cannot hold. Three of them expose any rounding."""
    amount = 2**53 + 1
    limit = 3 * amount
    admin, http = await management_client(tenant, pool, store)
    async with http:
        plan = uuid4()
        await create_plan(admin, plan, day=limit, week=limit, month=limit)
        await admin.put_customer(
            "c1", {"version": 0, "reason": "new", "plan": str(plan), "suspended": False}
        )
        for _ in range(3):
            result = await store.admit(tenant.org_id, admission(amount, customer="c1"))
            assert result.decision is Decision.ADMITTED
            assert result.hold_nano == amount
        # Exactly full: not even one nano-dollar remains.
        refused = await store.admit(tenant.org_id, admission(1, customer="c1"))
        assert refused.decision is Decision.DENIED
        points = (await admin.customer_usage("c1"))["points"]
    assert sum(int(point["held_nano"]) for point in points) == limit
    assert {held for held, _, _ in windows(tenant).values()} == {limit}
