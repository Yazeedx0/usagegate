import argparse
import asyncio
import json
import os
import platform
import random
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import accumulate, product
from pathlib import Path
from time import perf_counter_ns as tick
from typing import Any

import psycopg
from pg_harness import Cluster, Database, create_database
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from testing.bench.plans import compare_plans

from usagegate_core.admission import AdmissionRequest, BoundQuality, new_reservation_id
from usagegate_server.admission import AdmissionStore, Pool
from usagegate_server.db.errors import AdmissionStoreError, classify
from usagegate_server.db.pool import PoolSettings, create_pool

SECOND = 1_000_000_000
MAX_DRIFT_MS = 100
USD = 1_000_000_000
RATES = (100, 250, 500, 1000, 1500, 2000)
ESCROW_LEVELS = 2  # escrow on the shared root and project; the customer template stays direct
Metrics = dict[str, Any]


@dataclass(frozen=True)
class Case:
    rate: int
    seconds: int
    orgs: int = 1
    levels: int = 3
    reject: bool = False
    pool: int = 32
    control: str = "direct"
    # M4 escrow comparison. escrow_grant == 0 keeps escrow off (the M3 direct path). Escrow is
    # enabled on the shared root and project nodes; per-customer template leaves stay direct.
    escrow_grant: int = 0
    escrow_threshold: int = 0
    escrow_idle: int = 600
    workers: int = 1
    slots: int = 1
    root_limit: int | None = None
    reclaim_every_ms: int = 0
    # Limits as a multiple of the offered demand. 1 (M3) funds the run exactly, so escrow would
    # reach near-limit mode at the end of an "admit everything" cell; M4 comparisons use 2.
    capacity_factor: int = 1

    def offset_ns(self, index: int) -> int:
        """Absolute arrival offset. A stalled worker never shifts later arrivals."""
        return 0 if self.control == "burst" else index * SECOND // self.rate

    @property
    def count(self) -> int:
        return self.seconds * self.rate

    @property
    def expected_admitted(self) -> int:
        if self.reject:
            return 0
        if self.root_limit is not None:
            return min(self.count, self.root_limit)
        return self.count


class Histogram(Counter[int]):
    """Microsecond bins, nearest rank. Include slow observations without clipping."""

    def record(self, ns: int) -> None:
        self[ns // 1000] += 1

    def summary(self) -> Metrics:
        n = self.total()
        result: Metrics = {"n": n}
        seen = 0
        for us, count in sorted(self.items()):
            seen += count
            for label, per_mille in (("p50", 500), ("p95", 950), ("p99", 990), ("p99.9", 999)):
                if seen * 1000 >= n * per_mille:
                    result.setdefault(f"{label}_ms", us / 1000)
            if seen == n:
                result.setdefault("p100_ms", us / 1000)
        return result


def prepare(db: Database, case: Case) -> list[uuid.UUID]:
    orgs = [uuid.uuid4() for _ in range(case.orgs)]
    with psycopg.connect(db.admin_dsn) as conn:
        if case.control in {"analyze", "stale"}:
            # Keep automatic refresh from interfering with this short, isolated A/B only.
            conn.execute("ALTER TABLE usagegate.budget_counters SET (autovacuum_enabled=false)")
        conn.execute("CREATE EXTENSION pg_stat_statements")
        conn.execute("CREATE TABLE commit_probe (at timestamptz DEFAULT clock_timestamp())")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO usagegate.orgs (org_id,name) VALUES (%s,'bench')",
                [(org,) for org in orgs],
            )
    with psycopg.connect(db.app_dsn) as conn:
        for org in orgs:
            parent = None
            for level, selector in enumerate(
                ({}, {"project": "hot"}, {"customer": "*"})[: case.levels]
            ):
                node = uuid.uuid4()
                limit = 0 if case.reject and level == 0 else case.count * USD * case.capacity_factor
                if level == 0 and case.root_limit is not None:
                    limit = case.root_limit * USD
                conn.execute(
                    "SELECT ug_create_node(%s,%s,%s,'bench',%s,%s,'lifetime',"
                    "'UTC',NULL,NULL,false)",
                    (org, node, parent, Jsonb(selector), limit),
                )
                if case.escrow_grant and level < ESCROW_LEVELS:
                    conn.execute(
                        "SELECT ug_configure_node(%s,%s,%s,'on',%s,%s,%s,false)",
                        (
                            org,
                            node,
                            limit,
                            case.escrow_grant * USD,
                            case.escrow_threshold * USD,
                            case.escrow_idle,
                        ),
                    )
                parent = node
    return orgs


