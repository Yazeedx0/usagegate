import argparse
import asyncio
import json
import os
import platform
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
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

# B9: latency a guarded call adds over the same direct SDK call,
# against a zero-latency in-process fake provider. The guarded path includes the real
# admission API round trip (local PostgreSQL), two spool fsyncs and background shipping.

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


def measure(call: Callable[[], object], n: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        call()
    samples = []
    for _ in range(n):
        started = time.perf_counter()
        call()
        samples.append(time.perf_counter() - started)
    return samples


async def ameasure(call: Callable[[], Any], n: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        await call()
    samples = []
    for _ in range(n):
        started = time.perf_counter()
        await call()
        samples.append(time.perf_counter() - started)
    return samples


def run(stack: LocalStack, n: int, warmup: int, spool_root: Path) -> dict[str, Any]:
    org = stack.create_org()
    key = stack.issue_key(org)
    stack.create_node(org, 10**15, name="root")
    fake = FakeProvider()
    sdk = openai.OpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
    )
    direct = measure(lambda: sdk.chat.completions.create(**CHAT), n, warmup)
    with usagegate.Client(server_url=stack.url, api_key=key, spool_dir=spool_root / "sync") as ug:
        guarded = measure(lambda: ug.openai.chat(sdk, **CHAT), n, warmup)
        ug.flush(60)

    asdk = openai.AsyncOpenAI(
        api_key="k",
        base_url="http://fake/v1",
        http_client=httpx2.AsyncClient(transport=fake.async_transport(httpx2)),
    )

    async def async_run() -> tuple[list[float], list[float]]:
        adirect = await ameasure(lambda: asdk.chat.completions.create(**CHAT), n, warmup)
        async with usagegate.AsyncClient(
            server_url=stack.url, api_key=key, spool_dir=spool_root / "async"
        ) as aml:
            aguarded = await ameasure(lambda: aml.openai.chat(asdk, **CHAT), n, warmup)
            await aml.flush(60)
        return adirect, aguarded

    adirect, aguarded = asyncio.run(async_run())
    differences = stack.post_all(org)

    def summary(base: list[float], guard: list[float]) -> dict[str, Any]:
        b, g = percentiles(base), percentiles(guard)
        return {
            "direct": b,
            "guarded": g,
            "added": {k: round(g[k] - b[k], 3) for k in ("p50_ms", "p95_ms", "p99_ms")},
        }

    return {
        "calls_per_mode": n,
        "warmup": warmup,
        "sync": summary(direct, guarded),
        "async": summary(adirect, aguarded),
        "audit_differences": len(differences),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B9 hot-path overhead")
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
        with tempfile.TemporaryDirectory() as spool_root:
            result = run(stack, args.calls, args.warmup, Path(spool_root))
    finally:
        stack.stop()
        cluster.stop()
    report = {
        "benchmark": "B9",
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "host": {"platform": platform.platform(), "python": platform.python_version(),
                 "cpus": os.cpu_count()},
        "target": "added p99 <= 15 ms (direct admission mode)",
        **result,
    }  # fmt: skip
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")
    worst = max(report["sync"]["added"]["p99_ms"], report["async"]["added"]["p99_ms"])
    return 0 if worst <= 15 and report["audit_differences"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
