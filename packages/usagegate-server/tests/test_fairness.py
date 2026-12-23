import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
from builders import USD, admission
from conftest import Tenant
from pg_harness import Database
from psycopg_pool import PoolTimeout

from usagegate_core.admission import Decision
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.errors import OverloadedError
from usagegate_server.db.fairness import QUEUE_PER_CONNECTION, Gate, Work
from usagegate_server.db.pool import PoolSettings, create_pool

pytestmark = pytest.mark.anyio

SIZE = 4


async def settle() -> None:
    """Let every task that can run do so; nothing here waits for time or for I/O."""
    for _ in range(20):
        await asyncio.sleep(0)


class Holder:
    """Requests that keep their slot until they are told to finish."""

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.order: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []
        self.release = asyncio.Semaphore(0)

    def start(self, name: str, work: Work, org: uuid.UUID, timeout: float = 60) -> None:
        async def run() -> None:
            async with self.gate.slot(work, org, timeout):
                self.order.append(name)
                await self.release.acquire()

        self.tasks.append(asyncio.create_task(run()))

    async def finish(self) -> None:
        for _ in self.tasks:
            self.release.release()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def test_organizations_take_turns() -> None:
    gate = Gate(1)
    holder = Holder(gate)
    noisy, quiet = uuid.uuid4(), uuid.uuid4()
    for number in range(30):
        holder.start(f"noisy {number}", Work.ADMISSION, noisy)
    await settle()
    holder.start("quiet", Work.ADMISSION, quiet)
    await settle()
    await holder.finish()
    assert holder.order.index("quiet") <= 2
    assert len(holder.order) == 31
    assert gate.running.total() == 0


async def test_dashboards_and_workers_leave_connections_for_admission() -> None:
    gate = Gate(SIZE)
    holder = Holder(gate)
    for number in range(20):
        holder.start(f"console {number}", Work.CONSOLE, uuid.uuid4())
        holder.start(f"ingest {number}", Work.INGEST, uuid.uuid4())
    await settle()
    assert gate.running == {Work.CONSOLE: 1, Work.INGEST: 2}
    holder.start("admission", Work.ADMISSION, uuid.uuid4())
    await settle()
    assert holder.order[-1] == "admission"
    await holder.finish()


async def test_admission_uses_every_connection_when_nothing_else_waits() -> None:
    gate = Gate(SIZE)
    holder = Holder(gate)
    for number in range(SIZE):
        holder.start(str(number), Work.ADMISSION, uuid.uuid4())
    await settle()
    assert len(holder.order) == SIZE
    await holder.finish()


async def test_queue_is_bounded_per_organization() -> None:
    gate = Gate(1)
    holder = Holder(gate)
    noisy = uuid.uuid4()
    for number in range(1 + QUEUE_PER_CONNECTION):
        holder.start(str(number), Work.ADMISSION, noisy)
    await settle()
    with pytest.raises(OverloadedError):
        async with gate.slot(Work.ADMISSION, noisy, 60):
            pytest.fail("the queue of this organization was full")
    assert gate.refused[Work.ADMISSION] == 1
    holder.start("quiet", Work.ADMISSION, uuid.uuid4())  # another organization is not refused
    await settle()
    await holder.finish()
    assert "quiet" in holder.order


async def test_waiting_ends_by_timeout_and_cancellation_without_losing_a_slot() -> None:
    gate = Gate(1)
    holder = Holder(gate)
    org = uuid.uuid4()
    holder.start("running", Work.ADMISSION, org)
    await settle()
    with pytest.raises(PoolTimeout):
        async with gate.slot(Work.ADMISSION, org, 0.01):
            pytest.fail("no connection was free")
    holder.start("cancelled while waiting", Work.ADMISSION, org)
    holder.start("cancelled as its turn came", Work.ADMISSION, org)
    await settle()
    holder.tasks[1].cancel()
    await settle()
    holder.release.release()
    while not holder.tasks[0].done():
        await asyncio.sleep(0)
    holder.tasks[2].cancel()
    await settle()
    assert gate.running.total() == 0
    assert gate.waiting(Work.ADMISSION) == 0
    async with gate.slot(Work.ADMISSION, org, 1):
        assert gate.running.total() == 1


@pytest.fixture
async def small_pool(database: Database) -> AsyncIterator[Pool]:
    pool = create_pool(
        PoolSettings(conninfo=database.app_dsn, min_size=SIZE, max_size=SIZE, acquire_timeout_s=30)
    )
    await pool.open(wait=True)
    yield pool
    await pool.close()


async def test_noisy_organization_does_not_delay_a_quiet_one(
    database: Database, small_pool: Pool
) -> None:
    """Counted in admissions served, not in seconds, so that a slow machine cannot fail it."""
    noisy, quiet = Tenant(database), Tenant(database)
    for tenant in (noisy, quiet):
        tenant.node(1000 * USD)
    store = AdmissionStore(small_pool)
    served = 0

    async def flood() -> None:
        nonlocal served
        assert (await store.admit(noisy.org_id, admission(1))).decision is Decision.ADMITTED
        served += 1

    flooding = [asyncio.create_task(flood()) for _ in range(SIZE * QUEUE_PER_CONNECTION)]
    while served < SIZE:
        await asyncio.sleep(0)
    overtaken = []
    for _ in range(5):
        before = served
        assert (await store.admit(quiet.org_id, admission(1))).decision is Decision.ADMITTED
        overtaken.append(served - before)
    still_waiting = sum(not task.done() for task in flooding)
    await asyncio.gather(*flooding)
    assert still_waiting > 0  # otherwise nothing was measured
    # First in, first out would let the whole backlog pass: about 190 admissions for the first.
    assert max(overtaken) <= 10 * SIZE


async def test_overload_is_neither_a_denial_nor_an_admission(
    database: Database, small_pool: Pool
) -> None:
    tenant = Tenant(database)
    node = tenant.node(1000 * USD)
    store = AdmissionStore(small_pool)
    asked = SIZE * QUEUE_PER_CONNECTION * 2
    results = await asyncio.gather(
        *(store.admit(tenant.org_id, admission(1)) for _ in range(asked)), return_exceptions=True
    )
    refused = [r for r in results if isinstance(r, OverloadedError)]
    admitted = [r for r in results if not isinstance(r, BaseException)]
    assert refused
    assert len(refused) + len(admitted) == asked
    assert all(r.decision is Decision.ADMITTED for r in admitted)
    assert tenant.counter(node)["held_nano"] == len(admitted)
