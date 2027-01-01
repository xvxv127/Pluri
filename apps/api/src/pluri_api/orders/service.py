"""Read-only order preview. Never stores, unwraps, or calls an exchange."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.markets.service import MarketSnapshot
from pluri_api.orders.plan import OrderPlan, OrderRequestDraft, PlanConfig, plan_order

ClockMs = Callable[[], int]


class MarketSnapshotSource(Protocol):
    async def snapshot(self) -> MarketSnapshot: ...


class AccountReader(Protocol):
    async def list_metadata(self, user_id: str) -> list[CredentialMetadata]: ...


class OrderPlanner:
    """Build an order plan from public market data and the user's account list."""

    def __init__(
        self,
        market_data: MarketSnapshotSource,
        account_reader: AccountReader,
        clock_ms: ClockMs,
    ) -> None:
        self._market_data = market_data
        self._account_reader = account_reader
        self._clock_ms = clock_ms

    async def preview(self, user_id: str, draft: OrderRequestDraft) -> OrderPlan:
        snapshot = await self._market_data.snapshot()
        accounts = await self._account_reader.list_metadata(user_id)
        return plan_order(
            draft,
            snapshot,
            accounts,
            PlanConfig(now_ms=self._clock_ms()),
        )
