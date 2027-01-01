"""Order planner uses reads only. Fakes fail on write or exchange I/O."""

from __future__ import annotations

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
from pluri_api.markets.service import MarketDataUnavailable, MarketRow, MarketSnapshot
from pluri_api.orders.plan import OrderRequestDraft
from pluri_api.orders.service import OrderPlanner

_NOW = 1_700_000_000_000
_ACCOUNT = UUID("00000000-0000-4000-8000-00000000000a")


class _Market:
    def __init__(self, snapshot: MarketSnapshot | None = None, fail: bool = False) -> None:
        self.snapshot_value = snapshot
        self.fail = fail
        self.urls: list[str] = []

    async def snapshot(self) -> MarketSnapshot:
        self.urls.append("memory://snapshot")
        if self.fail:
            raise MarketDataUnavailable()
        assert self.snapshot_value is not None
        return self.snapshot_value


class _Reader:
    def __init__(self, rows: list[CredentialMetadata]) -> None:
        self.rows = rows
        self.writes = 0

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        return list(self.rows)

    async def put(self, *_args: object, **_kwargs: object) -> None:
        self.writes += 1
        raise AssertionError("store write")


def _snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        fetched_at_ms=_NOW,
        markets=(
            MarketRow(
                exchange_code="hyperliquid",
                environment="TESTNET",
                symbol="BTC",
                size_decimals=3,
                max_leverage=50,
                mid=Decimal("100"),
                oracle=Decimal("100"),
                tradable=True,
            ),
        ),
    )


def _meta() -> CredentialMetadata:
    return CredentialMetadata(
        account_id=_ACCOUNT,
        account_ref="hidden-ref",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        account_status=AccountStatus.ACTIVE,
        label="desk",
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
        account_ids=(_ACCOUNT,),
    )


@pytest.mark.asyncio
async def test_preview_reads_snapshot_and_accounts_only() -> None:
    market = _Market(_snapshot())
    reader = _Reader([_meta()])
    planner = OrderPlanner(market, reader, lambda: _NOW)
    plan = await planner.preview("user-one", _draft())
    assert plan.ok is True
    assert reader.writes == 0
    assert market.urls == ["memory://snapshot"]
    assert all("/exchange" not in url for url in market.urls)


@pytest.mark.asyncio
async def test_unavailable_market_data_propagates() -> None:
    planner = OrderPlanner(_Market(fail=True), _Reader([_meta()]), lambda: _NOW)
    with pytest.raises(MarketDataUnavailable):
        await planner.preview("user-one", _draft())
