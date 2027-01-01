"""Pure order preview planning. No I/O and no clock."""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import (
    AccountStatus,
    ExchangeEnvironment,
    OrderSide,
    OrderType,
    TimeInForce,
)
from pluri_api.markets.service import MarketRow, MarketSnapshot
from pluri_api.orders.plan import (
    ABOVE_MAX_ORDER_NOTIONAL,
    ACCOUNT_NOT_ACTIVE,
    ACCOUNT_NOT_FOUND,
    AGENT_EXPIRED,
    BELOW_MIN_NOTIONAL,
    BELOW_MIN_SIZE,
    ENVIRONMENT_NOT_ALLOWED,
    INSTRUMENT_NOT_TRADABLE,
    LIMIT_TOO_FAR,
    PRICE_UNAVAILABLE,
    OrderRequestDraft,
    PlanConfig,
    plan_order,
)

_NOW = 1_700_000_000_000
_ACCOUNT_A = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")
_OTHER = UUID("00000000-0000-4000-8000-00000000000c")


def _market(**overrides: object) -> MarketRow:
    values: dict[str, object] = {
        "exchange_code": "hyperliquid",
        "environment": "TESTNET",
        "symbol": "BTC",
        "size_decimals": 3,
        "max_leverage": 50,
        "mid": Decimal("100"),
        "oracle": Decimal("100"),
        "tradable": True,
    }
    values.update(overrides)
    return MarketRow(**values)  # type: ignore[arg-type]


def _snapshot(*rows: MarketRow) -> MarketSnapshot:
    markets = rows or (_market(),)
    return MarketSnapshot(fetched_at_ms=_NOW, markets=markets)


def _meta(
    account_id: UUID,
    *,
    label: str = "desk",
    status: AccountStatus = AccountStatus.ACTIVE,
    credential_status: str | None = "ACTIVE",
    environment: ExchangeEnvironment = ExchangeEnvironment.TESTNET,
    agent_valid_until_ms: int | None = None,
) -> CredentialMetadata:
    return CredentialMetadata(
        account_id=account_id,
        account_ref="hidden-ref",
        exchange_code="hyperliquid",
        environment=environment,
        account_status=status,
        label=label,
        credential_id=uuid4(),
        credential_status=credential_status,
        fingerprint="abcd1234",
        agent_valid_until_ms=agent_valid_until_ms,
    )


def _draft(**overrides: object) -> OrderRequestDraft:
    values: dict[str, object] = {
        "symbol": "BTC",
        "side": OrderSide.BUY,
        "order_type": OrderType.MARKET,
        "notional_usd": Decimal("100"),
        "limit_price": None,
        "time_in_force": TimeInForce.IOC,
        "max_slippage_bps": 100,
        "account_ids": (_ACCOUNT_A, _ACCOUNT_B),
    }
    values.update(overrides)
    return OrderRequestDraft(**values)  # type: ignore[arg-type]


def _config() -> PlanConfig:
    return PlanConfig(now_ms=_NOW)


def test_happy_path_two_accounts() -> None:
    plan = plan_order(
        _draft(),
        _snapshot(),
        [_meta(_ACCOUNT_A, label="alpha"), _meta(_ACCOUNT_B, label="beta")],
        _config(),
    )
    assert plan.ok is True
    assert plan.reference_price == Decimal("100")
    assert [item.account_id for item in plan.accounts] == [_ACCOUNT_A, _ACCOUNT_B]
    assert plan.accounts[0].quantity == Decimal("1.000")
    assert plan.accounts[0].estimated_notional == Decimal("100.000")
    assert plan.accounts[0].checks == ()
    assert plan.accounts[1].label == "beta"


def test_unknown_or_untradable_symbol_marks_every_found_account() -> None:
    unknown = plan_order(
        _draft(symbol="NOPE"),
        _snapshot(),
        [_meta(_ACCOUNT_A), _meta(_ACCOUNT_B)],
        _config(),
    )
    delisted = plan_order(
        _draft(),
        _snapshot(_market(tradable=False)),
        [_meta(_ACCOUNT_A), _meta(_ACCOUNT_B)],
        _config(),
    )
    for plan in (unknown, delisted):
        assert plan.ok is False
        assert all(INSTRUMENT_NOT_TRADABLE in item.checks for item in plan.accounts)


