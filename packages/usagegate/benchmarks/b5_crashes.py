import argparse
import asyncio
import json
import os
import platform
import signal
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import openai

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
# macOS: httpx's proxy discovery otherwise loads the SystemConfiguration framework in the
# parent, which is not fork-safe (children segfault). An explicit environment avoids it.
os.environ.setdefault("no_proxy", "*")

from testing.fake_provider import FakeProvider  # noqa: E402
from testing.stack import LocalStack  # noqa: E402

import usagegate  # noqa: E402
from usagegate.lifecycle import CallState  # noqa: E402
from usagegate.shipping import ingest_client  # noqa: E402
from usagegate_core.spool import Shipper, Spool  # noqa: E402

# B5: SIGKILL a client process at each O-pair checkpoint of a guarded
# call (FAILURE_SEMANTICS §2.1), adopt its intact spool from a fresh process, ship it to the
# real API, run the real poster, and compare every reservation with the crash matrix (§2.4).

CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}
CHECKPOINTS = ("O1-O2", "O2-O3", "O3-O4", "O4-O5", "O5-O6")
EXPECTED_STATE = {
    # Adopted spool proves no intent → released with proof.
    "O1-O2": "RELEASED",
    # Intent without outcome: dispatch cannot be excluded → hold stays (HELD until the lease
    # deadline, then UNCERTAIN by the sweeper); never released.
    "O2-O3": "HELD",
    "O3-O4": "HELD",
    "O4-O5": "HELD",
    # Settlement in the spool ships after adoption → exact.
    "O5-O6": "SETTLED_EXACT",
}


def _die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _crash(*_args: object, **_kwargs: object) -> None:
    _die()


def _install(checkpoint: str, fake: FakeProvider) -> None:
    """Arrange for this (child) process to SIGKILL itself at ``checkpoint``."""
    begin: Callable[..., Any] = CallState.begin_attempt
    close: Callable[..., Any] = CallState.close
    if checkpoint == "O1-O2":
        CallState.begin_attempt = _crash  # type: ignore[method-assign,assignment]
    elif checkpoint == "O2-O3":

        def after_intent(self: CallState, *a: Any, **k: Any) -> Any:
            begin(self, *a, **k)
            _die()

        CallState.begin_attempt = after_intent  # type: ignore[method-assign]
    elif checkpoint == "O3-O4":
        original = fake.reply

        def sent(*a: Any, **k: Any) -> Any:
            original(*a, **k)  # the provider received (and billed) the request
            _die()

        fake.reply = sent  # type: ignore[method-assign]
    elif checkpoint == "O4-O5":
        CallState.close = _crash  # type: ignore[method-assign]
    else:

        def after_settle(self: CallState, *a: Any, **k: Any) -> Any:
            close(self, *a, **k)
            _die()

        CallState.close = after_settle  # type: ignore[method-assign]


def _child(checkpoint: str, url: str, key: str, spool_dir: Path, billing: Path) -> None:
    fake = FakeProvider()
    _install(checkpoint, fake)
    sdk = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )
    ug = usagegate.Client(server_url=url, api_key=key, spool_dir=spool_dir, ship=False)
    try:
        ug.openai.chat(sdk, **CHAT)
    except BaseException as error:  # noqa: BLE001 - reported to the parent, then exit
        billing.write_text(json.dumps({"unexpected": repr(error)}))
        os._exit(3)
    billing.write_text(json.dumps({"unexpected": "returned without reaching the checkpoint"}))
    os._exit(3)


async def _ship(directory: Path, url: str, key: str) -> int:
    shipped = 0
    for spool in Spool.adopt_available(directory):
        try:
            async with ingest_client(url, key, 10.0) as client:
                shipper = Shipper(spool, client)
                while (count := await shipper.once()) > 0:
                    shipped += count
        finally:
            if not spool.retire():
                spool.close()
    return shipped


def run_checkpoint(stack: LocalStack, checkpoint: str, runs: int, work: Path) -> dict[str, Any]:
    org = stack.create_org()
    key = stack.issue_key(org)
    root = stack.create_node(org, 10**15, name="root")
    spool_dir = work / checkpoint
    spool_dir.mkdir(parents=True)
    killed = 0
    exits: Counter[str] = Counter()
    adoption_ms: list[float] = []
    for n in range(runs):
        marker = work / f"{checkpoint}-{n}.json"
        pid = os.fork()
        if pid == 0:  # child
            try:
                _child(checkpoint, stack.url, key, spool_dir, marker)
            finally:
                os._exit(4)
        _, status = os.waitpid(pid, 0)
        if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL:
            killed += 1
        else:
            exits[f"exit={os.waitstatus_to_exitcode(status)}"] += 1
        started = time.perf_counter()
        asyncio.run(_ship(spool_dir, stack.url, key))
        adoption_ms.append((time.perf_counter() - started) * 1000)
    posted_at = time.perf_counter()
    differences = stack.post_all(org)
    post_s = time.perf_counter() - posted_at
    states = Counter(
        row["state"]
        for row in stack.query(org, "SELECT state FROM reservations WHERE org_id = %s", org)
    )
    counter = stack.counter(org, root)
    reservations = sum(states.values())
    expected = EXPECTED_STATE[checkpoint]
    matches = states.get(expected, 0)
    return {
        "checkpoint": checkpoint,
        "runs": runs,
        "killed_by_sigkill": killed,
        "other_exits": dict(exits),
        "reservations": reservations,
        "expected_state": expected,
        "states": dict(states),
        "matrix_match_pct": round(100 * matches / runs, 3) if runs else 0.0,
        "audit_differences": len(differences),
        "counter": {k: (None if v is None else int(v)) for k, v in counter.items()},
        "adoption_ship_ms": {
            "p50": round(statistics.median(adoption_ms), 2),
            "p99": round(sorted(adoption_ms)[int(0.99 * (len(adoption_ms) - 1))], 2),
            "max": round(max(adoption_ms), 2),
        },
        "post_all_s": round(post_s, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1000)
    parser.add_argument("--checkpoint", choices=CHECKPOINTS, action="append")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(REPO / "packages" / "usagegate-server" / "tests"))
    from pg_harness import create_database, start_cluster  # noqa: PLC0415

    cluster = start_cluster()
    stack = LocalStack(create_database(cluster))
    stack.start()
    work = Path(os.environ.get("TMPDIR", "/tmp")) / f"b5-{os.getpid()}"  # noqa: S108
    results = []
    try:
        for checkpoint in args.checkpoint or CHECKPOINTS:
            result = run_checkpoint(stack, checkpoint, args.runs, work)
            print(json.dumps(result), flush=True)
            results.append(result)
    finally:
        stack.stop()
        cluster.stop()
    report = {
        "benchmark": "B5",
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "host": {"platform": platform.platform(), "python": platform.python_version(),
                 "cpus": os.cpu_count()},
        "results": results,
    }  # fmt: skip
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + "\n")
    ok = all(
        r["matrix_match_pct"] == 100.0 and r["killed_by_sigkill"] == r["runs"]
        and r["audit_differences"] == 0
        for r in results
    )  # fmt: skip
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
