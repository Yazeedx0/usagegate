import asyncio
import contextlib
import fcntl
import gzip
import logging
import os
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final, Protocol

from usagegate_core.admission import new_reservation_id
from usagegate_core.events import Fact, FactKind, ReleaseEvidence

MAX_BATCH = 1000
MAX_BYTES = 1 << 20
_DISPATCHING = (FactKind.ATTEMPT_INTENT, FactKind.LEASE_DEBIT, FactKind.UNENFORCED_CALL)


class LeaseUnavailableError(ValueError):
    """The lease was returned or cannot cover the debit. Nothing was written."""


@contextmanager
def _storage_errors() -> Iterator[None]:
    """Report a full or failing disk as OSError. SQLite has its own exception for it, and callers
    that apply a failure policy must not need to know which library stores the spool."""
    try:
        yield
    except sqlite3.OperationalError as error:
        raise OSError(f"spool storage failed: {error}") from error
    except sqlite3.DatabaseError as error:
        if type(error) is sqlite3.DatabaseError:  # damaged; its subclasses are caller mistakes
            raise OSError(f"spool storage failed: {error}") from error
        raise


def _require_unretired(path: Path) -> None:
    """Called with the lock held. A spool retired by its owner between a directory scan and
    this lock is gone: drop the lock file this open recreated (held by us, so no one else can
    be using it) and report it as not found."""
    if not path.exists():
        Path(str(path) + ".lock").unlink(missing_ok=True)
        raise FileNotFoundError(path)


