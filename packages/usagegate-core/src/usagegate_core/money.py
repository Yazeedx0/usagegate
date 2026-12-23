import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Final

NANOS_PER_USD: Final = 1_000_000_000
INT64_MIN: Final = -(2**63)
INT64_MAX: Final = 2**63 - 1
NANO_DECIMAL_PLACES: Final = 9
MAX_BUDGET_LIMIT: Final = 10**18
"""Largest configurable per-node budget limit in nano-USD ($10⁹), M3."""

_DECIMAL_LITERAL: Final = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


class MoneyError(Exception):
    """Base class for monetary arithmetic errors."""


class MoneyOverflowError(MoneyError):
    """A result does not fit the signed 64-bit nano-USD range."""


class InvalidAmountError(MoneyError, ValueError):
    """An input is not an exact, finite, well-formed monetary value."""


@dataclass(frozen=True, slots=True, order=True)
class NanoUSD:
    """An integer number of nano-USD within the PostgreSQL ``bigint`` range."""

    nanos: int

    def __post_init__(self) -> None:
        if type(self.nanos) is not int:
            raise InvalidAmountError(f"NanoUSD requires an int, got {type(self.nanos).__name__}")
        if not INT64_MIN <= self.nanos <= INT64_MAX:
            raise MoneyOverflowError(f"{self.nanos} nano-USD is outside the int64 range")

    @classmethod
    def zero(cls) -> "NanoUSD":
        return cls(0)

    def __add__(self, other: "NanoUSD") -> "NanoUSD":
        if not isinstance(other, NanoUSD):
            return NotImplemented
        return NanoUSD(self.nanos + other.nanos)

    def __sub__(self, other: "NanoUSD") -> "NanoUSD":
        if not isinstance(other, NanoUSD):
            return NotImplemented
        return NanoUSD(self.nanos - other.nanos)

    def __neg__(self) -> "NanoUSD":
        return NanoUSD(-self.nanos)

    def is_zero(self) -> bool:
        return self.nanos == 0

    def is_negative(self) -> bool:
        return self.nanos < 0

    def to_exact(self) -> "ExactNano":
        return ExactNano(Fraction(self.nanos))

    def __str__(self) -> str:
        return f"{format_decimal(Fraction(self.nanos, NANOS_PER_USD))} USD"


@dataclass(frozen=True, slots=True, order=True)
class ExactNano:
    """An exact rational amount of nano-USD. Intermediate results only."""

    value: Fraction

    def __post_init__(self) -> None:
        if type(self.value) is not Fraction:
            raise InvalidAmountError(
                f"ExactNano requires a Fraction, got {type(self.value).__name__}"
            )

    @classmethod
    def zero(cls) -> "ExactNano":
        return cls(Fraction(0))

    def __add__(self, other: "ExactNano") -> "ExactNano":
        if not isinstance(other, ExactNano):
            return NotImplemented
        return ExactNano(self.value + other.value)

    def __sub__(self, other: "ExactNano") -> "ExactNano":
        if not isinstance(other, ExactNano):
            return NotImplemented
        return ExactNano(self.value - other.value)

    def __neg__(self) -> "ExactNano":
        return ExactNano(-self.value)

    def is_integral(self) -> bool:
        return self.value.denominator == 1

    def __str__(self) -> str:
        return f"{self.value} nano-USD (exact)"


@dataclass(frozen=True, slots=True)
class RoundedAmount:
    """Result of a lossy rounding boundary: the integer amount plus everything that was dropped.

    ``residue == rounded - exact``, so ``exact`` is always recoverable (no silent loss).
    """

    rounded: NanoUSD
    exact: ExactNano

    @property
    def residue(self) -> Fraction:
        return self.rounded.nanos - self.exact.value


def sum_nano(amounts: Iterable[NanoUSD]) -> NanoUSD:
    """Exact sum. Only the total must fit int64; Python ints cannot overflow in between."""
    return NanoUSD(sum((amount.nanos for amount in amounts), 0))