def snapshot(db: Database) -> Metrics:
    with psycopg.connect(db.admin_dsn, row_factory=dict_row) as conn:
        row = conn.execute("""
        SELECT wal_sync, wal_sync_time, wal_bytes::bigint, deadlocks,
          (regexp_match(pg_read_file('/sys/fs/cgroup/cpu.stat'), 'usage_usec ([0-9]+)'))[1]::bigint
            cpu_us,
          (SELECT n_tup_upd FROM pg_stat_user_tables WHERE relname='budget_counters')
            counter_updates,
          (SELECT n_tup_hot_upd FROM pg_stat_user_tables WHERE relname='budget_counters')
            counter_hot_updates,
          coalesce((SELECT n_tup_upd FROM pg_stat_user_tables WHERE relname='escrow_leases'), 0)
            lease_updates
        FROM pg_stat_wal, pg_stat_database WHERE datname=current_database()
        """).fetchone()
    if not row:
        raise RuntimeError("missing database metrics")
    return row


async def sample(db: Database, stop: asyncio.Event, metrics: Metrics) -> None:
    waits = Histogram()
    commits = Histogram()
    events: Counter[str] = Counter()
    samples = 0
    next_probe = 0
    next_snapshot = 0
    progress = sql.SQL(Path(__file__).with_name("progress.sql").read_text())
    snapshots = []
    async with await psycopg.AsyncConnection.connect(db.admin_dsn, autocommit=True) as conn:
        while not stop.is_set():
            rows = await conn.execute("""
                SELECT coalesce(wait_event_type||':'||wait_event,'running'),
                  (extract(epoch FROM clock_timestamp()-l.waitstart)*1e9)::bigint
                FROM pg_stat_activity a LEFT JOIN pg_locks l ON l.pid=a.pid AND NOT l.granted
                  AND l.locktype IN ('tuple','transactionid')
                WHERE a.datname=current_database() AND a.state='active'
                  AND a.usename='usagegate_app' AND a.query LIKE '%ug_admit%'
            """)
            samples += 1
            for event, age in await rows.fetchall():
                events[event] += 1
                if age is not None:
                    waits.record(age)
            if tick() >= next_probe:
                next_probe = tick() + 100_000_000
                await conn.execute("BEGIN")
                await conn.execute("INSERT INTO commit_probe DEFAULT VALUES")
                start = tick()
                await conn.execute("COMMIT")
                commits.record(tick() - start)
            if tick() >= next_snapshot:
                next_snapshot = tick() + 15 * SECOND
                point = await (await conn.execute(progress)).fetchone()
                if point:
                    snapshots.append(point[0])
            await asyncio.sleep(0.01)
    metrics.update(
        samples=samples,
        progress=snapshots,
        active_backend_samples=dict(events),
        lock_age=waits.summary(),
        commit_probe=commits.summary(),
    )


