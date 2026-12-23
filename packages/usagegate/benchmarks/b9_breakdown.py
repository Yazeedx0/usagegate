import argparse
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import openai

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
os.environ.setdefault("no_proxy", "*")

from testing.fake_provider import FakeProvider  # noqa: E402
from testing.stack import LocalStack  # noqa: E402

import usagegate  # noqa: E402
from usagegate_core.admission import new_reservation_id  # noqa: E402
from usagegate_core.spool import Spool  # noqa: E402

# Attribution for B9 (docs/benchmarks/B9_OVERHEAD.md): cost of one durable spool commit, the
# number of durable commits per successful guarded call, and the guarded call with the
# background shipper off and on.

CHAT: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}


def percentiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000, 3)

    return {"p50_ms": at(0.50), "p95_ms": at(0.95), "p99_ms": at(0.99), "max_ms": at(1.0)}


def measure(call: Callable[[], object], n: int, warmup: int) -> dict[str, float]:
    for _ in range(warmup):
        call()
    samples = []
    for _ in range(n):
        started = time.perf_counter()
        call()
        samples.append(time.perf_counter() - started)
    return percentiles(samples)


@contextmanager
def counting_commits() -> Iterator[list[int]]:
    """Count durable spool transactions (each one commits with a full fsync)."""
    original = Spool._transaction
    count = [0]

    @contextmanager
    def counted(self: Spool) -> Iterator[None]:
        with original(self):
            yield
        count[0] += 1

    Spool._transaction = counted  # type: ignore[method-assign]
    try:
        yield count
    finally:
        Spool._transaction = original  # type: ignore[method-assign]


def run(stack: LocalStack, n: int, warmup: int, root: Path) -> dict[str, Any]:
    org = stack.create_org()
    key = stack.issue_key(org)
    stack.create_node(org, 10**15, name="root")
    fake = FakeProvider()
    sdk = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )
    spool = Spool.create(root / "raw")
    try:
        commit = measure(lambda: spool.track(new_reservation_id()), n, warmup)
    finally:
        spool.close()
    off = root / "off"
    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=off, ship=False) as ug:
        with counting_commits() as count:
            ug.openai.chat(sdk, **CHAT)
        commits = count[0]
        shipper_off = measure(lambda: ug.openai.chat(sdk, **CHAT), n, warmup)
    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=root / "on") as ug:
        shipper_on = measure(lambda: ug.openai.chat(sdk, **CHAT), n, warmup)
        ug.flush(60)
    return {
        "durable_spool_commit": commit,
        "durable_commits_per_successful_call": commits,
        "guarded_shipper_off": shipper_off,
        "guarded_shipper_on": shipper_on,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B9 overhead attribution")
    parser.add_argument("--calls", type=int, default=2000)
    parser.add_argument("--warmup", type=int, default=100)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(REPO / "packages" / "usagegate-server" / "tests"))
    from pg_harness import create_database, start_cluster  # noqa: PLC0415

    cluster = start_cluster()
    stack = LocalStack(create_database(cluster))
    stack.start()
    try:
        with tempfile.TemporaryDirectory() as root:
            result = run(stack, args.calls, args.warmup, Path(root))
    finally:
        stack.stop()
        cluster.stop()
    text = json.dumps(result, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
