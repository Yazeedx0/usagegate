import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

import httpx

from usagegate.admission import reads_reports
from usagegate.errors import SpoolUnavailable
from usagegate.leases import LeaseManager
from usagegate_core.spool import Shipper, Spool

# Process-local ownership of the durable spool (SDK_DESIGN §8). One spool file per process:
# a forked child never writes its parent's file (the spool refuses), so the runtime notices the
# pid change and opens a fresh file and shipper. Orphaned files of crashed predecessors in the
# same directory are adopted and drained (FAILURE_SEMANTICS §2.3), which turns their absent
# intents into release evidence and their recorded usage into exact settlements.

_NETWORK_FILESYSTEMS: Final = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "9p", "afs", "ceph", "glusterfs"}
)
_VOLATILE_FILESYSTEMS: Final = frozenset({"tmpfs", "ramfs"})
_log = logging.getLogger("usagegate")


def network_filesystem(path: Path) -> str | None:
    """The filesystem type of ``path`` if it is a network filesystem (Linux mountinfo only)."""
    kind = _filesystem(path)
    return kind if kind in _NETWORK_FILESYSTEMS else None


def volatile_filesystem(path: Path) -> str | None:
    """The filesystem type of ``path`` if its files live only in memory (Linux only)."""
    kind = _filesystem(path)
    return kind if kind in _VOLATILE_FILESYSTEMS else None


def _filesystem(path: Path) -> str | None:
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    target = str(path.resolve())
    best = ("", "")
    for line in lines:
        fields = line.split(" ")
        if " - " not in line or len(fields) < 5:  # noqa: PLR2004 - mountinfo format
            continue
        mount = fields[4]
        kind = line.split(" - ", 1)[1].split(" ")[0]
        if (target == mount or target.startswith(mount.rstrip("/") + "/")) and len(mount) > len(
            best[0]
        ):
            best = (mount, kind)
    return best[1] or None


def ingest_client(server_url: str, api_key: str, timeout: float) -> httpx.AsyncClient:
    """A dedicated authenticated HTTP client for /v1/ingest with finite timeouts."""
    return httpx.AsyncClient(
        base_url=server_url,
        timeout=timeout,
        headers={"Authorization": f"Bearer {api_key}"},
    )