def audit(db: Database, case: Case) -> Metrics:
    with psycopg.connect(db.admin_dsn, row_factory=dict_row) as conn:
        sql = conn.execute("""
            SELECT calls,round(mean_exec_time::numeric,4)::float8 mean_ms,
                   round(total_exec_time::numeric,2)::float8 total_ms,
                   shared_blks_hit,shared_blks_read,left(query,110) AS sql
            FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database
                WHERE datname=current_database()) AND userid='usagegate_app'::regrole
              AND query NOT LIKE '%ug_create_node%'
            ORDER BY total_exec_time DESC LIMIT 10
        """).fetchall()
        conn.execute("SET LOCAL search_path=usagegate")
        balances = conn.execute(
            """
            SELECT count(*) FILTER (WHERE state='HELD') held,
                   count(*) FILTER (WHERE state='DENIED') denied,
                   count(*) FILTER (WHERE jsonb_array_length(chain)<>%s OR
                     hold_nano<>CASE WHEN state='HELD' THEN 1000000000 ELSE 0 END) invalid,
                   (SELECT count(*) FROM reservation_transitions) transitions
            FROM reservations
        """,
            (case.levels,),
        ).fetchone()
        checks = conn.execute("""
            WITH expected AS (
                SELECT org_id,k.node_id,k.scope_key,k.window_id,sum(hold_nano) amount
                FROM reservations r CROSS JOIN LATERAL jsonb_to_recordset(r.chain)
                  k(node_id uuid,scope_key text,window_id text)
                GROUP BY 1,2,3,4)
            SELECT count(*) FILTER (WHERE held_nano IS DISTINCT FROM amount
               OR held_nano>limit_nano OR spent_nano<>0 OR uncertain_nano<>0) mismatches
            FROM expected FULL JOIN budget_counters USING(org_id,node_id,scope_key,window_id)
        """).fetchone()
        locks = conn.execute("""
            SELECT coalesce(sum(calls) FILTER (WHERE query LIKE '%FROM budget_counters bc%'
                                               AND query LIKE '%FOR UPDATE%'), 0)::bigint
                     counter_lock_statements,
                   coalesce(sum(calls) FILTER (WHERE query LIKE '%FROM escrow_leases el%'
                                               AND query LIKE '%FOR UPDATE%'), 0)::bigint
                     lease_lock_statements
            FROM public.pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database
                WHERE datname=current_database()) AND userid='usagegate_app'::regrole
        """).fetchone()
        escrow = conn.execute("""
            SELECT count(*) leases, coalesce(sum(refills), 0)::bigint refills,
                   coalesce(sum(admissions), 0)::bigint lease_admissions,
                   count(*) FILTER (WHERE close_reason = 'idle') reclaimed,
                   count(*) FILTER (WHERE close_reason = 'near_limit') near_limit_returns,
                   (SELECT count(*) FROM budget_counters WHERE escrow_exact) exact_counters,
                   (SELECT count(*) FROM reservation_transitions WHERE to_state = 'DENIED'
                      AND (detail ->> 'stranded_free_nano')::bigint > 0) stranded_denials
            FROM escrow_leases
        """).fetchone()
        escrow_mismatches = 0
        for org_row in conn.execute("SELECT org_id FROM orgs").fetchall():
            org = org_row["org_id"]
            found = conn.execute("SELECT count(*) AS n FROM ug_escrow_audit(%s)", (org,)).fetchone()
            escrow_mismatches += found["n"] if found else 1
    if not balances or not checks or not locks or not escrow:
        raise RuntimeError("missing audit rows")
    if case.escrow_grant:
        # Lease-backed holds are counted through the lease amount; the generic per-counter
        # comparison does not apply. The escrow audit recomputes every balance instead.
        checks = {"mismatches": escrow_mismatches}
    return {
        "statements": sql,
        **balances,
        **checks,
        **locks,
        "escrow": {**escrow, "audit_mismatches": escrow_mismatches},
    }


