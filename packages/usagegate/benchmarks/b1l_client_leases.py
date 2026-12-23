import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from bisect import bisect_right
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO), str(REPO / "packages" / "usagegate-server" / "tests")]
os.environ.setdefault("no_proxy", "*")

from pg_harness import create_database, start_cluster  # noqa: E402
from testing.stack import LocalStack  # noqa: E402

import usagegate  # noqa: E402
from usagegate_core.usage import UsageRecord, UsageStatus  # noqa: E402

# B1-L: agent-style load on 20 budget chains (root -> project) admitted
# from client leases, open loop, across many SDK processes. No provider is involved: a call is
# reserve + dispatch intent + settle through the public API, so it measures UsageGate alone.
#
# Denials are judged afterwards against the true headroom of the chain, rebuilt from every
# process's own log on the shared monotonic clock: +bound when admitted, back to the actual cost
# when settled. Capacity parked in other processes' leases is therefore headroom, and a denial
# while the headroom covers the bound is false.

REQUEST: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}
USAGE = UsageRecord(
    provider="openai",
    api="chat.completions",
    model="gpt-4o-mini",
    status=UsageStatus.COMPLETE,
    confirmed=(("input.text", 21), ("output.text", 40)),
    attributes=frozenset({("service_tier", "default")}),
    source="response",
)
ACTUAL_NANO = 21 * 150 + 40 * 600
"""gpt-4o-mini standard tier: 150 nano per input token, 600 per output token."""
HEADROOM = (0.0, 0.01, 0.05, 0.10, 0.25, 0.50, 1.0)


def worker(argv: list[str]) -> None:
    url, spool, output, number, chains, threads, rate, start, seconds = argv
    ug = usagegate.Client(
        server_url=url, api_key=os.environ["USAGEGATE_KEY"], spool_dir=spool, client_leases=True
    )
    _ = ug.runtime.spool  # created on first use, together with the lease manager
    manager = ug.runtime.leases
    grants: list[float] = []
    if manager is None:
        raise SystemExit("client leases are not enabled")
    post = manager._post

    async def timed(client: Any, path: str, body: dict[str, Any]) -> Any:
        began = time.perf_counter()
        response = await post(client, path, body)
        if path == "/v1/client-leases" and response is not None and response.status_code == 200:
            grants.append(time.perf_counter() - began)
        return response

    manager._post = timed  # type: ignore[method-assign]
    bound = ug.quote("openai", "chat.completions", REQUEST)
    chain = int(number) % int(chains)
    period = int(threads) / float(rate)
    first, end = float(start), float(start) + float(seconds)
    log: list[tuple[float, float, float, float, str]] = []
    lock = threading.Lock()

    def caller(slot: int) -> None:
        mine = []
        due = first + (slot + int(number) / 1000) * period / int(threads)
        while due < end:
            time.sleep(max(0.0, due - time.monotonic()))
            began = time.monotonic()
            settled = 0.0
            try:
                with ug.reserve(bound, tags={"project": f"p{chain}"}) as reservation:
                    for attempt in reservation.attempts():
                        with attempt:
                            admitted = time.monotonic()
                    kind = "local" if reservation.state.local else "direct"
                    reservation.settle(USAGE, http_status=200)
                settled = time.monotonic()
            except usagegate.BudgetExceeded:
                admitted, kind = time.monotonic(), "denied"
            except usagegate.UsageGateError as error:
                admitted, kind = time.monotonic(), type(error).__name__
            mine.append((due, began, admitted, settled, kind))
            due += period
        with lock:
            log.extend(mine)

    pool = [threading.Thread(target=caller, args=(slot,)) for slot in range(int(threads))]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    flushed = ug.flush(120)
    ug.close()
    Path(output).write_text(
        json.dumps({"chain": chain, "log": log, "grants": grants, "flushed": flushed})
    )


def percentiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    if not ordered:
        return {}

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))] * 1000, 3)

    return {"p50_ms": at(0.5), "p95_ms": at(0.95), "p99_ms": at(0.99), "max_ms": at(1.0)}


def denials(outputs: list[dict[str, Any]], limit: int, bound: int) -> list[dict[str, Any]]:
    """False-denial rate by true headroom at the moment of each decision."""
    buckets = [{"calls": 0, "denied": 0, "false": 0} for _ in HEADROOM]
    for chain in {output["chain"] for output in outputs}:
        calls = [call for o in outputs if o["chain"] == chain for call in o["log"]]
        # Capacity is taken when the call starts and given back when it ends: the overlap can
        # only lower the computed headroom, so no denial is called false because of timing.
        changes = [(began, -bound) for _, began, _, _, kind in calls if kind in {"local", "direct"}]
        changes += [(end, bound - ACTUAL_NANO) for _, _, _, end, _ in calls if end]
        changes.sort()
        times = [at for at, _ in changes]
        headroom = [limit]
        for _, change in changes:
            headroom.append(headroom[-1] + change)
        for _, _, decided, _, kind in calls:
            left = headroom[bisect_right(times, decided)] + (bound if kind != "denied" else 0)
            bucket = buckets[max(0, bisect_right(HEADROOM, left / limit) - 1)]
            bucket["calls"] += 1
            bucket["denied"] += kind == "denied"
            bucket["false"] += kind == "denied" and left >= bound
    return [
        {
            "headroom_from": low,
            **bucket,
            "false_denial_rate": round(bucket["false"] / bucket["calls"], 5),
        }
        for low, bucket in zip(HEADROOM, buckets, strict=True)
        if bucket["calls"]
    ]


