import csv
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from testing.bench.open_loop import Case, check_results, workload

REPORTS = Path("docs/benchmarks")
SOURCES = {"sustain": "m3-sustained", "matrix": "m3-matrix", "controls": "m3-controls"}


def rows(directory: Path) -> Iterator[dict[str, Any]]:
    for mode, name in SOURCES.items():
        payload = json.loads((directory / f"{name}.json").read_text())
        for expected, run in zip(workload(mode), payload["runs"], strict=True):
            case = Case(**run["case"])
            if expected != case:
                raise ValueError(f"unexpected case {case}")
            check_results(run, case)
            if (
                not run["clock_ok"]
                or not run["financial_match"]
                or sum(run["outcomes"].values()) != case.count
                or run["latency"]["arrival"]["n"] != case.count
            ):
                raise ValueError(f"incomplete or inconsistent run {case}")
            yield summary(mode, case, run)


def summary(mode: str, case: Case, run: dict[str, Any]) -> dict[str, Any]:
    counts = run["outcomes"]
    waits = run["active_backend_samples"]
    db = run["database"]
    query = next(q for q in run["statements"] if q["sql"].startswith("SELECT * FROM ug_admit("))
    hits = query["shared_blks_hit"]
    locks = sum(n for event, n in waits.items() if event.startswith("Lock:"))
    row = {
        "series": mode,
        "control": case.control,
        "target_rps": "" if case.control == "burst" else case.rate,
        "seconds": run["elapsed_s"],
        "clock_drift_ms": run["clock_drift_ms"],
        "orgs": case.orgs,
        "levels": case.levels,
        "expected": "deny" if case.reject else "admit",
        "pool_size": case.pool,
        "scheduled": case.count,
        "finished_within_window": "" if case.control == "burst" else run["within_window"],
        "admitted": counts.get("admitted", 0),
        "denied": counts.get("denied", 0),
        "lock_timeouts": counts.get("LockNotAvailable", 0),
        "pool_timeouts": counts.get("PoolTimeout", 0),
        "serialization_failures": counts.get("SerializationFailure", 0),
        "deadlocks": db["deadlocks"],
        "errors": case.count - run["held"] - run["denied"],
        "decision_rps": round(run["throughput"], 2),
        "client_cores": round(run["client_cores"], 3),
        "postgres_cores": round(run["db_cores"], 3),
        "postgres_cpu_pct_of_8": round(run["db_cores"] * 100 / 8, 2),
        "active_backends_mean": round(sum(waits.values()) / run["samples"], 2),
        "lock_pct_active_samples": round(100 * locks / max(1, sum(waits.values())), 2),
        "statement_mean_ms": query["mean_ms"],
        "shared_hits_per_call": round(hits / query["calls"], 2),
        "shared_reads_per_call": round(query["shared_blks_read"] / query["calls"], 4),
        "wal_sync_mean_ms": round(db["wal_sync_time"] / db["wal_sync"], 4)
        if db["wal_sync"]
        else "",
        "wal_bytes": db["wal_bytes"],
        "financial_match": run["financial_match"],
    }
    distribution = {
        **run["latency"],
        "lock_age": run["lock_age"],
        "commit_probe": run["commit_probe"],
    }
    for name in (
        "arrival",
        "schedule",
        "service",
        "pool",
        "transaction",
        "lock_age",
        "commit_probe",
        "statement",
        "commit",
    ):
        hist = distribution.get(name, {})
        row[f"{name}_n"] = hist.get("n", 0)
        for p in (50, 95, 99):
            key = f"p{p}_ms"
            row[f"{name}_{key}"] = hist.get(key, "")
    return row


def main() -> None:
    data = list(rows(REPORTS))
    with (REPORTS / "m3-open-loop.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(data[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(data)


if __name__ == "__main__":
    main()
