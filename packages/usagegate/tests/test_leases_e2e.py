import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pg_harness import Cluster, PostgresUnavailableError, create_database, start_cluster
from sdk_harness import manual
from testing.stack import LocalStack

import usagegate
from usagegate.errors import EnforcementUnavailable

# Client leases and fail_open with every real component: the SDK with its shipper thread, the
# API process, PostgreSQL and the settlement poster. An outage is the API process being gone.

USD = 10**9
BOUND = USD // 100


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


@pytest.fixture(autouse=True)
def running(stack: LocalStack) -> Iterator[None]:
    yield
    if stack._server is None:
        stack.start()


def eventually(condition: Callable[[], bool], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def connect(stack: LocalStack, org: uuid.UUID, spool: Path, **options: Any) -> usagegate.Client:
    return usagegate.Client(
        server_url=stack.url,
        api_key=stack.issue_key(org),
        spool_dir=spool,
        admission_timeout=0.2,
        **options,
    )


def call(ug: usagegate.Client) -> None:
    with ug.reserve(manual(BOUND)) as reservation:
        for attempt in reservation.attempts():
            with attempt:
                pass
        reservation.settle(None)


def leased(stack: LocalStack, amount: int, limit: int = USD) -> tuple[uuid.UUID, uuid.UUID]:
    org = stack.create_org()
    node = stack.create_node(org, limit)
    stack.set_failure_policy(org, node, "client_lease", amount=amount, ttl=600, percent=100)
    return org, node


def warm(ug: usagegate.Client) -> None:
    call(ug)
    eventually(lambda: ug.enforcement_status().leases == 1)


@pytest.mark.invariant("LS1", "LS3")
def test_calls_continue_within_the_lease_during_an_outage(
    stack: LocalStack, tmp_path: Path
) -> None:
    org, node = leased(stack, 5 * BOUND)
    with connect(stack, org, tmp_path / "spool", client_leases=True) as ug:
        warm(ug)
        stack.stop_api()
        for _ in range(5):
            call(ug)
        with pytest.raises(EnforcementUnavailable):
            call(ug)
        stack.start()
        assert ug.flush(30)
    assert stack.post_all(org) == []
    counter = stack.counter(org, node)
    # Every call kept its bound (usage was never reported) and the leases left nothing behind.
    assert counter["uncertain_nano"] == 6 * BOUND
    assert counter["held_nano"] == 0
    states = stack.query(org, "SELECT DISTINCT state FROM reservations WHERE kind='client_lease'")
    assert states == [{"state": "RELEASED"}]
    assert list((tmp_path / "spool").glob("*.sqlite3")) == []  # retired


def test_a_process_without_a_lease_fails_closed_during_an_outage(
    stack: LocalStack, tmp_path: Path
) -> None:
    org, _ = leased(stack, 5 * BOUND)
    stack.stop_api()
    with (
        connect(stack, org, tmp_path / "spool", client_leases=True, fail_open=True) as ug,
        pytest.raises(EnforcementUnavailable, match="fail_closed"),
    ):
        call(ug)


CRASH = """
import os, sys, time
sys.path[:0] = sys.argv[4:]
import usagegate
from usagegate import Bound
bound = Bound.manual(nano=int(sys.argv[3]), provider="openai", api="chat.completions",
                     model="gpt-4o-mini")
ug = usagegate.Client(server_url=sys.argv[1], api_key=os.environ["KEY"], spool_dir=sys.argv[2],
                       client_leases=True)
def call(crash=False):
    with ug.reserve(bound) as reservation:
        for attempt in reservation.attempts():
            with attempt:
                if crash:
                    os._exit(9)
        reservation.settle(None)
call()
while not ug.enforcement_status().leases:
    time.sleep(0.01)
call()
call(crash=True)
"""


@pytest.mark.invariant("LS3", "S6")
def test_a_crashed_holder_strands_its_lease_until_adoption(
    stack: LocalStack, tmp_path: Path
) -> None:
    org, node = leased(stack, 50 * BOUND)
    spool = tmp_path / "spool"
    result = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", CRASH, stack.url, str(spool), str(BOUND)],
        env={**os.environ, "KEY": stack.issue_key(org)},
        check=False,
        timeout=60,
    )
    assert result.returncode == 9
    assert stack.post_all(org) == []
    counter = stack.counter(org, node)
    assert counter["held_nano"] + counter["uncertain_nano"] >= 50 * BOUND  # stranded, visible
    with connect(stack, org, spool) as successor:  # adopts, with leases disabled
        assert successor.runtime.spool is not None
        eventually(lambda: len(list(spool.glob("*.sqlite3"))) == 1)
    assert stack.post_all(org) == []
    counter = stack.counter(org, node)
    # The two finished calls are uncertain; the one that died in flight keeps its own hold.
    assert (counter["held_nano"], counter["uncertain_nano"]) == (BOUND, 2 * BOUND)


def test_an_administrator_can_stop_a_holder(stack: LocalStack, tmp_path: Path) -> None:
    """Lowering the policy reaches holders at their next renewal; until then they are bounded."""
    org, node = leased(stack, 50 * BOUND)
    stack.set_failure_policy(org, node, "client_lease", amount=50 * BOUND, ttl=30, percent=100)
    with connect(stack, org, tmp_path / "spool", client_leases=True) as ug:
        warm(ug)
        call(ug)
        stack.set_failure_policy(org, node, "fail_closed")
        eventually(lambda: ug.enforcement_status().leases == 0, timeout=25)
        assert ug.flush(30)
    assert stack.post_all(org) == []
    assert stack.counter(org, node)["held_nano"] == 0


def test_fail_open_is_measured_and_alerted(stack: LocalStack, tmp_path: Path) -> None:
    org = stack.create_org()
    node = stack.create_node(org, 3 * BOUND)
    stack.set_failure_policy(org, node, "fail_open")
    with connect(stack, org, tmp_path / "spool", fail_open=True) as ug:
        call(ug)
        manager = ug.runtime.leases
        assert manager is not None
        eventually(lambda: manager.policy({}) == "fail_open")
        stack.stop_api()
        for _ in range(10):
            call(ug)
        assert ug.enforcement_status().fail_open_active
        stack.start()
        eventually(lambda: not ug.enforcement_status().fail_open_active, timeout=30)
        assert ug.flush(30)
        stack.post_all(org)
        with pytest.raises(usagegate.BudgetExceeded):
            call(ug)  # the overshoot is counted: enforcement refuses the next call
    assert stack.post_all(org) == []
    assert stack.counter(org, node)["uncertain_nano"] == 11 * BOUND
    alerts = stack.query(org, "SELECT kind, count(*) AS n FROM alert_outbox GROUP BY 1")
    assert {"kind": "fail_open_activated", "n": 1} in alerts
