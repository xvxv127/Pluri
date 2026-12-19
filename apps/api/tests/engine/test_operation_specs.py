"""Typed operation specs. Postgres skips locally. SIMULATED stores only."""

from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError
from tests.engine.helpers import (
    LEG_ID,
    REQUEST_ID,
    cancel_all_spec,
    cancel_spec,
    close_spec,
    default_instrument,
    default_spec,
    leverage_spec,
    pending_leg,
)
from tests.engine.repository_contract import FINGERPRINT, NOW, USER

from pluri_api.domain.enums import MarginMode, OrderType, RequestType
from pluri_api.engine.models import Action
from pluri_api.engine.repository import InvalidNewAction, NotFound
from pluri_api.engine.specs import (
    UNIT_QUANTITY,
    CancelAllSpec,
    CancelSpec,
    OrderSpec,
    SetLeverageSpec,
    leg_spec_from_payload,
    spec_from_payload,
    spec_quantity,
    spec_to_payload,
)

OTHER_USER = "user-2"


def _action() -> Action:
    return Action(request_id=REQUEST_ID, legs=(pending_leg(),))


@pytest.mark.parametrize(
    "spec",
    [
        default_spec(),
        close_spec(),
        cancel_spec(),
        cancel_all_spec(),
        cancel_all_spec(instrument=False),
        leverage_spec(),
    ],
)
def test_every_spec_type_round_trips_through_serialization(spec) -> None:
    payload = spec_to_payload(spec)
    assert "client_order_id" not in payload
    assert payload["spec_type"] == spec.spec_type
    restored = leg_spec_from_payload(payload)
    assert restored == spec
    assert type(restored) is type(spec)


def test_cancel_spec_stores_the_target_under_target_order_ref() -> None:
    payload = spec_to_payload(cancel_spec())
    assert payload["target_order_ref"] == "target1"
    assert "client_order_id" not in payload


def test_non_order_specs_imply_unit_quantity() -> None:
    assert spec_quantity(default_spec()) == Decimal("1")
    assert spec_quantity(cancel_spec()) == UNIT_QUANTITY
    assert spec_quantity(cancel_all_spec()) == UNIT_QUANTITY
    assert spec_quantity(leverage_spec()) == UNIT_QUANTITY
    assert UNIT_QUANTITY == Decimal("1")


def test_set_leverage_rejects_a_non_positive_leverage() -> None:
    with pytest.raises(ValidationError):
        SetLeverageSpec(
            instrument=default_instrument(),
            leverage=0,
            margin_mode=MarginMode.CROSS,
        )


def test_cancel_all_rejects_a_mismatched_instrument_exchange() -> None:
    with pytest.raises(ValidationError, match="exchange_code"):
        CancelAllSpec(
            exchange_code="hyperliquid",
            instrument=default_instrument("other"),
        )


def test_spec_payload_still_rejects_client_order_id() -> None:
    payload = spec_to_payload(cancel_spec())
    payload["client_order_id"] = "abc"
    with pytest.raises(ValueError, match="client_order_id"):
        leg_spec_from_payload(payload)


def test_old_open_payload_loads_as_order_spec() -> None:
    payload = spec_to_payload(default_spec())
    payload.pop("spec_type")
    restored = spec_from_payload(payload)
    assert isinstance(restored, OrderSpec)
    assert restored.quantity == Decimal("1")


async def test_every_spec_type_round_trips_through_the_store(engine_store) -> None:
    repo = engine_store.repo
    cases = (
        (RequestType.OPEN, default_spec()),
        (RequestType.CLOSE, close_spec()),
        (RequestType.CANCEL, cancel_spec()),
        (RequestType.CANCEL_ALL, cancel_all_spec(instrument=False)),
        (RequestType.SET_LEVERAGE, leverage_spec()),
    )
    for kind, spec in cases:
        request_id = {
            RequestType.OPEN: UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"),
            RequestType.CLOSE: UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2"),
            RequestType.CANCEL: UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa3"),
            RequestType.CANCEL_ALL: UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa4"),
            RequestType.SET_LEVERAGE: UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa5"),
        }[kind]
        leg_id = {
            RequestType.OPEN: UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"),
            RequestType.CLOSE: UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2"),
            RequestType.CANCEL: UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb3"),
            RequestType.CANCEL_ALL: UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb4"),
            RequestType.SET_LEVERAGE: UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb5"),
        }[kind]
        action = Action(
            request_id=request_id,
            legs=(pending_leg(request_id=request_id, leg_id=leg_id),),
        )
        await repo.create_action(USER, action, kind, FINGERPRINT, NOW, {leg_id: spec})
        assert await repo.get_leg_spec(USER, leg_id) == spec
        restarted = engine_store.restart()
        assert await restarted.get_leg_spec(USER, leg_id) == spec


