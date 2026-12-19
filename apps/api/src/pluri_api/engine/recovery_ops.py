"""Read-only recovery for stuck CANCEL, CANCEL_ALL and SET_LEVERAGE legs. Never sends."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.domain.errors import RateLimited
from pluri_api.domain.models import ExchangeOrder, Instrument, LeverageSetting
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import Clock, Sleeper
from pluri_api.engine.machine import IllegalTransition
from pluri_api.engine.models import (
    AdapterUnclear,
    EngineEvent,
    Leg,
    OperationDone,
    OperationNotApplied,
)
from pluri_api.engine.records import OpenAttempt
from pluri_api.engine.recovery import RecoveryConfig
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.engine.specs import CancelAllSpec, CancelSpec, LegSpec, SetLeverageSpec
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)

_DEFINITE_NOT_CANCELLED = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    }
)


class CancelLookup(Protocol):
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up the cancel target. This port cannot place or cancel."""


class OpenOrdersRead(Protocol):
    async def get_open_orders(self, session: AdapterSession) -> list[ExchangeOrder]:
        """Read open orders. This port cannot place or cancel."""


class LeverageRead(Protocol):
    async def get_leverage(
        self, session: AdapterSession, instrument: Instrument
    ) -> LeverageSetting:
        """Read live leverage. This port cannot set leverage or place."""


class OpsSessionProvider(Protocol):
    def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AbstractAsyncContextManager[tuple[object, AdapterSession]]:
        """Yield one read adapter and session. Decrypt credentials only inside open()."""


class OpsRecoveryResult(StrEnum):
    RESOLVED_DONE = "RESOLVED_DONE"
    RESOLVED_NOT_APPLIED = "RESOLVED_NOT_APPLIED"
    TOO_EARLY = "TOO_EARLY"
    STILL_UNCLEAR = "STILL_UNCLEAR"
    LOOKUP_FAILED = "LOOKUP_FAILED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    CONFLICT = "CONFLICT"
    SKIPPED_NO_SPEC = "SKIPPED_NO_SPEC"
    WRITE_FAILED = "WRITE_FAILED"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
    DEFERRED_LIMIT = "DEFERRED_LIMIT"
    DEFERRED_RATE_LIMIT = "DEFERRED_RATE_LIMIT"
    COOLDOWN = "COOLDOWN"
    KIND_NOT_SUPPORTED = "KIND_NOT_SUPPORTED"


@dataclass(frozen=True)
class OpsRecoveryItem:
    leg_id: UUID
    result: OpsRecoveryResult
    error_class: str | None = None


@dataclass(frozen=True)
class OpsRecoveryReport:
    legs: tuple[OpsRecoveryItem, ...]


class _WriteOutcome:
    def __init__(
        self,
        leg: Leg | None,
        result: OpsRecoveryResult | None,
        error_class: str | None = None,
    ) -> None:
        self.leg = leg
        self.result = result
        self.error_class = error_class


