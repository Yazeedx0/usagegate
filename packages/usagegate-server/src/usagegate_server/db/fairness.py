import asyncio
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import Enum
from typing import Any, Final

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from usagegate_server.db.errors import OverloadedError

# Who gets the next database connection of this process (ARCHITECTURE §11.4). The driver's pool
# serves waiters in order of arrival, so one organization with a thousand waiting requests would
# delay everybody else by all of them, and slow reports would block admissions.
#
# * Organizations take turns: a waiting organization is served after at most one connection for
#   each other waiting organization, however many requests those have.
# * Kinds of work share by weight, and only admission may use every connection. With four or more
#   connections, some always remain for it.
# * A queue is bounded per organization. Beyond the bound a request is refused at once (429).
#
# This is scheduling inside one process. Budgets do not depend on it.


class Work(Enum):
    """A kind of work, with its share of the connections when all kinds are waiting."""

    ADMISSION = 4
    INGEST = 2
    CONSOLE = 1


QUEUE_PER_CONNECTION: Final = 50


class Gate:
    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.limits = {
            Work.ADMISSION: capacity,
            Work.INGEST: max(1, capacity // 2),
            Work.CONSOLE: max(1, capacity // 4),
        }
        self.queue_limit = capacity * QUEUE_PER_CONNECTION
        self.running: Counter[Work] = Counter()
        self.refused: Counter[Work] = Counter()
        self._waiting: dict[Work, OrderedDict[uuid.UUID, deque[asyncio.Future[None]]]] = {
            work: OrderedDict() for work in Work
        }

    def waiting(self, work: Work) -> int:
        return sum(map(len, self._waiting[work].values()))

    @asynccontextmanager
    async def slot(self, work: Work, org: uuid.UUID, timeout: float) -> AsyncIterator[None]:
        queue = self._waiting[work].setdefault(org, deque())
        if len(queue) >= self.queue_limit:
            self.refused[work] += 1
            raise OverloadedError("too many requests of this organization are waiting")
        turn = asyncio.get_running_loop().create_future()
        queue.append(turn)
        self._start_next()
        if not turn.done():
            try:
                async with asyncio.timeout(timeout):
                    await turn
            except BaseException as error:
                self._give_up(work, org, turn)
                if isinstance(error, TimeoutError):
                    raise PoolTimeout(f"no connection was free within {timeout} s") from error
                raise
        try:
            yield
        finally:
            self._finished(work)

    def _give_up(self, work: Work, org: uuid.UUID, turn: "asyncio.Future[None]") -> None:
        if turn.done() and not turn.cancelled():  # its turn came while it was being cancelled
            self._finished(work)
            return
        queue = self._waiting[work].get(org)
        if queue is not None and turn in queue:
            queue.remove(turn)
            if not queue:
                del self._waiting[work][org]

    def _finished(self, work: Work) -> None:
        self.running[work] -= 1
        self._start_next()

    def _start_next(self) -> None:
        while self.running.total() < self.capacity:
            ready = [
                work
                for work in Work
                if self._waiting[work] and self.running[work] < self.limits[work]
            ]
            if not ready:
                return
            work = min(ready, key=lambda kind: self.running[kind] / kind.value)
            org, queue = self._waiting[work].popitem(last=False)
            turn = queue.popleft()
            if queue:
                self._waiting[work][org] = queue  # to the back: the other organizations are next
            if not turn.done():
                self.running[work] += 1
                turn.set_result(None)


class FairPool(AsyncConnectionPool[AsyncConnection[dict[str, Any]]]):
    """A connection pool whose requests on behalf of an organization go through the gate."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.gate = Gate(self.max_size)

    @asynccontextmanager
    async def borrow(
        self, work: Work, org: uuid.UUID
    ) -> AsyncIterator[AsyncConnection[dict[str, Any]]]:
        async with self.gate.slot(work, org, self.timeout), self.connection() as conn:
            yield conn
