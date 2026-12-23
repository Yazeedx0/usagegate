# ruff: noqa: S101, PLR2004, PLR0917 - as pyproject.toml ignores them in tests
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import Popen
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from testing.fake_provider import FakeProvider
from testing.stack import LocalStack

import usagegate

# The Java SDK against the real server, PostgreSQL and settlement poster. The provider is a local
# fake; nothing external is called. Run: uv run pytest testing/cross_language/java

REPO = Path(__file__).resolve().parents[3]
TARGET = Path(__file__).resolve().parent / "target"
USD = 10**9
BURST_TIMEOUT_S = 60


IMAGE = "maven:3.10.3-eclipse-temurin-25"
WORKER = "io.github.yazeedx0.usagegate.crosslanguage.Worker"


@dataclass(frozen=True)
class Java:
    """Runs the worker with the installed Java 17 or later, or in a container if there is none."""

    executable: str | None

    @property
    def killed(self) -> int:
        """The exit status after SIGKILL."""
        return -signal.SIGKILL if self.executable else 128 + signal.SIGKILL

    def url(self, url: str) -> str:
        return url if self.executable else url.replace("127.0.0.1", "host.docker.internal")

    def command(self, name: str, spool: Path, env: dict[str, str], *args: str) -> list[str]:
        if self.executable:
            classpath = f"{TARGET}/*:{TARGET}/lib/*"
            return [self.executable, "-cp", classpath, *args]
        return [
            *("docker", "run", "--rm", "-i", "--init", "--name", name, "--cpus", "3", "-m", "3g"),
            *("--add-host", "host.docker.internal:host-gateway"),
            *("--user", f"{os.getuid()}:{os.getgid()}"),
            *("-v", f"{TARGET}:/worker:ro", "-v", f"{spool}:{spool}", "-w", str(spool)),
            *(part for key in env for part in ("-e", key)),
            *("--entrypoint", "java", IMAGE, "-cp", "/worker/*:/worker/lib/*", *args),
        ]

    def start(self, spool: Path, env: dict[str, str], *args: str) -> tuple[str, Popen[str]]:
        name = f"usagegate-java-worker-{uuid4().hex[:12]}"
        spool.mkdir(exist_ok=True)
        process = subprocess.Popen(  # noqa: S603 - the worker built below
            self.command(name, spool, env, *args),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if env else None,
            text=True,
            bufsize=1,
            cwd=spool,
            env={**os.environ, **env},
        )
        return name, process

    def kill(self, name: str, process: Popen[str]) -> None:
        """Sends SIGKILL to the JVM itself; killing the docker client would leave it running."""
        if self.executable:
            process.kill()
        else:
            subprocess.run(  # noqa: S603
                ["docker", "kill", name],  # noqa: S607
                capture_output=True,
                timeout=60,
                check=False,
            )


