import argparse
import csv
import json
from pathlib import Path
from typing import Any

from testing.bench.open_loop import Case, check_results, workload

FIELDS = (
    "label",
    "mode",
    "rate",
    "orgs",
    "levels",
    "workers",
    "slots",
    "grant_usd",
    "admitted",
    "denied",
    "contention",
    "other_errors",
    "decision_rps",
    "p50_ms",
    "p95_ms",
    "p99_ms",
    "p99_9_ms",
    "pool_p99_ms",
    "txn_p99_ms",
    "txn_p99_9_ms",
    "lock_wait_share",
    "lock_age_p99_ms",
    "counter_lock_stmts",
    "lease_lock_stmts",
    "counter_updates",
    "lease_updates",
    "leases",
    "refills",
    "reclaimed",
    "near_limit_returns",
    "stranded_denials",
    "audit_mismatches",
    "deadlocks",
    "db_cores",
    "valid",
)


def label(case: Case) -> str:
    if case.root_limit is not None:
        return "near-limit"
    if case.reclaim_every_ms:
        return "idle-reclaim"
    if case.orgs > 1:
        return "32-orgs"
    return f"{case.levels}-level"


def row(run: dict[str, Any]) -> dict[str, Any]:
    case = Case(**run["case"])
    check_results(run, case)
    counts = run["outcomes"]
    latency = run["latency"]
    waits = run["active_backend_samples"]
    active = sum(waits.values()) or 1
    locks = sum(n for event, n in waits.items() if event.startswith("Lock:"))
    decided = counts.get("admitted", 0) + counts.get("denied", 0)
    contention = counts.get("LockNotAvailable", 0)
    return {
        "label": label(case),
        "mode": "escrow" if case.escrow_grant else "direct",
        "rate": case.rate,
        "orgs": case.orgs,
        "levels": case.levels,
        "workers": case.workers,
        "slots": case.slots if case.escrow_grant else "",
        "grant_usd": case.escrow_grant or "",
        "admitted": counts.get("admitted", 0),
        "denied": counts.get("denied", 0),
        "contention": contention,
        "other_errors": sum(counts.values()) - decided - contention,
        "decision_rps": round(run["throughput"], 1),
        "p50_ms": latency["arrival"].get("p50_ms"),
        "p95_ms": latency["arrival"].get("p95_ms"),
        "p99_ms": latency["arrival"].get("p99_ms"),
        "p99_9_ms": latency["arrival"].get("p99.9_ms"),
        "pool_p99_ms": latency["pool"].get("p99_ms"),
        "txn_p99_ms": latency["transaction"].get("p99_ms"),
        "txn_p99_9_ms": latency["transaction"].get("p99.9_ms"),
        "lock_wait_share": round(locks / active, 4),
        "lock_age_p99_ms": run["lock_age"].get("p99_ms", ""),
        "counter_lock_stmts": run["counter_lock_statements"],
        "lease_lock_stmts": run["lease_lock_statements"],
        "counter_updates": run["database"]["counter_updates"],
        "lease_updates": run["database"]["lease_updates"],
        "leases": run["escrow"]["leases"],
        "refills": run["escrow"]["refills"],
        "reclaimed": run["escrow"]["reclaimed"],
        "near_limit_returns": run["escrow"]["near_limit_returns"],
        "stranded_denials": run["escrow"]["stranded_denials"],
        "audit_mismatches": run["escrow"]["audit_mismatches"],
        "deadlocks": run["database"]["deadlocks"],
        "db_cores": round(run["db_cores"], 3),
        "valid": run["valid"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    payload = json.loads(args.report.read_text())
    runs = payload["runs"]
    expected = workload("escrow")
    if [Case(**run["case"]) for run in runs] != expected:
        raise ValueError("the report does not contain exactly the escrow workload, in order")
    rows = [row(run) for run in runs]
    with args.report.with_suffix(".csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print("| " + " | ".join(FIELDS) + " |")  # noqa: T201
    print("|" + "---|" * len(FIELDS))  # noqa: T201
    for item in rows:
        print("| " + " | ".join(str(item[f]) for f in FIELDS) + " |")  # noqa: T201


if __name__ == "__main__":
    main()