class OperationRecoveryJob:
    """Resolve stuck CANCEL, CANCEL_ALL and SET_LEVERAGE attempts by reads only.

    Never places, cancels, sets leverage, or looks up the attempt's derived client order id.
    """

    def __init__(
        self,
        repo: EngineRepository,
        provider: OpsSessionProvider,
        clock: Clock,
        sleeper: Sleeper,
        config: RecoveryConfig | None = None,
    ) -> None:
        self._repo = repo
        self._provider = provider
        self._clock = clock
        self._sleeper = sleeper
        self._config = config or RecoveryConfig()
        self._last_tried_ms: dict[UUID, int] = {}
        self._cooldown_until_ms: dict[UUID, int] = {}

    async def run_once(self) -> OpsRecoveryReport:
        listed = await self._repo.list_open_attempts_for_recovery()
        now = self._clock.now_ms()
        open_ids = {item.leg.leg_id for item in listed}
        self._drop_closed(open_ids)
        kind_cache: dict[tuple[str, UUID], RequestType | BaseException] = {}
        blocked: dict[UUID, OpsRecoveryItem] = {}
        open_items: list[OpenAttempt] = []
        for item in listed:
            kind_or_error = await self._cached_kind(item.user_id, item.request_id, kind_cache)
            if isinstance(kind_or_error, BaseException):
                blocked[item.leg.leg_id] = self._done(
                    item.leg,
                    item.leg.attempts[-1].attempt_no,
                    OpsRecoveryResult.LOOKUP_FAILED,
                    type(kind_or_error).__name__,
                )
                continue
            if kind_or_error not in {
                RequestType.CANCEL,
                RequestType.CANCEL_ALL,
                RequestType.SET_LEVERAGE,
            }:
                blocked[item.leg.leg_id] = self._done(
                    item.leg,
                    item.leg.attempts[-1].attempt_no,
                    OpsRecoveryResult.KIND_NOT_SUPPORTED,
                )
                continue
            open_items.append(item)
        cooling: list[OpenAttempt] = []
        eligible: list[OpenAttempt] = []
        for item in open_items:
            until = self._cooldown_until_ms.get(item.leg.leg_id)
            if until is not None and now < until:
                cooling.append(item)
            else:
                eligible.append(item)
        eligible.sort(key=self._fair_order)
        limit = self._config.max_legs_per_run
        selected = eligible[:limit]
        deferred = eligible[limit:]
        for item in selected:
            self._last_tried_ms[item.leg.leg_id] = now
        reports: dict[UUID, OpsRecoveryItem] = dict(blocked)
        reports.update(
            {
                item.leg.leg_id: OpsRecoveryItem(
                    leg_id=item.leg.leg_id, result=OpsRecoveryResult.COOLDOWN
                )
                for item in cooling
            }
        )
        reports.update(
            {
                item.leg.leg_id: OpsRecoveryItem(
                    leg_id=item.leg.leg_id, result=OpsRecoveryResult.DEFERRED_LIMIT
                )
                for item in deferred
            }
        )
        semaphore = asyncio.Semaphore(self._config.max_concurrency)
        rate_limited = asyncio.Event()

        async def run_one(item: OpenAttempt) -> None:
            async with semaphore:
                try:
                    result = await self._recover_leg(item, rate_limited)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.info("leg %s error %s", item.leg.leg_id, type(exc).__name__)
                    result = OpsRecoveryItem(
                        leg_id=item.leg.leg_id,
                        result=OpsRecoveryResult.UNEXPECTED_ERROR,
                        error_class=type(exc).__name__,
                    )
                reports[item.leg.leg_id] = result
                self._remember_result(item.leg.leg_id, result.result)

        if selected:
            await asyncio.gather(*(run_one(item) for item in selected))

        ordered_ids = [item.leg.leg_id for item in cooling]
        ordered_ids.extend(item.leg.leg_id for item in eligible)
        ordered_ids.extend(blocked)
        return OpsRecoveryReport(legs=tuple(reports[leg_id] for leg_id in ordered_ids))

    def _drop_closed(self, open_ids: set[UUID]) -> None:
        for store in (self._last_tried_ms, self._cooldown_until_ms):
            for leg_id in [key for key in store if key not in open_ids]:
                del store[leg_id]

    def _fair_order(self, item: OpenAttempt) -> tuple[int, int, str]:
        last = item.leg.attempts[-1]
        tried = self._last_tried_ms.get(item.leg.leg_id, 0)
        return (tried, last.not_before_lookup_ms, str(item.leg.leg_id))

    async def _cached_kind(
        self,
        user_id: str,
        request_id: UUID,
        cache: dict[tuple[str, UUID], RequestType | BaseException],
    ) -> RequestType | BaseException:
        key = (user_id, request_id)
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            record, _action = await self._repo.get_action(user_id, request_id)
        except (NotFound, StorageBusy, StorageIntegrityError) as exc:
            cache[key] = exc
            return exc
        cache[key] = record.kind
        return record.kind

    def _remember_result(self, leg_id: UUID, result: OpsRecoveryResult) -> None:
        if result is OpsRecoveryResult.KIND_NOT_SUPPORTED:
            return
        if result in {OpsRecoveryResult.STILL_UNCLEAR, OpsRecoveryResult.LOOKUP_FAILED}:
            self._cooldown_until_ms[leg_id] = (
                self._clock.now_ms() + self._config.unmapped_cooldown_ms
            )
            return
        self._cooldown_until_ms.pop(leg_id, None)

    async def _recover_leg(
        self, item: OpenAttempt, rate_limited: asyncio.Event
    ) -> OpsRecoveryItem:
        started = item.leg
        last = started.attempts[-1]
        now = self._clock.now_ms()
        if (
            started.status is LegStatus.SENDING
            and now < last.not_before_lookup_ms + self._config.grace_ms
        ):
            return self._done(started, last.attempt_no, OpsRecoveryResult.TOO_EARLY)
        if started.status is LegStatus.UNCLEAR and now < _ready_at(started):
            return self._done(started, last.attempt_no, OpsRecoveryResult.TOO_EARLY)

        try:
            spec = await self._repo.get_leg_spec(item.user_id, started.leg_id)
        except NotFound:
            return self._done(started, last.attempt_no, OpsRecoveryResult.SKIPPED_NO_SPEC)

        if rate_limited.is_set():
            return self._done(
                started, last.attempt_no, OpsRecoveryResult.DEFERRED_RATE_LIMIT
            )

        try:
            session_cm = self._provider.open(
                item.user_id, started.account_ref, started.exchange_code
            )
            adapter, session = await session_cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", started.leg_id, type(exc).__name__)
            return self._done(
                started,
                last.attempt_no,
                OpsRecoveryResult.PROVIDER_UNAVAILABLE,
                type(exc).__name__,
            )

        try:
            if (
                session.account_ref != started.account_ref
                or session.exchange_code != started.exchange_code
            ):
                return self._done(
                    started, last.attempt_no, OpsRecoveryResult.PROVIDER_UNAVAILABLE
                )
            current = started
            if current.status is LegStatus.SENDING:
                moved = await self._mark_unclear(current)
                if isinstance(moved, OpsRecoveryItem):
                    return moved
                current = moved
            record, _action = await self._repo.get_action(item.user_id, current.request_id)
            if record.kind is RequestType.CANCEL:
                return await self._resolve_cancel(
                    item, current, spec, adapter, session, rate_limited
                )
            if record.kind is RequestType.CANCEL_ALL:
                return await self._resolve_cancel_all(
                    item, current, spec, adapter, session, rate_limited
                )
            return await self._resolve_set_leverage(
                item, current, spec, adapter, session, rate_limited
            )
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", started.leg_id, type(exc).__name__)

    async def _mark_unclear(self, leg: Leg) -> Leg | OpsRecoveryItem:
        last = leg.attempts[-1]
        event = AdapterUnclear(
            sequence=leg.last_sequence + 1,
            attempt_no=last.attempt_no,
            conclusive_after_ms=last.not_before_lookup_ms,
        )
        written = await self._commit(leg, event)
        if written.result is not None or written.leg is None:
            return self._done(
                leg,
                last.attempt_no,
                written.result or OpsRecoveryResult.WRITE_FAILED,
                written.error_class,
            )
        return written.leg

    async def _resolve_cancel(
        self,
        item: OpenAttempt,
        started: Leg,
        spec: LegSpec,
        adapter: object,
        session: AdapterSession,
        rate_limited: asyncio.Event,
    ) -> OpsRecoveryItem:
        last = started.attempts[-1]
        if not isinstance(spec, CancelSpec):
            return self._done(started, last.attempt_no, OpsRecoveryResult.SKIPPED_NO_SPEC)
        found = await self._lookup_target(started, spec, adapter, session)
        if isinstance(found, OpsRecoveryItem):
            if found.error_class == RateLimited.__name__:
                rate_limited.set()
            return found
        current = await self._reread(item.user_id, started)
        if isinstance(current, OpsRecoveryItem):
            return current
        if found is None:
            return self._done(current, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)
        if not isinstance(found, ExchangeOrder):
            return self._done(current, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)
        if found.status is OrderStatus.CANCELLED:
            return await self._apply(current, OperationDone)
        if found.status in _DEFINITE_NOT_CANCELLED:
            return await self._apply_not_applied(current)
        return self._done(current, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)

    async def _resolve_cancel_all(
        self,
        item: OpenAttempt,
        started: Leg,
        spec: LegSpec,
        adapter: object,
        session: AdapterSession,
        rate_limited: asyncio.Event,
    ) -> OpsRecoveryItem:
        last = started.attempts[-1]
        if not isinstance(spec, CancelAllSpec):
            return self._done(started, last.attempt_no, OpsRecoveryResult.SKIPPED_NO_SPEC)
        found = await self._read_open_orders(started, adapter, session)
        if isinstance(found, OpsRecoveryItem):
            if found.error_class == RateLimited.__name__:
                rate_limited.set()
            return found
        current = await self._reread(item.user_id, started)
        if isinstance(current, OpsRecoveryItem):
            return current
        scoped = _orders_in_scope(found, spec)
        if scoped is None:
            return self._done(current, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)
        if not scoped:
            return await self._apply(current, OperationDone)
        return await self._apply_not_applied(current)

    async def _resolve_set_leverage(
        self,
        item: OpenAttempt,
        started: Leg,
        spec: LegSpec,
        adapter: object,
        session: AdapterSession,
        rate_limited: asyncio.Event,
    ) -> OpsRecoveryItem:
        last = started.attempts[-1]
        if not isinstance(spec, SetLeverageSpec):
            return self._done(started, last.attempt_no, OpsRecoveryResult.SKIPPED_NO_SPEC)
        found = await self._read_leverage(started, spec, adapter, session)
        if isinstance(found, OpsRecoveryItem):
            if found.error_class == RateLimited.__name__:
                rate_limited.set()
            return found
        current = await self._reread(item.user_id, started)
        if isinstance(current, OpsRecoveryItem):
            return current
        if not isinstance(found, LeverageSetting):
            return self._done(current, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)
        if found.leverage == spec.leverage and found.margin_mode is spec.margin_mode:
            return await self._apply(current, OperationDone)
        return await self._apply_not_applied(current)

    async def _read_leverage(
        self,
        leg: Leg,
        spec: SetLeverageSpec,
        adapter: object,
        session: AdapterSession,
    ) -> LeverageSetting | OpsRecoveryItem:
        last = leg.attempts[-1]
        try:
            return await asyncio.wait_for(
                adapter.get_leverage(session, spec.instrument),  # type: ignore[attr-defined]
                timeout=self._config.lookup_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(
                leg,
                last.attempt_no,
                OpsRecoveryResult.LOOKUP_FAILED,
                type(exc).__name__,
            )

    async def _lookup_target(
        self,
        leg: Leg,
        spec: CancelSpec,
        adapter: object,
        session: AdapterSession,
    ) -> ExchangeOrder | None | OpsRecoveryItem:
        last = leg.attempts[-1]
        try:
            return await asyncio.wait_for(
                adapter.get_order_by_client_id(  # type: ignore[attr-defined]
                    session, spec.instrument, spec.target_order_ref
                ),
                timeout=self._config.lookup_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(
                leg,
                last.attempt_no,
                OpsRecoveryResult.LOOKUP_FAILED,
                type(exc).__name__,
            )

    async def _read_open_orders(
        self,
        leg: Leg,
        adapter: object,
        session: AdapterSession,
    ) -> list[ExchangeOrder] | OpsRecoveryItem:
        last = leg.attempts[-1]
        try:
            orders = await asyncio.wait_for(
                adapter.get_open_orders(session),  # type: ignore[attr-defined]
                timeout=self._config.lookup_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(
                leg,
                last.attempt_no,
                OpsRecoveryResult.LOOKUP_FAILED,
                type(exc).__name__,
            )
        if not isinstance(orders, list):
            return self._done(leg, last.attempt_no, OpsRecoveryResult.STILL_UNCLEAR)
        return orders

    async def _apply(self, leg: Leg, event_cls: type[OperationDone]) -> OpsRecoveryItem:
        last = leg.attempts[-1]
        event = event_cls(sequence=leg.last_sequence + 1, attempt_no=last.attempt_no)
        written = await self._commit(leg, event)
        if written.result is not None:
            return self._done(leg, last.attempt_no, written.result, written.error_class)
        return self._done(leg, last.attempt_no, OpsRecoveryResult.RESOLVED_DONE)

    async def _apply_not_applied(self, leg: Leg) -> OpsRecoveryItem:
        last = leg.attempts[-1]
        now = self._clock.now_ms()
        if now < _ready_at(leg):
            return self._done(leg, last.attempt_no, OpsRecoveryResult.TOO_EARLY)
        event = OperationNotApplied(
            sequence=leg.last_sequence + 1,
            attempt_no=last.attempt_no,
            now_ms=now,
        )
        written = await self._commit(leg, event)
        if written.result is not None:
            return self._done(leg, last.attempt_no, written.result, written.error_class)
        stored = written.leg
        if stored is not None and stored.status is LegStatus.UNCLEAR:
            return self._done(leg, last.attempt_no, OpsRecoveryResult.TOO_EARLY)
        return self._done(leg, last.attempt_no, OpsRecoveryResult.RESOLVED_NOT_APPLIED)

    async def _reread(self, user_id: str, started: Leg) -> Leg | OpsRecoveryItem:
        current = await self._repo.get_leg(user_id, started.leg_id)
        if current.last_sequence != started.last_sequence:
            return self._done(
                current, started.attempts[-1].attempt_no, OpsRecoveryResult.CONFLICT
            )
        return current

    async def _commit(self, leg: Leg, event: EngineEvent) -> _WriteOutcome:
        async def persist() -> _WriteOutcome:
            retries = self._config.commit_retries
            attempt = 0
            while True:
                try:
                    stored = await self._repo.apply_event(
                        leg.leg_id, event, self._clock.now_ms()
                    )
                    return _WriteOutcome(stored, None)
                except StorageBusy:
                    if attempt >= retries:
                        return _WriteOutcome(
                            None, OpsRecoveryResult.WRITE_FAILED, StorageBusy.__name__
                        )
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except (EventConflict, IllegalTransition) as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, OpsRecoveryResult.CONFLICT, type(exc).__name__
                    )
                except StorageIntegrityError as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, OpsRecoveryResult.WRITE_FAILED, type(exc).__name__
                    )

        return await asyncio.shield(persist())

    def _backoff(self, attempt: int) -> float:
        steps = self._config.backoff_s
        if attempt < len(steps):
            return steps[attempt]
        return steps[-1]

    def _done(
        self,
        leg: Leg,
        attempt_no: int,
        result: OpsRecoveryResult,
        error_class: str | None = None,
    ) -> OpsRecoveryItem:
        logger.info(
            "leg %s attempt %s result %s",
            leg.leg_id,
            attempt_no,
            result.value,
        )
        return OpsRecoveryItem(leg_id=leg.leg_id, result=result, error_class=error_class)


def _ready_at(leg: Leg) -> int:
    last = leg.attempts[-1]
    conclusive = last.conclusive_after_ms
    if conclusive is None:
        return last.not_before_lookup_ms
    return max(conclusive, last.not_before_lookup_ms)


def _orders_in_scope(
    orders: list[object], spec: CancelAllSpec
) -> list[ExchangeOrder] | None:
    scoped: list[ExchangeOrder] = []
    for item in orders:
        if not isinstance(item, ExchangeOrder):
            return None
        if spec.instrument is None:
            scoped.append(item)
            continue
        if item.instrument_symbol == spec.instrument.canonical_symbol:
            scoped.append(item)
    return scoped
