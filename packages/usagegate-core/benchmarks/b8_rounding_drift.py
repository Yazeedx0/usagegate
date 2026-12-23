import argparse
import os
import platform
import random
import sys
import time
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from fractions import Fraction

from usagegate_core.money import ExactNano, round_hold, round_settlement

# Synthetic per-1M-token prices in nano-USD (USD × 10⁹), shaped like real catalogs.
PRICES_NANO_PER_MTOK = (
    37_500_000,
    75_000_000,
    150_000_000,
    250_000_000,
    300_000_000,
    1_250_000_000,
    2_500_000_000,
    3_000_000_000,
    10_000_000_000,
    15_000_000_000,
    75_000_000_000,
)
FACTORS_TENTHS = (5, 10, 11)  # multipliers 0.5, 1.0, 1.1 (batch, none, regional)


@dataclass(frozen=True)
class Scenario:
    name: str
    boundary: str
    denominator: int
    description: str
    generate: Callable[[random.Random], int]
    """Returns the numerator of one exact amount over ``denominator``."""


def _realistic(rng: random.Random) -> int:
    # q tokens × price per 1M × factor/10  ==  q × price × factor / 10⁷  → denominator 10⁷
    tokens = rng.randrange(1, 2_000_000)
    return tokens * rng.choice(PRICES_NANO_PER_MTOK) * rng.choice(FACTORS_TENTHS)


SCENARIOS = {
    s.name: s
    for s in (
        Scenario(
            "uniform_residues",
            "R-b",
            10**6,
            "amounts with uniformly distributed sub-nano residues (10⁻⁶ grid)",
            lambda rng: rng.randrange(0, 10**15),
        ),
        Scenario(
            "realistic_catalog",
            "R-b",
            10**7,
            "token counts × catalog-shaped prices × batch/regional multipliers",
            _realistic,
        ),
        Scenario(
            "realistic_reversals",
            "R-b",
            10**7,
            "negated realistic amounts (reversals / credits)",
            lambda rng: -_realistic(rng),
        ),
        Scenario(
            "adversarial_ties_even_floor",
            "R-b",
            2,
            "every amount is k + ½ with k even: every tie rounds down",
            lambda rng: 4 * rng.randrange(0, 10**12) + 1,
        ),
        Scenario(
            "adversarial_ties_odd_floor",
            "R-b",
            2,
            "every amount is k + ½ with k odd: every tie rounds up",
            lambda rng: 4 * rng.randrange(0, 10**12) + 3,
        ),
        Scenario(
            "adversarial_ties_mixed",
            "R-b",
            2,
            "every amount is an exact tie, parity random",
            lambda rng: 2 * rng.randrange(0, 10**12) + 1,
        ),
        Scenario(
            "adversarial_just_below_half",
            "R-b",
            2 * 10**9,
            "every amount is k + ½ − 5·10⁻¹⁰ nano: maximal non-tie round-down",
            lambda rng: (2 * rng.randrange(0, 10**9) + 1) * 10**9 - 1,
        ),
        Scenario(
            "adversarial_sub_nano",
            "R-b",
            10**9,
            "every amount is in (0, ½) nano: all settle to 0 (one-directional loss)",
            lambda rng: rng.randrange(1, 5 * 10**8),
        ),
        Scenario(
            "hold_ceiling_realistic",
            "R-a",
            10**7,
            "realistic amounts rounded up for holds (always ≥ exact)",
            _realistic,
        ),
    )
}


@dataclass(frozen=True)
class ChunkResult:
    count: int
    error_numerator: int  # Σ (rounded·D − numerator)
    max_abs_error_numerator: int
    ties: int


def _settle(exact: ExactNano) -> int:
    return round_settlement(exact).rounded.nanos


def _hold(exact: ExactNano) -> int:
    return round_hold(exact).nanos


def _run_chunk(args: tuple[str, int, int]) -> ChunkResult:
    name, seed, count = args
    scenario = SCENARIOS[name]
    rng = random.Random(seed)
    denominator = scenario.denominator
    rounding = _hold if scenario.boundary == "R-a" else _settle
    total = 0
    worst = 0
    ties = 0
    for _ in range(count):
        numerator = scenario.generate(rng)
        rounded = rounding(ExactNano(Fraction(numerator, denominator)))
        error = rounded * denominator - numerator
        total += error
        worst = max(worst, abs(error))
        if 2 * abs(error) == denominator:
            ties += 1
    return ChunkResult(count, total, worst, ties)


def _chunks(name: str, n: int, workers: int) -> Iterator[tuple[str, int, int]]:
    pieces = workers * 8
    base, extra = divmod(n, pieces)
    for index in range(pieces):
        count = base + (1 if index < extra else 0)
        if count:
            yield name, 1_000_003 * index + zlib.crc32(name.encode()), count


def _nano_text(value: Fraction) -> str:
    sign = "-" if value < 0 else "+"
    magnitude = abs(value)
    whole, remainder = divmod(magnitude.numerator, magnitude.denominator)
    frac_digits = (remainder * 10**6) // magnitude.denominator
    return f"{sign}{whole}.{frac_digits:06d}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, default=10**8, help="settlements per scenario")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--scenarios", nargs="*", default=list(SCENARIOS))
    args = parser.parse_args()

    print("# B8 rounding drift")
    print(
        f"python {platform.python_version()} ({platform.python_implementation()}), "
        f"{platform.platform()}, {platform.machine()}, "
        f"cpus={os.cpu_count()}, workers={args.workers}"
    )
    print(
        f"N per scenario = {args.n:,}; PYTHONHASHSEED={os.environ.get('PYTHONHASHSEED', 'unset')}\n"
    )
    header = (
        "| scenario | boundary | N | signed drift (nano-USD) | drift / N | bound | "
        "max per-op |error| | ties | seconds | ops/s |"
    )
    print(header)
    print("|" + "---|" * 10)
    failures = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for name in args.scenarios:
            scenario = SCENARIOS[name]
            started = time.perf_counter()
            results = list(pool.map(_run_chunk, _chunks(name, args.n, args.workers)))
            elapsed = time.perf_counter() - started
            count = sum(r.count for r in results)
            drift = Fraction(sum(r.error_numerator for r in results), scenario.denominator)
            worst = Fraction(max(r.max_abs_error_numerator for r in results), scenario.denominator)
            ties = sum(r.ties for r in results)
            if scenario.boundary == "R-b":
                bound = Fraction(count, 2)
                ok = abs(drift) <= bound and worst <= Fraction(1, 2)
                bound_text = f"±{count // 2:,}.{5 if count % 2 else 0}"
            else:
                bound = Fraction(count)
                ok = 0 <= drift < bound and worst < 1
                bound_text = f"[0, {count:,})"
            failures += not ok
            print(
                f"| {name} | {scenario.boundary} | {count:,} | {_nano_text(drift)} | "
                f"{float(drift / count):+.6f} | {bound_text} | {float(worst):.9f} | {ties:,} | "
                f"{elapsed:.1f} | {count / elapsed:,.0f} |" + ("" if ok else " **BOUND VIOLATED**")
            )
            sys.stdout.flush()
    print("\nall bounds hold" if failures == 0 else f"\n{failures} scenario(s) violated the bound")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
