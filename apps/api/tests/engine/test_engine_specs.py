"""OrderSpec validation, payload round trip, and drift guard against OrderIntent."""

from decimal import Decimal

import pytest
from pydantic import ValidationError
from tests.engine.helpers import default_instrument, default_spec

from pluri_api.domain.models import OrderIntent
from pluri_api.engine.specs import OrderSpec, spec_from_payload, spec_to_payload


def _limit_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "instrument": default_instrument(),
        "order_side": "BUY",
        "order_type": "LIMIT",
        "quantity": "1",
        "limit_price": "12.5",
        "time_in_force": "GTC",
        "reduce_only": False,
    }
    payload.update(overrides)
    return payload


def test_limit_spec_round_trips_with_decimal_strings() -> None:
    spec = default_spec()
    payload = spec_to_payload(spec)
    assert payload["quantity"] == "1"
    assert payload["limit_price"] == "12.5"
    assert isinstance(payload["quantity"], str)
    assert "client_order_id" not in payload
    restored = spec_from_payload(payload)
    assert restored == spec
    assert restored.quantity == Decimal("1")


def test_market_spec_round_trips_with_decimal_strings() -> None:
    spec = OrderSpec.model_validate(
        _limit_payload(order_type="MARKET", limit_price=None, time_in_force="IOC")
    )
    payload = spec_to_payload(spec)
    assert payload["quantity"] == "1"
    assert payload["limit_price"] is None
    restored = spec_from_payload(payload)
    assert restored == spec


def test_spec_payload_rejects_a_float() -> None:
    payload = spec_to_payload(default_spec())
    payload["quantity"] = 1.5
    with pytest.raises(ValueError, match="float"):
        spec_from_payload(payload)


def test_spec_payload_rejects_client_order_id() -> None:
    payload = spec_to_payload(default_spec())
    payload["client_order_id"] = "abc"
    with pytest.raises(ValueError, match="client_order_id"):
        spec_from_payload(payload)


def test_spec_payload_rejects_unknown_keys() -> None:
    payload = spec_to_payload(default_spec())
    payload["extra"] = "no"
    with pytest.raises(ValidationError):
        spec_from_payload(payload)


def test_from_intent_and_to_intent_are_inverse() -> None:
    intent = OrderIntent.model_validate({**_limit_payload(), "client_order_id": "planid"})
    spec = OrderSpec.from_intent(intent)
    assert spec.to_intent("planid") == intent
    assert "client_order_id" not in spec.model_dump()


def test_order_spec_limit_requires_limit_price() -> None:
    with pytest.raises(ValidationError, match="requires limit_price"):
        OrderSpec.model_validate(_limit_payload(limit_price=None))


def test_order_spec_market_forbids_limit_price() -> None:
    with pytest.raises(ValidationError, match="must not have limit_price"):
        OrderSpec.model_validate(_limit_payload(order_type="MARKET"))


def test_order_spec_market_cannot_use_alo() -> None:
    with pytest.raises(ValidationError, match="cannot use ALO"):
        OrderSpec.model_validate(
            _limit_payload(order_type="MARKET", limit_price=None, time_in_force="ALO")
        )


def test_order_spec_max_slippage_only_on_market() -> None:
    with pytest.raises(ValidationError, match="only allowed on a MARKET"):
        OrderSpec.model_validate(_limit_payload(max_slippage_bps=10))


def test_order_spec_max_slippage_cannot_exceed_1000() -> None:
    with pytest.raises(ValidationError, match="cannot exceed 1000"):
        OrderSpec.model_validate(
            _limit_payload(
                order_type="MARKET",
                limit_price=None,
                time_in_force="IOC",
                max_slippage_bps=1001,
            )
        )


def test_order_spec_has_every_order_intent_field_except_client_order_id() -> None:
    intent_fields = set(OrderIntent.model_fields) - {"client_order_id"}
    spec_fields = set(OrderSpec.model_fields)
    assert intent_fields <= spec_fields
    assert "client_order_id" not in spec_fields


def test_old_open_spec_without_spec_type_still_loads() -> None:
    payload = spec_to_payload(default_spec())
    payload.pop("spec_type")
    restored = spec_from_payload(payload)
    assert restored == default_spec()
    assert restored.spec_type == "ORDER"
