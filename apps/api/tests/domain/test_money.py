from decimal import Decimal, localcontext

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pluri_api.domain.money import (
    actual_notional,
    quantity_from_notional,
    round_down_to_step,
    round_price_to_tick,
)

_positive = st.decimals(
    min_value=Decimal("0.00000001"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)
_budget = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("1000000"),
    allow_nan=False,
    allow_infinity=False,
    places=8,
)


def test_round_down_to_step_moves_toward_zero() -> None:
    assert round_down_to_step("1.29", "0.1") == Decimal("1.2")
    assert round_down_to_step(10, 3) == Decimal("9")
    assert round_down_to_step(Decimal("-1.29"), Decimal("0.1")) == Decimal("-1.2")
    assert round_down_to_step("0.5", "1") == Decimal("0")
    assert round_down_to_step("1.20", "0.1") == Decimal("1.2")


def test_round_down_to_step_rejects_bad_step() -> None:
    with pytest.raises(ValueError, match="step must be positive"):
        round_down_to_step("1", "0")
    with pytest.raises(ValueError, match="step must be positive"):
        round_down_to_step("1", "-0.1")


def test_round_price_to_tick() -> None:
    assert round_price_to_tick("100.01", "0.05", "down") == Decimal("100.00")
    assert round_price_to_tick("100.01", "0.05", "up") == Decimal("100.05")
    assert round_price_to_tick("100.05", "0.05", "down") == Decimal("100.05")
    assert round_price_to_tick("100.05", "0.05", "up") == Decimal("100.05")
    assert round_price_to_tick("-1.27", "0.1", "down") == Decimal("-1.3")
    assert round_price_to_tick("-1.27", "0.1", "up") == Decimal("-1.2")


def test_round_price_to_tick_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="direction"):
        round_price_to_tick("1", "0.1", "sideways")
    with pytest.raises(ValueError, match="tick must be positive"):
        round_price_to_tick("1", "0", "down")


def test_one_thousand_dollars_at_one_hundred_fifty() -> None:
    quantity = quantity_from_notional("1000", "150.37", "0.01", "1")
    assert quantity == Decimal("6.65")
    assert actual_notional(quantity, "150.37", "1") == Decimal("999.9605")
    assert actual_notional(quantity + Decimal("0.01"), "150.37", "1") > Decimal("1000")


def test_quantity_from_notional_respects_contract_multiplier() -> None:
    quantity = quantity_from_notional(1000, 50, "0.1", 10)
    assert quantity == Decimal("2.0")
    assert actual_notional(quantity, 50, 10) == Decimal("1000")


def test_quantity_is_zero_when_one_lot_does_not_fit() -> None:
    assert quantity_from_notional("10", "150", "0.1", "1") == Decimal("0")


@pytest.mark.parametrize(
    "fn,args",
    [
        (round_down_to_step, (1.2, "0.1")),
        (round_down_to_step, ("1.2", 0.1)),
        (round_price_to_tick, (1.2, "0.1", "down")),
        (round_price_to_tick, ("1.2", 0.1, "up")),
        (quantity_from_notional, (1.0, "2", "0.1", "1")),
        (quantity_from_notional, ("10", 2.0, "0.1", "1")),
        (quantity_from_notional, ("10", "2", 0.1, "1")),
        (quantity_from_notional, ("10", "2", "0.1", 1.0)),
        (actual_notional, (1.0, "2", "1")),
        (actual_notional, ("1", 2.0, "1")),
        (actual_notional, ("1", "2", 1.5)),
    ],
)
def test_floats_are_rejected(fn, args) -> None:
    with pytest.raises(TypeError):
        fn(*args)


def test_bool_and_non_finite_values_are_rejected() -> None:
    with pytest.raises(TypeError):
        round_down_to_step(True, "1")
    with pytest.raises(ValueError):
        round_down_to_step("NaN", "1")
    with pytest.raises(ValueError):
        actual_notional("Infinity", "1", "1")


@given(notional=_budget, price=_positive, lot=_positive, multiplier=_positive)
@settings(max_examples=200, deadline=None)
def test_quantity_never_exceeds_requested_notional(notional, price, lot, multiplier) -> None:
    quantity = quantity_from_notional(notional, price, lot, multiplier)
    assert quantity >= 0
    with localcontext() as ctx:
        ctx.prec = 80
        assert (quantity / lot) == (quantity / lot).to_integral_value()
        assert quantity * price * multiplier <= notional
        assert (quantity + lot) * price * multiplier > notional
    assert actual_notional(quantity, price, multiplier) <= notional
