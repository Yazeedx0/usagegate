from decimal import Decimal
from fractions import Fraction
from typing import NoReturn

from usagegate_core.money import InvalidAmountError, parse_decimal
from usagegate_core.pricing.upstream.report import ImportFormatError


def reject_constant(text: str) -> NoReturn:
    raise ImportFormatError(f"JSON constant {text} is not allowed in price data")


def exact_number(value: object, where: str) -> Fraction:
    """Exact upstream number: JSON ints, Decimal-parsed JSON floats, or decimal strings."""
    try:
        if type(value) is int:
            return Fraction(value)
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ImportFormatError(f"{where}: non-finite number")
            return Fraction(value)
        if isinstance(value, str):
            return parse_decimal(value)
    except InvalidAmountError as error:
        raise ImportFormatError(f"{where}: {error}") from error
    raise ImportFormatError(f"{where}: expected a number, got {type(value).__name__}")