class Spool:
    """Single-process writer. A successor can drain but never dispatch from this file."""

    @classmethod
    def create(cls, directory: Path, *, limit: int = 1 << 30) -> "Spool":
        """Create a distinct process file under a tenant-specific directory."""
        return cls(directory.joinpath(f"{uuid.uuid4().hex}.spool.sqlite3"), limit=limit)

    @classmethod
    def adopt_available(cls, directory: Path) -> Iterator["Spool"]:
        """Yield exclusively owned backlogs. The caller must close each returned handle."""
        for path in directory.glob("*.spool.sqlite3"):
            try:
                spool = cls(path, adopt=True)
            except (BlockingIOError, FileNotFoundError):
                continue  # owned by a live process, or retired since the directory scan
            except (OSError, sqlite3.Error, TypeError, ValueError):
                logging.getLogger(__name__).exception("cannot recover spool %s", path)
                continue
            if spool.batch()[0]:
                yield spool
            elif not spool.retire():
                spool.close()

    def __init__(self, path: Path, *, adopt: bool = False, limit: int = 1 << 30) -> None:
        self.path = path
        self.limit = limit
        self.pid = os.getpid()
        self.adopted = adopt
        self.lock = threading.Lock()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if adopt:
                _require_unretired(path)
            with _storage_errors():
                self._open(path, adopt=adopt)
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            os.close(self.fd)
            raise

    def _open(self, path: Path, *, adopt: bool) -> None:
        if not adopt:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(
            path.resolve().as_uri() + "?mode=rw", uri=True, check_same_thread=False
        )
        if self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise OSError("SQLite WAL unavailable")
        self.db.execute("PRAGMA synchronous=FULL")
        # Apple platforms: fsync() does not flush the drive cache, so a "durable" commit can be
        # lost on power failure (FAILURE_SEMANTICS §1, S6). F_FULLFSYNC makes O2/O5 durable
        # there; SQLite ignores both pragmas on every other platform.
        self.db.execute("PRAGMA fullfsync=ON")
        self.db.execute("PRAGMA checkpoint_fullfsync=ON")
        # Also on adoption: a spool written before client leases existed has no such table. The
        # row of an open lease is what allows a debit, and what an adopter returns after a crash.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, return_key TEXT NOT NULL, "
            "amount INTEGER NOT NULL, used INTEGER NOT NULL, seq INTEGER NOT NULL)"
        )
        if not adopt:
            self.db.executescript("""
                CREATE TABLE state(instance TEXT PRIMARY KEY, high INTEGER, ack INTEGER);
                CREATE TABLE queue(seq INTEGER PRIMARY KEY, body BLOB NOT NULL);
                CREATE TABLE waiting(rid TEXT PRIMARY KEY);
                CREATE TABLE dispatched(rid TEXT PRIMARY KEY);
            """)
            with self.db:
                self.db.execute("INSERT INTO state VALUES (?,0,0)", (uuid.uuid4().hex,))
        self.instance, high, ack = self.db.execute("SELECT * FROM state").fetchone()
        if self.db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise OSError("damaged spool")
        count, low, top = self.db.execute("SELECT count(*),min(seq),max(seq) FROM queue").fetchone()
        if ack < 0 or count != high - ack or (count and (low != ack + 1 or top != high)):
            raise OSError("spool sequence gap")
        if adopt:
            self._recover(high)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._check_pid()
        with self.lock, _storage_errors(), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def _check_pid(self) -> None:
        if os.getpid() != self.pid:
            raise RuntimeError("forked child must open its own spool")

    def _capacity(self) -> None:
        page = self.db.execute("PRAGMA page_size").fetchone()[0]
        used = self.db.execute("PRAGMA page_count").fetchone()[0]
        free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
        if (used - free) * page >= self.limit:
            raise OSError("spool full")

    def track(self, rid: uuid.UUID) -> None:
        """Persist before admission. Only a tracked call without an intent can be released."""
        if self.adopted:
            raise RuntimeError("adopted spool")
        with self._transaction():
            self._capacity()
            if self.db.execute("SELECT 1 FROM dispatched WHERE rid=?", (str(rid),)).fetchone():
                raise ValueError("dispatch already recorded")
            self.db.execute("INSERT INTO waiting VALUES (?)", (str(rid),))

    def append(self, *facts: Fact) -> None:
        """Commit one intent or an entire O5 group before returning to the caller."""
        if self.adopted:
            raise RuntimeError("adopted spool")
        with self._transaction():
            for fact in facts:
                if fact.kind in _DISPATCHING:
                    self._capacity()
                self._insert(fact)
                if fact.kind == FactKind.ATTEMPT_INTENT:
                    self._capacity()

    def open_lease(self, lease_id: uuid.UUID, return_key: bytes) -> None:
        """Persist before requesting the lease, so that a crash at any later point returns it."""
        if self.adopted:
            raise RuntimeError("adopted spool")
        with self._transaction():
            self._capacity()
            self.db.execute(
                "INSERT INTO leases VALUES (?,?,0,0,0)", (str(lease_id), return_key.hex())
            )

    def activate_lease(self, lease_id: uuid.UUID, amount_nano: int) -> None:
        """Record the granted amount; until then the lease cannot be debited."""
        with self._transaction():
            self.db.execute("UPDATE leases SET amount=? WHERE id=?", (amount_nano, str(lease_id)))

    def return_lease(self, lease_id: uuid.UUID) -> None:
        """End local use of a lease. No debit can follow; repeating the call does nothing."""
        with self._transaction():
            self._return_lease(str(lease_id))

    def _return_lease(self, lease_id: str) -> None:
        row = self.db.execute("SELECT return_key,seq FROM leases WHERE id=?", (lease_id,))
        if (found := row.fetchone()) is None:
            return
        self.db.execute("DELETE FROM leases WHERE id=?", (lease_id,))
        self._insert(
            Fact(
                event_id=new_reservation_id(),
                instance_id=self.instance,
                local_seq=1,
                sequence=1,
                reservation_id=uuid.UUID(lease_id),
                occurred_at=datetime.now(UTC),
                kind=FactKind.LEASE_RETURNED,
                lease_seq=found[1],
                return_key=found[0],
            )
        )

    def _debited(self, fact: Fact) -> Fact:
        """Number a debit and take its bound from the lease, in the caller's transaction."""
        if fact.call is None or fact.lease_id is None:
            raise ValueError("not a lease debit")
        key = str(fact.lease_id)
        updated = self.db.execute(
            "UPDATE leases SET used=used+?1, seq=seq+1 WHERE id=?2 AND used+?1<=amount",
            (fact.call.bound_nano, key),
        )
        if updated.rowcount != 1:
            raise LeaseUnavailableError(key)
        seq = self.db.execute("SELECT seq FROM leases WHERE id=?", (key,)).fetchone()[0]
        return replace(fact, lease_seq=seq)

    def _insert(self, fact: Fact) -> None:
        if fact.kind == FactKind.LEASE_DEBIT:
            fact = self._debited(fact)
        seq = self.db.execute("SELECT high+1 FROM state").fetchone()[0]
        body = replace(fact, instance_id=self.instance, local_seq=seq).canonical_json().encode()
        if len(body) > MAX_BYTES - 2:
            raise ValueError("fact exceeds transport size")
        self.db.execute("INSERT INTO queue VALUES (?,?)", (seq, body))
        self.db.execute("UPDATE state SET high=?", (seq,))
        if fact.kind in (FactKind.ATTEMPT_INTENT, FactKind.ATTEMPT_FINISHED):
            self.db.execute(
                "INSERT OR IGNORE INTO dispatched VALUES (?)", (str(fact.reservation_id),)
            )
        elif fact.kind == FactKind.RESERVATION_SETTLED:
            self.db.execute("DELETE FROM dispatched WHERE rid=?", (str(fact.reservation_id),))
        self.db.execute("DELETE FROM waiting WHERE rid=?", (str(fact.reservation_id),))

    def _recover(self, high: int) -> None:
        with self._transaction():
            waiting = self.db.execute("SELECT rid FROM waiting").fetchall()
            for (rid,) in waiting:
                self._insert(
                    Fact(
                        event_id=new_reservation_id(),
                        instance_id=self.instance,
                        local_seq=1,
                        sequence=1,
                        reservation_id=uuid.UUID(rid),
                        occurred_at=datetime.now(UTC),
                        kind=FactKind.RESERVATION_RELEASED,
                        evidence=ReleaseEvidence(
                            spool_instance_id=self.instance,
                            highest_local_seq=high + len(waiting),
                            integrity_ok=True,
                            gap_free=True,
                        ),
                    )
                )
            for (lease_id,) in self.db.execute("SELECT id FROM leases").fetchall():
                self._return_lease(lease_id)

    def batch(self) -> tuple[int, bytes]:
        self._check_pid()
        with self.lock:
            rows = []
            end = 0
            size = 2
            for seq, body in self.db.execute(
                "SELECT seq,body FROM queue ORDER BY seq LIMIT ?", (MAX_BATCH,)
            ):
                if size + len(body) > MAX_BYTES:
                    break
                rows.append(body)
                end = seq
                size += len(body) + 1
            return end, b"[" + b",".join(rows) + b"]"

    def acknowledge(self, end: int) -> None:
        with self._transaction():
            if not self.db.execute("SELECT 1 FROM queue WHERE seq=?", (end,)).fetchone():
                raise ValueError("unknown acknowledgement")
            self.db.execute("DELETE FROM queue WHERE seq<=?", (end,))
            self.db.execute("UPDATE state SET ack=?", (end,))

    def retire(self) -> bool:
        """Delete this spool file if it can no longer matter; True if it was deleted.

        A spool is retired once every fact is acknowledged by the server and it holds no
        open obligation: an adopted spool (its waiting set was converted into release facts
        at adoption, and no process will dispatch from it again), or this process's own
        spool with no admission awaiting an intent, no intent awaiting its settlement and
        no open client lease.
        Without retirement, every restart or crash would leave a file behind forever and
        adoption would rescan all of them. The handle is closed when True is returned.
        """
        self._check_pid()
        with self.lock:
            if self.fd < 0:
                return False
            pending = self.db.execute("SELECT count(*) FROM queue").fetchone()[0]
            open_calls = 0
            if not self.adopted:
                open_calls = self.db.execute(
                    "SELECT (SELECT count(*) FROM waiting) + (SELECT count(*) FROM dispatched)"
                    " + (SELECT count(*) FROM leases)"
                ).fetchone()[0]
            if pending or open_calls:
                return False
            self.db.close()
            # Remove the database before its lock file, while still holding the lock: a
            # concurrent adopter either fails to lock or no longer finds the database.
            for suffix in ("", "-wal", "-shm", ".lock"):
                Path(str(self.path) + suffix).unlink(missing_ok=True)
            os.close(self.fd)
            self.fd = -1
            return True

    def close(self) -> None:
        self._check_pid()
        with self.lock:
            if self.fd >= 0:
                self.db.close()
                os.close(self.fd)
                self.fd = -1


