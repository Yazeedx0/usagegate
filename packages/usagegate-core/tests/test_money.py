from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pricing_oracle as oracle
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

import usagegate_core
from usagegate_core.money import (
    INT64_MAX,
    INT64_MIN,
    MAX_BUDGET_LIMIT,
    NANOS_PER_USD,
    ExactNano,
    InvalidAmountError,
    MoneyOverflowError,
    NanoUSD,
    format_decimal,
    format_usd,
    nano_from_usd,
    parse_decimal,
    round_hold,
    round_settlement,
    sum_exact,
    sum_nano,
)
from usagegate_devtools.source_checks import Rule, check_source

int64 = st.integers(min_value=INT64_MIN, max_value=INT64_MAX)
exact_amounts = st.fractions(max_denominator=10**12).filter(lambda f: abs(f) < 10**15)


def frac(value: Fraction) -> oracle.Ratio:
    return value.numerator, value.denominator


# ----------------------------------------------------------------------------- M1


@pytest.mark.invariant("M1")
class TestNoFloatingPoint:
    @pytest.mark.parametrize("bad", [1.0, 0.5, float("inf"), True, Decimal(1), "1", None])
    def test_nano_usd_accepts_only_int(self, bad: object) -> None:
        with pytest.raises(InvalidAmountError):
            NanoUSD(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", [0.5, 1, Decimal("0.5"), "1/2"])
    def test_exact_nano_accepts_only_fraction(self, bad: object) -> None:
        with pytest.raises(InvalidAmountError):
            ExactNano(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "text", ["nan", "inf", "-Infinity", "1/3", "0x10", "1_000", "", " ", "1.2.3", "e5"]
    )
    def test_parse_decimal_rejects_non_decimal_literals(self, text: str) -> None:
        with pytest.raises(InvalidAmountError):
            parse_decimal(text)

    @pytest.mark.parametrize("bad", [0.5, Decimal("0.5"), 1])
    def test_parse_decimal_rejects_non_string_input(self, bad: object) -> None:
        with pytest.raises(InvalidAmountError):
            parse_decimal(bad)  # type: ignore[arg-type]

    @given(
        st.integers(min_value=-(10**20), max_value=10**20), st.integers(min_value=-30, max_value=30)
    )
    def test_decimal_text_parses_exactly_like_the_oracle(self, digits: int, exponent: int) -> None:
        text = f"{digits}e{exponent}"
        assert frac(parse_decimal(text)) == oracle.parse_decimal(text)

    def test_financial_package_contains_no_float_constructs(self) -> None:
        """Structural check: run the UG001-UG003 rule over every core module, no suppressions."""
        package = Path(usagegate_core.__file__).parent
        modules = sorted(package.rglob("*.py"))
        assert modules
        for module in modules:
            source = module.read_text(encoding="utf-8")
            assert "ug: allow" not in source, f"{module} suppresses a financial rule"
            violations = check_source(source, str(module), frozenset(), exact_arithmetic=True)
            assert [v for v in violations if v.rule in {Rule.FLOAT, Rule.TRUE_DIVISION}] == []


# ----------------------------------------------------------------------------- M2


@pytest.mark.invariant("M2")
class TestSingleIntegerUnit:
    def test_amounts_are_integer_nano_usd(self) -> None:
        one_usd = NanoUSD(NANOS_PER_USD)
        assert one_usd.nanos == 1_000_000_000
        assert str(one_usd) == "1 USD"
        assert str(NanoUSD(1)) == "0.000000001 USD"

    def test_no_implicit_conversion_with_plain_numbers(self) -> None:
        amount = NanoUSD(5)
        with pytest.raises(TypeError):
            _ = amount + 1  # type: ignore[operator]
        with pytest.raises(TypeError):
            _ = amount + ExactNano(Fraction(1))  # type: ignore[operator]
        five: object = 5
        assert amount != five
        assert not hasattr(amount, "__int__")
        assert not hasattr(amount, "__float__")

    @given(int64, int64)
    def test_arithmetic_stays_in_the_integer_unit(self, a: int, b: int) -> None:
        assume(INT64_MIN <= a + b <= INT64_MAX and INT64_MIN <= a - b <= INT64_MAX)
        assert (NanoUSD(a) + NanoUSD(b)).nanos == a + b
        assert (NanoUSD(a) - NanoUSD(b)).nanos == a - b
        assert type((NanoUSD(a) + NanoUSD(b)).nanos) is int

    def test_rounding_boundaries_return_integer_amounts(self) -> None:
        exact = ExactNano(Fraction(7, 3))
        assert isinstance(round_settlement(exact).rounded, NanoUSD)
        assert isinstance(round_hold(exact), NanoUSD)
        assert isinstance(nano_from_usd("0.1").rounded, NanoUSD)


# ----------------------------------------------------------------------------- M3


@pytest.mark.invariant("M3")
class TestCapacity:
    def test_int64_boundaries(self) -> None:
        assert NanoUSD(INT64_MAX).nanos == 2**63 - 1
        assert NanoUSD(INT64_MIN).nanos == -(2**63)
        with pytest.raises(MoneyOverflowError):
            NanoUSD(INT64_MAX + 1)
        with pytest.raises(MoneyOverflowError):
            NanoUSD(INT64_MIN - 1)

    def test_arithmetic_overflow_is_detected_not_wrapped(self) -> None:
        with pytest.raises(MoneyOverflowError):
            _ = NanoUSD(INT64_MAX) + NanoUSD(1)
        with pytest.raises(MoneyOverflowError):
            _ = NanoUSD(INT64_MIN) - NanoUSD(1)
        with pytest.raises(MoneyOverflowError):
            _ = -NanoUSD(INT64_MIN)

    def test_sums_may_pass_through_large_values_but_total_must_fit(self) -> None:
        assert (
            sum_nano([NanoUSD(INT64_MAX), NanoUSD(INT64_MAX), NanoUSD(-INT64_MAX)]).nanos
            == INT64_MAX
        )
        with pytest.raises(MoneyOverflowError):
            sum_nano([NanoUSD(INT64_MAX), NanoUSD(1)])

    def test_rounding_an_exact_amount_beyond_int64_overflows(self) -> None:
        with pytest.raises(MoneyOverflowError):
            round_settlement(ExactNano(Fraction(INT64_MAX) + Fraction(1, 2) + 1))
        with pytest.raises(MoneyOverflowError):
            round_hold(ExactNano(Fraction(INT64_MAX) + Fraction(1, 10**9)))

    def test_budget_limit_cap_is_one_billion_usd_and_representable(self) -> None:
        assert MAX_BUDGET_LIMIT == 10**9 * NANOS_PER_USD
        assert NanoUSD(MAX_BUDGET_LIMIT).nanos < INT64_MAX

    @given(st.integers(min_value=-(2**70), max_value=2**70))
    def test_construction_succeeds_exactly_inside_the_range(self, value: int) -> None:
        if INT64_MIN <= value <= INT64_MAX:
            assert NanoUSD(value).nanos == value
        else:
            with pytest.raises(MoneyOverflowError):
                NanoUSD(value)


# ----------------------------------------------------------------------------- M7 + R-a/R-b


@pytest.mark.invariant("M7")
class TestSettlementRoundingDrift:
    @pytest.mark.parametrize(
        ("exact", "expected"),
        [
            (Fraction(0), 0),
            (Fraction(1, 2), 0),
            (Fraction(3, 2), 2),
            (Fraction(5, 2), 2),
            (Fraction(-1, 2), 0),
            (Fraction(-3, 2), -2),
            (Fraction(-5, 2), -2),
            (Fraction(499_999, 1_000_000), 0),
            (Fraction(500_001, 1_000_000), 1),
            (Fraction(-500_001, 1_000_000), -1),
            (Fraction(1, 10**30), 0),
        ],
    )
    def test_half_even_ties_and_neighbours(self, exact: Fraction, expected: int) -> None:
        assert round_settlement(ExactNano(exact)).rounded.nanos == expected

    @given(exact_amounts)
    def test_matches_independent_oracle_and_keeps_residue(self, value: Fraction) -> None:
        settled = round_settlement(ExactNano(value))
        assert settled.rounded.nanos == oracle.round_half_even(frac(value))
        assert settled.exact.value == value
        assert settled.residue == settled.rounded.nanos - value
        assert abs(settled.residue) <= Fraction(1, 2)

    @given(st.lists(exact_amounts, max_size=200))
    def test_cumulative_drift_never_exceeds_half_a_nano_per_settlement(
        self, values: list[Fraction]
    ) -> None:
        rounded = sum(round_settlement(ExactNano(v)).rounded.nanos for v in values)
        drift = rounded - sum(values, Fraction(0))
        assert abs(drift) <= Fraction(len(values), 2)

    @pytest.mark.parametrize("n", [1, 2, 1_000, 100_001])
    def test_adversarial_ties_reach_the_bound_exactly(self, n: int) -> None:
        """All ties on an even integer round down: drift is -n/2, so the bound is tight."""
        values = [Fraction(4 * k + 1, 2) for k in range(n)]  # 0.5, 2.5, 4.5, ... (even floors)
        drift = sum(round_settlement(ExactNano(v)).rounded.nanos for v in values) - sum(values)
        assert drift == Fraction(-n, 2)

    def test_alternating_ties_cancel(self) -> None:
        values = [Fraction(2 * k + 1, 2) for k in range(10_000)]  # 0.5, 1.5, 2.5, ...
        drift = sum(round_settlement(ExactNano(v)).rounded.nanos for v in values) - sum(values)
        assert drift == 0

    def test_sub_nano_charges_round_to_zero_but_stay_visible_as_exact(self) -> None:
        tiny = ExactNano(Fraction(375, 10_000))  # 0.0375 nano-USD
        settled = round_settlement(tiny)
        assert settled.rounded.is_zero()
        assert settled.exact == tiny
        assert settled.residue == -Fraction(375, 10_000)

    @given(exact_amounts)
    def test_negative_adjustments_round_symmetrically(self, value: Fraction) -> None:
        positive = round_settlement(ExactNano(value)).rounded
        negative = round_settlement(ExactNano(-value)).rounded
        assert negative == -positive


class TestHoldRounding:
    @given(exact_amounts.filter(lambda f: f >= 0))
    def test_hold_is_the_smallest_integer_not_below_the_bound(self, value: Fraction) -> None:
        hold = round_hold(ExactNano(value)).nanos
        assert hold == oracle.round_up(frac(value))
        assert hold >= value > hold - 1

    def test_minimum_positive_bound_reserves_one_nano(self) -> None:
        assert round_hold(ExactNano(Fraction(1, 10**30))).nanos == 1
        assert round_hold(ExactNano(Fraction(0))).nanos == 0

    def test_negative_bound_is_rejected(self) -> None:
        with pytest.raises(InvalidAmountError):
            round_hold(ExactNano(Fraction(-1, 2)))


class TestProviderAmounts:
    @pytest.mark.parametrize(
        ("text", "nanos", "residue"),
        [
            ("0", 0, Fraction(0)),
            ("0.000000001", 1, Fraction(0)),
            ("123.78912", 123_789_120_000, Fraction(0)),
            ("-4.5", -4_500_000_000, Fraction(0)),
            ("0.0000000015", 2, Fraction(1, 2)),
            ("0.0000000025", 2, Fraction(-1, 2)),
            ("1e-10", 0, Fraction(-1, 10)),
            ("2.5E-6", 2_500, Fraction(0)),
        ],
    )
    def test_exact_up_to_nine_places_then_half_even_with_residue(
        self, text: str, nanos: int, residue: Fraction
    ) -> None:
        converted = nano_from_usd(text)
        assert converted.rounded.nanos == nanos
        assert converted.residue == residue

    def test_decimal_input_is_exact_and_non_finite_is_rejected(self) -> None:
        assert nano_from_usd(Decimal("0.1")).rounded.nanos == 100_000_000
        for bad in (Decimal("NaN"), Decimal("Infinity")):
            with pytest.raises(InvalidAmountError):
                nano_from_usd(bad)


class TestDisplayAndFormatting:
    @pytest.mark.parametrize(
        ("nanos", "places", "text"),
        [
            (0, 2, "$0.00"),
            (1_005_000_000, 2, "$1.00"),
            (1_015_000_000, 2, "$1.02"),
            (-1_015_000_000, 2, "-$1.02"),
            (1, 9, "$0.000000001"),
            (2_500_000_000, 0, "$2"),
        ],
    )
    def test_display_is_half_even_text(self, nanos: int, places: int, text: str) -> None:
        assert format_usd(NanoUSD(nanos), places) == text

    def test_display_places_are_bounded(self) -> None:
        with pytest.raises(ValueError, match="places"):
            format_usd(NanoUSD(1), 10)

    @given(
        st.integers(min_value=-(10**30), max_value=10**30), st.integers(min_value=0, max_value=20)
    )
    def test_format_decimal_round_trips(self, digits: int, places: int) -> None:
        value = Fraction(digits, 10**places)
        assert parse_decimal(format_decimal(value)) == value

    def test_format_decimal_rejects_non_terminating(self) -> None:
        with pytest.raises(InvalidAmountError):
            format_decimal(Fraction(1, 3))


def test_zero_value_operations() -> None:
    zero = NanoUSD.zero()
    assert zero.is_zero()
    assert not zero.is_negative()
    assert zero + zero == zero
    assert -zero == zero
    assert sum_nano([]) == zero
    assert sum_exact([]) == ExactNano.zero()
    assert round_settlement(ExactNano.zero()).rounded == zero
    assert round_hold(ExactNano.zero()) == zero
