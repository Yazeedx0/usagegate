# B8 — Rounding drift

Executed 2026-12-20 for milestone M1. Script:
`packages/usagegate-core/benchmarks/b8_rounding_drift.py`. This part covers the rounding boundaries.
[Part 2](#part-2-holds-and-releases-through-the-real-pipeline) runs holds and releases against real
PostgreSQL counters (invariants M5 and M6).

## Environment

| Item | Value |
|---|---|
| Hardware | Apple M5, 10 cores, 16 GiB RAM |
| OS | macOS 27.3 (arm64) |
| Python | CPython 3.15.3 (via uv 0.13.15) |
| Workers | 10 processes (`ProcessPoolExecutor`) |
| N | 100,000,000 settlements per scenario (900,000,000 total) |
| Wall time | 3 min 25 s (1,802 CPU-seconds) |

## Methodology

- Every amount is generated deterministically (fixed per-chunk seeds via CRC32, independent of
  `PYTHONHASHSEED`). It is passed through the **production** boundary functions:
  `usagegate_core.money.round_settlement` (R-b, half-even) or `round_hold` (R-a, ceil).
- Each scenario's amounts share a known common denominator D. The signed error
  Σ(rounded·D − numerator) is therefore an exact integer sum. **No floating point is used in the
  measurement.** Floats appear only in the "drift / N" and "ops/s" display columns.
- The run asserts the mathematical bound for each scenario:
  - R-b: |Σ drift| ≤ N/2 and every per-operation |error| ≤ ½;
  - R-a: 0 ≤ Σ drift < N and every per-operation error < 1.
- The full run was executed **twice** (once before final lint-only refactors, once on the final
  code). All drift, bound, max-error, and tie-count columns are **identical** across both runs.
  Only timings differ.

## Results (final run)

| Scenario | Boundary | Workload | Signed drift (nano-USD) | Drift / N | Mathematical bound | Max per-op \|error\| | Exact ties |
|---|---|---|---|---|---|---|---|
| uniform_residues | R-b | residues uniform on a 10⁻⁶ grid | −2,594.574717 | −0.000026 | ±50,000,000 | 0.5 | 100 |
| realistic_catalog | R-b | token counts × catalog-shaped prices × batch/regional multipliers | +1,641.25 | +0.000016 | ±50,000,000 | 0.5 | 6,059,694 |
| realistic_reversals | R-b | negated realistic amounts | −107.75 | −0.000001 | ±50,000,000 | 0.5 | 6,062,823 |
| adversarial_ties_even_floor | R-b | every amount k + ½, k even | **−50,000,000** | −0.5 | ±50,000,000 | 0.5 | 100,000,000 |
| adversarial_ties_odd_floor | R-b | every amount k + ½, k odd | **+50,000,000** | +0.5 | ±50,000,000 | 0.5 | 100,000,000 |
| adversarial_ties_mixed | R-b | every amount a tie, parity random | −7,051 | −0.000071 | ±50,000,000 | 0.5 | 100,000,000 |
| adversarial_just_below_half | R-b | every amount k + ½ − 5·10⁻¹⁰ | −49,999,999.95 | −0.5 | ±50,000,000 | 0.4999999995 | 0 |
| adversarial_sub_nano | R-b | every amount in (0, ½) nano | −24,997,984.567546 | −0.24998 | ±50,000,000 | 0.499999993 | 0 |
| hold_ceiling_realistic | R-a | realistic amounts, rounded up | +4,544,770.5 | +0.045448 | [0, 100,000,000) | 0.75 | 6,057,639 |

Throughput (informational, not a requirement): 3.9–5.3 M rounding operations per second across
10 processes. That is roughly 0.4–0.5 M/s per core, including Fraction construction and
workload generation.

## Interpretation

- **The bound holds in every scenario, and it is tight.** Adversarial all-tie workloads with a
  fixed floor parity reach exactly −N/2 or +N/2. No smaller worst-case bound is true for
  per-settlement half-even rounding. In absolute terms, 10⁸ settlements → at most $0.05.
- **Direction matters only under adversarial distributions.** With realistic and uniform
  residues, the drift is ~10⁻⁵ nano per settlement and its sign is not systematic. Mixed-parity
  ties cancel (−7,051 over 10⁸ ties, consistent with a random walk of order √N ≈ 10⁴).
- **Sub-nano charges are one-directional.** When every charge is below ½ nano, half-even settles
  all of them to 0. The loss is about ¼ nano per settlement and is never silent: the exact amount
  and residue are kept with every settlement (R-b stores the exact pre-rounding value). Pricing
  individual single-token requests at very low prices is the realistic way to approach this regime.
- **Holds over-reserve by design.** Ceil adds 0.045 nano per hold on realistic amounts (bound < 1).
  Holds are released using the stored integer, so this is never a ledger amount.

## Mathematical bound vs. observation

| Statement | Status |
|---|---|
| \|drift\| ≤ N/2 for R-b | **Proven** (each \|residue\| ≤ ½ by construction of half-even). Asserted in this benchmark and in property tests (`test_money.py`, M7) |
| The bound is attained | **Observed** in the adversarial tie scenarios (exactly ±N/2) |
| Realistic drift ≈ 0 | **Observed** for the synthetic realistic workload above. Not a guarantee for every real price/usage distribution |
| Hold drift in [0, N) | **Proven** for ceil; observed +0.045 N on the realistic workload |

## Part 2: holds and releases through the real pipeline

| Workload | Observed | Criterion |
|---|---|---|
| 4 organizations × 250,000 holds and releases, 250 per transaction, PostgreSQL 17 | 512.315 s, zero counter and lifecycle residue | Both residues exactly zero |

It used the production admission, inbox, poster and release functions. The counter is checked after
every batch, and release counts and the audit at the end. An earlier run also had zero residue, in
475.281 s. A Docker shutdown interrupted one more run, which is not counted. The timing is
descriptive and says nothing about production latency.

```sh
PYTHONPATH=packages/usagegate-server/tests uv run python packages/usagegate-server/benchmarks/b8_cycles.py
```
