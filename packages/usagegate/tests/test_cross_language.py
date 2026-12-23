import base64
import gzip
import http.client
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from testing.stack import LocalStack

import usagegate
from usagegate_core.events import Fact
from usagegate_core.usage import UsageRecord, UsageStatus
from usagegate_server.auth import Scope

# Mixed-language end-to-end tests against the real server and PostgreSQL.
#
# Every test uses the real usagegate-server process, real PostgreSQL and the real settlement
# poster. Provider and network failures are deterministic local transports; no paid external calls
# are made. The TypeScript SDK must be built first (``npm run build`` in ``sdks/typescript``).


REPO = Path(__file__).resolve().parents[3]
TS_SCRIPT = REPO / "testing" / "cross_language" / "ts_sdk.mjs"
TS_DIST = REPO / "sdks" / "typescript" / "dist" / "index.js"
USD = 10**9
# Burst tests check financial outcomes, not latency: a slow runner must not turn queueing on one
# hot budget into admission timeouts.
BURST_TIMEOUT_S = 60.0
NODE_BIN = shutil.which("node") or "node"


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    try:
        running = start_cluster()
    except PostgresUnavailableError as error:
        if os.environ.get("USAGEGATE_REQUIRE_POSTGRES") == "1":
            pytest.fail(f"PostgreSQL required but unavailable: {error}")
        pytest.skip(f"PostgreSQL unavailable: {error}")
    yield running
    running.stop()


@pytest.fixture(scope="module")
def stack(cluster: Cluster) -> Iterator[LocalStack]:
    local = LocalStack(create_database(cluster))
    local.start()
    yield local
    local.stop()


@pytest.fixture(scope="module", autouse=True)
def require_typescript() -> None:
    if shutil.which(NODE_BIN) is None:
        pytest.skip("node is not installed")
    modules = REPO / "sdks" / "typescript" / "node_modules" / "@anthropic-ai" / "sdk"
    if TS_DIST.exists() and modules.exists():
        return
    message = "TypeScript SDK is not built; run `npm ci && npm run build` in sdks/typescript"
    if os.environ.get("USAGEGATE_REQUIRE_TYPESCRIPT") == "1":
        pytest.fail(message)
    pytest.skip(message)


def _admin_key(stack: LocalStack, org: UUID) -> str:
    return stack.issue_key(org, frozenset(Scope))


def _management(stack: LocalStack, org: UUID) -> tuple[usagegate.ManagementClient, str]:
    key = _admin_key(stack, org)
    return usagegate.ManagementClient(stack.url, key), key


def _plan_and_customer(
    admin: usagegate.ManagementClient,
    plan: UUID,
    customer: str,
    *,
    limit_nano: int,
    parent: UUID,
    day: int | None = None,
    week: int | None = None,
    month: int | None = None,
) -> None:
    admin.put_plan(
        plan,
        {
            "version": 0,
            "reason": "test plan",
            "name": "test plan",
            "timezone": "UTC",
            "day_limit_nano": day if day is not None else limit_nano,
            "week_limit_nano": week if week is not None else limit_nano,
            "month_limit_nano": month if month is not None else limit_nano,
            "strict": False,
            "parent": str(parent),
        },
    )
    admin.put_customer(
        customer,
        {
            "version": 0,
            "reason": "test customer",
            "plan": str(plan),
            "timezone": "UTC",
            "suspended": False,
        },
    )