class SpoolRuntime:
    """Owns this process's spool and ships it in the background on a dedicated thread.

    The shipper runs its own event loop on a daemon thread, so the synchronous SDK never
    blocks on shipping and the asynchronous SDK never shares its loop with ingest backoff.
    """

    def __init__(
        self,
        directory: Path,
        *,
        server_url: str,
        api_key: str,
        limit: int = 1 << 30,
        ship: bool = True,
        request_timeout: float = 10.0,
        client_leases: bool = False,
        fail_open: bool = False,
        ephemeral: bool = False,
    ) -> None:
        self.ephemeral = ephemeral
        self.client_leases = client_leases
        self.fail_open = fail_open
        self._leases: LeaseManager | None = None
        self.directory = directory
        self.server_url = server_url
        self.api_key = api_key
        self.limit = limit
        self.ship = ship
        self.request_timeout = request_timeout
        self._lock = threading.Lock()
        self._pid = -1
        self._spool: Spool | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._shippers: list[Shipper] = []
        self._closed = False
        self.reads_reports = False
        """The server interprets reported usage itself. Until it says so (an older one never
        does), usage is interpreted here, by the same code."""

    @property
    def spool(self) -> Spool:
        """This process's spool, created on first use (and re-created after a fork)."""
        with self._lock:
            if self._closed:
                raise SpoolUnavailable("the UsageGate client is closed")
            if self._spool is None or self._pid != os.getpid():
                self._start()
            assert self._spool is not None  # noqa: S101 - established by _start
            return self._spool

    @property
    def leases(self) -> LeaseManager | None:
        """Client leases and failure policies of this process's spool, if enabled."""
        return self._leases if self._pid == os.getpid() else None

    def _start(self) -> None:
        if self._pid != -1 and self._pid != os.getpid():
            # Forked child: the parent's spool, loop and thread are not ours. Drop them
            # without closing (closing would act on the parent's file descriptors).
            self._spool = None
            self._leases = None
            self._loop = None
            self._thread = None
            self._tasks = []
            self._shippers = []
        kind = volatile_filesystem(self.directory)
        if kind is not None and not self.ephemeral:
            raise SpoolUnavailable(
                f"spool directory {self.directory} is on {kind}, which loses dispatched calls on "
                "a restart. Use persistent local storage, or pass ephemeral=True for budgets "
                "with an acknowledged fail_open policy"
            )
        kind = network_filesystem(self.directory)
        if kind is not None:
            _log.warning(
                "spool directory %s is on a %s network filesystem: fsync semantics may not "
                "hold (assumption S6); use local storage",
                self.directory,
                kind,
            )
        try:
            self._spool = Spool.create(self.directory, limit=self.limit)
        except (OSError, ValueError) as error:
            raise SpoolUnavailable(f"cannot create spool in {self.directory}: {error}") from error
        self._pid = os.getpid()
        if self.client_leases or self.fail_open:
            self._leases = LeaseManager(
                self._spool,
                client_leases=self.client_leases,
                fail_open=self.fail_open,
                on_answer=self.server_answered,
            )
        if self.ship:
            self._start_thread()

    def _start_thread(self) -> None:
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        spool = self._spool
        assert spool is not None  # noqa: S101

        def run() -> None:
            asyncio.set_event_loop(loop)
            client = ingest_client(self.server_url, self.api_key, self.request_timeout)
            self._shippers = [Shipper(spool, client)]
            self._tasks.append(loop.create_task(self._shippers[0].run()))
            if self._leases is not None:
                self._tasks.append(loop.create_task(self._leases.run(client)))
            for adopted in Spool.adopt_available(self.directory):
                self._shippers.append(Shipper(adopted, client))
                self._tasks.append(loop.create_task(_drain(self._shippers[-1])))
            ready.set()
            try:
                loop.run_forever()
            finally:
                loop.run_until_complete(client.aclose())
                loop.close()

        self._loop = loop
        self._thread = threading.Thread(target=run, name="usagegate-shipper", daemon=True)
        self._thread.start()
        ready.wait(timeout=10)

    def _tell(self, message: Callable[[Shipper], None]) -> None:
        loop = self._loop
        if loop is not None and self._pid == os.getpid():
            with contextlib.suppress(RuntimeError):  # the loop was just closed
                for shipper in list(self._shippers):
                    loop.call_soon_threadsafe(message, shipper)

    def server_answered(self, headers: Mapping[str, str]) -> None:
        """An admission was answered: a shipper that is backing off may try again early."""
        self.reads_reports = reads_reports(headers)
        if any(shipper.failing for shipper in self._shippers):
            self._tell(Shipper.server_answered)

    def flush(self, timeout: float = 10.0) -> bool:
        """Ship everything recorded so far. Returns False if facts remain after ``timeout``."""
        spool = self._spool
        if spool is None or self._pid != os.getpid():
            return True
        self._tell(Shipper.hurry)
        give_up = time.monotonic() + timeout
        while time.monotonic() < give_up:
            if not spool.batch()[0]:
                return True
            time.sleep(0.02)
        return not spool.batch()[0]

    def close(self, timeout: float = 10.0) -> None:
        """Flush (bounded), stop the shipper and close the spool. Unshipped facts stay on disk
        and are shipped by the next process that adopts the file."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._spool is None or self._pid != os.getpid():
            return
        if self._leases is not None:
            self._leases.close(timeout)  # returns the leases, so that the flush reports them
        if self.ship and not self.flush(timeout):
            _log.warning("closing with unshipped facts; a successor process will adopt them")
        loop, thread = self._loop, self._thread
        if loop is not None and thread is not None:

            def stop() -> None:
                for task in self._tasks:
                    task.cancel()
                loop.stop()

            loop.call_soon_threadsafe(stop)
            thread.join(timeout=timeout)
        # A cleanly closed, fully shipped spool with no open call is deleted; otherwise it
        # stays on disk for the next process to adopt.
        if not (self.ship and self._spool.retire()):
            self._spool.close()
        self._spool = None


async def _drain(shipper: Shipper) -> None:
    try:
        await shipper.run()  # returns once an adopted spool is empty
    finally:
        with contextlib.suppress(Exception):
            if not shipper.spool.retire():
                shipper.spool.close()
