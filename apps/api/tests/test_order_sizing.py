"""Notional sizing. Pure Decimal math. No network."""

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pluri_api.orders.sizing import size_from_notional

_NOTIONAL = st.decimals(
    min_value=Decimal("0.01"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=2,
)
_PRICE = st.decimals(
    min_value=Decimal("0.01"),
    max_value=Decimal("100000"),
    allow_nan=False,
    allow_infinity=False,
    places=6,
)
_DECIMALS = st.integers(min_value=0, max_value=8)


@given(notional=_NOTIONAL, price=_PRICE, size_decimals=_DECIMALS)
@settings(max_examples=80)
def test_sized_notional_never_exceeds_budget(
    notional: Decimal, price: Decimal, size_decimals: int
) -> None:
    sized = size_from_notional(notional, price, size_decimals)
    assert sized >= 0
    assert sized * price <= notional
    exponent = sized.as_tuple().exponent
    places = 0 if not isinstance(exponent, int) or exponent >= 0 else -exponent
    assert places <= size_decimals


@given(
    first=_NOTIONAL,
    second=_NOTIONAL,
    price=_PRICE,
    size_decimals=_DECIMALS,
)
@settings(max_examples=80)
def test_size_is_monotonic_in_notional(
    first: Decimal, second: Decimal, price: Decimal, size_decimals: int
) -> None:
    low, high = (first, second) if first <= second else (second, first)
    assert size_from_notional(low, price, size_decimals) <= size_from_notional(
        high, price, size_decimals
    )


def test_rounds_down_and_can_be_zero() -> None:
    assert size_from_notional(Decimal("10"), Decimal("3"), 2) == Decimal("3.33")
    assert size_from_notional(Decimal("1"), Decimal("10000"), 2) == Decimal("0")


@pytest.mark.parametrize(
    ("notional", "price", "size_decimals"),
    [
        (Decimal("0"), Decimal("1"), 2),
        (Decimal("-1"), Decimal("1"), 2),
        (Decimal("1"), Decimal("0"), 2),
        (Decimal("1"), Decimal("-1"), 2),
        (Decimal("1"), Decimal("1"), -1),
    ],
)
def test_invalid_inputs_raise_fixed_message(
    notional: Decimal, price: Decimal, size_decimals: int
) -> None:
    with pytest.raises(ValueError, match="^size inputs are invalid$") as caught:
        size_from_notional(notional, price, size_decimals)
    assert str(notional) not in str(caught.value)
    assert str(price) not in str(caught.value)
