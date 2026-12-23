# ruff: noqa: S101, PLR2004, PLR0917 - as pyproject.toml ignores them in tests
import json
import os
import signal
import subprocess
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from testing.stack import LocalStack

import usagegate

# The Go SDK against the real server, PostgreSQL and settlement poster. The provider is a local
# fake; nothing external is called. Run: uv run pytest testing/cross_language/go

REPO = Path(__file__).resolve().parents[3]
USD = 10**9
BURST_TIMEOUT_S = 60


@pytest.fixture(scope="module")
def worker() -> str:
    try:
        built = subprocess.run(  # noqa: S603 - fixed script path
            [str(REPO / "sdks" / "go" / "scripts" / "build_worker.sh")],
            capture_output=True,
            text=True,
            timeout=900,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        message = f"the Go worker cannot be built: {error} {getattr(error, 'stderr', '')}"
        if os.environ.get("USAGEGATE_REQUIRE_GO") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return built.stdout.strip().splitlines()[-1]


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


def _run(worker: str, stack: LocalStack, key: str, spool: Path, **args: Any) -> list[Any]:
    completed = subprocess.run(  # noqa: S603 - the worker built above
        [worker, _arguments(stack, key, spool, **args)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return [json.loads(line) for line in completed.stdout.splitlines()]


def _arguments(stack: LocalStack, key: str, spool: Path, **args: Any) -> str:
    return json.dumps(
        {
            "server_url": stack.url,
            "api_key": key,
            "spool_dir": str(spool),
            "nano": "1000000",
            "timeout_seconds": 10,
            **args,
        }
    )


@contextmanager
def _worker(worker: str, arguments: str) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen(  # noqa: S603 - the worker built above
        [worker, arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    ) as process:
        try:
            yield process
        finally:
            process.kill()


def _read(process: subprocess.Popen[str]) -> Any:
    assert process.stdout is not None
    line = process.stdout.readline()
    assert line, "the Go worker exited without output"
    return json.loads(line)


def _tell(process: subprocess.Popen[str], command: str) -> None:
    assert process.stdin is not None
    process.stdin.write(command + "\n")
    process.stdin.flush()


def _spool_files(spool: Path) -> list[Path]:
    return [path for path in spool.rglob("*") if path.is_file()]


def test_go_and_python_share_one_budget(worker: str, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    project = stack.create_node(org, 20 * USD, parent=root, selector={"project": "mixed"})
    tags = {"project": "mixed"}
    # One spool directory for both languages: neither may touch the files of the other.
    spool = tmp_path / "spool"
    arguments = _arguments(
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

    with _worker(worker, arguments) as process:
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
        go = _read(process)

        assert go["errors"] == []
        assert len(go["ids"]) + len(admitted) == 10, (go, len(admitted))
        assert sum(go["denied"].values()) + len(denied) == 990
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
    assert [path for path in _spool_files(spool) if "gospool" in path.name] == []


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


@pytest.mark.parametrize(
    ("events", "state", "spent", "uncertain"),
    [
        # 20 x 800 + 10 x 80 + 7 x 4000 nano-USD
        pytest.param(STREAM, "SETTLED_EXACT", 44_800, 0, id="complete"),
        # One output token is proven; the rest of the $0.001 hold stays uncertain.
        pytest.param(STREAM[:3], "PARTIAL", 20_800, 979_200, id="cut"),
    ],
)
def test_streamed_call_settles(
    worker: str,
    stack: LocalStack,
    tmp_path: Path,
    events: list[bytes],
    state: str,
    spent: int,
    uncertain: int,
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root")
    complete = events is STREAM
    with _provider(events, complete=complete) as provider:
        result, closed = _run(
            worker, stack, stack.issue_key(org), tmp_path, mode="stream", provider_url=provider
        )
    assert closed == {"closed": True}
    assert (result["outcome"], result["text"]) == ("reported", "hello")
    assert ("error" in result) != complete
    assert stack.post_all(org) == []
    assert stack.query(org, "SELECT reservation_id, state FROM reservations") == [
        {"reservation_id": UUID(result["id"]), "state": state}
    ]
    expected = {"spent_nano": spent, "uncertain_nano": uncertain, "held_nano": 0}
    assert expected.items() <= stack.counter(org, root).items()


# What the worker streams: "hello" to claude-3-5-haiku-latest, with 64 output tokens at most.
STREAMED = {
    "model": "claude-3-5-haiku-latest",
    "max_tokens": 64,
    "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
}


def test_server_bounds_and_prices_a_measured_call(
    worker: str, stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    with (
        _provider(STREAM, complete=True) as provider,
        usagegate.Client(server_url=stack.url, api_key=key, spool_dir=str(tmp_path / "py")) as ug,
    ):
        bound = ug.fetch_quote("anthropic", "messages", STREAMED)
        result, _closed = _run(
            worker, stack, key, tmp_path / "go", mode="stream", nano="0", provider_url=provider
        )
    assert (result["outcome"], result["text"]) == ("reported", "hello")
    assert stack.query(org, "SELECT bound_nano, bound_quality FROM reservations") == [
        {"bound_nano": bound.hold_nano, "bound_quality": bound.quality}
    ]
    assert stack.post_all(org) == []
    expected = {"spent_nano": 44_800, "uncertain_nano": 0, "held_nano": 0}
    assert expected.items() <= stack.counter(org, root).items()


def test_server_prices_reports_of_other_apis(
    worker: str, stack: LocalStack, tmp_path: Path
) -> None:
    contents = [{"role": "user", "parts": [{"text": "hi"}]}]
    chat = {"model": "gpt-4o-mini", "messages": [], "max_tokens": 9}
    counters = {
        "prompt_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 3},
        "completion_tokens": 4,
        "total_tokens": 14,
    }
    gemini = {"promptTokenCount": 100, "candidatesTokenCount": 10, "thoughtsTokenCount": 5}
    calls: list[tuple[str, str, dict[str, Any], dict[str, Any], int | None]] = [
        (
            "openai",
            "chat.completions",
            chat,
            {"model": "gpt-4o-mini-2024-07-18", "service_tier": "default", "usage": counters},
            7 * 150 + 3 * 75 + 4 * 600,
        ),
        (
            "openai",
            "embeddings",
            {"model": "text-embedding-3-small", "input": "hi"},
            {"model": "text-embedding-3-small", "usage": {"prompt_tokens": 2, "total_tokens": 2}},
            2 * 20,
        ),
        (
            "google",
            "generate_content",
            {
                "model": "gemini-2.5-flash",
                "contents": contents,
                "generationConfig": {"maxOutputTokens": 20},
            },
            {
                "modelVersion": "gemini-2.5-flash",
                "usageMetadata": {**gemini, "totalTokenCount": 115},
            },
            100 * 300 + 15 * 2500,
        ),
        # Without usage, the cost is unknown and the whole hold stays uncertain.
        ("openai", "chat.completions", chat, {"model": "gpt-4o-mini"}, None),
    ]
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root")
    settled, _closed = _run(
        worker,
        stack,
        stack.issue_key(org),
        tmp_path,
        mode="settle",
        requests=[
            {"provider": provider, "api": api, "body": body, "response": response}
            for provider, api, body, response, _price in calls
        ],
    )
    assert {call["outcome"] for call in settled} == {"reported"}
    assert stack.post_all(org) == []
    states = {
        str(row["reservation_id"]): (row["bound_nano"], row["state"])
        for row in stack.query(org, "SELECT reservation_id, bound_nano, state FROM reservations")
    }
    for call, (*_request, price) in zip(settled, calls, strict=True):
        state = "UNCERTAIN" if price is None else "SETTLED_EXACT"
        assert states[call["id"]] == (int(call["bound"]), state)
    expected = {
        "spent_nano": sum(price or 0 for *_request, price in calls),
        "uncertain_nano": int(settled[-1]["bound"]),
        "held_nano": 0,
    }
    assert expected.items() <= stack.counter(org, root).items()


def test_retry_tops_up_the_hold(worker: str, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root")
    with _provider(STREAM, complete=True, failures=1) as provider:
        result, _closed = _run(
            worker, stack, stack.issue_key(org), tmp_path, mode="stream", provider_url=provider
        )
    assert result["outcome"] == "reported"
    assert "error" not in result
    assert stack.post_all(org) == []
    # The HTTP 500 may have been billed, so the reservation is PARTIAL: everything in the topped-up
    # hold of $0.002 that is not proven spent stays uncertain (FINANCIAL_INVARIANTS section 2.1).
    expected = {"spent_nano": 44_800, "uncertain_nano": 1_955_200, "held_nano": 0}
    assert expected.items() <= stack.counter(org, root).items()


def test_extension_moves_the_deadline(worker: str, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    stack.create_node(org, 10 * USD, name="root")
    _run(worker, stack, stack.issue_key(org), tmp_path, mode="extend")
    assert stack.query(
        org, "SELECT deadline - created_at > interval '59 minutes' AS extended FROM reservations"
    ) == [{"extended": True}]


def test_strict_budget_refuses_an_unverified_bound(
    worker: str, stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root", strict=True)
    arguments = _arguments(stack, stack.issue_key(org), tmp_path, mode="burst", count=1)
    with _worker(worker, arguments) as process:
        assert _read(process) == {"waiting": True}
        _tell(process, "start")
        result = _read(process)
        _tell(process, "release")
        assert process.wait(30) == 0
    assert result["ids"] == []
    assert result["denied"] == {}
    assert "HTTP 422, unbounded_request" in result["errors"][0]
    assert stack.counter(org, root)["held_nano"] == 0


def test_strict_budget_refuses_an_unverified_request(
    worker: str, stack: LocalStack, tmp_path: Path
) -> None:
    org = stack.create_org()
    root = stack.create_node(org, 10 * USD, name="root", strict=True)
    with _provider([], complete=True) as provider:  # a call that reached it would not fail
        result, _closed = _run(
            worker,
            stack,
            stack.issue_key(org),
            tmp_path,
            mode="stream",
            nano="0",
            provider_url=provider,
        )
    assert "prices are not provider-verified" in result["error"]
    assert "outcome" not in result
    assert stack.counter(org, root)["held_nano"] == 0


def test_killed_process_is_recovered(worker: str, stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    with _worker(worker, _arguments(stack, key, tmp_path, mode="crash")) as process:
        ids = _read(process)
        process.send_signal(signal.SIGKILL)
        assert process.wait(30) == -signal.SIGKILL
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


def test_quotes_of_both_languages_agree(worker: str, stack: LocalStack, tmp_path: Path) -> None:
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
    ]
    org = stack.create_org()
    stack.create_node(org, 10 * USD, name="root")
    key = stack.issue_key(org)
    quotes, _closed = _run(
        worker,
        stack,
        key,
        tmp_path / "go",
        mode="quote",
        requests=[{"provider": p, "api": a, "body": body} for (p, a), body in requests],
    )
    ug = usagegate.Client(server_url=stack.url, api_key=key, spool_dir=str(tmp_path / "py"))
    try:
        for ((provider, api), body), go in zip(requests, quotes, strict=True):
            try:
                python = ug.fetch_quote(provider, api, body)
            except usagegate.UnboundedRequest:
                assert "error" in go, body
                continue
            assert (go["hold"], go["quality"]) == (str(python.hold_nano), python.quality), body
            assert tuple(go["reasons"]) == python.reasons, body
    finally:
        ug.close()