def sum_exact(amounts: Iterable[ExactNano]) -> ExactNano:
    return ExactNano(sum((amount.value for amount in amounts), Fraction(0)))


def round_settlement(exact: ExactNano) -> RoundedAmount:
    """R-b: round an exact settlement total to nano-USD, ties to even.

    Symmetric for negative amounts (reversals, credits): -2.5 → -2, -3.5 → -4.
    """
    return RoundedAmount(NanoUSD(_half_even(exact.value)), exact)


def round_hold(exact: ExactNano) -> NanoUSD:
    """R-a: round an exact upper bound up, so a hold never under-reserves.

    Bounds are maximum costs and cannot be negative; a negative bound is a caller bug.
    """
    if exact.value < 0:
        raise InvalidAmountError(f"a hold bound cannot be negative: {exact.value}")
    numerator, denominator = exact.value.numerator, exact.value.denominator
    return NanoUSD(-(-numerator // denominator))


def nano_from_usd(amount: str | Decimal) -> RoundedAmount:
    """R-c: convert a provider-reported USD decimal (text or ``Decimal``) into nano-USD.

    Exact when the value has at most ``NANO_DECIMAL_PLACES`` fractional digits. Otherwise it is
    rounded half-even, and the residue stays available on the returned value for storage alongside
    the cost line.
    """
    usd = parse_decimal(amount) if isinstance(amount, str) else _fraction_from_decimal(amount)
    return round_settlement(ExactNano(usd * NANOS_PER_USD))


def format_usd(amount: NanoUSD, places: int = 2) -> str:
    """R-d: presentation text rounded half-even to ``places`` decimals. Never an amount."""
    if not 0 <= places <= NANO_DECIMAL_PLACES:
        raise ValueError(f"places must be between 0 and {NANO_DECIMAL_PLACES}")
    scale = 10 ** (NANO_DECIMAL_PLACES - places)
    shown = _half_even(Fraction(amount.nanos, scale))
    sign = "-" if shown < 0 else ""
    whole, fraction = divmod(abs(shown), 10**places)
    if places == 0:
        return f"{sign}${whole}"
    return f"{sign}${whole}.{fraction:0{places}d}"


def parse_decimal(text: str) -> Fraction:
    """Parse a finite decimal literal (e.g. ``"0.0375"``, ``"2e-06"``) exactly.

    Rejects NaN, infinities, rationals such as ``"1/3"``, and anything that is not a plain
    decimal literal, so catalog values stay human-auditable.
    """
    if type(text) is not str or not _DECIMAL_LITERAL.match(text.strip()):
        raise InvalidAmountError(f"not a finite decimal literal: {text!r}")
    return Fraction(text.strip())


def is_terminating_decimal(value: Fraction) -> bool:
    """True if ``value`` has a finite decimal expansion (denominator of the form 2ᵃ5ᵇ)."""
    denominator = value.denominator
    for prime in (2, 5):
        while denominator % prime == 0:
            denominator //= prime
    return denominator == 1


def format_decimal(value: Fraction) -> str:
    """Render a terminating decimal exactly, without exponent or trailing zeros."""
    if not is_terminating_decimal(value):
        raise InvalidAmountError(f"{value} has no finite decimal representation")
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    places = 0
    while (magnitude * 10**places).denominator != 1:
        places += 1
    digits = str((magnitude * 10**places).numerator).rjust(places + 1, "0")
    if places == 0:
        return f"{sign}{digits}"
    return f"{sign}{digits[:-places]}.{digits[-places:]}"


def _fraction_from_decimal(value: Decimal) -> Fraction:
    if not value.is_finite():
        raise InvalidAmountError(f"not a finite decimal: {value}")
    return Fraction(value)


def _half_even(value: Fraction) -> int:
    quotient, remainder = divmod(value.numerator, value.denominator)
    twice = 2 * remainder
    if twice < value.denominator:
        return quotient
    if twice > value.denominator:
        return quotient + 1
    return quotient if quotient % 2 == 0 else quotient + 1