class Response(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    def json(self) -> Any: ...


class Transport(Protocol):
    async def post(self, url: str, *, content: bytes, headers: dict[str, str]) -> Response: ...


class Shipper:
    """Use a dedicated authenticated async HTTP client with a finite request timeout.

    After failures it waits up to ``MAX_BACKOFF_MS``. Until facts arrive, the server counts too
    little (``fail_open``) or holds too much, so the wait ends early when there is a reason to
    expect success: see ``hurry`` and ``server_answered``.
    """

    IDLE_MS: Final = 500
    MAX_BACKOFF_MS: Final = 60_000
    EARLY_RETRY_MS: Final = 5_000

    def __init__(self, spool: Spool, client: Transport) -> None:
        self.spool = spool
        self.client = client
        self.retry_after = 0
        self.lock = asyncio.Lock()
        self.failing = False
        self._delay_ms = self.IDLE_MS
        self._tried_ns = 0
        self._woken = asyncio.Event()

    def hurry(self) -> None:
        """Somebody waits for the backlog (flush, shutdown): retry now, then quickly."""
        self._delay_ms = self.IDLE_MS
        self._woken.set()

    def server_answered(self) -> None:
        """Another request got an answer, so the server may be back. Ingestion can still be
        what fails, so this shortens the wait only to ``EARLY_RETRY_MS``."""
        waited_ms = (time.monotonic_ns() - self._tried_ns) // 1_000_000
        if self.failing and waited_ms >= self.EARLY_RETRY_MS:
            self._woken.set()

    async def once(self) -> int:
        async with self.lock:
            self.retry_after = 0
            end, body = await asyncio.to_thread(self.spool.batch)
            if not end:
                return 0
            compressed = await asyncio.to_thread(gzip.compress, body, 1)
            response = await self.client.post(
                "/v1/ingest",
                content=compressed,
                headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            )
            if response.status_code != HTTPStatus.OK:
                delay = response.headers.get("retry-after", "")
                self.retry_after = int(delay) if delay.isdecimal() else 0
                raise OSError(f"ingest returned HTTP {response.status_code}")
            ack = response.json()
            if ack != {"instance_id": self.spool.instance, "local_seq": end}:
                raise OSError("unexpected acknowledgement")
            await asyncio.to_thread(self.spool.acknowledge, end)
            return end

    async def run(self) -> None:
        while True:
            self._woken.clear()
            self._tried_ns = time.monotonic_ns()
            try:
                shipped = await self.once()
                self.failing = False
                self._delay_ms = self.IDLE_MS
                if not shipped:
                    if self.spool.adopted:
                        return
                    await self._pause(self.IDLE_MS)
            except Exception as error:
                log = logging.getLogger(__name__)
                log.warning(
                    "shipment failed, retaining local facts: %s: %s",
                    type(error).__name__,
                    error,
                    exc_info=log.isEnabledFor(logging.DEBUG),
                )
                self.failing = True
                await asyncio.sleep(self.retry_after)  # the server's own wish is not shortened
                delay_ms = self._delay_ms
                self._delay_ms = min(delay_ms * 2, self.MAX_BACKOFF_MS)
                # Jitter: processes that failed together must not all return together.
                await self._pause(random.randint(delay_ms // 2, delay_ms))  # noqa: S311

    async def _pause(self, milliseconds: int) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timedelta(milliseconds=milliseconds).total_seconds()):
                await self._woken.wait()