class SplitStore(AdmissionStore):
    """Diagnostic only. Measure SQL and COMMIT separately at the cost of two extra trips."""

    def __init__(self, pool: Pool, hist: dict[str, Histogram]) -> None:
        super().__init__(pool, outcome_retries=0)
        self.hist = hist

    async def _one_row(
        self,
        statement: str,
        params: Mapping[str, object],
        operation: str,
        *,
        client: bool = False,
    ) -> Mapping[str, Any]:
        del client  # diagnostic split timing; no commit timeout or S4 notice handling
        start = tick()
        try:
            async with self._pool.connection() as conn:
                acquired = tick()
                self.hist["pool"].record(acquired - start)
                async with conn.transaction():
                    begun = tick()
                    cursor = await conn.execute(statement, params)
                    row = await cursor.fetchone()
                    sent = tick()
                finished = tick()
                self.hist["transaction"].record(finished - acquired)
                self.hist["statement"].record(sent - begun)
                self.hist["commit"].record(finished - sent)
        except psycopg.Error as exc:
            raise classify(exc, sent=True) from exc
        if row is None:
            raise RuntimeError(f"{operation} missing result")
        return row


async def refresh(db: Database, first: int, metrics: Metrics) -> None:
    async with await psycopg.AsyncConnection.connect(db.admin_dsn, autocommit=True) as conn:
        await asyncio.sleep(max(0, (first - tick()) / SECOND + 5))
        started = tick()
        await conn.execute("ANALYZE usagegate.budget_counters")
        metrics["analyze_ms"] = (tick() - started) / 1e6


async def reclaimer(
    store: AdmissionStore, orgs: list[uuid.UUID], case: Case, end: int, counts: Counter[str]
) -> None:
    """Background idle-lease reclaimer, as a separate operator process would run it."""
    while tick() < end:
        await asyncio.sleep(case.reclaim_every_ms / 1000)
        for org in orgs:
            try:
                counts["closed"] += await store.reclaim_idle_leases(org, 1000)
                counts["runs"] += 1
            except AdmissionStoreError as exc:
                counts[type(exc).__name__] += 1


