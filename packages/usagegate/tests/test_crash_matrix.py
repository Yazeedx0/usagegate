import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from testing.stack import LocalStack

import usagegate

# FAILURE_SEMANTICS §2.4 with real parts: an SDK process is killed with SIGKILL between two
# steps, its spool is then intact, missing, damaged or not writable, and a new process starts on
# the same directory. The provider is a real HTTP server that counts what it would charge.

USD = 10**9
BOUND = USD // 100
INPUT_TOKENS = 1000

CHILD = """
import os, signal, sys
sys.path[:0] = sys.argv[5:]
import httpx, usagegate
from usagegate import Bound
from usagegate_core.usage import UsageRecord, UsageStatus
server, provider, spool, point = sys.argv[1:5]

def at(step):
    if step == point:
        os.kill(os.getpid(), signal.SIGKILL)

ug = usagegate.Client(server_url=server, api_key=os.environ["KEY"], spool_dir=spool,
                       ship=point == "O6")
bound = Bound.manual(nano=int(os.environ["BOUND"]), provider="google", api="generate_content",
                     model="gemini-2.5-flash")
at("start")
with ug.reserve(bound) as reservation:
    at("O1")
    for attempt in reservation.attempts():
        with attempt:
            at("O2")
            reply = httpx.post(provider, content=str(os.getpid() if point == "O3" else 0))
            at("O4")
    usage = UsageRecord(provider="google", api="generate_content", model="gemini-2.5-flash",
                        status=UsageStatus.COMPLETE, source="response",
                        confirmed=(("input.text", reply.json()["input"]),))
    reservation.settle(usage)
at("O5")
assert ug.flush(30)
at("O6")
"""


@dataclass
class Provider:
    """Charges for every request it reads, then answers or kills the caller first."""

    url: str = ""
    charged_tokens: list[int] = field(default_factory=list)


@pytest.fixture(scope="module")
def stack() -> Iterator[LocalStack]:
    try:
        cluster: Cluster = start_cluster()
    except PostgresUnavailableError as error:
        if os.environ.get("USAGEGATE_REQUIRE_POSTGRES") == "1":
            pytest.fail(f"PostgreSQL required but unavailable: {error}")
        pytest.skip(f"PostgreSQL unavailable: {error}")
    local = LocalStack(create_database(cluster))
    local.start()
    yield local
    local.stop()
    cluster.stop()


@pytest.fixture
def provider() -> Iterator[Provider]:
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            caller = int(self.rfile.read(int(self.headers["content-length"])))
            state.charged_tokens.append(INPUT_TOKENS)
            if caller:
                os.kill(caller, signal.SIGKILL)
            body = b'{"input": %d}' % INPUT_TOKENS
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@dataclass
class Case:
    stack: LocalStack
    provider: Provider
    org: uuid.UUID
    node: uuid.UUID
    spool: Path

    def kill_at(self, point: str) -> None:
        paths = [str(Path(module.__file__ or "").parents[1]) for module in (usagegate,)]
        result = subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-c", CHILD, self.stack.url, self.provider.url, str(self.spool),
             point, *paths],
            env={**os.environ, "KEY": self.stack.issue_key(self.org), "BOUND": str(BOUND)},
            check=False,
            timeout=60,
            stderr=subprocess.PIPE,
        )  # fmt: skip
        assert result.returncode == -signal.SIGKILL, result.stderr.decode()

    def files(self) -> list[Path]:
        return [path for path in self.spool.glob("*") if path.suffix != ".lock"]

    def restart(self) -> None:
        """A new process on the same directory recovers what it can and ships it."""
        with usagegate.Client(
            server_url=self.stack.url, api_key=self.stack.issue_key(self.org), spool_dir=self.spool
        ) as ug:
            deadline = time.monotonic() + 20
            own = ug.runtime.spool.path
            while recoverable(self.spool, own):
                assert time.monotonic() < deadline, "the crashed spool was not recovered"
                time.sleep(0.02)

    def balance(self) -> tuple[int, int, int]:
        assert self.stack.post_all(self.org) == []
        counter = self.stack.counter(self.org, self.node)
        return counter["held_nano"], counter["uncertain_nano"], counter["spent_nano"]

    def deadline_passes(self) -> None:
        with psycopg.connect(self.stack.database.admin_dsn) as conn:
            conn.execute(
                "UPDATE usagegate.reservations SET deadline=now()-interval '1 day' "
                "WHERE org_id=%s AND state='HELD'",
                (self.org,),
            )

    def states(self) -> list[str]:
        return [
            row["state"] for row in self.stack.query(self.org, "SELECT state FROM reservations")
        ]


def recoverable(directory: Path, own: Path) -> bool:
    """Whether a valid spool of another process is still waiting in the directory."""
    for path in directory.glob("*.sqlite3"):
        if path != own:
            try:
                # sqlite3's own context manager ends the transaction but does not close.
                with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                    if db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]:
                        return True
            except sqlite3.Error:
                continue
    return False


