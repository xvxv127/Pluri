"""Order preview and store-only submit. Never unwraps or calls an exchange."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from pluri_api.credentials.store import CredentialMetadata
from pluri_api.domain.enums import RequestType
from pluri_api.engine.machine import derive_action_status
from pluri_api.engine.models import Action
from pluri_api.engine.repository import EngineRepository, NotFound, RequestIdConflict
from pluri_api.markets.service import MarketSnapshot
from pluri_api.orders.build import build_action
from pluri_api.orders.fingerprint import request_fingerprint
from pluri_api.orders.plan import (
    ACCOUNT_NOT_FOUND,
    OrderPlan,
    OrderRequestDraft,
    PlanConfig,
    plan_order,
)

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
        snapshot, accounts = await self.load(user_id)
        return plan_order(
            draft,
            snapshot,
            accounts,
            PlanConfig(now_ms=self._clock_ms()),
        )

    async def load(
        self, user_id: str
    ) -> tuple[MarketSnapshot, list[CredentialMetadata]]:
        snapshot = await self._market_data.snapshot()
        accounts = await self.list_accounts(user_id)
        return snapshot, accounts

    async def list_accounts(self, user_id: str) -> list[CredentialMetadata]:
        return await self._account_reader.list_metadata(user_id)


NewLegId = Callable[[], UUID]


@dataclass(frozen=True)
class LegView:
    account_id: UUID
    label: str | None
    quantity: Decimal
    filled_quantity: Decimal
    status: str


@dataclass(frozen=True)
class OrderStatusView:
    request_id: UUID
    status: str
    legs: tuple[LegView, ...]


@dataclass(frozen=True)
class NotAllowedAccount:
    account_id: UUID
    checks: tuple[str, ...]


@dataclass(frozen=True)
class SubmitResult:
    created: bool
    view: OrderStatusView | None
    not_allowed: tuple[NotAllowedAccount, ...] | None


class PlannerLike(Protocol):
    async def load(
        self, user_id: str
    ) -> tuple[MarketSnapshot, list[CredentialMetadata]]: ...

    async def list_accounts(self, user_id: str) -> list[CredentialMetadata]: ...


class OrderSubmitter:
    """Store a planned OPEN action. Does not send it."""

    def __init__(
        self,
        planner: PlannerLike,
        engine_repo: EngineRepository,
        clock_ms: ClockMs,
        new_leg_id: NewLegId,
    ) -> None:
        self._planner = planner
        self._engine_repo = engine_repo
        self._clock_ms = clock_ms
        self._new_leg_id = new_leg_id

    async def submit(
        self, user_id: str, request_id: UUID, draft: OrderRequestDraft
    ) -> SubmitResult:
        fingerprint = request_fingerprint(draft)
        existing = await self._existing(user_id, request_id)
        if existing is not None:
            record, action = existing
            if record.request_fingerprint != fingerprint:
                raise RequestIdConflict("request_id was reused with a different fingerprint")
            view = await self._view(user_id, action)
            return SubmitResult(created=False, view=view, not_allowed=None)

        snapshot, accounts = await self._planner.load(user_id)
        plan = plan_order(
            draft,
            snapshot,
            accounts,
            PlanConfig(now_ms=self._clock_ms()),
        )
        if not plan.ok:
            return SubmitResult(
                created=False,
                view=None,
                not_allowed=_not_allowed(plan),
            )

        instrument = snapshot.instrument_for(draft.symbol)
        if instrument is None:
            raise ValueError("order cannot be stored")
        by_id = {row.account_id: row for row in accounts}
        action, specs = build_action(
            request_id,
            draft,
            plan,
            by_id,
            instrument,
            self._new_leg_id,
        )
        record, stored, created = await self._engine_repo.create_action(
            user_id,
            action,
            RequestType.OPEN,
            fingerprint,
            self._clock_ms(),
            specs,
        )
        del record
        view = await self._view(user_id, stored)
        return SubmitResult(created=created, view=view, not_allowed=None)

    async def status(self, user_id: str, request_id: UUID) -> OrderStatusView | None:
        existing = await self._existing(user_id, request_id)
        if existing is None:
            return None
        _record, action = existing
        return await self._view(user_id, action)

    async def _existing(self, user_id: str, request_id: UUID):
        try:
            return await self._engine_repo.get_action(user_id, request_id)
        except NotFound:
            return None

    async def _view(self, user_id: str, action: Action) -> OrderStatusView:
        accounts = await self._planner.list_accounts(user_id)
        by_ref = {row.account_ref: row for row in accounts}
        legs: list[LegView] = []
        for leg in action.legs:
            meta = by_ref.get(leg.account_ref)
            if meta is None:
                raise ValueError("order status is unavailable")
            legs.append(
                LegView(
                    account_id=meta.account_id,
                    label=meta.label,
                    quantity=leg.quantity,
                    filled_quantity=leg.filled_quantity,
                    status=leg.status.value,
                )
            )
        return OrderStatusView(
            request_id=action.request_id,
            status=derive_action_status(action).value,
            legs=tuple(legs),
        )


def _not_allowed(plan: OrderPlan) -> tuple[NotAllowedAccount, ...]:
    rows: list[NotAllowedAccount] = []
    for item in plan.accounts:
        checks = item.checks
        if checks == (ACCOUNT_NOT_FOUND,):
            checks = (ACCOUNT_NOT_FOUND,)
        rows.append(NotAllowedAccount(account_id=item.account_id, checks=checks))
    return tuple(rows)