async def load(db: Database, case: Case, orgs: list[uuid.UUID]) -> Metrics:  # noqa: PLR0915
    # One pool per simulated API worker; the total connection count stays case.pool.
    per_worker = case.pool // case.workers
    pools = [
        create_pool(
            PoolSettings(
                conninfo=db.app_dsn, min_size=per_worker, max_size=per_worker, acquire_timeout_s=10
            )
        )
        for _ in range(case.workers)
    ]
    pool = pools[0]
    hist: defaultdict[str, Histogram] = defaultdict(Histogram)
    outcomes: Counter[str] = Counter()
    minutes: defaultdict[int, Histogram] = defaultdict(Histogram)
    samples: Metrics = {}
    completed = 0
    rng = random.Random(42)  # noqa: S311 - deterministic load
    weights = [1 / i for i in range(1, 10001)]

    cumulative = list(accumulate(weights))

    def observe(_operation: str, wait: int, transaction: int) -> None:
        hist["pool"].record(wait)
        hist["transaction"].record(transaction)

    holders = [f"bench{w}" if case.escrow_grant else None for w in range(case.workers)]
    stores = [
        AdmissionStore(
            p, outcome_retries=0, observer=observe, escrow_holder=h, escrow_slots=case.slots
        )
        for p, h in zip(pools, holders, strict=True)
    ]
    if case.control == "split":
        stores = [SplitStore(pool, hist)]
    for each in pools:
        await each.open(wait=True)
    stop = asyncio.Event()
    monitor = asyncio.create_task(sample(db, stop, samples))
    before = snapshot(db)
    wall_start = time.time_ns()
    monotonic_start = tick()
    first = monotonic_start + 100_000_000
    end = first + (0 if case.control == "burst" else case.seconds * SECOND)
    cpu = time.process_time_ns()
    pending = iter(range(case.count))

    async def worker() -> None:
        nonlocal completed
        for i in pending:
            due = first + case.offset_ns(i)
            while (delay := due - tick()) > 0:
                await asyncio.sleep(delay / SECOND)
            hist["schedule"].record(tick() - due)
            customer = rng.choices(range(10000), cum_weights=cumulative)[0]
            request = AdmissionRequest(
                reservation_id=new_reservation_id(),
                logical_call_id=uuid.uuid4(),
                tags={"project": "hot", "customer": str(customer)},
                bound_nano=USD,
                bound_quality=BoundQuality.PROVISIONAL,
                provider="bench",
                api="bench",
                model="bench",
                lease_seconds=3600,
            )
            start = tick()
            try:
                result = await stores[i % len(stores)].admit(orgs[i % len(orgs)], request)
                outcomes[result.decision.value] += 1
            except AdmissionStoreError as exc:
                outcomes[type(exc.__cause__ or exc).__name__] += 1
            now = tick()
            completed += int(now <= end)
            hist["service"].record(now - start)
            hist["arrival"].record(now - due)
            minutes[i // (case.rate * 60)].record(now - due)
            if (i + 1) % (case.rate * 60) == 0:
                print(datetime.now(UTC), i + 1, outcomes, flush=True)  # noqa: T201

    try:
        clients = case.count if case.control == "burst" else 256
        tasks = [worker() for _ in range(clients)]
        if case.control == "analyze":
            tasks.append(refresh(db, first, samples))
        reclaims: Counter[str] = Counter()
        if case.reclaim_every_ms:
            tasks.append(reclaimer(stores[0], orgs, case, end, reclaims))
        await asyncio.gather(*tasks)
        samples["reclaim_runs"] = dict(reclaims)
        finished = tick()
        wall_elapsed = time.time_ns() - wall_start
        client_cpu = time.process_time_ns() - cpu
    finally:
        stop.set()
        await monitor
        for each in pools:
            await each.close()
    elapsed = max(finished - first, end - first) / SECOND
    # Allow backends to flush cumulative stats after disconnect.
    await asyncio.sleep(1.1)
    after = snapshot(db)
    delta = {k: after[k] - v for k, v in before.items()}
    decisions = outcomes["admitted"] + outcomes["denied"]
    return dict(
        case=asdict(case),
        outcomes=dict(outcomes),
        elapsed_s=elapsed,
        clock_drift_ms=(wall_elapsed - (finished - monotonic_start)) / 1e6,
        wall_start_utc=datetime.fromtimestamp(wall_start / SECOND, UTC).isoformat(),
        wall_end_utc=datetime.fromtimestamp((wall_start + wall_elapsed) / SECOND, UTC).isoformat(),
        within_window=completed,
        throughput=decisions / elapsed,
        client_cores=client_cpu / SECOND / elapsed,
        db_cores=delta["cpu_us"] / 1e6 / elapsed,
        database=delta,
        latency={k: h.summary() for k, h in hist.items()},
        minute_latency=[minutes[i].summary() for i in sorted(minutes)],
        **samples,
    )


def workload(mode: str) -> list[Case]:
    if mode == "matrix":
        return [
            Case(rate, 10, orgs, levels, reject)
            for rate, orgs, levels, reject in product(RATES, (1, 32), (1, 3), (False, True))
        ]
    if mode == "controls":
        return [
            *(Case(1000, 1, pool=n, control="burst") for n in (8, 32, 64)),
            *(Case(rate, 5, control="split") for rate in RATES),
            Case(1000, 60, control="stale"),
            Case(1000, 60, control="analyze"),
        ]
    if mode == "escrow":
        return escrow_workload()
    if mode == "sustain":
        return [Case(1000, 1800)]
    if mode == "smoke":
        return [Case(500, 2)]
    if mode == "escrow-smoke":
        return [
            Case(500, 2),
            Case(500, 2, escrow_grant=50, workers=2, slots=2, capacity_factor=2),
            Case(500, 2, root_limit=500, escrow_grant=50, escrow_threshold=50, workers=2),
        ]
    raise ValueError(mode)


def escrow_workload() -> list[Case]:
    """M4 short comparisons: each escrow cell has a direct control under the same conditions.

    Limits are twice the offered demand (capacity_factor=2) so that only the explicit
    near-limit cells approach a limit.
    """
    grant = 50  # USD per grant; varied separately below
    roomy: dict[str, Any] = {"capacity_factor": 2}
    escrow: dict[str, Any] = {"escrow_grant": grant, "workers": 4, "slots": 2, **roomy}
    cases: list[Case] = []
    for rate, levels in product((1000, 2000, 3000), (1, 3)):
        cases.extend(
            (
                Case(rate, 10, levels=levels, workers=4, **roomy),
                Case(rate, 10, levels=levels, **escrow),
            )
        )
    cases.extend((Case(2000, 10, orgs=32, workers=4, **roomy), Case(2000, 10, orgs=32, **escrow)))
    cases.extend(
        Case(2000, 10, escrow_grant=grant, workers=workers, slots=slots, **roomy)
        for workers, slots in ((1, 1), (4, 1), (4, 4), (8, 4))
    )
    # Direct controls for the 1- and 8-pool splits (the 4-pool control is above).
    cases.extend((Case(2000, 10, **roomy), Case(2000, 10, workers=8, **roomy)))
    # $1 grants refill on every admission (refill-heavy); $500 grants rarely refill.
    cases.extend(
        Case(2000, 10, escrow_grant=size, workers=4, slots=2, **roomy) for size in (1, 5, 500)
    )
    # Near the limit: half the arrivals fit. Exactness, recall and the near-limit switch.
    cases.extend(
        (
            Case(2000, 10, root_limit=10_000, workers=4, **roomy),
            Case(2000, 10, root_limit=10_000, escrow_threshold=500, **escrow),
        )
    )
    # Idle reclaim under load: one-second idle leases, reclaimer every 250 ms.
    cases.append(Case(2000, 10, escrow_idle=1, reclaim_every_ms=250, **escrow))
    return cases


def check_results(run: Metrics, case: Case) -> None:
    counts = run["outcomes"]
    decided = counts.get("admitted", 0) + counts.get("denied", 0)
    run["financial_match"] = (
        run["invalid"] == run["mismatches"] == 0
        and run["held"] == counts.get("admitted", 0)
        and run["denied"] == counts.get("denied", 0)
        and run["transitions"] == decided
        and run["held"] == case.expected_admitted
    )
    run["clock_ok"] = abs(run.get("clock_drift_ms", 0)) < MAX_DRIFT_MS
    run["valid"] = (
        run["clock_ok"]
        and run["financial_match"]
        and run["database"]["deadlocks"] == 0
        and decided == sum(counts.values()) == case.count == run["latency"]["arrival"]["n"]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=("smoke", "matrix", "sustain", "plans", "controls", "escrow", "escrow-smoke"),
    )
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    cluster = Cluster(os.environ["BENCH_DSN"])
    result: Metrics = {
        "host": platform.platform(),
        "python": platform.python_version(),
        "started": datetime.now(UTC).isoformat(),
        "runs": [],
    }
    with psycopg.connect(cluster.admin_dsn) as conn:
        result["postgres_version"] = conn.info.server_version
    if args.mode == "plans":
        result["plans"] = compare_plans(create_database(cluster).admin_dsn)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        return
    for case in workload(args.mode):
        db = create_database(cluster)
        orgs = prepare(db, case)
        print(datetime.now(UTC), case)  # noqa: T201
        run = asyncio.run(load(db, case, orgs))
        args.output.write_text(json.dumps({**result, "pending_audit": run}, indent=2) + "\n")
        run.update(audit(db, case))
        check_results(run, case)
        print(run["valid"], run["outcomes"], run["latency"]["arrival"])  # noqa: T201
        result["runs"].append(run)
        args.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
