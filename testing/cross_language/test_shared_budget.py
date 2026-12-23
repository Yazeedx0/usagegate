# ruff: noqa: S101, PLR2004 - as pyproject.toml ignores them in tests
import json
import subprocess
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from testing.cross_language.java.test_java import Java, _installed_java, _worker
from testing.stack import LocalStack

import usagegate

# One budget, four languages at the same time, against the real server and PostgreSQL. Needs Docker
# and the built TypeScript SDK. Run: uv run pytest testing/cross_language/test_shared_budget.py

REPO = Path(__file__).resolve().parents[2]
USD = 10**9
EACH = 250
TIMEOUT_S = 60


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    try:
        running = start_cluster()
    except PostgresUnavailableError as error:
        pytest.skip(f"PostgreSQL unavailable: {error}")
    yield running
    running.stop()


@pytest.fixture(scope="module")
def stack(cluster: Cluster) -> Iterator[LocalStack]:
    local = LocalStack(create_database(cluster))
    local.start()
    yield local
    local.stop()


@pytest.fixture(scope="module")
def go() -> str:
    return _build("go").splitlines()[-1]


@pytest.fixture(scope="module")
def java() -> Java:
    _build("java")
    return Java(_installed_java())


def _build(language: str) -> str:
    built = subprocess.run(  # noqa: S603 - fixed script path
        [str(REPO / "sdks" / language / "scripts" / "build_worker.sh")],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if built.returncode:
        pytest.skip(f"the {language} worker cannot be built: {built.stderr or built.stdout}")
    return built.stdout.strip()


class Burst:
    """A worker process that waits, reserves many times at once, and releases when told."""

    def __init__(self, process: "subprocess.Popen[str]") -> None:
        self.process = process

    def read(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        assert line, "the worker exited without output"
        answer: dict[str, Any] = json.loads(line)
        return answer

    def tell(self, line: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()


@contextmanager
def _started(*command: str) -> Iterator[Burst]:
    with subprocess.Popen(  # noqa: S603 - the workers built above
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1
    ) as process:
        try:
            yield Burst(process)
        finally:
            process.kill()


@contextmanager
def _workers(
    stack: LocalStack, key: str, go: str, java: Java, spools: Path
) -> Iterator[dict[str, Burst]]:
    """The TypeScript, Go and Java workers, each with an open client that waits for "start"."""
    common = {"mode": "burst", "count": EACH, "nano": str(USD), "tags": {"project": "mixed"}}
    snake = {**common, "api_key": key, "timeout_seconds": TIMEOUT_S}
    typescript = {
        **common,
        "apiKey": key,
        "admissionTimeoutMs": TIMEOUT_S * 1000,
        "serverUrl": stack.url,
        "spoolDir": str(spools / "typescript"),
    }
    golang = {**snake, "server_url": stack.url, "spool_dir": str(spools / "go")}
    jvm = {**snake, "server_url": java.url(stack.url), "spool_dir": str(spools / "java")}
    script = str(REPO / "testing" / "cross_language" / "ts_sdk.mjs")
    with (
        _started("node", script, json.dumps(typescript)) as node_worker,
        _started(go, json.dumps(golang)) as go_worker,
        _worker(java, spools / "java", json.dumps(jvm)) as (_, java_process),
    ):
        workers = {"typescript": node_worker, "go": go_worker, "java": Burst(java_process)}
        for worker in workers.values():
            worker.read()
        yield workers


def test_four_languages_share_ten_dollars(
    stack: LocalStack, go: str, java: Java, tmp_path: Path
) -> None:
    org, other = stack.create_org(), stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10 * USD, name="root")
    project = stack.create_node(org, 20 * USD, parent=root, selector={"project": "mixed"})
    untouched = stack.create_node(other, 10 * USD, name="root")
    bound = usagegate.Bound.manual(
        nano=USD, provider="openai", api="chat.completions", model="gpt-4o-mini"
    )
    begin = threading.Event()

    def reserve(index: int) -> usagegate.Reservation | None:
        begin.wait()
        reservation = ug.reserve(bound, tags={"project": "mixed", "index": str(index)})
        try:
            reservation.open()
        except usagegate.BudgetExceeded:
            return None
        return reservation

    with (
        _workers(stack, key, go, java, tmp_path) as workers,
        usagegate.Client(
            server_url=stack.url,
            api_key=key,
            spool_dir=str(tmp_path / "python"),
            admission_timeout=float(TIMEOUT_S),
        ) as ug,
    ):
        with ThreadPoolExecutor(64) as pool:
            futures = [pool.submit(reserve, index) for index in range(EACH)]
            for worker in workers.values():
                worker.tell("start")
            begin.set()
            python = [r for future in futures if (r := future.result()) is not None]
        results = {language: worker.read() for language, worker in workers.items()}

        # A failure of the infrastructure is not a denial: there must be none.
        assert [result["errors"] for result in results.values()] == [[], [], []]
        admitted = [str(reservation.reservation_id) for reservation in python]
        admitted += [value for result in results.values() for value in result["ids"]]
        assert len(admitted) == len(set(admitted)) == 10
        for node in (root, project):
            assert _amounts(stack, org, node) == (10 * USD, 0, 0)
        states = stack.query(
            org, "SELECT state, count(*) AS n FROM reservations GROUP BY state ORDER BY state"
        )
        assert states == [{"state": "DENIED", "n": 990}, {"state": "HELD", "n": 10}]
        stored = stack.query(org, "SELECT reservation_id FROM reservations WHERE state = 'HELD'")
        assert {str(row["reservation_id"]) for row in stored} == set(admitted)

        for worker in workers.values():
            worker.tell("release")
        for reservation in python:
            reservation.close()
        assert ug.flush(30)
        for worker in workers.values():
            assert worker.process.wait(60) == 0

    assert stack.post_all(org) == []  # the audit finds no difference
    for node in (root, project):
        assert _amounts(stack, org, node) == (0, 0, 0)
    assert stack.query(other, "SELECT count(*) AS n FROM reservations") == [{"n": 0}]
    assert _amounts(stack, other, untouched) == (0, 0, 0)


def _amounts(stack: LocalStack, org: UUID, node: UUID) -> tuple[int, int, int]:
    counter = stack.counter(org, node)
    return counter["held_nano"], counter["uncertain_nano"], counter["spent_nano"]
