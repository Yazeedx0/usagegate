from typing import Any

from testing.bench.open_loop import SECOND, Case, Histogram, check_results, workload


def test_scheduled_arrivals_do_not_move_when_a_worker_is_late() -> None:
    case = Case(2000, 1)
    # Five completions at 10 ms still include each request's queueing from its original slot.
    latency = Histogram()
    for index in range(5):
        latency.record(10_000_000 - case.offset_ns(index))
    assert latency.summary() == {
        "n": 5,
        "p50_ms": 9,
        "p95_ms": 10,
        "p99_ms": 10,
        "p99.9_ms": 10,
        "p100_ms": 10,
    }
    assert case.offset_ns(case.count - 1) == SECOND - 500_000
    assert Histogram().summary() == {"n": 0}


def test_rate_matrix_has_all_controls() -> None:
    matrix = workload("matrix")
    assert len(matrix) == 48
    for rate in (100, 250, 500, 1000, 1500, 2000):
        assert {c for c in matrix if c.rate == rate} == {
            Case(rate, 10, orgs, depth, reject)
            for orgs in (1, 32)
            for depth in (1, 3)
            for reject in (True, False)
        }


def test_timeout_is_neither_a_denial_nor_a_counter_discrepancy() -> None:
    report: dict[str, Any] = {
        "invalid": 0,
        "mismatches": 0,
        "held": 0,
        "denied": 9,
        "transitions": 9,
        "outcomes": {"denied": 9, "LockNotAvailable": 1},
        "database": {"deadlocks": 0},
        "latency": {"arrival": {"n": 10}},
    }
    case = Case(10, 1, reject=True)
    check_results(report, case)
    assert report["financial_match"]
    assert not report["valid"]
    report["outcomes"] = {"denied": 10}
    check_results(report, case)
    assert not report["financial_match"]
    report["denied"] = report["transitions"] = 10
    check_results(report, case)
    assert report["valid"]
    report["mismatches"] = 1
    check_results(report, case)
    assert not report["financial_match"]
    assert not report["valid"]
    report["mismatches"] = 0
    report["clock_drift_ms"] = 76_000
    check_results(report, case)
    assert report["financial_match"]
    assert not report["clock_ok"]
    assert not report["valid"]


def test_every_escrow_cell_has_a_direct_control() -> None:
    cases = workload("escrow")
    direct = {c for c in cases if not c.escrow_grant}
    for case in (c for c in cases if c.escrow_grant):
        control = Case(
            case.rate,
            case.seconds,
            case.orgs,
            case.levels,
            workers=case.workers,
            root_limit=case.root_limit,
            capacity_factor=case.capacity_factor,
        )
        assert control in direct, case
    near_limit = [c for c in cases if c.root_limit is not None]
    assert {c.expected_admitted for c in near_limit} == {10_000}
    assert all(c.capacity_factor == 2 for c in cases)