def run(rate: float, args: argparse.Namespace, tmp: Path) -> dict[str, Any]:
    cluster = start_cluster()
    stack = LocalStack(create_database(cluster))
    stack.start()
    stack.start_worker()
    try:
        probe = usagegate.Client(
            server_url=stack.url, api_key="k", spool_dir=tmp / "probe", ship=False
        )
        bound = probe.quote("openai", "chat.completions", REQUEST).hold_nano
        probe.close()
        org = stack.create_org()
        demand = int(rate * args.seconds / args.chains) * ACTUAL_NANO
        limit = int(demand * args.budget_share)
        root = stack.create_node(org, 100 * demand * args.chains, name="root")
        nodes = [
            stack.create_node(org, limit, name=f"p{n}", parent=root, selector={"project": f"p{n}"})
            for n in range(args.chains)
        ]
        per_chain = max(1, args.processes // args.chains)
        # Enough for about two seconds of one process, and never more than its fair share.
        amount = max(
            2 * bound,
            min(int(2 * rate / args.processes) * bound, limit // (4 * per_chain)),
        )
        for node in [root, *nodes]:
            stack.set_failure_policy(
                org, node, "client_lease", amount=amount, ttl=args.lease_ttl, percent=50
            )
        key = stack.issue_key(org)
        start = time.monotonic() + args.startup
        processes = [
            subprocess.Popen(  # noqa: S603 - fixed argv
                [sys.executable, __file__, "--worker", stack.url, str(tmp / f"s{n}"),
                 str(tmp / f"{n}.json"), str(n), str(args.chains), str(args.threads),
                 str(rate / args.processes), str(start), str(args.seconds)],
                env={**os.environ, "USAGEGATE_KEY": key},
            )
            for n in range(args.processes)
        ]  # fmt: skip
        failed = sum(process.wait() != 0 for process in processes)
        outputs = [
            json.loads(path.read_text())
            for n in range(args.processes)
            if (path := tmp / f"{n}.json").exists()
        ]
        stack.stop_worker()
        differences = stack.post_all(org)
        counters = [stack.counter(org, node) for node in [root, *nodes]]
    finally:
        stack.stop()
        cluster.stop()
    calls = [call for output in outputs for call in output["log"]]
    kinds: dict[str, int] = {}
    for call in calls:
        kinds[call[4]] = kinds.get(call[4], 0) + 1
    served = kinds.get("local", 0) + kinds.get("direct", 0)
    finished = max((max(call[2], call[3]) for call in calls), default=start) - start
    return {
        "offered_per_second": rate,
        "completed_per_second": round(len(calls) / max(finished, args.seconds), 1),
        "calls": kinds,
        "lease_amount_nano": amount,
        "bound_nano": bound,
        "project_limit_nano": limit,
        "local_admission": percentiles([c[2] - c[1] for c in calls if c[4] == "local"]),
        "local_admission_from_arrival": percentiles(
            [c[2] - c[0] for c in calls if c[4] == "local"]
        ),
        "direct_admission": percentiles([c[2] - c[1] for c in calls if c[4] == "direct"]),
        "settle": percentiles([c[3] - c[2] for c in calls if c[3]]),
        "lease_grants": sum(len(output["grants"]) for output in outputs),
        "lease_grant": percentiles([g for output in outputs for g in output["grants"]]),
        "denials_by_headroom": denials(outputs, limit, bound),
        "failed_processes": failed,
        "unflushed_processes": sum(not output["flushed"] for output in outputs),
        "audit_differences": len(differences),
        "overshoot_nano": max(0, *(c["spent_nano"] - c["limit_nano"] for c in counters)),
        "ledger_matches_calls": counters[0]["spent_nano"] == served * ACTUAL_NANO,
        "left_held_nano": counters[0]["held_nano"] + counters[0]["uncertain_nano"],
    }


def verdict(result: dict[str, Any]) -> dict[str, bool]:
    ample = [b for b in result["denials_by_headroom"] if b["headroom_from"] >= 0.10]
    false = sum(b["false"] for b in ample) / max(1, sum(b["calls"] for b in ample))
    return {
        "rate": result["completed_per_second"] >= 0.99 * result["offered_per_second"],
        "local_p99_1ms": result["local_admission"].get("p99_ms", float("inf")) <= 1,
        "grant_p99_20ms": result["lease_grant"].get("p99_ms", float("inf")) <= 20,
        "false_denials_2pct": false <= 0.02,
        "financial": result["audit_differences"] == 0
        and result["overshoot_nano"] == 0
        and result["ledger_matches_calls"]
        and not result["failed_processes"]
        and not result["unflushed_processes"],
    }


def main() -> int:
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2:])
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--rates", type=float, nargs="+", default=[5000.0])
    parser.add_argument("--processes", type=int, default=100)
    parser.add_argument("--threads", type=int, default=4, help="callers per process")
    parser.add_argument("--chains", type=int, default=20)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--startup", type=float, default=30.0)
    parser.add_argument("--budget-share", type=float, default=0.9, help="budget / demand")
    parser.add_argument("--lease-ttl", type=int, default=60)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    runs = []
    for rate in args.rates:
        with tempfile.TemporaryDirectory() as tmp:
            result = run(rate, args, Path(tmp))
        result["criteria"] = verdict(result)
        runs.append(result)
        print(json.dumps(result), flush=True)
    report = {
        "benchmark": "B1-L",
        "at": datetime.now(UTC).isoformat(),
        "host": f"{platform.platform()} {platform.machine()} cpus={os.cpu_count()}",
        "python": platform.python_version(),
        "parameters": {k: v for k, v in vars(args).items() if k != "output"},
        "runs": runs,
    }
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    return 0 if all(all(r["criteria"].values()) for r in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