def test_missing_mid_is_price_unavailable() -> None:
    plan = plan_order(
        _draft(),
        _snapshot(_market(mid=None)),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    assert PRICE_UNAVAILABLE in plan.accounts[0].checks
    assert plan.reference_price is None
    assert plan.ok is False


def test_missing_and_foreign_account_ids_are_identical() -> None:
    random_id = uuid4()
    plan = plan_order(
        _draft(account_ids=(_OTHER, random_id)),
        _snapshot(),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    assert plan.accounts[0].checks == (ACCOUNT_NOT_FOUND,)
    assert plan.accounts[1].checks == (ACCOUNT_NOT_FOUND,)
    assert plan.accounts[0].label is None
    assert plan.accounts[0].quantity == Decimal("0")
    assert plan.accounts[1].quantity == Decimal("0")


def test_inactive_account_or_credential() -> None:
    connecting = plan_order(
        _draft(account_ids=(_ACCOUNT_A,)),
        _snapshot(),
        [_meta(_ACCOUNT_A, status=AccountStatus.CONNECTING)],
        _config(),
    )
    pending = plan_order(
        _draft(account_ids=(_ACCOUNT_A,)),
        _snapshot(),
        [_meta(_ACCOUNT_A, credential_status="PENDING")],
        _config(),
    )
    assert ACCOUNT_NOT_ACTIVE in connecting.accounts[0].checks
    assert ACCOUNT_NOT_ACTIVE in pending.accounts[0].checks


def test_expired_agent() -> None:
    plan = plan_order(
        _draft(account_ids=(_ACCOUNT_A,)),
        _snapshot(),
        [_meta(_ACCOUNT_A, agent_valid_until_ms=_NOW)],
        _config(),
    )
    assert AGENT_EXPIRED in plan.accounts[0].checks


def test_live_environment_is_refused() -> None:
    plan = plan_order(
        _draft(account_ids=(_ACCOUNT_A,)),
        _snapshot(),
        [_meta(_ACCOUNT_A, environment=ExchangeEnvironment.LIVE)],
        _config(),
    )
    assert ENVIRONMENT_NOT_ALLOWED in plan.accounts[0].checks


def test_size_and_notional_checks() -> None:
    tiny = plan_order(
        _draft(account_ids=(_ACCOUNT_A,), notional_usd=Decimal("0.01")),
        _snapshot(_market(mid=Decimal("100000"), size_decimals=3)),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    huge = plan_order(
        _draft(account_ids=(_ACCOUNT_A,), notional_usd=Decimal("10000.01")),
        _snapshot(),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    small = plan_order(
        _draft(account_ids=(_ACCOUNT_A,), notional_usd=Decimal("9.99")),
        _snapshot(),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    assert BELOW_MIN_SIZE in tiny.accounts[0].checks
    assert ABOVE_MAX_ORDER_NOTIONAL in huge.accounts[0].checks
    assert BELOW_MIN_NOTIONAL in small.accounts[0].checks


def test_limit_too_far_from_mid() -> None:
    plan = plan_order(
        _draft(
            account_ids=(_ACCOUNT_A,),
            order_type=OrderType.LIMIT,
            limit_price=Decimal("110"),
            time_in_force=TimeInForce.GTC,
            max_slippage_bps=None,
        ),
        _snapshot(),
        [_meta(_ACCOUNT_A)],
        _config(),
    )
    assert LIMIT_TOO_FAR in plan.accounts[0].checks


def test_duplicate_account_ids_count_once() -> None:
    plan = plan_order(
        _draft(account_ids=(_ACCOUNT_A, _ACCOUNT_A, _ACCOUNT_B)),
        _snapshot(),
        [_meta(_ACCOUNT_A), _meta(_ACCOUNT_B)],
        _config(),
    )
    assert [item.account_id for item in plan.accounts] == [_ACCOUNT_A, _ACCOUNT_B]


def test_more_than_twenty_accounts_are_rejected() -> None:
    ids = tuple(uuid4() for _ in range(21))
    with pytest.raises(ValueError, match="order draft is invalid"):
        plan_order(_draft(account_ids=ids), _snapshot(), [], _config())


def test_limit_without_price_and_market_with_price_are_rejected() -> None:
    with pytest.raises(ValueError, match="order draft is invalid"):
        plan_order(
            _draft(
                order_type=OrderType.LIMIT,
                limit_price=None,
                max_slippage_bps=None,
                time_in_force=TimeInForce.GTC,
            ),
            _snapshot(),
            [_meta(_ACCOUNT_A)],
            _config(),
        )
    with pytest.raises(ValueError, match="order draft is invalid"):
        plan_order(
            _draft(limit_price=Decimal("100")),
            _snapshot(),
            [_meta(_ACCOUNT_A)],
            _config(),
        )
