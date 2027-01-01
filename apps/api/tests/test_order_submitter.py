"""Store-only submitter. Fakes fail on unwrap or exchange I/O."""

from __future__ import annotations

import asyncio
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
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.repository import NotFound, RequestIdConflict
from pluri_api.markets.service import MarketRow, MarketSnapshot
from pluri_api.orders.plan import OrderRequestDraft
from pluri_api.orders.service import OrderPlanner, OrderSubmitter

_NOW = 1_700_000_000_000
_ACCOUNT_A = UUID("00000000-0000-4000-8000-00000000000a")
_ACCOUNT_B = UUID("00000000-0000-4000-8000-00000000000b")
_HIDDEN_REF_A = "hidden-ref-a"
_HIDDEN_REF_B = "hidden-ref-b"


class _Market:
    def __init__(self) -> None:
        self.mid = Decimal("100")
        self.next_mid: Decimal | None = None
        self.urls: list[str] = []
        self.calls = 0

    async def snapshot(self) -> MarketSnapshot:
        self.calls += 1
        self.urls.append("memory://snapshot")
        mid = self.mid
        if self.next_mid is not None and self.calls > 1:
            mid = self.next_mid
        return MarketSnapshot(
            fetched_at_ms=_NOW,
            markets=(
                MarketRow(
                    exchange_code="hyperliquid",
                    environment="TESTNET",
                    symbol="BTC",
                    size_decimals=3,
                    max_leverage=50,
                    mid=mid,
                    oracle=mid,
                    tradable=True,
                ),
            ),
            instruments=(default_instrument(),),
        )


class _Reader:
    def __init__(self, rows: list[CredentialMetadata]) -> None:
        self.rows = rows
        self.writes = 0
        self.list_calls = 0

    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]:
        del user_id
        self.list_calls += 1
        return list(self.rows)

    async def put(self, *_args: object, **_kwargs: object) -> None:
        self.writes += 1
        raise AssertionError("store write")


class _Planner:
    def __init__(self, inner: OrderPlanner) -> None:
        self.inner = inner

    async def load(self, user_id: str):
        return await self.inner.load(user_id)

    async def list_accounts(self, user_id: str):
        return await self.inner.list_accounts(user_id)


class _NoUnwrap:
    def unwrap(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("unwrap")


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


def _setup(mid: Decimal = Decimal("100")):
    market = _Market()
    market.mid = mid
    reader = _Reader(
        [_meta(_ACCOUNT_A, _HIDDEN_REF_A, "alpha"), _meta(_ACCOUNT_B, _HIDDEN_REF_B, "beta")]
    )
    planner = _Planner(OrderPlanner(market, reader, lambda: _NOW))
    repo = InMemoryEngineRepository()
    submitter = OrderSubmitter(planner, repo, lambda: _NOW, uuid4)
    return market, reader, planner, repo, submitter, _NoUnwrap()


@pytest.mark.asyncio
async def test_submit_happy_path_two_accounts() -> None:
    market, reader, planner, repo, submitter, keys = _setup()
    request_id = uuid4()
    result = await submitter.submit("user-one", request_id, _draft())
    assert result.created is True
    assert result.view is not None
    assert result.view.status == "PENDING"
    assert [leg.account_id for leg in result.view.legs] == [_ACCOUNT_A, _ACCOUNT_B]
    assert reader.writes == 0
    assert all("/exchange" not in url for url in market.urls)
    _record, action = await repo.get_action("user-one", request_id)
    assert len(action.legs) == 2
    del keys
    del planner


@pytest.mark.asyncio
async def test_replay_same_request_does_not_replan() -> None:
    _market, _reader, _planner, _repo, submitter, _keys = _setup()
    request_id = uuid4()
    first = await submitter.submit("user-one", request_id, _draft())
    second = await submitter.submit("user-one", request_id, _draft())
    assert first.created is True
    assert second.created is False
    assert _market.calls == 1


@pytest.mark.asyncio
async def test_replay_after_price_move_still_matches() -> None:
    market, _reader, _planner, _repo, submitter, _keys = _setup()
    request_id = uuid4()
    await submitter.submit("user-one", request_id, _draft())
    market.mid = Decimal("110")
    replay = await submitter.submit("user-one", request_id, _draft())
    assert replay.created is False
    assert market.calls == 1


@pytest.mark.asyncio
async def test_same_request_id_different_body_conflicts() -> None:
    _market, _reader, _planner, _repo, submitter, _keys = _setup()
    request_id = uuid4()
    await submitter.submit("user-one", request_id, _draft())
    with pytest.raises(RequestIdConflict):
        await submitter.submit(
            "user-one", request_id, _draft(notional_usd=Decimal("200"))
        )


@pytest.mark.asyncio
async def test_plan_not_ok_stores_nothing() -> None:
    _market, _reader, _planner, repo, submitter, _keys = _setup()
    request_id = uuid4()
    result = await submitter.submit(
        "user-one", request_id, _draft(account_ids=(uuid4(),))
    )
    assert result.not_allowed is not None
    with pytest.raises(NotFound):
        await repo.get_action("user-one", request_id)
    assert repo.snapshot()["actions"] == {}


@pytest.mark.asyncio
async def test_other_user_request_is_not_found_and_ids_are_independent() -> None:
    _market, _reader, _planner, repo, submitter, _keys = _setup()
    request_id = uuid4()
    first = await submitter.submit("user-one", request_id, _draft())
    assert await submitter.status("user-two", request_id) is None
    second = await submitter.submit("user-two", request_id, _draft())
    assert first.created is True
    assert second.created is True
    await repo.get_action("user-one", request_id)
    await repo.get_action("user-two", request_id)


@pytest.mark.asyncio
async def test_concurrent_identical_submits_create_one_action() -> None:
    _market, _reader, _planner, repo, submitter, _keys = _setup()
    request_id = uuid4()
    first, second = await asyncio.gather(
        submitter.submit("user-one", request_id, _draft()),
        submitter.submit("user-one", request_id, _draft()),
    )
    created = [first.created, second.created]
    assert created.count(True) == 1
    assert created.count(False) == 1
    _record, action = await repo.get_action("user-one", request_id)
    assert len(action.legs) == 2


@pytest.mark.asyncio
async def test_fresh_submit_loads_market_and_accounts_once() -> None:
    market, reader, _planner, repo, submitter, _keys = _setup()
    market.next_mid = Decimal("200")
    request_id = uuid4()
    result = await submitter.submit("user-one", request_id, _draft())
    assert result.created is True
    assert market.calls == 1
    # One list_metadata for planning, plus one more for the status view.
    assert reader.list_calls == 2
    _record, action = await repo.get_action("user-one", request_id)
    assert all(leg.quantity == Decimal("1.000") for leg in action.legs)
    assert result.view is not None
    assert all(leg.quantity == Decimal("1.000") for leg in result.view.legs)