def _spawn_ts(args: dict[str, Any]) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - fixed executable and test script path
        [NODE_BIN, str(TS_SCRIPT), json.dumps(args)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _read_line(proc: subprocess.Popen[str]) -> dict[str, Any]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        raise AssertionError(f"TypeScript worker exited without output; stderr={stderr}")
    return cast("dict[str, Any]", json.loads(line))


def _run_ts(args: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    completed = subprocess.run(  # noqa: S603 - fixed executable and test script path
        [NODE_BIN, str(TS_SCRIPT), json.dumps(args)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"TypeScript worker failed ({completed.returncode}): {completed.stderr}\n"
            f"{completed.stdout}"
        )
    return cast("dict[str, Any]", json.loads(completed.stdout.strip().splitlines()[-1]))


def _release_ts_worker(proc: subprocess.Popen[str]) -> dict[str, Any]:
    assert proc.stdin is not None
    proc.stdin.write("release\n")
    proc.stdin.flush()
    final = _read_line(proc)
    stderr = proc.communicate(timeout=30)[1]
    assert proc.returncode == 0, stderr
    return final


def _bound(nano: int = USD) -> usagegate.Bound:
    return usagegate.Bound.manual(
        nano=nano, provider="openai", api="chat.completions", model="gpt-4o-mini"
    )


def _python_client(
    stack: LocalStack, key: str, spool_dir: str, customer: str | None = None, timeout: float = 10.0
) -> usagegate.Client:
    return usagegate.Client(
        server_url=stack.url,
        api_key=key,
        spool_dir=spool_dir,
        admission_timeout=timeout,
        customer=customer,
    )


def _python_burst(
    stack: LocalStack,
    key: str,
    spool_dir: str,
    count: int,
    *,
    tags: dict[str, str],
    customer: str | None,
    start_event: threading.Event,
    nano: int = USD,
) -> tuple[
    usagegate.Client,
    list[usagegate.Reservation],
    list[tuple[str, str | None, str | None]],
    list[str],
]:
    ug = _python_client(stack, key, spool_dir, customer, BURST_TIMEOUT_S)
    bound = _bound(nano)
    admitted: list[usagegate.Reservation] = []
    denied: list[tuple[str, str | None, str | None]] = []
    errors: list[str] = []
    lock = threading.Lock()

    def task(index: int) -> None:
        start_event.wait()
        reservation = ug.reserve(
            bound,
            tags={**tags, "worker": "py", "index": str(index)},
        )
        try:
            reservation.open()
            with lock:
                admitted.append(reservation)
        except usagegate.BudgetExceeded as error:
            with lock:
                denied.append((str(reservation.reservation_id), error.reason, str(error.node)))
        except Exception as error:  # noqa: BLE001 - test collects infra failures distinctly
            with lock:
                errors.append(f"{type(error).__name__}: {error}")

    with ThreadPoolExecutor(max_workers=min(64, count)) as pool:
        futures = [pool.submit(task, index) for index in range(count)]
        for future in futures:
            future.result()
    return ug, admitted, denied, errors


def _count(stack: LocalStack, org: UUID, sql: str, *params: Any) -> Any:
    return stack.query(org, sql, *params)[0]


def test_mixed_language_budget_burst(  # noqa: PLR0915 - end-to-end scenario steps
    stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="org-root")
    project = stack.create_node(
        org, 10 * USD, parent=root, selector={"project": "mixed-burst"}, name="project"
    )
    admin, _ = _management(stack, org)
    plan = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c")
    _plan_and_customer(admin, plan, "mixed-customer", limit_nano=10 * USD, parent=project)
    admin.close()
    other_org = stack.create_org()
    other_node = stack.create_node(other_org, 10 * USD, name="other-root")

    py_spool = str(tmp_path / "py-spool")
    ts_spool = str(tmp_path / "ts-spool")
    proc = _spawn_ts(
        {
            "mode": "burst",
            "admissionTimeoutMs": int(BURST_TIMEOUT_S * 1000),
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": ts_spool,
            "count": 500,
            "nano": str(USD),
            "tags": {"project": "mixed-burst"},
            "customer": "mixed-customer",
        }
    )
    assert _read_line(proc) == {"awaitingStart": True}
    start_event = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        py_future = pool.submit(
            _python_burst,
            stack,
            key,
            py_spool,
            500,
            tags={"project": "mixed-burst"},
            customer="mixed-customer",
            start_event=start_event,
            nano=USD,
        )
        assert proc.stdin is not None
        proc.stdin.write("start\n")
        proc.stdin.flush()
        start_event.set()
        ug, admitted, _denied, errors = py_future.result()
    ts_result = _read_line(proc)

    assert ts_result["errors"] == []
    assert errors == []
    assert ts_result["admitted"] + len(admitted) == 10, (ts_result, len(admitted))
    assert ts_result["denied"] + len(_denied) == 990
    all_ids = set(ts_result["ids"]) | {str(r.reservation_id) for r in admitted}
    assert len(all_ids) == 10
    assert all(denied_reason for _, denied_reason, _ in _denied)

    # Shared counters: exactly $10 held across org, project and customer windows.
    assert stack.counter(org, root)["held_nano"] == 10 * USD
    assert stack.counter(org, root)["uncertain_nano"] == 0
    assert stack.counter(org, root)["spent_nano"] == 0
    assert stack.counter(org, project)["held_nano"] == 10 * USD
    rows = stack.query(
        org,
        """SELECT bn.window_kind, bc.held_nano, bc.uncertain_nano, bc.spent_nano
           FROM budget_counters bc
           JOIN budget_nodes bn ON bn.org_id = bc.org_id AND bn.node_id = bc.node_id
           WHERE bn.selector->>'customer' = %s""",
        "mixed-customer",
    )
    assert len(rows) == 3  # day, week, month
    assert all(row["held_nano"] == 10 * USD for row in rows)
    assert all(row["uncertain_nano"] == 0 and row["spent_nano"] == 0 for row in rows)
    counts = stack.query(
        org,
        """SELECT count(*) AS total,
                  count(*) FILTER (WHERE state = 'HELD') AS held,
                  count(DISTINCT reservation_id) AS distinct_ids
           FROM reservations""",
    )[0]
    assert counts == {"total": 1000, "held": 10, "distinct_ids": 1000}
    assert stack.counter(other_org, other_node)["held_nano"] == 0
    assert _count(stack, other_org, "SELECT count(*) AS n FROM reservations") == {"n": 0}

    final = _release_ts_worker(proc)
    assert final["released"] is True
    assert final["flushed"] is True
    for reservation in admitted:
        reservation.close()
    assert ug.flush(30)
    ug.close()

    assert stack.post_all(org) == []
    for node in (root, project):
        assert stack.counter(org, node)["held_nano"] == 0
        assert stack.counter(org, node)["uncertain_nano"] == 0
        assert stack.counter(org, node)["spent_nano"] == 0
    rows = stack.query(
        org,
        """SELECT bc.held_nano, bc.uncertain_nano, bc.spent_nano
           FROM budget_counters bc
           JOIN budget_nodes bn ON bn.org_id = bc.org_id AND bn.node_id = bc.node_id
           WHERE bn.selector->>'customer' = %s""",
        "mixed-customer",
    )
    assert all(row == {"held_nano": 0, "uncertain_nano": 0, "spent_nano": 0} for row in rows)


def test_shared_project_exhaustion(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 100 * USD, name="org-root")
    project = stack.create_node(
        org, 5 * USD, parent=root, selector={"project": "p-shared"}, name="project"
    )
    proc = _spawn_ts(
        {
            "mode": "burst",
            "admissionTimeoutMs": int(BURST_TIMEOUT_S * 1000),
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts"),
            "count": 100,
            "nano": str(USD),
            "tags": {"project": "p-shared"},
        }
    )
    assert _read_line(proc) == {"awaitingStart": True}
    start_event = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            _python_burst,
            stack,
            key,
            str(tmp_path / "py"),
            100,
            tags={"project": "p-shared"},
            customer=None,
            start_event=start_event,
        )
        assert proc.stdin is not None
        proc.stdin.write("start\n")
        proc.stdin.flush()
        start_event.set()
        ug, admitted, _denied, errors = future.result()
    ts_result = _read_line(proc)
    assert errors == []
    assert ts_result["errors"] == []
    assert len(admitted) + ts_result["admitted"] == 5
    assert stack.counter(org, project)["held_nano"] == 5 * USD
    assert stack.counter(org, root)["held_nano"] == 5 * USD
    final = _release_ts_worker(proc)
    assert final["released"]
    assert final["flushed"]
    for reservation in admitted:
        reservation.close()
    assert ug.flush(30)
    ug.close()
    assert stack.post_all(org) == []
    assert stack.counter(org, project)["held_nano"] == 0
    assert stack.counter(org, root)["held_nano"] == 0


def test_simultaneous_customer_materialization(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 100 * USD, name="org-root")
    project = stack.create_node(
        org, 20 * USD, parent=root, selector={"project": "p-mat"}, name="project"
    )
    admin, _ = _management(stack, org)
    plan = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d")
    _plan_and_customer(admin, plan, "mat-customer", limit_nano=10 * USD, parent=project)
    admin.close()
    proc = _spawn_ts(
        {
            "mode": "burst",
            "admissionTimeoutMs": int(BURST_TIMEOUT_S * 1000),
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts"),
            "count": 5,
            "nano": str(USD),
            "tags": {"project": "p-mat"},
            "customer": "mat-customer",
        }
    )
    assert _read_line(proc) == {"awaitingStart": True}
    start_event = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            _python_burst,
            stack,
            key,
            str(tmp_path / "py"),
            5,
            tags={"project": "p-mat"},
            customer="mat-customer",
            start_event=start_event,
        )
        assert proc.stdin is not None
        proc.stdin.write("start\n")
        proc.stdin.flush()
        start_event.set()
        ug, admitted, _denied, errors = future.result()
    ts_result = _read_line(proc)
    assert errors == []
    assert ts_result["errors"] == []
    assert len(admitted) == 5
    assert ts_result["admitted"] == 5
    nodes = stack.query(
        org,
        """SELECT window_kind, count(*) AS n
           FROM budget_nodes WHERE selector->>'customer' = %s
           GROUP BY window_kind ORDER BY window_kind""",
        "mat-customer",
    )
    assert nodes == [
        {"window_kind": "day", "n": 1},
        {"window_kind": "month", "n": 1},
        {"window_kind": "week", "n": 1},
    ]
    assert stack.counter(org, project)["held_nano"] == 10 * USD
    final = _release_ts_worker(proc)
    assert final["released"]
    assert final["flushed"]
    for reservation in admitted:
        reservation.close()
    assert ug.flush(30)
    ug.close()
    assert stack.post_all(org) == []


def test_concurrent_customer_suspension(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 100 * USD, name="org-root")
    admin, _ = _management(stack, org)
    plan = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e")
    _plan_and_customer(admin, plan, "suspend-customer", limit_nano=10 * USD, parent=root)
    proc = _spawn_ts(
        {
            "mode": "burst",
            "admissionTimeoutMs": int(BURST_TIMEOUT_S * 1000),
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts"),
            "count": 20,
            "nano": str(USD),
            "customer": "suspend-customer",
        }
    )
    assert _read_line(proc) == {"awaitingStart": True}
    start_event = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            _python_burst,
            stack,
            key,
            str(tmp_path / "py"),
            20,
            tags={},
            customer="suspend-customer",
            start_event=start_event,
        )
        assert proc.stdin is not None
        proc.stdin.write("start\n")
        proc.stdin.flush()
        start_event.set()
        # Suspend concurrently with the in-flight admissions.
        detail = admin.customer("suspend-customer")
        version = int(detail["customer"]["version"])
        admin.put_customer(
            "suspend-customer",
            {
                "version": version,
                "reason": "concurrent suspension",
                "plan": str(plan),
                "timezone": "UTC",
                "suspended": True,
            },
        )
        admin.close()
        ug, admitted, _denied, errors = future.result()
    ts_result = _read_line(proc)
    assert errors == []
    assert ts_result["errors"] == []
    assert len(admitted) + ts_result["admitted"] <= 20

    # Every new admission after suspension is denied with reason "suspended" in both SDKs.
    post_py = _bound()
    reservation = ug.reserve(post_py, tags={})
    with pytest.raises(usagegate.BudgetExceeded) as caught:
        reservation.open()
    assert caught.value.reason == "suspended"
    # Ensure the post-suspension TS reservation is denied by running a one-shot burst.
    one = _spawn_ts(
        {
            "mode": "burst",
            "admissionTimeoutMs": int(BURST_TIMEOUT_S * 1000),
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts-one"),
            "count": 1,
            "nano": str(USD),
            "customer": "suspend-customer",
        }
    )
    assert _read_line(one) == {"awaitingStart": True}
    assert one.stdin is not None
    one.stdin.write("start\n")
    one.stdin.flush()
    one_result = _read_line(one)
    assert one_result["admitted"] == 0
    assert one_result["denied"] == 1
    assert one_result["deniedEntries"][0]["reason"] == "suspended"
    _release_ts_worker(one)

    final = _release_ts_worker(proc)
    assert final["released"]
    assert final["flushed"]
    for held in admitted:
        held.close()
    assert ug.flush(30)
    ug.close()
    assert stack.post_all(org) == []


