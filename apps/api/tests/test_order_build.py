"""Pure action builder. No I/O and no clock."""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from tests.engine.helpers import default_instrument

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import (
    AccountStatus,
    ExchangeEnvironment,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.specs import PLACEHOLDER_CLIENT_ORDER_ID
from pluri_api.orders.build import build_action
from pluri_api.orders.plan import AccountPlan, OrderPlan, OrderRequestDraft

_REQUEST = UUID("00000000-0000-4000-8000-0000000000aa")
_ACCOUNT_A = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")
_LEG_IDS = [
    UUID("00000000-0000-4000-8000-0000000000a1"),
    UUID("00000000-0000-4000-8000-0000000000a2"),
]


def _meta(account_id: UUID, ref: str, label: str) -> CredentialMetadata:
    return CredentialMetadata(
        account_id=account_id,
        account_ref=ref,
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        account_status=AccountStatus.ACTIVE,
        label=label,
        credential_id=uuid4(),
        credential_status="ACTIVE",
        fingerprint="abcd1234",
        agent_valid_until_ms=None,
    )


def _draft() -> OrderRequestDraft:
    return OrderRequestDraft(
        symbol="BTC",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        notional_usd=Decimal("100"),
        limit_price=None,
        time_in_force=TimeInForce.IOC,
        max_slippage_bps=100,
        account_ids=(_ACCOUNT_A, _ACCOUNT_B),
    )


def _plan(*, ok: bool = True, quantity: Decimal = Decimal("1.000")) -> OrderPlan:
    checks: tuple[str, ...] = () if ok else ("ACCOUNT_NOT_ACTIVE",)
    accounts = tuple(
        AccountPlan(
            account_id=account_id,
            label=label,
            account_status=AccountStatus.ACTIVE,
            quantity=quantity,
            reference_price=Decimal("100"),
            estimated_notional=Decimal("100"),
            checks=checks,
        )
        for account_id, label in ((_ACCOUNT_A, "alpha"), (_ACCOUNT_B, "beta"))
    )
    return OrderPlan(
        symbol="BTC",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        reference_price=Decimal("100"),
        accounts=accounts,
        ok=ok,
        fetched_at_ms=1,
    )


def test_build_action_makes_one_pending_leg_and_spec_per_account() -> None:
    ids = iter(_LEG_IDS)
    accounts = {
        _ACCOUNT_A: _meta(_ACCOUNT_A, "ref-a", "alpha"),
        _ACCOUNT_B: _meta(_ACCOUNT_B, "ref-b", "beta"),
    }
    action, specs = build_action(
        _REQUEST,
        _draft(),
        _plan(),
        accounts,
        default_instrument(),
        lambda: next(ids),
    )
    assert [leg.leg_id for leg in action.legs] == _LEG_IDS
    assert [leg.account_ref for leg in action.legs] == ["ref-a", "ref-b"]
    assert all(leg.status is LegStatus.PENDING for leg in action.legs)
    assert all(leg.filled_quantity == 0 for leg in action.legs)
    assert all(leg.quantity == Decimal("1.000") for leg in action.legs)
    assert set(specs) == set(_LEG_IDS)
    spec = specs[_LEG_IDS[0]]
    assert spec.quantity == Decimal("1.000")
    assert spec.order_type is OrderType.MARKET
    assert spec.max_slippage_bps == 100
    assert spec.reduce_only is False
    assert spec.leverage is None
    assert spec.take_profit is None
    assert spec.stop_loss is None
    assert PLACEHOLDER_CLIENT_ORDER_ID not in spec.model_dump()


def test_build_action_refuses_a_plan_that_is_not_ok() -> None:
    with pytest.raises(ValueError, match="^order cannot be stored$"):
        build_action(
            _REQUEST,
            _draft(),
            _plan(ok=False),
            {_ACCOUNT_A: _meta(_ACCOUNT_A, "ref-a", "alpha")},
            default_instrument(),
            uuid4,
        )


def test_build_action_refuses_a_zero_quantity() -> None:
    with pytest.raises(ValueError, match="^order cannot be stored$"):
        build_action(
            _REQUEST,
            _draft(),
            _plan(quantity=Decimal("0")),
            {
                _ACCOUNT_A: _meta(_ACCOUNT_A, "ref-a", "alpha"),
                _ACCOUNT_B: _meta(_ACCOUNT_B, "ref-b", "beta"),
            },
            default_instrument(),
            uuid4,
        )
