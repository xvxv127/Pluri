"""Fill tracking for resting OPEN and PARTIALLY_FILLED orders. Never sends."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.domain.errors import RateLimited
from pluri_api.domain.models import ExchangeOrder, Instrument
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import Clock, Sleeper
from pluri_api.engine.machine import IllegalTransition
from pluri_api.engine.models import CancelConfirmed, EngineEvent, FillUpdate, Leg
from pluri_api.engine.records import TrackedLeg
from pluri_api.engine.recovery import (
    FoundLookupKind,
    LookupAdapter,
    LookupSessionProvider,
    classify_found_order,
)
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrackingConfig:
    max_legs_per_run: int = 20
    min_interval_s: float = 60
    lookup_timeout_s: float = 20
    commit_retries: int = 6
    backoff_s: tuple[float, ...] = (0.2, 0.5, 1, 2, 4, 8)
    unmapped_cooldown_s: int = 300
    stale_after_s: int = 86_400


class TrackingResult(StrEnum):
    FILL_RECORDED = "FILL_RECORDED"
    CANCEL_RECORDED = "CANCEL_RECORDED"
    UNCHANGED = "UNCHANGED"
    NOT_FOUND_NO_ACTION = "NOT_FOUND_NO_ACTION"
    LOOKUP_FAILED = "LOOKUP_FAILED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    CONFLICT = "CONFLICT"
    FOUND_UNMAPPED = "FOUND_UNMAPPED"
    WRITE_FAILED = "WRITE_FAILED"
    NEEDS_REVIEW_RECORDED = "NEEDS_REVIEW_RECORDED"
    DEFERRED_RATE_LIMIT = "DEFERRED_RATE_LIMIT"
    DEFERRED_LIMIT = "DEFERRED_LIMIT"
    SKIPPED_INTERVAL = "SKIPPED_INTERVAL"
    COOLDOWN = "COOLDOWN"
    SKIPPED_NO_SPEC = "SKIPPED_NO_SPEC"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
    KIND_NOT_SUPPORTED = "KIND_NOT_SUPPORTED"


@dataclass(frozen=True)
class TrackingItem:
    leg_id: UUID
    result: TrackingResult
    error_class: str | None = None


@dataclass(frozen=True)
class TrackingReport:
    legs: tuple[TrackingItem, ...]
    stale: tuple[UUID, ...] = ()


class _WriteOutcome:
    def __init__(
        self,
        leg: Leg | None,
        result: TrackingResult | None,
        error_class: str | None = None,
    ) -> None:
        self.leg = leg
        self.result = result
        self.error_class = error_class


class FillTracker:
    """Poll resting orders by client id and record fills. Never places or cancels.

    OPEN and CLOSE resting orders are tracked the same way. Other kinds stay
    KIND_NOT_SUPPORTED.
    """

    def __init__(
        self,
        repo: EngineRepository,
        provider: LookupSessionProvider,
        clock: Clock,
        sleeper: Sleeper,
        config: TrackingConfig | None = None,
    ) -> None:
        self._repo = repo
        self._provider = provider
        self._clock = clock
        self._sleeper = sleeper
        self._config = config or TrackingConfig()
        self._last_polled_ms: dict[UUID, int] = {}
        self._first_seen_ms: dict[UUID, int] = {}
        self._cooldown_until_ms: dict[UUID, int] = {}

    async def run_once(self) -> TrackingReport:
        listed = await self._repo.list_open_legs_for_tracking()
        now = self._clock.now_ms()
        open_ids = {item.leg.leg_id for item in listed}
        self._drop_closed(open_ids)
        for item in listed:
            self._first_seen_ms.setdefault(item.leg.leg_id, now)

        kind_cache: dict[tuple[str, UUID], RequestType | BaseException] = {}
        blocked: dict[UUID, TrackingItem] = {}
        open_items: list[TrackedLeg] = []
        for item in listed:
            kind_or_error = await self._cached_kind(item.user_id, item.request_id, kind_cache)
            if isinstance(kind_or_error, BaseException):
                blocked[item.leg.leg_id] = self._done(
                    item.leg,
                    TrackingResult.LOOKUP_FAILED,
                    type(kind_or_error).__name__,
                )
                continue
            if kind_or_error not in {RequestType.OPEN, RequestType.CLOSE}:
                blocked[item.leg.leg_id] = self._done(
                    item.leg, TrackingResult.KIND_NOT_SUPPORTED
                )
                continue
            open_items.append(item)

        cooling: list[TrackedLeg] = []
        skipped: list[TrackedLeg] = []
        eligible: list[TrackedLeg] = []
        min_interval_ms = int(self._config.min_interval_s * 1000)
        for item in open_items:
            until = self._cooldown_until_ms.get(item.leg.leg_id)
            if until is not None and now < until:
                cooling.append(item)
                continue
            last = self._last_polled_ms.get(item.leg.leg_id)
            if last is not None and now - last < min_interval_ms:
                skipped.append(item)
                continue
            eligible.append(item)
        eligible.sort(key=self._fair_order)
        limit = self._config.max_legs_per_run
        selected = eligible[:limit]
        deferred = eligible[limit:]

        reports: dict[UUID, TrackingItem] = dict(blocked)
        for item in cooling:
            reports[item.leg.leg_id] = self._done(item.leg, TrackingResult.COOLDOWN)
        for item in skipped:
            reports[item.leg.leg_id] = self._done(
                item.leg, TrackingResult.SKIPPED_INTERVAL
            )
        for item in deferred:
            reports[item.leg.leg_id] = self._done(item.leg, TrackingResult.DEFERRED_LIMIT)

        rate_limited = False
        for item in selected:
            if rate_limited:
                result = self._done(item.leg, TrackingResult.DEFERRED_RATE_LIMIT)
            else:
                try:
                    result = await self._track_leg(item)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.info("leg %s error %s", item.leg.leg_id, type(exc).__name__)
                    result = self._done(
                        item.leg,
                        TrackingResult.UNEXPECTED_ERROR,
                        type(exc).__name__,
                    )
                if result.error_class == RateLimited.__name__:
                    rate_limited = True
            reports[item.leg.leg_id] = result
            self._remember_result(item.leg.leg_id, result.result)

        ordered_ids = [item.leg.leg_id for item in cooling]
        ordered_ids.extend(item.leg.leg_id for item in skipped)
        ordered_ids.extend(item.leg.leg_id for item in eligible)
        ordered_ids.extend(blocked)
        stale = tuple(
            item.leg.leg_id
            for item in listed
            if now - self._first_seen_ms[item.leg.leg_id]
            >= self._config.stale_after_s * 1000
        )
        return TrackingReport(
            legs=tuple(reports[leg_id] for leg_id in ordered_ids),
            stale=stale,
        )

    def _drop_closed(self, open_ids: set[UUID]) -> None:
        for store in (self._last_polled_ms, self._first_seen_ms, self._cooldown_until_ms):
            for leg_id in [key for key in store if key not in open_ids]:
                del store[leg_id]

    def _fair_order(self, item: TrackedLeg) -> tuple[int, str]:
        tried = self._last_polled_ms.get(item.leg.leg_id, 0)
        return (tried, str(item.leg.leg_id))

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

    def _remember_result(self, leg_id: UUID, result: TrackingResult) -> None:
        if result is TrackingResult.KIND_NOT_SUPPORTED:
            return
        if result is TrackingResult.FOUND_UNMAPPED:
            self._cooldown_until_ms[leg_id] = (
                self._clock.now_ms() + self._config.unmapped_cooldown_s * 1000
            )
            return
        self._cooldown_until_ms.pop(leg_id, None)

    async def _track_leg(self, item: TrackedLeg) -> TrackingItem:
        started = item.leg
        try:
            spec = await self._repo.get_order_spec(item.user_id, started.leg_id)
        except NotFound:
            return self._done(started, TrackingResult.SKIPPED_NO_SPEC)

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
                started, TrackingResult.PROVIDER_UNAVAILABLE, type(exc).__name__
            )

        try:
            if (
                session.account_ref != started.account_ref
                or session.exchange_code != started.exchange_code
            ):
                return self._done(started, TrackingResult.PROVIDER_UNAVAILABLE)
            return await self._lookup_and_apply(
                item, started, spec.instrument, adapter, session
            )
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", started.leg_id, type(exc).__name__)

    async def _lookup_and_apply(
        self,
        item: TrackedLeg,
        started: Leg,
        instrument: Instrument,
        adapter: LookupAdapter,
        session: AdapterSession,
    ) -> TrackingItem:
        last = started.attempts[-1]
        found = await self._lookup(
            started, adapter, session, instrument, last.client_order_id
        )
        if isinstance(found, TrackingItem):
            return found
        if found is None:
            return self._done(started, TrackingResult.NOT_FOUND_NO_ACTION)

        current = await self._reread(item.user_id, started)
        if isinstance(current, TrackingItem):
            return current
        return await self._apply_found(item.user_id, current, found)

    async def _lookup(
        self,
        leg: Leg,
        adapter: LookupAdapter,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None | TrackingItem:
        self._last_polled_ms[leg.leg_id] = self._clock.now_ms()
        try:
            return await asyncio.wait_for(
                adapter.get_order_by_client_id(session, instrument, client_order_id),
                timeout=self._config.lookup_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(leg, TrackingResult.LOOKUP_FAILED, type(exc).__name__)

    async def _reread(self, user_id: str, started: Leg) -> Leg | TrackingItem:
        current = await self._repo.get_leg(user_id, started.leg_id)
        if (
            current.last_sequence != started.last_sequence
            or current.status != started.status
        ):
            return self._done(current, TrackingResult.CONFLICT)
        return current

    async def _apply_found(
        self, user_id: str, leg: Leg, order: ExchangeOrder
    ) -> TrackingItem:
        last = leg.attempts[-1]
        classified = classify_found_order(leg, order, last.client_order_id)
        events = _events_for(leg, classified)
        if events is None:
            return self._done(leg, TrackingResult.FOUND_UNMAPPED)
        if not events:
            return self._done(leg, TrackingResult.UNCHANGED)

        stored = leg
        for event in events:
            written = await self._commit(user_id, stored, event)
            if written.result is not None:
                return self._done(leg, written.result, written.error_class)
            if written.leg is None:
                return self._done(leg, TrackingResult.WRITE_FAILED)
            stored = written.leg
            if stored.status is LegStatus.NEEDS_REVIEW:
                return self._done(leg, TrackingResult.NEEDS_REVIEW_RECORDED)
        if stored.status is LegStatus.CANCELLED:
            return self._done(leg, TrackingResult.CANCEL_RECORDED)
        return self._done(leg, TrackingResult.FILL_RECORDED)

    async def _commit(
        self, user_id: str, leg: Leg, event: EngineEvent
    ) -> _WriteOutcome:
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
                            None, TrackingResult.WRITE_FAILED, StorageBusy.__name__
                        )
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except EventConflict as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, TrackingResult.CONFLICT, type(exc).__name__
                    )
                except IllegalTransition as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    current = await self._repo.get_leg(user_id, leg.leg_id)
                    if (
                        current.last_sequence == leg.last_sequence
                        and current.status == leg.status
                    ):
                        return _WriteOutcome(
                            None, TrackingResult.FOUND_UNMAPPED, type(exc).__name__
                        )
                    return _WriteOutcome(
                        None, TrackingResult.CONFLICT, type(exc).__name__
                    )
                except StorageIntegrityError as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, TrackingResult.WRITE_FAILED, type(exc).__name__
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
        result: TrackingResult,
        error_class: str | None = None,
    ) -> TrackingItem:
        logger.info("leg %s result %s", leg.leg_id, result.value)
        return TrackingItem(leg_id=leg.leg_id, result=result, error_class=error_class)


def _events_for(leg: Leg, found) -> list[EngineEvent] | None:
    if found.kind is not FoundLookupKind.PLACED:
        return None
    status = found.order_status
    filled = found.filled_quantity
    oid = found.exchange_order_id
    if status is None or filled is None or oid is None:
        return None
    if filled < leg.filled_quantity or filled > leg.quantity:
        return [_fill_event(leg, _status_for_fill(filled, leg.quantity), filled, oid)]
    if status is OrderStatus.CANCELLED:
        events: list[EngineEvent] = []
        next_sequence = leg.last_sequence + 1
        if filled > leg.filled_quantity:
            if filled == leg.quantity:
                return [_fill_event(leg, OrderStatus.FILLED, filled, oid)]
            events.append(
                _fill_event(leg, OrderStatus.PARTIALLY_FILLED, filled, oid)
            )
            next_sequence += 1
        events.append(
            CancelConfirmed(
                sequence=next_sequence,
                attempt_no=leg.attempts[-1].attempt_no,
            )
        )
        return events
    if status is OrderStatus.FILLED:
        return [_fill_event(leg, OrderStatus.FILLED, filled, oid)]
    if filled == leg.filled_quantity and _status_matches_leg(status, leg.status):
        return []
    if status in {OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED}:
        return [_fill_event(leg, status, filled, oid)]
    return None


def _fill_event(
    leg: Leg, status: OrderStatus, filled: Decimal, oid: str
) -> FillUpdate:
    return FillUpdate(
        sequence=leg.last_sequence + 1,
        attempt_no=leg.attempts[-1].attempt_no,
        order_status=status,
        filled_quantity=filled,
        exchange_order_id=oid,
    )


def _status_for_fill(filled: Decimal, quantity: Decimal) -> OrderStatus:
    if filled <= 0:
        return OrderStatus.OPEN
    if filled >= quantity:
        return OrderStatus.FILLED
    return OrderStatus.PARTIALLY_FILLED


def _status_matches_leg(status: OrderStatus, leg_status: LegStatus) -> bool:
    if status is OrderStatus.OPEN:
        return leg_status is LegStatus.OPEN
    if status is OrderStatus.PARTIALLY_FILLED:
        return leg_status is LegStatus.PARTIALLY_FILLED
    return False