def test_mixed_language_settlement_and_audit(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="org-root")
    ts = _run_ts(
        {
            "mode": "settle",
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts"),
            "inputTokens": 1000,
            "outputTokens": 500,
        }
    )
    assert ts["flushed"]
    assert ts["errorCount"] == 0
    ug = _python_client(stack, key, str(tmp_path / "py"))
    bound = _bound()
    reservation = ug.reserve(bound, tags={"worker": "py"})
    with reservation:
        for attempt in reservation.attempts():
            with attempt:
                pass
        usage = UsageRecord(
            provider="openai",
            api="chat.completions",
            model="gpt-4o-mini",
            status=UsageStatus.COMPLETE,
            confirmed=(("input.text", 200), ("output.text", 100)),
            attributes=frozenset({("service_tier", "default")}),
            source="response",
        )
        reservation.settle(usage, http_status=200, provider_request_id="py_req")
    assert ug.flush(30)
    ug.close()
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    # 150 nano per input token, 600 nano per output token (gpt-4o-mini standard tier).
    expected = (1000 + 200) * 150 + (500 + 100) * 600
    assert counter == {
        "limit_nano": 10 * USD,
        "held_nano": 0,
        "uncertain_nano": 0,
        "spent_nano": expected,
    }
    reservations = stack.query(org, "SELECT state FROM reservations ORDER BY reservation_id")
    assert [row["state"] for row in reservations] == ["SETTLED_EXACT", "SETTLED_EXACT"]