def _installed_java() -> str | None:
    java = shutil.which("java")
    if java is None:
        return None
    # macOS has a stub that only tells the user to install Java.
    settings = subprocess.run(  # noqa: S603
        [java, "-XshowSettings:properties", "-version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    version = re.search(r"java\.specification\.version = (\d+)", settings.stderr)
    return java if version and int(version[1]) >= 17 else None


@pytest.fixture(scope="module")
def worker() -> Java:
    try:
        subprocess.run(  # noqa: S603 - fixed script path
            [str(REPO / "sdks" / "java" / "scripts" / "build_worker.sh")],
            capture_output=True,
            text=True,
            timeout=900,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        message = f"the Java worker cannot be built: {error} {getattr(error, 'stdout', '')}"
        if os.environ.get("USAGEGATE_REQUIRE_JAVA") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return Java(_installed_java())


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


def _run(worker: Java, stack: LocalStack, key: str, spool: Path, **args: Any) -> list[Any]:
    with _worker(worker, spool, _arguments(worker, stack, key, spool, **args)) as (_, process):
        output, _ = process.communicate(timeout=120)
        assert process.returncode == 0, output
    return [json.loads(line) for line in output.splitlines()]


def _arguments(worker: Java, stack: LocalStack, key: str, spool: Path, **args: Any) -> str:
    return json.dumps(
        {
            "server_url": worker.url(stack.url),
            "api_key": key,
            "spool_dir": str(spool),
            "nano": "1000000",
            "timeout_seconds": 10,
            **args,
        }
    )


@contextmanager
def _worker(worker: Java, spool: Path, arguments: str) -> Iterator[tuple[str, Popen[str]]]:
    name, process = worker.start(spool, {}, WORKER)
    with process:
        try:
            _tell(process, arguments)
            yield name, process
        finally:
            if process.poll() is None:
                worker.kill(name, process)


def _read(process: Popen[str]) -> Any:
    assert process.stdout is not None
    line = process.stdout.readline()
    assert line, "the Java worker exited without output"
    return json.loads(line)


def _tell(process: Popen[str], command: str) -> None:
    assert process.stdin is not None
    process.stdin.write(command + "\n")
    process.stdin.flush()


def _spool_files(spool: Path) -> list[Path]:
    return [path for path in spool.rglob("*") if path.is_file()]


def test_java_and_python_share_one_budget(worker: Java, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    project = stack.create_node(org, 20 * USD, parent=root, selector={"project": "mixed"})
    tags = {"project": "mixed"}
    # One spool directory for both languages: neither may touch the files of the other.
    spool = tmp_path / "spool"
    arguments = _arguments(
        worker,
        stack,
        key,
        spool,
        mode="burst",
        count=500,
        nano=str(USD),
        tags=tags,
        customer="cust-A",
        timeout_seconds=BURST_TIMEOUT_S,
    )
    bound = usagegate.Bound.manual(
        nano=USD, provider="openai", api="chat.completions", model="gpt-4o-mini"
    )
    begin = threading.Event()
    admitted: list[usagegate.Reservation] = []
    denied: list[str] = []

    def reserve(ug: usagegate.Client, index: int) -> None:
        begin.wait()
        reservation = ug.reserve(bound, tags={**tags, "worker": "py", "index": str(index)})
        try:
            reservation.open()
            admitted.append(reservation)
        except usagegate.BudgetExceeded as error:
            denied.append(str(error.node))

    with _worker(worker, spool, arguments) as (_, process):
        assert _read(process) == {"waiting": True}
        ug = usagegate.Client(
            server_url=stack.url,
            api_key=key,
            spool_dir=str(spool),
            admission_timeout=float(BURST_TIMEOUT_S),
            customer="cust-A",
        )
        with ThreadPoolExecutor(64) as pool:
            futures = [pool.submit(reserve, ug, index) for index in range(500)]
            _tell(process, "start")
            begin.set()
            for future in futures:
                future.result()
        java = _read(process)

        assert java["errors"] == []
        assert len(java["ids"]) + len(admitted) == 10, (java, len(admitted))
        assert sum(java["denied"].values()) + len(denied) == 990
        assert set(denied) <= {str(root)}
        held = {"held_nano": 10 * USD, "uncertain_nano": 0, "spent_nano": 0}
        for node in (root, project):
            assert held.items() <= stack.counter(org, node).items()
        states = stack.query(
            org,
            "SELECT state, count(*) AS n FROM reservations GROUP BY state ORDER BY state",
        )
        assert states == [{"state": "DENIED", "n": 990}, {"state": "HELD", "n": 10}]

        _tell(process, "release")
        for reservation in admitted:
            reservation.close()
        ug.flush(30)
        ug.close()
        assert _read(process) == {"closed": True}
        assert process.wait(30) == 0

    assert stack.post_all(org) == []
    empty = {"held_nano": 0, "uncertain_nano": 0, "spent_nano": 0}
    for node in (root, project):
        assert empty.items() <= stack.counter(org, node).items()
    assert [path for path in _spool_files(spool) if "javaspool" in path.name] == []


def _event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


STREAM = [
    _event(
        "message_start",
        message={
            "id": "msg_1",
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
    ),
    _event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
    _event("content_block_delta", index=0, delta={"type": "text_delta", "text": "hello"}),
    _event("content_block_stop", index=0),
    _event("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 7}),
    _event("message_stop"),
]


@contextmanager
def _provider(events: list[bytes], *, complete: bool, failures: int = 0) -> Iterator[str]:
    remaining = [failures]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            if remaining[0]:
                remaining[0] -= 1
                self.send_response(500)
                self.send_header("Retry-After-Ms", "1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for event in events:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
            if complete:
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = not complete  # without the last chunk, the client sees a cut

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# What the worker asks for in the mode "stream".
STREAM_REQUEST: dict[str, Any] = {
    "model": "claude-3-5-haiku-latest",
    "max_tokens": 64,
    "messages": [{"role": "user", "content": "hello"}],
}


def _server_bound(stack: LocalStack, key: str, spool: Path) -> int:
    """The bound that Python gets for the request of the worker."""
    ug = usagegate.Client(server_url=stack.url, api_key=key, spool_dir=str(spool))
    try:
        return ug.fetch_quote("anthropic", "messages", STREAM_REQUEST).hold_nano
    finally:
        ug.close()


@pytest.mark.parametrize("stated", [False, True], ids=["measured", "stated"])
@pytest.mark.parametrize(
    ("events", "complete", "state", "spent"),
    [
        # 20 x 800 + 10 x 80 + 7 x 4000 nano-USD
        pytest.param(STREAM, True, "SETTLED_EXACT", 44_800, id="complete"),
        # One output token is proven; the rest of the hold stays uncertain.
        pytest.param(STREAM[:3], False, "PARTIAL", 20_800, id="cut"),
    ],
)
def test_streamed_call_settles(
    worker: Java,
    stack: LocalStack,
    tmp_path: Path,
    *,
    events: list[bytes],
    complete: bool,
    state: str,
    spent: int,
    stated: bool,
) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    bound = 1_000_000 if stated else _server_bound(stack, key, tmp_path / "py")
    with _provider(events, complete=complete) as provider:
        result, closed = _run(
            worker,
            stack,
            key,
            tmp_path / "java",
            mode="stream",
            provider_url=worker.url(provider),
            stated=stated,
        )
    assert closed == {"closed": True}
    assert (result["outcome"], result["text"]) == ("reported", "hello")
    assert result["failed"] == (not complete)
    assert stack.post_all(org) == []
    assert stack.query(org, "SELECT reservation_id, state, bound_nano FROM reservations") == [
        {"reservation_id": UUID(result["id"]), "state": state, "bound_nano": bound}
    ]
    uncertain = 0 if complete else bound - spent
    expected = {"spent_nano": spent, "uncertain_nano": uncertain, "held_nano": 0}
    assert expected.items() <= stack.counter(org, root).items()


def test_retry_tops_up_the_hold(worker: Java, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    bound = _server_bound(stack, key, tmp_path / "py")
    with _provider(STREAM, complete=True, failures=1) as provider:
        result, _closed = _run(
            worker,
            stack,
            key,
            tmp_path / "java",
            mode="stream",
            provider_url=worker.url(provider),
        )
    assert (result["outcome"], result["failed"]) == ("reported", False)
    assert stack.post_all(org) == []
    # The HTTP 500 may have been billed, so the reservation is PARTIAL: everything in the hold for
    # two attempts that is not proven spent stays uncertain (FINANCIAL_INVARIANTS section 2.1).
    expected = {"spent_nano": 44_800, "uncertain_nano": 2 * bound - 44_800, "held_nano": 0}
    assert expected.items() <= stack.counter(org, root).items()


def test_extension_moves_the_deadline(worker: Java, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    stack.create_node(org, 10 * USD, name="root")
    _run(worker, stack, stack.issue_key(org), tmp_path, mode="extend")
    assert stack.query(
        org, "SELECT deadline - created_at > interval '59 minutes' AS extended FROM reservations"
    ) == [{"extended": True}]


def test_strict_budget_refuses_an_unverified_bound(
    worker: Java, stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root", strict=True)
    arguments = _arguments(worker, stack, stack.issue_key(org), tmp_path, mode="burst", count=1)
    with _worker(worker, tmp_path, arguments) as (_, process):
        assert _read(process) == {"waiting": True}
        _tell(process, "start")
        result = _read(process)
        _tell(process, "release")
        assert process.wait(30) == 0
    assert result["ids"] == []
    assert result["denied"] == {}
    assert "HTTP 422, unbounded_request" in result["errors"][0]
    assert stack.counter(org, root)["held_nano"] == 0


def test_strict_call_needs_a_bound_that_the_server_verified(
    worker: Java, stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root")
    with _provider(STREAM, complete=True) as provider:
        result, _closed = _run(
            worker,
            stack,
            stack.issue_key(org),
            tmp_path,
            mode="stream",
            provider_url=worker.url(provider),
            strict=True,
        )
    assert result["refused"], result  # the prices of a new server are not verified
    assert result["text"] == ""
    assert stack.query(org, "SELECT count(*) AS n FROM reservations WHERE state = 'HELD'") == [
        {"n": 0}
    ]
    assert stack.counter(org, root)["held_nano"] == 0


def test_killed_process_is_recovered(worker: Java, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    arguments = _arguments(worker, stack, key, tmp_path, mode="crash")
    with _worker(worker, tmp_path, arguments) as (name, process):
        ids = _read(process)
        worker.kill(name, process)
        assert process.wait(30) == worker.killed
    count = "SELECT count(*) AS n FROM event_inbox"
    assert stack.query(org, count) == [{"n": 0}]
    assert stack.post_all(org) == []
    assert stack.counter(org, root)["held_nano"] == 3_000_000

    for _ in range(2):  # a second restart finds nothing and changes nothing
        assert _run(worker, stack, key, tmp_path, mode="recover") == [{"closed": True}]
        assert stack.query(org, count) == [{"n": 5}]
        assert stack.post_all(org) == []
        # settled: 400 x 150 + 200 x 600. dispatched: may have been billed, so its hold stays
        # until the server's own deadline. admitted: released with proof.
        expected = {"spent_nano": 180_000, "uncertain_nano": 0, "held_nano": 1_000_000}
        assert expected.items() <= stack.counter(org, root).items()
    states = {
        str(row["reservation_id"]): row["state"]
        for row in stack.query(org, "SELECT reservation_id, state FROM reservations")
    }
    assert states[ids["settled"]] == "SETTLED_EXACT"
    assert states[ids["admitted"]] == "RELEASED"
    assert _spool_files(tmp_path) == []


def test_quotes_match_those_of_python(worker: Java, stack: LocalStack, tmp_path: Path) -> None:
    messages = [
        {"role": "system", "content": "Übersetze"},
        {"role": "user", "content": "héllo 漢字"},
    ]
    chat, responses = ("openai", "chat.completions"), ("openai", "responses")
    anthropic = ("anthropic", "messages")
    cached = [{"type": "text", "text": "x" * 5000, "cache_control": {"type": "ephemeral"}}]
    requests: list[tuple[tuple[str, str], dict[str, Any]]] = [
        (chat, {"model": "gpt-4o-mini", "messages": messages, "max_completion_tokens": 100}),
        (chat, {"model": "gpt-4o", "messages": messages, "max_tokens": 9, "n": 3}),
        (chat, {"model": "gpt-4.1", "messages": messages}),
        (chat, {"model": "o3", "messages": messages, "service_tier": "flex"}),
        (chat, {"model": "gpt-4o-mini", "messages": messages, "web_search_options": {}}),
        (responses, {"model": "gpt-4.1-mini", "input": "hi", "max_output_tokens": 50}),
        (responses, {"model": "gpt-4.1", "input": messages, "instructions": "be brief"}),
        (responses, {"model": "gpt-4o", "input": "hi", "previous_response_id": "resp_1"}),
        (("openai", "embeddings"), {"model": "text-embedding-3-large", "input": ["a", "bc"]}),
        (("openai", "embeddings"), {"model": "text-embedding-3-small", "input": [1, 2, 3]}),
        (anthropic, {"model": "claude-3-5-haiku-latest", "messages": messages, "max_tokens": 10}),
        (
            anthropic,
            {
                "model": "claude-sonnet-4-5",
                "system": cached,
                "messages": [{"role": "user", "content": "y" * 250_000}],
                "max_tokens": 1000,
            },
        ),
        (
            anthropic,
            {
                "model": "claude-opus-4-6",
                "messages": messages,
                "max_tokens": 10,
                "inference_geo": "us",
            },
        ),
        (anthropic, {**STREAM_REQUEST, "fallbacks": [{"model": "claude-opus-4-6"}]}),
        (
            ("google", "generate_content"),
            {
                "model": "gemini-2.5-flash",
                "contents": "hi",
                "config": {"maxOutputTokens": 9, "responseModalities": ["TEXT", "IMAGE"]},
            },
        ),
        (chat, {"model": "no-such-model", "messages": messages, "max_tokens": 9}),
    ]
    org = stack.create_org()
    stack.create_node(org, 10 * USD, name="root")
    key = stack.issue_key(org)
    quotes, _closed = _run(
        worker,
        stack,
        key,
        tmp_path / "java",
        mode="quote",
        requests=[{"provider": p, "api": a, "body": body} for (p, a), body in requests],
    )
    ug = usagegate.Client(server_url=stack.url, api_key=key, spool_dir=str(tmp_path / "py"))
    try:
        for ((provider, api), body), java in zip(requests, quotes, strict=True):
            expected: dict[str, Any]
            try:
                python = ug.fetch_quote(provider, api, body)
            except usagegate.UnboundedRequest as error:
                expected = {"refused": list(error.reasons)}
            else:
                expected = {
                    "hold_nano": str(python.hold_nano),
                    "quality": python.quality,
                    "reasons": list(python.reasons),
                }
            assert expected.items() <= java.items(), body
    finally:
        ug.close()


EXAMPLES = "io.github.yazeedx0.usagegate.examples."


@pytest.mark.parametrize(
    ("example", "output", "hosts", "booked"),
    [
        ("OpenAiChat", "ok", {"OPENAI_BASE_URL": "/v1", "OPENAI_API_KEY": None}, "spent_nano"),
        # The fake sends one "ok" for each of its five output tokens. It does not say which service
        # tier or region it used, and prices depend on them, so the server books no exact cost.
        (
            "AnthropicStreamKt",
            "ok" * 5,
            {"ANTHROPIC_BASE_URL": "", "ANTHROPIC_API_KEY": None},
            "uncertain_nano",
        ),
        ("CustomProvider", "settled: EXACT", {}, "spent_nano"),
    ],
)
def test_examples_run_without_a_paid_call(
    worker: Java,
    stack: LocalStack,
    tmp_path: Path,
    example: str,
    output: str,
    hosts: dict[str, str | None],
    booked: str,
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root")
    fake = FakeProvider()
    config = uvicorn.Config(fake.asgi, interface="asgi3", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert time.monotonic() < deadline, "the fake provider did not start"
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        env = {
            "USAGEGATE_URL": worker.url(stack.url),
            "USAGEGATE_API_KEY": stack.issue_key(org),
            **{
                name: "fake" if path is None else worker.url(f"http://127.0.0.1:{port}{path}")
                for name, path in hosts.items()
            },
        }
        name, process = worker.start(tmp_path, env, EXAMPLES + example)
        with process:
            try:
                stdout, stderr = process.communicate(timeout=120)
            finally:
                if process.poll() is None:
                    worker.kill(name, process)
    finally:
        server.should_exit = True
        thread.join()
    assert process.returncode == 0, stderr
    assert stdout.strip() == output
    assert len(fake.billing) == (1 if hosts else 0)
    assert stack.post_all(org) == []
    counter = stack.counter(org, root)
    amounts = {name: counter[name] for name in ("held_nano", "spent_nano", "uncertain_nano")}
    assert [name for name, nano in amounts.items() if nano] == [booked], (amounts, stderr)
