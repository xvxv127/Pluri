"""Request fingerprint. Plan prices and quantities are not included."""

from decimal import Decimal
from uuid import UUID

from pluri_api.domain.enums import OrderSide, OrderType, TimeInForce
from pluri_api.orders.fingerprint import request_fingerprint
from pluri_api.orders.plan import OrderRequestDraft

_ACCOUNT_A = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")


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


def test_account_order_does_not_change_the_fingerprint() -> None:
    first = request_fingerprint(_draft(account_ids=(_ACCOUNT_A, _ACCOUNT_B)))
    second = request_fingerprint(_draft(account_ids=(_ACCOUNT_B, _ACCOUNT_A)))
    assert first == second
    assert len(first) == 64


def test_any_request_field_change_changes_the_fingerprint() -> None:
    base = request_fingerprint(_draft())
    changed = [
        _draft(symbol="ETH"),
        _draft(side=OrderSide.SELL),
        _draft(
            order_type=OrderType.LIMIT,
            limit_price=Decimal("100"),
            time_in_force=TimeInForce.GTC,
            max_slippage_bps=None,
        ),
        _draft(notional_usd=Decimal("101")),
        _draft(time_in_force=TimeInForce.GTC),
        _draft(max_slippage_bps=50),
        _draft(account_ids=(_ACCOUNT_A,)),
    ]
    fingerprints = [request_fingerprint(item) for item in changed]
    assert all(item != base for item in fingerprints)
    assert len(set(fingerprints)) == len(fingerprints)


def test_exchange_code_change_changes_the_fingerprint() -> None:
    base = request_fingerprint(_draft())
    other = request_fingerprint(_draft(exchange_code="other"))
    assert other != base
