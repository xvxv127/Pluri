"""Send phase for opening, closing, cancel and leverage. Persist, then call once."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pluri_api.domain.enums import (
    CancelOutcome,
    MarginMode,
    OrderStatus,
    PositionSide,
    RequestType,
)
from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
    RateLimited,
    TradingError,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import (
    CancelAllResult,
    ExchangeOrder,
    Instrument,
    OrderIntent,
    Position,
)
from pluri_api.engine.enums import ActionStatus, LegStatus
from pluri_api.engine.machine import IllegalTransition, derive_action_status
from pluri_api.engine.models import (
    PLACED_ORDER_STATUSES,
    Action,
    AdapterNotSent,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    AttemptStarted,
    EngineEvent,
    Leg,
    OperationDone,
    PreflightFailed,
    fill_matches_status,
)
from pluri_api.engine.pause import PauseDecision, PauseGate
from pluri_api.engine.presend import CHECK_FAILED, PreSendChecker
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.engine.specs import (
    PLACEHOLDER_CLIENT_ORDER_ID,
    CancelAllSpec,
    CancelSpec,
    LegSpec,
    OrderSpec,
    SetLeverageSpec,
    spec_exchange_code,
)
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)

# VERIFY: Hyperliquid adapter.py keeps these as private _EXPIRES_AFTER_MS = 8000
# and _CONCLUSIVE_AFTER_MS = 10_000. The adapter does not expose them. The fake
# adapter hardcodes 18_000 separately on unclear cancel_all.
UNCLEAR_MARGIN_MS = 18_000
# VERIFY: covers executor retry delays and the 2 s clock skew guard.
START_SLACK_MS = 5_000


class Clock(Protocol):
    def now_ms(self) -> int:
        """Current local time in milliseconds."""


class Sleeper(Protocol):
    async def sleep(self, seconds: float) -> None:
        """Wait. Tests supply a fake that does not really sleep."""


class PlaceOrderAdapter(Protocol):
    async def place_order(
        self, session: AdapterSession, intent: OrderIntent
    ) -> ExchangeOrder:
        """Submit once. Never retry. This port cannot close a position."""


class ClosePositionAdapter(Protocol):
    async def close_position(
        self,
        session: AdapterSession,
        instrument: Instrument,
        quantity: Decimal | None,
        client_order_id: str,
        position_side: PositionSide | None = None,
        max_slippage_bps: int | None = None,
    ) -> ExchangeOrder:
        """Submit one reduce-only close. Never retry. This port cannot place."""

    async def get_positions(self, session: AdapterSession) -> list[Position]:
        """Read positions for the pre-send check. The checker itself uses a read-only port."""


class CancelOrderAdapter(Protocol):
    async def cancel_order(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder:
        """Cancel one order once. Never retry. This port cannot place or close."""


class CancelAllAdapter(Protocol):
    async def cancel_all(
        self,
        session: AdapterSession,
        instrument: Instrument | None,
    ) -> CancelAllResult:
        """Cancel open orders once. Never retry. This port cannot place or close."""


class SetLeverageAdapter(Protocol):
    async def set_leverage(
        self,
        session: AdapterSession,
        instrument: Instrument,
        leverage: int,
        margin_mode: MarginMode,
    ) -> None:
        """Set leverage once. Never retry. This port cannot place, close or cancel."""


class LegSessionProvider(Protocol):
    def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AbstractAsyncContextManager[tuple[PlaceOrderAdapter, AdapterSession]]:
        """Yield one adapter and session. Decrypt credentials only inside open()."""


@dataclass(frozen=True)
class ExecutorConfig:
    send_timeout_s: float = 30
    started_retries: int = 3
    outcome_retries: int = 6
    backoff_s: tuple[float, ...] = (0.2, 0.5, 1, 2, 4, 8)
    unclear_margin_ms: int = UNCLEAR_MARGIN_MS
    start_slack_ms: int = START_SLACK_MS
    pause_check_timeout_s: float = 2.0
    account_lock_timeout_s: float = 30


class ResultCode(StrEnum):
    SENT_RECORDED = "SENT_RECORDED"
    REFUSED_RECORDED = "REFUSED_RECORDED"
    NOT_SENT_RECORDED = "NOT_SENT_RECORDED"
    UNCLEAR_RECORDED = "UNCLEAR_RECORDED"
    NOT_STARTED_STORAGE = "NOT_STARTED_STORAGE"
    OUTCOME_NOT_RECORDED = "OUTCOME_NOT_RECORDED"
    CLAIMED_BY_OTHER = "CLAIMED_BY_OTHER"
    SKIPPED_NOT_PENDING = "SKIPPED_NOT_PENDING"
    INTENT_MISMATCH = "INTENT_MISMATCH"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
    KIND_NOT_SUPPORTED = "KIND_NOT_SUPPORTED"
    PRESEND_REFUSED = "PRESEND_REFUSED"
    CHECK_UNAVAILABLE = "CHECK_UNAVAILABLE"
    PAUSED = "PAUSED"


class PlaceClass(StrEnum):
    REJECTED = "REJECTED"
    NOT_SENT = "NOT_SENT"
    UNCLEAR = "UNCLEAR"


@dataclass(frozen=True)
class LegReport:
    leg: Leg
    result: ResultCode
    error_class: str | None = None


@dataclass(frozen=True)
class ExecutionReport:
    legs: tuple[LegReport, ...]
    action_status: ActionStatus


OrderPlan = Mapping[UUID, OrderIntent]


def classify_place_error(exc: BaseException) -> PlaceClass:
    """Classify a place_order failure.

    Adapter facts from STEP 0:

    | Class | Meaning for the first call of a new id |
    |---|---|
    | ExchangeRejected, InsufficientMargin, AuthFailed | clear refusal |
    | NotSupported, ValidationFailed, ExchangeDown | provably not sent |
    | RateLimited, UnknownOutcome, asyncio.TimeoutError, any other | UNCLEAR |

    Hyperliquid remaps a post-send ValidationFailed to UnknownOutcome.
    Hyperliquid ExchangeDown is only ConnectError or ConnectTimeout, and the
    ledger is marked NOT_SENT. The fake adapter raises ExchangeDown before
    submit or when the adapter is closed. RateLimited on Hyperliquid is HTTP
    429 after the post, with the ledger UNRESOLVED, so it is UNCLEAR.
    """
    if isinstance(exc, (ExchangeRejected, InsufficientMargin, AuthFailed)):
        return PlaceClass.REJECTED
    if isinstance(exc, (NotSupported, ValidationFailed, ExchangeDown)):
        return PlaceClass.NOT_SENT
    if isinstance(exc, (RateLimited, UnknownOutcome, TimeoutError, asyncio.TimeoutError)):
        return PlaceClass.UNCLEAR
    return PlaceClass.UNCLEAR


def _reason_for(exc: BaseException) -> str:
    """Error class name plus the exchange code only. Never exchange_text."""
    name = type(exc).__name__
    if isinstance(exc, ExchangeRejected) and exc.exchange_code:
        text = f"{name} {exc.exchange_code}"
    else:
        text = name
    return text[:128]


def _intent_matches_leg(intent: OrderIntent, leg: Leg) -> bool:
    if intent.quantity != leg.quantity:
        return False
    if intent.instrument.exchange_code != leg.exchange_code:
        return False
    return True


def _spec_matches_leg(spec: OrderSpec, leg: Leg) -> bool:
    if spec.quantity != leg.quantity:
        return False
    if spec.instrument.exchange_code != leg.exchange_code:
        return False
    return True


def _operation_spec_matches_leg(spec: LegSpec, leg: Leg, kind: RequestType) -> bool:
    if kind is RequestType.CANCEL:
        if not isinstance(spec, CancelSpec):
            return False
        return spec.instrument.exchange_code == leg.exchange_code
    if kind is RequestType.CANCEL_ALL:
        if not isinstance(spec, CancelAllSpec):
            return False
        return spec_exchange_code(spec) == leg.exchange_code
    if kind is RequestType.SET_LEVERAGE:
        if not isinstance(spec, SetLeverageSpec):
            return False
        return spec.instrument.exchange_code == leg.exchange_code
    return False


def classify_cancel_error(exc: BaseException) -> PlaceClass:
    """Classify a cancel_order error.

    The adapter docstring does not mark any cancel_order error as provably
    not sent. ExchangeRejected is a definite refusal. UnknownOutcome and every
    other error stay UNCLEAR. Nothing here maps an unknown outcome to REJECTED
    or NOT_SENT.
    """
    if isinstance(exc, ExchangeRejected):
        return PlaceClass.REJECTED
    return PlaceClass.UNCLEAR


def classify_set_leverage_error(exc: BaseException) -> PlaceClass:
    """Classify a set_leverage error.

    The adapter docstring does not mark ValidationFailed or ExchangeDown as
    provably not sent. ExchangeRejected is a definite refusal. NotSupported
    is raised before any send, including isolated on Hyperliquid, so it is
    NOT_SENT. UnknownOutcome and every other error stay UNCLEAR.
    """
    if isinstance(exc, ExchangeRejected):
        return PlaceClass.REJECTED
    if isinstance(exc, NotSupported):
        return PlaceClass.NOT_SENT
    return PlaceClass.UNCLEAR


def classify_cancel_all_error(exc: BaseException) -> PlaceClass:
    """Classify a cancel_all error.

    The adapter raises a TradingError only when nothing was sent, except
    UnknownOutcome, which means the outcome is unknown. UnknownOutcome is
    UNCLEAR. Other TradingErrors are NOT_SENT. Anything else is UNCLEAR.
    """
    if isinstance(exc, UnknownOutcome):
        return PlaceClass.UNCLEAR
    if isinstance(exc, TradingError):
        return PlaceClass.NOT_SENT
    return PlaceClass.UNCLEAR


def _presend_conflict_report(stored: Leg) -> LegReport:
    if stored.status is LegStatus.SKIPPED_INVALID:
        return LegReport(leg=stored, result=ResultCode.PRESEND_REFUSED)
    if stored.status is LegStatus.SENDING:
        return LegReport(leg=stored, result=ResultCode.CLAIMED_BY_OTHER)
    if stored.status is LegStatus.PENDING:
        return LegReport(leg=stored, result=ResultCode.UNEXPECTED_ERROR)
    return LegReport(leg=stored, result=ResultCode.SKIPPED_NOT_PENDING)


def _session_matches_leg(session: AdapterSession, leg: Leg) -> bool:
    return session.account_ref == leg.account_ref and session.exchange_code == leg.exchange_code


class _AccountLockSlot:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class _AccountLockTable:
    """In-process OPEN send locks keyed by exchange and account. Dropped when idle."""

    def __init__(self) -> None:
        self._slots: dict[tuple[str, str], _AccountLockSlot] = {}
        self._table = asyncio.Lock()

    def __len__(self) -> int:
        return len(self._slots)

    async def acquire(self, exchange_code: str, account_ref: str, timeout_s: float) -> None:
        key = (exchange_code, account_ref)
        async with self._table:
            slot = self._slots.get(key)
            if slot is None:
                slot = _AccountLockSlot()
                self._slots[key] = slot
            slot.users += 1
        waiter = asyncio.create_task(slot.lock.acquire())
        try:
            await asyncio.wait_for(asyncio.shield(waiter), timeout=timeout_s)
        except BaseException:
            if not waiter.done():
                waiter.cancel()
                try:
                    await waiter
                except asyncio.CancelledError:
                    pass
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                slot.lock.release()
            await self._drop_user(key, slot)
            raise

    async def release(self, exchange_code: str, account_ref: str) -> None:
        key = (exchange_code, account_ref)
        async with self._table:
            slot = self._slots.get(key)
        if slot is None:
            return
        slot.lock.release()
        await self._drop_user(key, slot)

    async def _drop_user(self, key: tuple[str, str], slot: _AccountLockSlot) -> None:
        async with self._table:
            slot.users -= 1
            if slot.users <= 0 and self._slots.get(key) is slot:
                self._slots.pop(key, None)


class Executor:
    """Send PENDING opening, closing, cancel and leverage legs. Edits only through apply_event."""

    def __init__(
        self,
        repo: EngineRepository,
        provider: LegSessionProvider,
        clock: Clock,
        sleeper: Sleeper,
        config: ExecutorConfig | None = None,
        presend_checker: PreSendChecker | None = None,
        cancel_checker: PreSendChecker | None = None,
        cancel_all_checker: PreSendChecker | None = None,
        leverage_checker: PreSendChecker | None = None,
        *,
        pause_gate: PauseGate,
        open_checker: PreSendChecker,
    ) -> None:
        self._repo = repo
        self._provider = provider
        self._clock = clock
        self._sleeper = sleeper
        self._config = config or ExecutorConfig()
        self._presend_checker = presend_checker
        self._cancel_checker = cancel_checker
        self._cancel_all_checker = cancel_all_checker
        self._leverage_checker = leverage_checker
        self._pause_gate = pause_gate
        self._open_checker = open_checker
        if self._config.pause_check_timeout_s <= 0:
            raise ValueError("pause_check_timeout_s must be positive")
        if self._config.account_lock_timeout_s <= 0:
            raise ValueError("account_lock_timeout_s must be positive")
        self._account_locks = _AccountLockTable()

    async def execute_stored_action(
        self, user_id: str, request_id: UUID
    ) -> ExecutionReport:
        record, action = await self._repo.get_action(user_id, request_id)
        if record.kind is RequestType.CLOSE:
            if self._presend_checker is None:
                return self._kind_blocked_report(action)
            specs = await self._repo.get_order_specs(user_id, request_id)
            return await self._execute_close_action(user_id, action, specs)
        if record.kind is RequestType.CANCEL:
            if self._cancel_checker is None:
                return self._kind_blocked_report(action)
            specs = await self._repo.get_leg_specs(user_id, request_id)
            return await self._execute_operation_action(
                user_id, action, specs, RequestType.CANCEL
            )
        if record.kind is RequestType.CANCEL_ALL:
            if self._cancel_all_checker is None:
                return self._kind_blocked_report(action)
            specs = await self._repo.get_leg_specs(user_id, request_id)
            return await self._execute_operation_action(
                user_id, action, specs, RequestType.CANCEL_ALL
            )
        if record.kind is RequestType.SET_LEVERAGE:
            if self._leverage_checker is None:
                return self._kind_blocked_report(action)
            specs = await self._repo.get_leg_specs(user_id, request_id)
            return await self._execute_operation_action(
                user_id, action, specs, RequestType.SET_LEVERAGE
            )
        if record.kind is not RequestType.OPEN:
            return self._kind_blocked_report(action)
        specs = await self._repo.get_order_specs(user_id, request_id)
        plan = {
            leg_id: spec.to_intent(PLACEHOLDER_CLIENT_ORDER_ID)
            for leg_id, spec in specs.items()
        }
        return await self._execute_open_action(user_id, action, plan)

    async def execute_action(
        self, user_id: str, request_id: UUID, plan: OrderPlan
    ) -> ExecutionReport:
        record, action = await self._repo.get_action(user_id, request_id)
        if record.kind is not RequestType.OPEN:
            return self._kind_blocked_report(action)
        return await self._execute_open_action(user_id, action, plan)

    async def _execute_open_action(
        self, user_id: str, action: Action, plan: OrderPlan
    ) -> ExecutionReport:
        reports: dict[UUID, LegReport] = {}
        pending: list[Leg] = []
        for leg in action.legs:
            if leg.status is not LegStatus.PENDING:
                reports[leg.leg_id] = LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
            else:
                pending.append(leg)

        async def run_one(leg: Leg) -> None:
            try:
                reports[leg.leg_id] = await self.send_leg(user_id, leg.leg_id, plan)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                stored = await self._safe_leg(user_id, leg.leg_id, leg)
                reports[leg.leg_id] = LegReport(
                    leg=stored,
                    result=_fallback_code(stored.status),
                    error_class=type(exc).__name__,
                )

        if pending:
            await asyncio.gather(*(run_one(leg) for leg in pending))

        ordered = tuple(reports[leg.leg_id] for leg in action.legs)
        rebuilt = Action(
            request_id=action.request_id,
            legs=tuple(item.leg for item in ordered),
        )
        return ExecutionReport(legs=ordered, action_status=derive_action_status(rebuilt))

    async def _execute_close_action(
        self, user_id: str, action: Action, specs: Mapping[UUID, OrderSpec]
    ) -> ExecutionReport:
        reports: dict[UUID, LegReport] = {}
        pending: list[Leg] = []
        for leg in action.legs:
            if leg.status is not LegStatus.PENDING:
                reports[leg.leg_id] = LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
            else:
                pending.append(leg)

        async def run_one(leg: Leg) -> None:
            try:
                reports[leg.leg_id] = await self.send_close_leg(
                    user_id, leg.leg_id, specs.get(leg.leg_id)
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                stored = await self._safe_leg(user_id, leg.leg_id, leg)
                reports[leg.leg_id] = LegReport(
                    leg=stored,
                    result=_fallback_code(stored.status),
                    error_class=type(exc).__name__,
                )

        if pending:
            await asyncio.gather(*(run_one(leg) for leg in pending))

        ordered = tuple(reports[leg.leg_id] for leg in action.legs)
        rebuilt = Action(
            request_id=action.request_id,
            legs=tuple(item.leg for item in ordered),
        )
        return ExecutionReport(legs=ordered, action_status=derive_action_status(rebuilt))

    def _kind_blocked_report(self, action: Action) -> ExecutionReport:
        reports = tuple(
            LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED) for leg in action.legs
        )
        for item in reports:
            logger.info("leg %s result %s", item.leg.leg_id, item.result.value)
        return ExecutionReport(
            legs=reports, action_status=derive_action_status(action)
        )

    async def send_leg(
        self, user_id: str, leg_id: UUID, plan: OrderPlan
    ) -> LegReport:
        leg = await self._repo.get_leg(user_id, leg_id)
        if leg.status is not LegStatus.PENDING:
            return LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
        paused = await self._pre_session_pause(user_id, leg)
        if paused is not None:
            return paused

        blocked = await self._refuse_unless_open(user_id, leg)
        if blocked is not None:
            if blocked.result is ResultCode.KIND_NOT_SUPPORTED:
                return await self._maybe_send_stored(user_id, leg)
            return blocked

        intent = plan.get(leg_id)
        if intent is None or not _intent_matches_leg(intent, leg):
            return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)

        try:
            session_cm = self._provider.open(user_id, leg.account_ref, leg.exchange_code)
            adapter, session = await session_cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.PROVIDER_UNAVAILABLE,
                error_class=type(exc).__name__,
            )

        try:
            if not _session_matches_leg(session, leg):
                return LegReport(leg=leg, result=ResultCode.PROVIDER_UNAVAILABLE)
            if intent.reduce_only:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            try:
                spec = OrderSpec.from_intent(intent)
            except Exception:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            held = False
            try:
                try:
                    await self._account_locks.acquire(
                        leg.exchange_code,
                        leg.account_ref,
                        self._config.account_lock_timeout_s,
                    )
                    held = True
                except TimeoutError:
                    return LegReport(leg=leg, result=ResultCode.CHECK_UNAVAILABLE)
                checked = await self._run_presend(
                    user_id, leg, spec, adapter, session, checker=self._open_checker
                )
                if checked is not None:
                    return checked
                return await self._claim_and_send(user_id, leg, intent, adapter, session)
            finally:
                if held:
                    await self._account_locks.release(leg.exchange_code, leg.account_ref)
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", leg_id, type(exc).__name__)

    async def _refuse_unless_open(self, user_id: str, leg: Leg) -> LegReport | None:
        """Fail closed unless the stored action is OPEN. No session and no write."""
        try:
            record, _action = await self._repo.get_action(user_id, leg.request_id)
        except NotFound:
            logger.info("leg %s error %s", leg.leg_id, NotFound.__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.NOT_STARTED_STORAGE,
                error_class=NotFound.__name__,
            )
        except (StorageBusy, StorageIntegrityError) as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.NOT_STARTED_STORAGE,
                error_class=type(exc).__name__,
            )
        if record.kind is not RequestType.OPEN:
            logger.info("leg %s result %s", leg.leg_id, ResultCode.KIND_NOT_SUPPORTED.value)
            return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
        return None

    async def _maybe_send_stored(self, user_id: str, leg: Leg) -> LegReport:
        """CLOSE, CANCEL, CANCEL_ALL and SET_LEVERAGE need a checker."""
        try:
            record, _action = await self._repo.get_action(user_id, leg.request_id)
        except (NotFound, StorageBusy, StorageIntegrityError) as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.NOT_STARTED_STORAGE,
                error_class=type(exc).__name__,
            )
        if record.kind is RequestType.CLOSE:
            if self._presend_checker is None:
                return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
            try:
                spec = await self._repo.get_order_spec(user_id, leg.leg_id)
            except NotFound:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            return await self.send_close_leg(user_id, leg.leg_id, spec)
        if record.kind is RequestType.CANCEL:
            if self._cancel_checker is None:
                return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
            try:
                spec = await self._repo.get_leg_spec(user_id, leg.leg_id)
            except NotFound:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            return await self.send_cancel_leg(user_id, leg.leg_id, spec)
        if record.kind is RequestType.CANCEL_ALL:
            if self._cancel_all_checker is None:
                return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
            try:
                spec = await self._repo.get_leg_spec(user_id, leg.leg_id)
            except NotFound:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            return await self.send_cancel_all_leg(user_id, leg.leg_id, spec)
        if record.kind is RequestType.SET_LEVERAGE:
            if self._leverage_checker is None:
                return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
            try:
                spec = await self._repo.get_leg_spec(user_id, leg.leg_id)
            except NotFound:
                return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
            return await self.send_set_leverage_leg(user_id, leg.leg_id, spec)
        return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)

    async def send_close_leg(
        self, user_id: str, leg_id: UUID, spec: OrderSpec | None
    ) -> LegReport:
        """Send one CLOSE leg. The stored spec quantity is used. Never None."""
        leg = await self._repo.get_leg(user_id, leg_id)
        if leg.status is not LegStatus.PENDING:
            return LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
        paused = await self._pre_session_pause(user_id, leg)
        if paused is not None:
            return paused
        if self._presend_checker is None:
            logger.info("leg %s result %s", leg.leg_id, ResultCode.KIND_NOT_SUPPORTED.value)
            return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
        if spec is None or not _spec_matches_leg(spec, leg):
            return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)
        if not spec.reduce_only or spec.max_slippage_bps is None:
            return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)

        try:
            session_cm = self._provider.open(user_id, leg.account_ref, leg.exchange_code)
            adapter, session = await session_cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.PROVIDER_UNAVAILABLE,
                error_class=type(exc).__name__,
            )

        try:
            if not _session_matches_leg(session, leg):
                return LegReport(leg=leg, result=ResultCode.PROVIDER_UNAVAILABLE)
            checked = await self._run_presend(user_id, leg, spec, adapter, session)
            if checked is not None:
                return checked
            close_adapter = adapter  # runtime adapter must expose close_position
            return await self._claim_and_close(
                user_id, leg, spec, close_adapter, session
            )
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", leg_id, type(exc).__name__)

    async def _execute_operation_action(
        self,
        user_id: str,
        action: Action,
        specs: Mapping[UUID, LegSpec],
        kind: RequestType,
    ) -> ExecutionReport:
        reports: dict[UUID, LegReport] = {}
        pending: list[Leg] = []
        for leg in action.legs:
            if leg.status is not LegStatus.PENDING:
                reports[leg.leg_id] = LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
            else:
                pending.append(leg)

        async def run_one(leg: Leg) -> None:
            try:
                spec = specs.get(leg.leg_id)
                if kind is RequestType.CANCEL:
                    reports[leg.leg_id] = await self.send_cancel_leg(
                        user_id, leg.leg_id, spec
                    )
                elif kind is RequestType.CANCEL_ALL:
                    reports[leg.leg_id] = await self.send_cancel_all_leg(
                        user_id, leg.leg_id, spec
                    )
                else:
                    reports[leg.leg_id] = await self.send_set_leverage_leg(
                        user_id, leg.leg_id, spec
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                stored = await self._safe_leg(user_id, leg.leg_id, leg)
                reports[leg.leg_id] = LegReport(
                    leg=stored,
                    result=_fallback_code(stored.status),
                    error_class=type(exc).__name__,
                )

        if pending:
            await asyncio.gather(*(run_one(leg) for leg in pending))

        ordered = tuple(reports[leg.leg_id] for leg in action.legs)
        rebuilt = Action(
            request_id=action.request_id,
            legs=tuple(item.leg for item in ordered),
        )
        return ExecutionReport(legs=ordered, action_status=derive_action_status(rebuilt))

    async def send_cancel_leg(
        self, user_id: str, leg_id: UUID, spec: LegSpec | None
    ) -> LegReport:
        """Send one CANCEL leg. The target client id is the stored spec, never the derived id."""
        return await self._send_operation_leg(
            user_id, leg_id, spec, RequestType.CANCEL, self._cancel_checker
        )

    async def send_cancel_all_leg(
        self, user_id: str, leg_id: UUID, spec: LegSpec | None
    ) -> LegReport:
        """Send one CANCEL_ALL leg. The scope is the stored spec."""
        return await self._send_operation_leg(
            user_id, leg_id, spec, RequestType.CANCEL_ALL, self._cancel_all_checker
        )

    async def send_set_leverage_leg(
        self, user_id: str, leg_id: UUID, spec: LegSpec | None
    ) -> LegReport:
        """Send one SET_LEVERAGE leg. The stored spec is the requested setting."""
        return await self._send_operation_leg(
            user_id, leg_id, spec, RequestType.SET_LEVERAGE, self._leverage_checker
        )

    async def _send_operation_leg(
        self,
        user_id: str,
        leg_id: UUID,
        spec: LegSpec | None,
        kind: RequestType,
        checker: PreSendChecker | None,
    ) -> LegReport:
        leg = await self._repo.get_leg(user_id, leg_id)
        if leg.status is not LegStatus.PENDING:
            return LegReport(leg=leg, result=ResultCode.SKIPPED_NOT_PENDING)
        paused = await self._pre_session_pause(user_id, leg)
        if paused is not None:
            return paused
        if checker is None:
            logger.info("leg %s result %s", leg.leg_id, ResultCode.KIND_NOT_SUPPORTED.value)
            return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
        if spec is None or not _operation_spec_matches_leg(spec, leg, kind):
            return LegReport(leg=leg, result=ResultCode.INTENT_MISMATCH)

        try:
            session_cm = self._provider.open(user_id, leg.account_ref, leg.exchange_code)
            adapter, session = await session_cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.PROVIDER_UNAVAILABLE,
                error_class=type(exc).__name__,
            )

        try:
            if not _session_matches_leg(session, leg):
                return LegReport(leg=leg, result=ResultCode.PROVIDER_UNAVAILABLE)
            checked = await self._run_presend(
                user_id, leg, spec, adapter, session, checker
            )
            if checked is not None:
                return checked
            return await self._claim_and_operate(
                user_id, leg, spec, adapter, session, kind
            )
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", leg_id, type(exc).__name__)

    async def _run_presend(
        self,
        user_id: str,
        leg: Leg,
        spec: LegSpec,
        adapter: object,
        session: AdapterSession,
        checker: PreSendChecker | None = None,
    ) -> LegReport | None:
        used = self._presend_checker if checker is None else checker
        if used is None:
            return LegReport(leg=leg, result=ResultCode.KIND_NOT_SUPPORTED)
        try:
            result = await used.check(leg, spec, session, adapter)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return LegReport(
                leg=leg,
                result=ResultCode.CHECK_UNAVAILABLE,
                error_class=type(exc).__name__,
            )
        if result.ok:
            return None
        logger.info("leg %s result %s", leg.leg_id, result.reason_code)
        if result.reason_code == CHECK_FAILED or not result.reason_code:
            return LegReport(leg=leg, result=ResultCode.CHECK_UNAVAILABLE)
        return await self._record_presend_refusal(user_id, leg, result.reason_code)

    async def _record_presend_refusal(
        self, user_id: str, leg: Leg, reason_code: str
    ) -> LegReport:
        event = PreflightFailed(sequence=leg.last_sequence + 1, reason=reason_code)
        try:
            stored = await self._repo.apply_event(
                leg.leg_id, event, self._clock.now_ms()
            )
            logger.info("leg %s result %s", leg.leg_id, ResultCode.PRESEND_REFUSED.value)
            return LegReport(leg=stored, result=ResultCode.PRESEND_REFUSED)
        except EventConflict:
            stored = await self._safe_leg(user_id, leg.leg_id, leg)
            return _presend_conflict_report(stored)
        except IllegalTransition:
            stored = await self._safe_leg(user_id, leg.leg_id, leg)
            return _presend_conflict_report(stored)
        except (StorageBusy, StorageIntegrityError) as exc:
            stored = await self._safe_leg(user_id, leg.leg_id, leg)
            return LegReport(
                leg=stored,
                result=ResultCode.NOT_STARTED_STORAGE,
                error_class=type(exc).__name__,
            )

    async def _claim_and_close(
        self,
        user_id: str,
        leg: Leg,
        spec: OrderSpec,
        adapter: object,
        session: AdapterSession,
    ) -> LegReport:
        claim_id = uuid4().hex
        now = self._clock.now_ms()
        attempt_no = len(leg.attempts) + 1
        started = AttemptStarted(
            sequence=leg.last_sequence + 1,
            attempt_no=attempt_no,
            not_before_lookup_ms=(
                now + self._config.unclear_margin_ms + self._config.start_slack_ms
            ),
            claim_id=claim_id,
        )
        claimed = await self._commit_started(user_id, leg, started)
        if isinstance(claimed, LegReport):
            return claimed

        if claimed.status is not LegStatus.SENDING or not claimed.attempts:
            return await self._after_failed_claim(user_id, leg.leg_id)
        last = claimed.attempts[-1]
        if last.attempt_no != attempt_no:
            return await self._after_failed_claim(user_id, leg.leg_id)

        derived = derive_client_order_id(claimed.request_id, claimed.leg_id, last.attempt_no)
        if derived != last.client_order_id:
            raise RuntimeError("stored client_order_id is not the derived id")

        logger.info(
            "leg %s attempt %s event %s",
            claimed.leg_id,
            last.attempt_no,
            "AttemptStarted",
        )
        paused = await self._pre_send_pause(user_id, claimed, last.attempt_no)
        if paused is not None:
            return paused
        # The pause read happens before this guard so a slow read can only
        # produce StartedTooLate, never a late send. Nothing slow may sit
        # between this check and the adapter call.
        if self._clock.now_ms() > now + self._config.start_slack_ms:
            late = AdapterNotSent(
                sequence=claimed.last_sequence + 1,
                attempt_no=last.attempt_no,
                reason="StartedTooLate",
            )
            recorded = await self._commit_outcome(claimed, late)
            if recorded is None:
                stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
                logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
                return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
            return LegReport(leg=recorded, result=ResultCode.NOT_SENT_RECORDED)
        outcome = await self._close_once(adapter, session, spec, derived)
        event = self._event_for_outcome(claimed, last.attempt_no, outcome)
        recorded = await self._commit_outcome(claimed, event)
        if recorded is None:
            stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
            logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
            return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
        return LegReport(leg=recorded, result=_result_for_event(event))

    async def _close_once(
        self,
        adapter: object,
        session: AdapterSession,
        spec: OrderSpec,
        client_order_id: str,
    ) -> ExchangeOrder | BaseException:
        closer = adapter
        try:
            return await asyncio.wait_for(
                closer.close_position(  # type: ignore[attr-defined]
                    session,
                    spec.instrument,
                    spec.quantity,
                    client_order_id,
                    position_side=spec.position_side,
                    max_slippage_bps=spec.max_slippage_bps,
                ),
                timeout=self._config.send_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("close_position error %s", type(exc).__name__)
            if isinstance(exc, UnknownOutcome):
                return exc
            return exc

    async def _claim_and_operate(
        self,
        user_id: str,
        leg: Leg,
        spec: LegSpec,
        adapter: object,
        session: AdapterSession,
        kind: RequestType,
    ) -> LegReport:
        claim_id = uuid4().hex
        now = self._clock.now_ms()
        attempt_no = len(leg.attempts) + 1
        started = AttemptStarted(
            sequence=leg.last_sequence + 1,
            attempt_no=attempt_no,
            not_before_lookup_ms=(
                now + self._config.unclear_margin_ms + self._config.start_slack_ms
            ),
            claim_id=claim_id,
        )
        claimed = await self._commit_started(user_id, leg, started)
        if isinstance(claimed, LegReport):
            return claimed

        if claimed.status is not LegStatus.SENDING or not claimed.attempts:
            return await self._after_failed_claim(user_id, leg.leg_id)
        last = claimed.attempts[-1]
        if last.attempt_no != attempt_no:
            return await self._after_failed_claim(user_id, leg.leg_id)

        derived = derive_client_order_id(claimed.request_id, claimed.leg_id, last.attempt_no)
        if derived != last.client_order_id:
            raise RuntimeError("stored client_order_id is not the derived id")

        logger.info(
            "leg %s attempt %s event %s",
            claimed.leg_id,
            last.attempt_no,
            "AttemptStarted",
        )
        paused = await self._pre_send_pause(user_id, claimed, last.attempt_no)
        if paused is not None:
            return paused
        # The pause read happens before this guard so a slow read can only
        # produce StartedTooLate, never a late send. Nothing slow may sit
        # between this check and the adapter call.
        if self._clock.now_ms() > now + self._config.start_slack_ms:
            late = AdapterNotSent(
                sequence=claimed.last_sequence + 1,
                attempt_no=last.attempt_no,
                reason="StartedTooLate",
            )
            recorded = await self._commit_outcome(claimed, late)
            if recorded is None:
                stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
                logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
                return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
            return LegReport(leg=recorded, result=ResultCode.NOT_SENT_RECORDED)
        if kind is RequestType.CANCEL:
            outcome = await self._cancel_once(adapter, session, spec)
            event = self._event_for_cancel(claimed, last.attempt_no, outcome)
        elif kind is RequestType.CANCEL_ALL:
            outcome = await self._cancel_all_once(adapter, session, spec)
            event = self._event_for_cancel_all(claimed, last.attempt_no, outcome)
        else:
            outcome = await self._set_leverage_once(adapter, session, spec)
            event = self._event_for_set_leverage(claimed, last.attempt_no, outcome)
        recorded = await self._commit_outcome(claimed, event)
        if recorded is None:
            stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
            logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
            return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
        return LegReport(leg=recorded, result=_result_for_event(event))

    async def _cancel_once(
        self,
        adapter: object,
        session: AdapterSession,
        spec: LegSpec,
    ) -> ExchangeOrder | BaseException:
        if not isinstance(spec, CancelSpec):
            return ValidationFailed("cancel spec is required")
        try:
            return await asyncio.wait_for(
                adapter.cancel_order(  # type: ignore[attr-defined]
                    session, spec.instrument, spec.target_order_ref
                ),
                timeout=self._config.send_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("cancel_order error %s", type(exc).__name__)
            if isinstance(exc, UnknownOutcome):
                return exc
            return exc

    async def _set_leverage_once(
        self,
        adapter: object,
        session: AdapterSession,
        spec: LegSpec,
    ) -> None | BaseException:
        if not isinstance(spec, SetLeverageSpec):
            return ValidationFailed("leverage spec is required")
        try:
            await asyncio.wait_for(
                adapter.set_leverage(  # type: ignore[attr-defined]
                    session, spec.instrument, spec.leverage, spec.margin_mode
                ),
                timeout=self._config.send_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("set_leverage error %s", type(exc).__name__)
            if isinstance(exc, UnknownOutcome):
                return exc
            return exc
        return None

    def _event_for_set_leverage(
        self,
        leg: Leg,
        attempt_no: int,
        outcome: None | BaseException,
    ) -> EngineEvent:
        sequence = leg.last_sequence + 1
        not_before = leg.attempts[-1].not_before_lookup_ms
        if outcome is None:
            return OperationDone(sequence=sequence, attempt_no=attempt_no)
        if not isinstance(outcome, BaseException):
            return AdapterUnclear(
                sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
            )
        kind = classify_set_leverage_error(outcome)
        if kind is PlaceClass.REJECTED:
            return AdapterRejected(
                sequence=sequence, attempt_no=attempt_no, reason=_reason_for(outcome)
            )
        if kind is PlaceClass.NOT_SENT:
            return AdapterNotSent(
                sequence=sequence, attempt_no=attempt_no, reason=_reason_for(outcome)
            )
        conclusive = not_before
        if isinstance(outcome, UnknownOutcome) and outcome.conclusive_after_ms is not None:
            conclusive = outcome.conclusive_after_ms
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=conclusive
        )

    async def _cancel_all_once(
        self,
        adapter: object,
        session: AdapterSession,
        spec: LegSpec,
    ) -> CancelAllResult | BaseException:
        if not isinstance(spec, CancelAllSpec):
            return ValidationFailed("cancel-all spec is required")
        try:
            return await asyncio.wait_for(
                adapter.cancel_all(session, spec.instrument),  # type: ignore[attr-defined]
                timeout=self._config.send_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("cancel_all error %s", type(exc).__name__)
            if isinstance(exc, UnknownOutcome):
                return exc
            return exc

    def _event_for_cancel(
        self,
        leg: Leg,
        attempt_no: int,
        outcome: ExchangeOrder | BaseException,
    ) -> EngineEvent:
        sequence = leg.last_sequence + 1
        not_before = leg.attempts[-1].not_before_lookup_ms
        if isinstance(outcome, BaseException):
            return self._event_for_cancel_error(sequence, attempt_no, outcome, not_before)
        if not isinstance(outcome, ExchangeOrder):
            return AdapterUnclear(
                sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
            )
        if outcome.status is OrderStatus.CANCELLED:
            return OperationDone(sequence=sequence, attempt_no=attempt_no)
        if outcome.status in {
            OrderStatus.FILLED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }:
            return AdapterRejected(
                sequence=sequence, attempt_no=attempt_no, reason="TARGET_NOT_CANCELLED"
            )
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
        )

    def _event_for_cancel_error(
        self,
        sequence: int,
        attempt_no: int,
        exc: BaseException,
        not_before: int,
    ) -> EngineEvent:
        kind = classify_cancel_error(exc)
        if kind is PlaceClass.REJECTED:
            return AdapterRejected(
                sequence=sequence, attempt_no=attempt_no, reason=_reason_for(exc)
            )
        conclusive = not_before
        if isinstance(exc, UnknownOutcome) and exc.conclusive_after_ms is not None:
            conclusive = exc.conclusive_after_ms
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=conclusive
        )

    def _event_for_cancel_all(
        self,
        leg: Leg,
        attempt_no: int,
        outcome: CancelAllResult | BaseException,
    ) -> EngineEvent:
        sequence = leg.last_sequence + 1
        not_before = leg.attempts[-1].not_before_lookup_ms
        if isinstance(outcome, BaseException):
            kind = classify_cancel_all_error(outcome)
            if kind is PlaceClass.NOT_SENT:
                return AdapterNotSent(
                    sequence=sequence, attempt_no=attempt_no, reason=_reason_for(outcome)
                )
            conclusive = not_before
            if isinstance(outcome, UnknownOutcome) and outcome.conclusive_after_ms is not None:
                conclusive = outcome.conclusive_after_ms
            return AdapterUnclear(
                sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=conclusive
            )
        if not isinstance(outcome, CancelAllResult):
            return AdapterUnclear(
                sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
            )
        if outcome.local_unresolved or any(
            item.outcome is CancelOutcome.UNKNOWN for item in outcome.items
        ):
            return AdapterUnclear(
                sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
            )
        if (
            all(item.outcome is CancelOutcome.CANCELLED for item in outcome.items)
            and outcome.skipped_unsupported_orders == 0
        ):
            return OperationDone(sequence=sequence, attempt_no=attempt_no)
        return AdapterRejected(
            sequence=sequence,
            attempt_no=attempt_no,
            reason=_partial_cancel_reason(outcome),
        )

    async def _claim_and_send(
        self,
        user_id: str,
        leg: Leg,
        intent: OrderIntent,
        adapter: PlaceOrderAdapter,
        session: AdapterSession,
    ) -> LegReport:
        claim_id = uuid4().hex
        now = self._clock.now_ms()
        attempt_no = len(leg.attempts) + 1
        started = AttemptStarted(
            sequence=leg.last_sequence + 1,
            attempt_no=attempt_no,
            not_before_lookup_ms=(
                now + self._config.unclear_margin_ms + self._config.start_slack_ms
            ),
            claim_id=claim_id,
        )
        claimed = await self._commit_started(user_id, leg, started)
        if isinstance(claimed, LegReport):
            return claimed

        if claimed.status is not LegStatus.SENDING or not claimed.attempts:
            return await self._after_failed_claim(user_id, leg.leg_id)
        last = claimed.attempts[-1]
        if last.attempt_no != attempt_no:
            return await self._after_failed_claim(user_id, leg.leg_id)

        derived = derive_client_order_id(claimed.request_id, claimed.leg_id, last.attempt_no)
        if derived != last.client_order_id:
            raise RuntimeError("stored client_order_id is not the derived id")
        send_intent = intent.model_copy(update={"client_order_id": derived})
        if send_intent.client_order_id != last.client_order_id:
            raise RuntimeError("send intent client_order_id does not match the attempt")

        logger.info(
            "leg %s attempt %s event %s",
            claimed.leg_id,
            last.attempt_no,
            "AttemptStarted",
        )
        paused = await self._pre_send_pause(user_id, claimed, last.attempt_no)
        if paused is not None:
            return paused
        # The pause read happens before this guard so a slow read can only
        # produce StartedTooLate, never a late send. Nothing slow may sit
        # between this check and the adapter call.
        if self._clock.now_ms() > now + self._config.start_slack_ms:
            late = AdapterNotSent(
                sequence=claimed.last_sequence + 1,
                attempt_no=last.attempt_no,
                reason="StartedTooLate",
            )
            recorded = await self._commit_outcome(claimed, late)
            if recorded is None:
                stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
                logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
                return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
            return LegReport(leg=recorded, result=ResultCode.NOT_SENT_RECORDED)
        outcome = await self._place_once(adapter, session, send_intent)
        event = self._event_for_outcome(claimed, last.attempt_no, outcome)
        recorded = await self._commit_outcome(claimed, event)
        if recorded is None:
            stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
            logger.info("leg %s error %s", claimed.leg_id, "OUTCOME_NOT_RECORDED")
            return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
        return LegReport(leg=recorded, result=_result_for_event(event))

    async def _read_pause(self, user_id: str) -> PauseDecision:
        try:
            decision = await asyncio.wait_for(
                self._pause_gate.check(user_id),
                timeout=self._config.pause_check_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return PauseDecision(False, "PAUSE_UNREADABLE")
        if not isinstance(decision, PauseDecision):
            return PauseDecision(False, "PAUSE_UNREADABLE")
        return decision

    async def _pre_session_pause(self, user_id: str, leg: Leg) -> LegReport | None:
        decision = await self._read_pause(user_id)
        if decision.allowed:
            return None
        logger.info("result %s", ResultCode.PAUSED.value)
        return LegReport(leg=leg, result=ResultCode.PAUSED, error_class=None)

    async def _pre_send_pause(
        self, user_id: str, claimed: Leg, attempt_no: int
    ) -> LegReport | None:
        decision = await self._read_pause(user_id)
        if decision.allowed:
            return None
        paused = AdapterNotSent(
            sequence=claimed.last_sequence + 1,
            attempt_no=attempt_no,
            reason="Paused",
        )
        recorded = await self._commit_outcome(claimed, paused)
        if recorded is None:
            stored = await self._safe_leg(user_id, claimed.leg_id, claimed)
            logger.info("error %s", "OUTCOME_NOT_RECORDED")
            return LegReport(leg=stored, result=ResultCode.OUTCOME_NOT_RECORDED)
        return LegReport(leg=recorded, result=ResultCode.NOT_SENT_RECORDED)

    async def _commit_started(
        self, user_id: str, leg: Leg, event: AttemptStarted
    ) -> Leg | LegReport:
        retries = self._config.started_retries
        attempt = 0
        while True:
            try:
                return await self._repo.apply_event(leg.leg_id, event, self._clock.now_ms())
            except StorageBusy:
                if attempt >= retries:
                    stored = await self._safe_leg(user_id, leg.leg_id, leg)
                    return LegReport(leg=stored, result=ResultCode.NOT_STARTED_STORAGE)
                await self._sleeper.sleep(self._backoff(attempt))
                attempt += 1
            except EventConflict:
                stored = await self._safe_leg(user_id, leg.leg_id, leg)
                return LegReport(leg=stored, result=ResultCode.CLAIMED_BY_OTHER)
            except IllegalTransition:
                return await self._after_failed_claim(user_id, leg.leg_id)
            except StorageIntegrityError as exc:
                stored = await self._safe_leg(user_id, leg.leg_id, leg)
                return LegReport(
                    leg=stored,
                    result=ResultCode.NOT_STARTED_STORAGE,
                    error_class=type(exc).__name__,
                )

    async def _after_failed_claim(self, user_id: str, leg_id: UUID) -> LegReport:
        stored = await self._repo.get_leg(user_id, leg_id)
        if stored.status is LegStatus.PENDING:
            return LegReport(leg=stored, result=ResultCode.UNEXPECTED_ERROR)
        if stored.status is LegStatus.SENDING:
            return LegReport(leg=stored, result=ResultCode.CLAIMED_BY_OTHER)
        return LegReport(leg=stored, result=ResultCode.SKIPPED_NOT_PENDING)

    async def _place_once(
        self,
        adapter: PlaceOrderAdapter,
        session: AdapterSession,
        intent: OrderIntent,
    ) -> ExchangeOrder | BaseException:
        try:
            return await asyncio.wait_for(
                adapter.place_order(session, intent),
                timeout=self._config.send_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("place_order error %s", type(exc).__name__)
            if isinstance(exc, UnknownOutcome):
                return exc
            return exc

    def _event_for_outcome(
        self, leg: Leg, attempt_no: int, outcome: ExchangeOrder | BaseException
    ) -> EngineEvent:
        sequence = leg.last_sequence + 1
        not_before = leg.attempts[-1].not_before_lookup_ms
        if isinstance(outcome, BaseException):
            return self._event_for_error(sequence, attempt_no, outcome, not_before)
        return self._event_for_order(sequence, attempt_no, outcome, leg, not_before)

    def _event_for_error(
        self,
        sequence: int,
        attempt_no: int,
        exc: BaseException,
        not_before: int,
    ) -> EngineEvent:
        kind = classify_place_error(exc)
        if kind is PlaceClass.REJECTED:
            return AdapterRejected(
                sequence=sequence, attempt_no=attempt_no, reason=_reason_for(exc)
            )
        if kind is PlaceClass.NOT_SENT:
            return AdapterNotSent(
                sequence=sequence, attempt_no=attempt_no, reason=_reason_for(exc)
            )
        conclusive = not_before
        if isinstance(exc, UnknownOutcome) and exc.conclusive_after_ms is not None:
            conclusive = exc.conclusive_after_ms
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=conclusive
        )

    def _event_for_order(
        self,
        sequence: int,
        attempt_no: int,
        order: ExchangeOrder,
        leg: Leg,
        not_before: int,
    ) -> EngineEvent:
        status = order.status
        filled = order.filled_quantity
        oid = order.exchange_order_id
        if status is OrderStatus.EXPIRED:
            status = OrderStatus.CANCELLED
        if status is OrderStatus.REJECTED:
            return AdapterRejected(sequence=sequence, attempt_no=attempt_no, reason="REJECTED")
        if (
            status in PLACED_ORDER_STATUSES
            and oid is not None
            and fill_matches_status(status, filled, leg.quantity)
        ):
            return AdapterPlaced(
                sequence=sequence,
                attempt_no=attempt_no,
                order_status=status,
                filled_quantity=filled,
                exchange_order_id=oid,
            )
        return AdapterUnclear(
            sequence=sequence, attempt_no=attempt_no, conclusive_after_ms=not_before
        )

    async def _commit_outcome(self, leg: Leg, event: EngineEvent) -> Leg | None:
        async def persist() -> Leg | None:
            retries = self._config.outcome_retries
            attempt = 0
            while True:
                try:
                    return await self._repo.apply_event(
                        leg.leg_id, event, self._clock.now_ms()
                    )
                except StorageBusy:
                    if attempt >= retries:
                        return None
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except (StorageIntegrityError, IllegalTransition, EventConflict) as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return None

        return await asyncio.shield(persist())

    def _backoff(self, attempt: int) -> float:
        steps = self._config.backoff_s
        if attempt < len(steps):
            return steps[attempt]
        return steps[-1]

    async def _safe_leg(self, user_id: str, leg_id: UUID, fallback: Leg) -> Leg:
        try:
            return await self._repo.get_leg(user_id, leg_id)
        except (NotFound, StorageBusy, StorageIntegrityError):
            return fallback


def _partial_cancel_reason(result: CancelAllResult) -> str:
    cancelled = sum(1 for item in result.items if item.outcome is CancelOutcome.CANCELLED)
    rejected = sum(1 for item in result.items if item.outcome is CancelOutcome.REJECTED)
    not_sent = sum(1 for item in result.items if item.outcome is CancelOutcome.NOT_SENT)
    unsupported = result.skipped_unsupported_orders
    return (
        "PARTIAL_CANCEL "
        f"cancelled={cancelled} rejected={rejected} not_sent={not_sent} "
        f"unsupported={unsupported}"
    )


def _result_for_event(event: EngineEvent) -> ResultCode:
    if isinstance(event, (AdapterPlaced, OperationDone)):
        return ResultCode.SENT_RECORDED
    if isinstance(event, AdapterRejected):
        return ResultCode.REFUSED_RECORDED
    if isinstance(event, AdapterNotSent):
        return ResultCode.NOT_SENT_RECORDED
    return ResultCode.UNCLEAR_RECORDED


def _fallback_code(status: LegStatus) -> ResultCode:
    if status is LegStatus.PENDING:
        return ResultCode.NOT_STARTED_STORAGE
    if status in {LegStatus.SENDING, LegStatus.UNCLEAR}:
        return ResultCode.OUTCOME_NOT_RECORDED
    return ResultCode.UNEXPECTED_ERROR
