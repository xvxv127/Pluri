from decimal import Decimal

import pytest

from pluri_api.domain.errors import ValidationFailed
from pluri_api.domain.models import Instrument, OrderIntent
from pluri_api.domain.validation import validate_order_against_instrument

_INSTRUMENT = {
    "canonical_symbol": "BTC-USD",
    "exchange_code": "hl",
    "venue_symbol": "BTC",
    "tick_size": "0.1",
    "lot_size": "0.001",
    "min_notional": "10",
    "max_leverage": 50,
    "contract_multiplier": "1",
    "margin_asset": "USDC",
    "api_tradable": True,
}


def _intent(**overrides: object) -> OrderIntent:
    payload: dict[str, object] = {
        "client_order_id": "abc123",
        "instrument": _INSTRUMENT,
        "order_side": "BUY",
        "order_type": "LIMIT",
        "quantity": "0.1",
        "limit_price": "100",
        "time_in_force": "GTC",
        "reduce_only": False,
    }
    payload.update(overrides)
    return OrderIntent.model_validate(payload)


def _with_instrument(**overrides: object) -> OrderIntent:
    instrument = {**_INSTRUMENT, **overrides}
    return _intent(instrument=instrument)


@pytest.mark.parametrize(
    ("intent", "reference_price", "enforce_price_tick", "code"),
    [
        (_intent(), None, True, None),
        (_intent(order_type="MARKET", limit_price=None), Decimal("100"), True, None),
        (_intent(limit_price="100.05"), None, False, None),
        (_with_instrument(api_tradable=False), None, True, "not_tradable"),
        (_intent(quantity="0.0015", limit_price="10000"), None, True, "quantity_step"),
        (_intent(leverage=51), None, True, "leverage_too_high"),
        (_intent(order_type="MARKET", limit_price=None), None, True, "missing_reference_price"),
        (_intent(quantity="0.01"), None, True, "notional_too_small"),
        (_intent(limit_price="100.05"), None, True, "price_tick"),
    ],
)
def test_validate_order_against_instrument(
    intent: OrderIntent,
    reference_price: Decimal | None,
    enforce_price_tick: bool,
    code: str | None,
) -> None:
    if code is None:
        validate_order_against_instrument(
            intent,
            reference_price=reference_price,
            enforce_price_tick=enforce_price_tick,
        )
        return
    with pytest.raises(ValidationFailed, match=code) as caught:
        validate_order_against_instrument(
            intent,
            reference_price=reference_price,
            enforce_price_tick=enforce_price_tick,
        )
    assert caught.value.code == "validation_failed"
    assert caught.value.message == code


def test_notional_uses_contract_multiplier() -> None:
    instrument = Instrument.model_validate(
        {**_INSTRUMENT, "contract_multiplier": "10", "min_notional": "10"}
    )
    intent = _intent(instrument=instrument, quantity="0.1", limit_price="100")
    validate_order_against_instrument(intent)
    small = _intent(instrument=instrument, quantity="0.001", limit_price="100")
    with pytest.raises(ValidationFailed, match="notional_too_small"):
        validate_order_against_instrument(small)
