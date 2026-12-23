import argparse
import asyncio
import json
import platform
import random
import statistics
import sys
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from usagegate_core.admission import AdmissionRequest, BoundQuality, Decision, new_reservation_id
from usagegate_server.admission import AdmissionStore
from usagegate_server.db.errors import ContentionError
from usagegate_server.db.pool import PoolSettings, create_pool


def percentile(values: list[int], fraction: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(fraction * len(ordered) + 0.999999) - 1))
    return ordered[index]


def stats(values: list[int]) -> dict[str, int]:
    return {
        "p50_ns": percentile(values, 0.50),
        "p95_ns": percentile(values, 0.95),
        "p99_ns": percentile(values, 0.99),
        "max_ns": max(values, default=0),
        "mean_ns": int(statistics.fmean(values)) if values else 0,
    }


def database_stats(dsn: str) -> dict[str, Any]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
        ).fetchone()
        version = conn.execute("SHOW server_version").fetchone()
    if version is None:
        raise RuntimeError("missing PostgreSQL version")
    return {"deadlocks": int(row[0]) if row else 0, "server_version": str(version[0])}


def setup(
    dsn: str, app_dsn: str, requests: int, bound: int, *, hierarchy: bool
) -> tuple[uuid.UUID, uuid.UUID]:
    org_id, node_id = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO usagegate.orgs (org_id, name) VALUES (%s, %s)",
            (org_id, f"benchmark-{org_id.hex[:8]}"),
        )
    with psycopg.connect(app_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT ug_create_node(%s, %s, NULL, 'benchmark', %s, %s, 'lifetime', "
            "'UTC', NULL, NULL, false)",
            (org_id, node_id, Jsonb({}), max(1, requests * bound)),
        )
        if hierarchy:
            project = uuid.uuid4()
            for node, parent, selector in (
                (project, node_id, {"project": "hot"}),
                (uuid.uuid4(), project, {"customer": "*"}),
            ):
                conn.execute(
                    "SELECT ug_create_node(%s, %s, %s, 'child', %s, %s, 'lifetime', "
                    "'UTC', NULL, NULL, false)",
                    (org_id, node, parent, Jsonb(selector), requests * bound),
                )
    return org_id, node_id


async def lock_sampler(dsn: str, stop: asyncio.Event, samples: list[int], waits: list[int]) -> None:
    """Sample hot admission backends waiting on locks (approximately 1 ms resolution)."""
    conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
    try:
        while not stop.is_set():
            cursor = await conn.execute(
                "SELECT (extract(epoch FROM clock_timestamp() - l.waitstart) * 1e9)::bigint "
                "FROM pg_stat_activity a JOIN pg_locks l ON a.pid = l.pid "
                "WHERE a.datname = current_database() AND NOT l.granted "
                "AND l.locktype IN ('tuple','transactionid') AND l.waitstart IS NOT NULL "
                "AND a.query LIKE '%ug_admit%'"
            )
            rows = await cursor.fetchall()
            samples.append(len(rows))
            waits.extend(int(row[0]) for row in rows)
            await asyncio.sleep(0.001)
    finally:
        await conn.close()


def query_plans(dsn: str, org_id: uuid.UUID, node_id: uuid.UUID) -> dict[str, list[str]]:
    statements = {
        "reservation_replay": (
            "EXPLAIN (COSTS true) SELECT * FROM usagegate.reservations "  # noqa: S608 - local UUIDs
            f"WHERE org_id = '{org_id}' AND reservation_id = '{uuid.uuid4()}'"
        ),
        "counter_lock": (
            "EXPLAIN (COSTS true) SELECT * FROM usagegate.budget_counters "  # noqa: S608 - local UUIDs
            f"WHERE org_id = '{org_id}' AND node_id = '{node_id}' "
            "AND scope_key = '' AND window_id = 'lifetime' FOR UPDATE"
        ),
        "due_holds": (
            "EXPLAIN (COSTS true) SELECT reservation_id FROM usagegate.reservations "  # noqa: S608 - local UUID
            f"WHERE org_id = '{org_id}' AND state = 'HELD' AND deadline <= now() "
            "ORDER BY deadline, reservation_id LIMIT 100 FOR UPDATE SKIP LOCKED"
        ),
    }
    plans: dict[str, list[str]] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        for name, statement in statements.items():
            plans[name] = [row[0] for row in conn.execute(statement).fetchall()]
    return plans


async def run(args: argparse.Namespace) -> dict[str, Any]:  # noqa: PLR0915 - benchmark orchestration
    expected = args.capacity if args.capacity is not None else args.requests
    org_id, node_id = setup(
        args.admin_dsn, args.app_dsn, expected, args.bound_nano, hierarchy=args.hierarchy
    )
    decisions: Counter[str] = Counter()
    retries: Counter[str] = Counter()
    before = database_stats(args.admin_dsn)
    latencies: list[int] = []
    pool_waits: list[int] = []
    transactions: list[int] = []
    errors: Counter[str] = Counter()
    lock_samples: list[int] = []
    waits: list[int] = []
    rng = random.Random(42)  # noqa: S311 - reproducible workload
    customers = rng.choices(range(10000), weights=[1 / i for i in range(1, 10001)], k=args.requests)

    def observe(operation: str, pool_wait_ns: int, transaction_ns: int) -> None:
        if operation == "admit":
            pool_waits.append(pool_wait_ns)
            transactions.append(transaction_ns)

    pool = create_pool(
        PoolSettings(
            conninfo=args.app_dsn,
            min_size=min(args.concurrency, 8),
            max_size=args.concurrency,
            acquire_timeout_s=10,
        )
    )
    await pool.open(wait=True)
    stop = asyncio.Event()
    sampler = asyncio.create_task(lock_sampler(args.admin_dsn, stop, lock_samples, waits))
    started_at = datetime.now(UTC).isoformat()
    started = time.perf_counter_ns()
    try:
        store = AdmissionStore(pool, outcome_retries=2, observer=observe)
        gate = asyncio.Event()

        async def one(index: int) -> None:
            request = AdmissionRequest(
                reservation_id=new_reservation_id(),
                logical_call_id=uuid.uuid4(),
                tags={"project": "hot", "customer": f"customer-{customers[index]}"},
                bound_nano=args.bound_nano,
                bound_quality=BoundQuality.PROVISIONAL,
                provider="benchmark",
                api="admission",
                model="benchmark",
                lease_seconds=60,
            )
            await gate.wait()
            begun = time.perf_counter_ns()
            for attempt in range(20):
                try:
                    result = await store.admit(org_id, request)
                    decisions[result.decision.value] += 1
                    break
                except ContentionError as error:
                    retries[type(error.__cause__).__name__] += 1
                    await asyncio.sleep(min(0.001 * (2**attempt), 0.05))
                except Exception as error:  # noqa: BLE001 - benchmark reports every failure
                    errors[type(error).__name__] += 1
                    return
            else:
                errors["contention_exhausted"] += 1
                return
            latencies.append(time.perf_counter_ns() - begun)

        tasks = [asyncio.create_task(one(i)) for i in range(args.requests)]
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(*tasks)
    finally:
        elapsed_ns = time.perf_counter_ns() - started
        stop.set()
        await sampler
        await pool.close()
    pool_stats = pool.get_stats()
    after = database_stats(args.admin_dsn)
    with psycopg.connect(args.app_dsn) as conn:
        conn.execute("SELECT set_config('usagegate.org_id', %s, true)", (str(org_id),))
        counter = conn.execute(
            "SELECT held_nano FROM budget_counters WHERE node_id = %s", (node_id,)
        ).fetchone()
        accepted = conn.execute("SELECT count(*) FROM reservations WHERE state = 'HELD'").fetchone()
        rejected = conn.execute(
            "SELECT count(*) FROM reservations WHERE state = 'DENIED'"
        ).fetchone()
    if counter is None or accepted is None or rejected is None:
        raise RuntimeError("missing persisted admission state")
    held, persisted, denied = counter[0], accepted[0], rejected[0]
    if (
        held != expected * args.bound_nano
        or persisted != expected
        or denied != args.requests - expected
        or decisions[Decision.ADMITTED.value] != persisted
        or decisions[Decision.DENIED.value] != denied
    ):
        errors["counter_mismatch"] += 1
    return {
        "benchmark": "M3 direct admission baseline (escrow off)",
        "started_at": started_at,
        "environment": {
            "platform": platform.platform(),
            "python": sys.version,
            "postgres": after["server_version"],
            "note": (
                "local single-node PostgreSQL; no synchronous standby; "
                "not the B1 reference environment"
            ),
        },
        "workload": {
            "requests": args.requests,
            "concurrency": args.concurrency,
            "bound_nano": args.bound_nano,
            "chain": "root/project/customer" if args.hierarchy else "one lifetime root",
            "customers": "10,000 ranks, Zipf exponent 1, seed 42",
            "distinct_customers": len(set(customers)),
            "provider_calls": 0,
            "settlements": 0,
        },
        "results": {
            "elapsed_ns": elapsed_ns,
            "completed": len(latencies),
            "admitted": decisions[Decision.ADMITTED.value],
            "denied": decisions[Decision.DENIED.value],
            "expected_admissions": expected,
            "persisted_denied": denied,
            "contention_retries": dict(retries),
            "serialization_failures": retries["SerializationFailure"],
            "pool_request_errors": pool_stats.get("requests_errors", 0),
            "throughput_per_s": len(latencies) / (elapsed_ns / 1_000_000_000),
            "latency": stats(latencies),
            "pool_wait": stats(pool_waits),
            "transaction_including_commit": stats(transactions),
            "query_count": len(transactions),
            "database_round_trips": len(transactions),
            "queries_per_completed_admission": len(transactions) / max(1, len(latencies)),
            "lock_wait_sampler": {
                "sleep_between_queries_ms": 1,
                "samples": len(lock_samples),
                "samples_with_lock_wait": sum(value > 0 for value in lock_samples),
                "wait_age": stats(waits),
                "definition": "pg_locks tuple and transactionid wait ages at sample time. "
                "Long waits may appear repeatedly and short waits may be missed.",
            },
            "deadlocks": after["deadlocks"] - before["deadlocks"],
            "errors": dict(errors),
            "persisted_held_nano": held,
            "persisted_held_reservations": persisted,
        },
        "query_plans": query_plans(args.admin_dsn, org_id, node_id),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-dsn", required=True)
    parser.add_argument("--admin-dsn", required=True)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--bound-nano", type=int, default=1)
    parser.add_argument("--hierarchy", action="store_true")
    parser.add_argument("--capacity", type=int, help="number of holds the root can fund")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.requests < 1 or args.concurrency < 1 or args.bound_nano < 1:
        parser.error("requests, concurrency and bound-nano must be positive")
    if args.capacity is not None and not 1 <= args.capacity <= args.requests:
        parser.error("capacity must be between one and requests")
    report = asyncio.run(run(args))
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)  # noqa: T201 - benchmark output
    return 1 if report["results"]["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