@pytest.mark.parametrize(
    ("kind", "spec"),
    [
        (RequestType.OPEN, cancel_spec()),
        (RequestType.OPEN, cancel_all_spec()),
        (RequestType.OPEN, leverage_spec()),
        (RequestType.CLOSE, cancel_spec()),
        (RequestType.CLOSE, cancel_all_spec()),
        (RequestType.CLOSE, leverage_spec()),
        (RequestType.CANCEL, default_spec()),
        (RequestType.CANCEL, cancel_all_spec()),
        (RequestType.CANCEL, leverage_spec()),
        (RequestType.CANCEL_ALL, default_spec()),
        (RequestType.CANCEL_ALL, cancel_spec()),
        (RequestType.CANCEL_ALL, leverage_spec()),
        (RequestType.SET_LEVERAGE, default_spec()),
        (RequestType.SET_LEVERAGE, cancel_spec()),
        (RequestType.SET_LEVERAGE, cancel_all_spec()),
    ],
)
async def test_kind_spec_mismatch_is_refused(engine_store, kind, spec) -> None:
    repo = engine_store.repo
    with pytest.raises(InvalidNewAction) as caught:
        await repo.create_action(
            USER, _action(), kind, FINGERPRINT, NOW, {LEG_ID: spec}
        )
    assert caught.value.code == "invalid_new_action"
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)


@pytest.mark.parametrize(
    "spec",
    [
        close_spec().model_copy(update={"reduce_only": False}),
        OrderSpec.model_validate(
            {
                "instrument": default_instrument(),
                "order_side": "SELL",
                "order_type": OrderType.LIMIT,
                "quantity": "1",
                "limit_price": "12.5",
                "time_in_force": "GTC",
                "reduce_only": True,
            }
        ),
        OrderSpec.model_validate(
            {
                "instrument": default_instrument(),
                "order_side": "SELL",
                "order_type": OrderType.MARKET,
                "quantity": "1",
                "limit_price": None,
                "time_in_force": "IOC",
                "reduce_only": True,
            }
        ),
    ],
)
async def test_close_refuses_an_invalid_order_spec(engine_store, spec) -> None:
    repo = engine_store.repo
    with pytest.raises(InvalidNewAction):
        await repo.create_action(
            USER, _action(), RequestType.CLOSE, FINGERPRINT, NOW, {LEG_ID: spec}
        )
    with pytest.raises(NotFound):
        await repo.get_action(USER, REQUEST_ID)


async def test_get_order_spec_on_a_cancel_leg_is_not_found(engine_store) -> None:
    repo = engine_store.repo
    await repo.create_action(
        USER,
        _action(),
        RequestType.CANCEL,
        FINGERPRINT,
        NOW,
        {LEG_ID: cancel_spec()},
    )
    with pytest.raises(NotFound) as caught:
        await repo.get_order_spec(USER, LEG_ID)
    assert caught.value.code == "not_found"
    assert await repo.get_leg_spec(USER, LEG_ID) == cancel_spec()


async def test_typed_spec_reads_are_user_scoped(engine_store) -> None:
    repo = engine_store.repo
    await repo.create_action(
        USER,
        _action(),
        RequestType.CANCEL,
        FINGERPRINT,
        NOW,
        {LEG_ID: cancel_spec()},
    )
    with pytest.raises(NotFound):
        await repo.get_leg_spec(OTHER_USER, LEG_ID)
    with pytest.raises(NotFound):
        await repo.get_leg_specs(OTHER_USER, REQUEST_ID)
    assert await repo.get_leg_spec(USER, LEG_ID) == cancel_spec()


def test_cancel_spec_forbids_a_client_order_id_field() -> None:
    with pytest.raises(ValidationError):
        CancelSpec.model_validate(
            {
                "instrument": default_instrument(),
                "target_order_ref": "target1",
                "client_order_id": "abc",
            }
        )