@contextmanager
def _anthropic_cut_provider() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            event = {
                "type": "message_start",
                "message": {
                    "id": "msg_cut",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-3-5-haiku-latest",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 20,
                        "cache_read_input_tokens": 10,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 1,
                        "service_tier": "standard",
                        "speed": "standard",
                        "inference_geo": "global",
                    },
                },
            }
            payload = f"event: message_start\ndata: {json.dumps(event)}\n\n".encode()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True
            with suppress(OSError):
                self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_streaming_interruption_records_lower_bound(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="org-root")
    with _anthropic_cut_provider() as provider_url:
        result = _run_ts(
            {
                "mode": "stream_cut",
                "serverUrl": stack.url,
                "apiKey": key,
                "spoolDir": str(tmp_path / "ts"),
                "providerUrl": provider_url,
                "tags": {"scenario": "stream-cut"},
            }
        )
    # The SDK reports what was counted and how the stream ended. The server draws the conclusion.
    assert result["usage"]["input_tokens"] == 20
    # The connection was closed in order, so only the missing end shows that something is missing.
    assert result["end"]["ended"] is False
    assert result["end"]["totals"] is False
    assert result["flushed"] is True
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    # lower bound: 20*800 + 10*80 + 1*4000 = 20,800 nano; rest of $0.001 hold is uncertain.
    assert counter["spent_nano"] == 20_800
    assert counter["uncertain_nano"] == 1_000_000 - 20_800
    assert counter["held_nano"] == 0
    states = stack.query(org, "SELECT state FROM reservations")
    assert [row["state"] for row in states] == ["PARTIAL"]