@pytest.fixture
def case(stack: LocalStack, provider: Provider, tmp_path: Path) -> Iterator[Case]:
    org = stack.create_org()
    yield Case(stack, provider, org, stack.create_node(org, USD), tmp_path / "spool")
    if (tmp_path / "spool").exists():
        (tmp_path / "spool").chmod(0o700)


def intact(case: Case) -> None:
    pass


def missing(case: Case) -> None:
    for path in case.files():
        path.unlink()


def damaged(case: Case) -> None:
    """Overwritten pages, as a failing disk leaves them."""
    for path in case.files():
        path.write_bytes(b"\xff" * path.stat().st_size)


def exact_price(case: Case) -> int:
    tokens = sum(case.provider.charged_tokens)
    return tokens * 300  # gemini-2.5-flash text input: $0.30 per million tokens


# (killed after this step, what an intact spool proves, what a lost spool leaves)
MATRIX = [
    ("start", "nothing", "nothing"),
    ("O1", "released", "uncertain"),
    ("O2", "uncertain", "uncertain"),
    ("O3", "uncertain", "uncertain"),
    ("O4", "uncertain", "uncertain"),
    ("O5", "exact", "uncertain"),
    ("O6", "exact", "exact"),
]


@pytest.mark.invariant("R2", "R7", "I2")
@pytest.mark.parametrize("condition", [intact, missing, damaged])
@pytest.mark.parametrize(("point", "with_spool", "without"), MATRIX)
def test_every_crash_point_is_accounted_for(
    case: Case, point: str, with_spool: str, without: str, condition: Callable[[Case], None]
) -> None:
    case.kill_at(point)
    billed = exact_price(case)
    assert (billed > 0) == (point in ("O3", "O4", "O5", "O6"))
    # Until something is proven the hold stays, so what the provider charged is always covered.
    if point not in ("start", "O6"):
        assert case.balance() == (BOUND, 0, 0)
    condition(case)
    case.restart()
    case.deadline_passes()
    expected = with_spool if condition is intact else without
    assert (
        case.balance()
        == {
            "nothing": (0, 0, 0),
            "released": (0, 0, 0),
            "uncertain": (0, BOUND, 0),
            "exact": (0, 0, billed),
        }[expected]
    )
    assert sum(case.balance()) >= billed
    assert len(case.states()) == (point != "start")
    # Another restart and another settlement pass change nothing.
    before = case.balance()
    case.restart()
    assert case.balance() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize(("point", "recovered"), [("O1", 0), ("O5", INPUT_TOKENS * 300)])
def test_a_read_only_directory_only_delays_recovery(case: Case, point: str, recovered: int) -> None:
    case.kill_at(point)
    case.spool.chmod(0o500)
    with pytest.raises(usagegate.SpoolUnavailable):
        case.restart()  # refuses to work without a durable record
    assert case.balance() == (BOUND, 0, 0)
    case.spool.chmod(0o700)
    case.restart()
    assert case.balance() == (0, 0, recovered)


@pytest.mark.invariant("R6")
def test_evidence_after_the_deadline_corrects_the_charge(case: Case) -> None:
    """The volume comes back after the hold was written off as uncertain."""
    case.kill_at("O5")
    away = case.spool.with_name("detached")
    case.spool.rename(away)
    case.deadline_passes()
    assert case.balance() == (0, BOUND, 0)
    away.rename(case.spool)
    case.restart()
    assert case.balance() == (0, 0, exact_price(case))


@pytest.mark.parametrize("calls_before", [0, 1, 2, 3])
def test_a_full_disk_stops_calls_and_keeps_charges(case: Case, calls_before: int) -> None:
    """SQLITE_FULL, as on a full disk, at whichever record no longer fits."""
    ug = usagegate.Client(
        server_url=case.stack.url,
        api_key=case.stack.issue_key(case.org),
        spool_dir=case.spool,
        ship=False,
    )
    bound = usagegate.Bound.manual(
        nano=BOUND, provider="google", api="generate_content", model="gemini-2.5-flash"
    )
    sent: list[int] = []

    def calls(count: int) -> None:
        for _ in range(count):
            with ug.reserve(bound) as reservation:
                for attempt in reservation.attempts():
                    with attempt:
                        sent.append(1)
                reservation.settle(None)

    calls(calls_before)
    db = ug.runtime.spool.db
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={pages}")
    with pytest.raises(usagegate.SpoolUnavailable, match="full"):
        calls(50)
    assert len(sent) < calls_before + 50
    case.deadline_passes()
    # Every dispatched call is charged. The refused one may be, if it was admitted already.
    held, uncertain, spent = case.balance()
    assert (held, spent) == (0, 0)
    assert uncertain in (len(sent) * BOUND, (len(sent) + 1) * BOUND)
    ug.close()
