from collections.abc import Iterator
from contextlib import contextmanager
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    Decimal,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, PlainSerializer

_DIRECTIONS = {"down": ROUND_FLOOR, "up": ROUND_CEILING}
_MAX_ABS = 10**18
_MAX_SIGNIFICANT_DIGITS = 40
_MIN_EXPONENT = -18


def parse_decimal(value: object) -> Decimal:
    """Accept Decimal, str, or int. A binary float is always an error."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError("money values must be Decimal, str, or int")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        if abs(value) > _MAX_ABS:
            raise ValueError("value exceeds 10**18")
        number = Decimal(value)
    elif isinstance(value, str):
        early = _from_extreme_string(value)
        if early is not None:
            return early
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("money value is not a valid decimal") from exc
    else:
        raise TypeError("money values must be Decimal, str, or int")
    if not number.is_finite():
        raise ValueError("money value must be finite")
    return _limit_decimal(number)


def _from_extreme_string(value: str) -> Decimal | None:
    """Reject absurd exponents before Decimal() does any heavy work."""
    body = value.strip().lower()
    if "e" not in body:
        return None
    mantissa, exp_text = body.split("e", 1)
    if exp_text in {"", "+", "-"}:
        return None
    try:
        exponent = int(exp_text)
    except ValueError:
        return None
    if -100 <= exponent <= 100:
        return None
    if _mantissa_is_zero(mantissa):
        return Decimal(0)
    raise ValueError("value is out of range")


def _mantissa_is_zero(mantissa: str) -> bool:
    digits = mantissa.lstrip("+-").replace(".", "")
    return digits != "" and set(digits) <= {"0"}


def _limit_decimal(number: Decimal) -> Decimal:
    if number == 0:
        return Decimal(0)
    sign, digits, exponent = number.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("money value must be finite")
    if len(digits) > _MAX_SIGNIFICANT_DIGITS:
        raise ValueError("too many significant digits")
    if exponent < _MIN_EXPONENT:
        raise ValueError("too many decimal places")
    adjusted = len(digits) - 1 + exponent
    if adjusted > 18:
        raise ValueError("value exceeds 10**18")
    if adjusted == 18:
        coefficient = 0
        for digit in digits:
            coefficient = coefficient * 10 + digit
        power = 18 - exponent
        if power < 0 or coefficient > 10**power:
            raise ValueError("value exceeds 10**18")
    if sign:
        return -number.copy_abs()
    return number


def _positive(number: Decimal) -> Decimal:
    if number <= 0:
        raise ValueError("value must be positive")
    return number


def _non_negative(number: Decimal) -> Decimal:
    if number < 0:
        raise ValueError("value must not be negative")
    return number


def _decimal_to_str(number: Decimal) -> str:
    return format(number, "f")


def _parse_model_decimal(value: object) -> Decimal:
    try:
        return parse_decimal(value)
    except TypeError as exc:
        raise ValueError("money values must be Decimal, str, or int") from exc


_json_decimal = PlainSerializer(_decimal_to_str, when_used="json", return_type=str)

DecimalValue = Annotated[Decimal, BeforeValidator(_parse_model_decimal), _json_decimal]
PositiveDecimal = Annotated[
    Decimal,
    BeforeValidator(_parse_model_decimal),
    AfterValidator(_positive),
    _json_decimal,
]
NonNegativeDecimal = Annotated[
    Decimal,
    BeforeValidator(_parse_model_decimal),
    AfterValidator(_non_negative),
    _json_decimal,
]


@contextmanager
def _exact() -> Iterator[None]:
    with localcontext() as ctx:
        ctx.prec = 200
        ctx.traps[Inexact] = True
        ctx.traps[Overflow] = True
        ctx.traps[InvalidOperation] = True
        yield


def _zero(number: Decimal) -> Decimal:
    if number == 0:
        return Decimal(0)
    return number


def _multiple(amount: Decimal, size: Decimal, rounding: str) -> Decimal:
    """Exact multiple of size. // truncates toward zero; remainder selects floor or ceiling."""
    with _exact():
        quotient = amount // size
        remainder = amount - (quotient * size)
        if remainder != 0 and rounding == ROUND_FLOOR and (amount < 0) != (size < 0):
            quotient -= 1
        elif remainder != 0 and rounding == ROUND_CEILING and (amount < 0) == (size < 0):
            quotient += 1
        result = quotient * size
    return _zero(result)


def round_down_to_step(value: object, step: object) -> Decimal:
    """Largest multiple of step that is closer to zero than value, or equal to it."""
    amount = parse_decimal(value)
    size = parse_decimal(step)
    if size <= 0:
        raise ValueError("step must be positive")
    return _multiple(amount, size, ROUND_DOWN)


def round_price_to_tick(price: object, tick: object, direction: str) -> Decimal:
    """Move a price down or up onto a tick. An exact tick is left unchanged."""
    if direction not in _DIRECTIONS:
        raise ValueError("direction must be 'down' or 'up'")
    amount = parse_decimal(price)
    size = parse_decimal(tick)
    if size <= 0:
        raise ValueError("tick must be positive")
    return _multiple(amount, size, _DIRECTIONS[direction])


def actual_notional(quantity: object, price: object, contract_multiplier: object) -> Decimal:
    qty = parse_decimal(quantity)
    px = parse_decimal(price)
    multiplier = parse_decimal(contract_multiplier)
    with _exact():
        result = qty * px * multiplier
    return _zero(result)


def quantity_from_notional(
    notional_usd: object,
    price: object,
    lot_size: object,
    contract_multiplier: object,
) -> Decimal:
    """Largest lot multiple whose notional does not exceed notional_usd.

    A result of zero means the budget is below one lot. Callers must reject
    the request as too small and never submit a zero-quantity order.
    """
    budget = parse_decimal(notional_usd)
    px = parse_decimal(price)
    lot = parse_decimal(lot_size)
    multiplier = parse_decimal(contract_multiplier)
    if budget < 0:
        raise ValueError("notional_usd must not be negative")
    if px <= 0:
        raise ValueError("price must be positive")
    if lot <= 0:
        raise ValueError("lot_size must be positive")
    if multiplier <= 0:
        raise ValueError("contract_multiplier must be positive")
    with _exact():
        denominator = px * multiplier * lot
        quotient = budget // denominator
        remainder = budget - (quotient * denominator)
        if remainder != 0 and remainder.copy_abs() >= denominator.copy_abs():
            raise RuntimeError("lot division remainder was not exact")
        quantity = quotient * lot
    quantity = _limit_decimal(quantity)
    if actual_notional(quantity, px, multiplier) > budget:
        raise RuntimeError("computed quantity exceeds notional")
    return _zero(quantity)