def test_crash_and_restart_ships_durable_facts(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="org-root")
    spool = str(tmp_path / "spool")
    crashed = _run_ts(
        {
            "mode": "crash_settle",
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": spool,
            "tags": {"scenario": "crash"},
        }
    )
    assert crashed["crashed"] is True
    assert _count(stack, org, "SELECT count(*) AS n FROM event_inbox") == {"n": 0}
    recovered = _run_ts(
        {
            "mode": "recover",
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": spool,
        }
    )
    assert recovered == {"recovered": True, "flushed": True}
    assert _count(stack, org, "SELECT count(*) AS n FROM event_inbox") == {"n": 3}
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    # 400 input * 150 + 200 output * 600 = 180,000 nano.
    assert counter["spent_nano"] == 180_000
    assert counter["held_nano"] == 0
    assert counter["uncertain_nano"] == 0
    assert list(Path(spool).glob("*.spool.sqlite3")) == []


@contextmanager
def _lossy_ingest_proxy(target_url: str) -> Iterator[tuple[str, dict[str, Any]]]:
    target = urlsplit(target_url)
    state: dict[str, Any] = {"ingest_calls": [], "first_dropped": False}

    class Proxy(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _read_body(self) -> bytes:
            if self.headers.get("transfer-encoding", "").lower() == "chunked":
                chunks: list[bytes] = []
                while True:
                    line = self.rfile.readline().strip()
                    size = int(line.split(b";", 1)[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                return b"".join(chunks)
            length = int(self.headers.get("content-length", "0"))
            return self.rfile.read(length) if length else b""

        def _forward(self, method: str) -> None:
            body = self._read_body()
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower()
                not in {
                    "host",
                    "content-length",
                    "connection",
                    "transfer-encoding",
                    "accept-encoding",
                }
            }
            conn = http.client.HTTPConnection(
                target.hostname or "127.0.0.1", target.port or 80, timeout=30
            )
            try:
                conn.request(method, self.path, body=body, headers=headers)
                response = conn.getresponse()
                response_body = response.read()
                response_headers = response.getheaders()
                status = response.status
            finally:
                conn.close()
            if self.path == "/v1/ingest":
                compressed = self.headers.get("content-encoding", "").lower() == "gzip"
                parsed = json.loads((gzip.decompress(body) if compressed else body).decode())
                state["ingest_calls"].append(parsed)
                if not state["first_dropped"]:
                    state["first_dropped"] = True
                    payload = json.dumps(
                        {"error": {"code": "lost_ack", "message": "ack lost after commit"}}
                    ).encode()
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
            self.send_response(status)
            for key, value in response_headers:
                if key.lower() not in {
                    "content-length",
                    "transfer-encoding",
                    "connection",
                    "date",
                    "server",
                }:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def do_POST(self) -> None:
            self._forward("POST")

        def do_GET(self) -> None:
            self._forward("GET")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_lost_acknowledgement_replays_identical_batch(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="org-root")
    with _lossy_ingest_proxy(stack.url) as (proxy_url, state):
        result = _run_ts(
            {
                "mode": "settle",
                "serverUrl": proxy_url,
                "apiKey": key,
                "spoolDir": str(tmp_path / "ts"),
                "inputTokens": 1000,
                "outputTokens": 500,
            }
        )
    assert result["flushed"] is True
    # The shipper reports the lost acknowledgement to onError, then replays the batch.
    assert result["errorCount"] >= 1
    calls = state["ingest_calls"]
    assert len(calls) >= 2
    first_ids = [fact["event_id"] for fact in calls[0]]
    second_ids = [fact["event_id"] for fact in calls[1]]
    assert first_ids == second_ids
    assert _count(stack, org, "SELECT count(*) AS n FROM event_inbox") == {"n": 3}
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    assert counter["spent_nano"] == 1000 * 150 + 500 * 600
    assert counter["held_nano"] == 0
    assert counter["uncertain_nano"] == 0


def test_cross_language_idempotency_and_large_integer_serialization(stack: LocalStack) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10**18, name="big-root")
    reservation_id = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a80"
    logical_id = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a80"
    bound = 9_007_199_254_740_993  # 2^53 + 1: unsafe as a JavaScript number
    body = {
        "reservation_id": reservation_id,
        "logical_call_id": logical_id,
        "tags": {"customer": "big-customer", "team": "search"},
        "bound_nano": bound,
        "bound_quality": "provisional",
        "provider": "openai",
        "api": "chat.completions",
        "model": "gpt-4o-mini",
        "lease_seconds": 600,
        "customer": "big-customer",
    }
    response = httpx.post(
        f"{stack.url}/v1/admissions",
        json=body,
        headers={"Authorization": f"Bearer {key}"},
        timeout=10,
    )
    response.raise_for_status()
    py_decision = response.json()
    assert py_decision["decision"] == "admitted"
    assert py_decision["hold_nano"] == bound
    assert py_decision["replay"] is False

    ts_decision = _run_ts(
        {
            "mode": "admit_raw",
            "serverUrl": stack.url,
            "apiKey": key,
            "reservationId": reservation_id,
            "logicalCallId": logical_id,
            "tags": {"customer": "big-customer", "team": "search"},
            "boundNano": str(bound),
            "customer": "big-customer",
        }
    )
    assert ts_decision["decision"] == "admitted"
    assert ts_decision["holdNano"] == str(bound)
    assert ts_decision["replay"] is True
    rows = stack.query(org, "SELECT hold_nano, bound_nano FROM reservations")
    assert rows == [{"hold_nano": bound, "bound_nano": bound}]
    assert stack.counter(org, root)["held_nano"] == bound


def test_async_customer_context_isolation_across_ts_requests(
    stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 100 * USD, name="org-root")
    admin, _ = _management(stack, org)
    plan = UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a90")
    for index in range(5):
        customer = f"ts-cust-{index}"
        admin.put_plan(
            plan,
            {
                "version": 0,
                "reason": "plan",
                "name": "plan",
                "timezone": "UTC",
                "day_limit_nano": 10 * USD,
                "week_limit_nano": 10 * USD,
                "month_limit_nano": 10 * USD,
                "strict": False,
                "parent": str(root),
            },
        ) if index == 0 else None
        admin.put_customer(
            customer,
            {
                "version": 0,
                "reason": "customer",
                "plan": str(plan),
                "timezone": "UTC",
                "suspended": False,
            },
        )
    admin.close()
    proc = _spawn_ts(
        {
            "mode": "customers",
            "serverUrl": stack.url,
            "apiKey": key,
            "spoolDir": str(tmp_path / "ts"),
            "count": 5,
            "nano": str(USD),
            "tags": {"scenario": "context-isolation"},
        }
    )
    assert _read_line(proc) == {"awaitingStart": True}
    assert proc.stdin is not None
    proc.stdin.write("start\n")
    proc.stdin.flush()
    ready = _read_line(proc)
    assert len(ready["ids"]) == 5
    rows = stack.query(
        org,
        "SELECT reservation_id::text AS id, tags FROM reservations ORDER BY reservation_id",
    )
    by_id = {row["id"]: row["tags"] for row in rows}
    for index, reservation_id in enumerate(ready["ids"]):
        tags = by_id[reservation_id]
        assert tags["customer"] == f"ts-cust-{index}"
        assert tags["request"] == f"ts-request-{index}"
    for index in range(5):
        counters = stack.query(
            org,
            """SELECT bn.window_kind, bc.held_nano
               FROM budget_counters bc
               JOIN budget_nodes bn ON bn.org_id = bc.org_id AND bn.node_id = bc.node_id
               WHERE bn.selector->>'customer' = %s""",
            f"ts-cust-{index}",
        )
        assert len(counters) == 3
        assert all(row["held_nano"] == USD for row in counters)
    final = _release_ts_worker(proc)
    assert final["released"]
    assert final["flushed"]
    assert stack.post_all(org) == []


# ---------------------------------------------------------------- client leases and policies

LEASE_BOUND = USD // 100
LEASE_CALL_COST = 100 * 150 + 50 * 600


class _LeasedTs:
    """A TypeScript process under a failure policy, driven one command at a time."""

    def __init__(self, stack: LocalStack, key: str, spool: Path, **options: Any) -> None:
        self.proc = _spawn_ts(
            {
                "mode": "leases",
                "serverUrl": stack.url,
                "apiKey": key,
                "spoolDir": str(spool),
                "nano": str(LEASE_BOUND),
                "inputTokens": 100,
                "outputTokens": 50,
                "admissionTimeoutMs": 200,
                **options,
            }
        )
        assert _read_line(self.proc) == {"ready": True}

    def send(self, command: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def __call__(self, command: str) -> Any:
        self.send(command)
        return _read_line(self.proc)[command.split(maxsplit=1)[0]]

    def __enter__(self) -> "_LeasedTs":
        return self

    def __exit__(self, *_: object) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.communicate(timeout=30)


def _leased_call(ug: usagegate.Client) -> str:
    try:
        with ug.reserve(_bound(LEASE_BOUND)) as reservation:
            for attempt in reservation.attempts():
                with attempt:
                    pass
            reservation.settle(
                UsageRecord(
                    provider="openai",
                    api="chat.completions",
                    model="gpt-4o-mini",
                    status=UsageStatus.COMPLETE,
                    confirmed=(("input.text", 100), ("output.text", 50)),
                    attributes=frozenset({("service_tier", "default")}),
                    source="response",
                )
            )
    except usagegate.EnforcementUnavailable as error:
        return f"refused:{error.policy}"
    return "dispatched"


def _eventually(condition: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def _leased_org(stack: LocalStack, limit: int, amount: int) -> tuple[UUID, UUID, str]:
    org = stack.create_org()
    node = stack.create_node(org, limit)
    stack.set_failure_policy(org, node, "client_lease", amount=amount, ttl=600, percent=100)
    return org, node, stack.issue_key(org)


@pytest.fixture
def interruptible(stack: LocalStack) -> Iterator[LocalStack]:
    yield stack
    if stack._server is None:
        stack.start()


@pytest.mark.invariant("LS1", "LS3")
def test_two_languages_share_a_budget_through_an_outage(
    interruptible: LocalStack, tmp_path: Path
) -> None:
    stack = interruptible
    # One direct call and one lease of ten calls per process use up the whole limit.
    org, node, key = _leased_org(stack, 22 * LEASE_BOUND, 10 * LEASE_BOUND)
    ug = usagegate.Client(
        server_url=stack.url,
        api_key=key,
        spool_dir=tmp_path / "py",
        admission_timeout=0.2,
        client_leases=True,
    )
    with ug, _LeasedTs(stack, key, tmp_path / "ts", clientLeases=True) as ts:
        assert _leased_call(ug) == "dispatched"
        _eventually(lambda: ug.enforcement_status().leases == 1)
        assert ts("call 1") == {"admission": 1}
        ts("lease")
        assert stack.counter(org, node)["held_nano"] == 22 * LEASE_BOUND

        stack.stop_api()
        ts.send("call 15")
        with ThreadPoolExecutor(max_workers=15) as pool:
            outcomes = list(pool.map(lambda _: _leased_call(ug), range(15)))
        assert _read_line(ts.proc) == {"call": {"client_lease": 10, "refused:client_lease": 5}}
        assert outcomes.count("dispatched") == 10
        assert outcomes.count("refused:client_lease") == 5

        stack.start()
        assert ts("flush") is True
        ts("close")
        assert ts.proc.wait(30) == 0
        assert ug.flush(30)
    assert stack.post_all(org) == []
    assert stack.counter(org, node) == {
        "limit_nano": 22 * LEASE_BOUND,
        "held_nano": 0,
        "uncertain_nano": 0,
        "spent_nano": 22 * LEASE_CALL_COST,
    }
    states = stack.query(
        org, "SELECT kind, state, count(*) AS n FROM reservations GROUP BY 1, 2 ORDER BY 1, 2"
    )
    by_kind = {(row["kind"], row["state"]): row["n"] for row in states}
    assert sum(n for (_, state), n in by_kind.items() if state == "SETTLED_EXACT") == 22
    assert {state for kind, state in by_kind if kind == "client_lease"} == {"RELEASED"}
    for spool in ("py", "ts"):
        assert list((tmp_path / spool).glob("*.sqlite3")) == []


@pytest.mark.invariant("LS3", "S6")
@pytest.mark.parametrize("successor", ["python", "typescript"])
def test_a_crashed_typescript_holder_is_recovered(
    stack: LocalStack, tmp_path: Path, successor: str
) -> None:
    org, node, key = _leased_org(stack, USD, 50 * LEASE_BOUND)
    spool = tmp_path / "spool"
    with _LeasedTs(stack, key, spool, clientLeases=True) as ts:
        assert ts("call 1") == {"admission": 1}
        ts("lease")
        assert ts("call 1") == {"client_lease": 1}
        ts.send("crash")
        assert ts.proc.wait(30) == -9
    assert len(list(spool.glob("*.sqlite3"))) == 1
    if successor == "typescript":
        recover = {"mode": "recover", "serverUrl": stack.url, "apiKey": key, "spoolDir": str(spool)}
        assert _run_ts(recover) == {"recovered": True, "flushed": True}
    else:
        with _python_client(stack, key, str(spool)) as ug:
            assert ug.runtime.spool is not None
            _eventually(lambda: len(list(spool.glob("*.sqlite3"))) == 1)
    assert list(spool.glob("*.sqlite3")) == []
    assert stack.post_all(org) == []
    counter = stack.counter(org, node)
    # Only the call that died in flight keeps its hold; the rest of the lease is free again.
    assert (counter["held_nano"], counter["uncertain_nano"], counter["spent_nano"]) == (
        LEASE_BOUND,
        0,
        2 * LEASE_CALL_COST,
    )


@pytest.mark.invariant("S6")
def test_python_never_adopts_the_spool_of_a_live_typescript_process(
    stack: LocalStack, tmp_path: Path
) -> None:
    """The SDKs lock their spools differently, so SQLite's own lock has to keep them apart."""
    org, node, key = _leased_org(stack, USD, 50 * LEASE_BOUND)
    spool = tmp_path / "shared"
    with _LeasedTs(stack, key, spool, clientLeases=True) as ts:
        assert ts("call 1") == {"admission": 1}
        ts("lease")
        with _python_client(stack, key, str(spool)) as ug:
            assert _leased_call(ug) == "dispatched"
        returned = "SELECT count(*) AS n FROM event_inbox WHERE payload->>'kind' = 'lease_returned'"
        assert _count(stack, org, returned) == {"n": 0}
        assert ts("call 5") == {"client_lease": 5}
        assert ts("flush") is True
        ts("close")
    assert stack.post_all(org) == []
    counter = stack.counter(org, node)
    assert (counter["held_nano"], counter["spent_nano"]) == (0, 7 * LEASE_CALL_COST)


def test_typescript_fail_open_is_measured_and_alerted(
    interruptible: LocalStack, tmp_path: Path
) -> None:
    stack = interruptible
    org = stack.create_org()
    node = stack.create_node(org, 3 * LEASE_CALL_COST + LEASE_BOUND)
    stack.set_failure_policy(org, node, "fail_open")
    with _LeasedTs(stack, stack.issue_key(org), tmp_path / "ts", failOpen=True) as ts:
        assert ts("call 1") == {"admission": 1}
        ts("policy fail_open")
        stack.stop_api()
        assert ts("call 10") == {"unenforced": 10}
        stack.start()
        ts("recovered")
        assert ts("flush") is True
        assert stack.post_all(org) == []
        assert stack.counter(org, node)["spent_nano"] == 11 * LEASE_CALL_COST
        assert ts("call 1") == {"denied": 1}  # the overshoot is counted
        ts("close")
    assert stack.post_all(org) == []
    alerts = stack.query(org, "SELECT kind, count(*) AS n FROM alert_outbox GROUP BY 1")
    assert {"kind": "fail_open_activated", "n": 1} in alerts


def test_client_lease_facts_have_the_same_canonical_encoding() -> None:
    encoded = _run_ts({"mode": "facts"})
    kinds = []
    for item in cast("list[str]", encoded):
        text = base64.b64decode(item).decode()
        fact = Fact.from_json_dict(json.loads(text))
        assert fact.canonical_json() == text
        kinds.append(fact.kind.value)
    assert kinds == ["lease_debit", "unenforced_call", "lease_returned"]
