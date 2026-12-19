"""Lookup-only recovery for stuck SENDING and UNCLEAR legs. Never sends."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pluri_api.domain.enums import OrderStatus, RequestType
from pluri_api.domain.errors import RateLimited
from pluri_api.domain.models import ExchangeOrder, Instrument
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import Clock, Sleeper
from pluri_api.engine.machine import IllegalTransition
from pluri_api.engine.models import (
    PLACED_ORDER_STATUSES,
    AdapterPlaced,
    AdapterRejected,
    AdapterUnclear,
    EngineEvent,
    Leg,
    LookupFound,
    LookupNotFound,
    LookupRejected,
    fill_matches_status,
)
from pluri_api.engine.records import OpenAttempt
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)

# VERIFY: must be >= the executor send_timeout so a healthy executor is never raced.
_DEFAULT_GRACE_MS = 30_000
# VERIFY: Hyperliquid lookup weight is 22 (userAbstraction 20 + orderStatus 2).
_DEFAULT_MAX_LEGS_PER_RUN = 20
_REJECTED_ON_LOOKUP = "RejectedOnLookup"


class LookupAdapter(Protocol):
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by client id. This protocol cannot send or cancel."""


class LookupSessionProvider(Protocol):
    def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AbstractAsyncContextManager[tuple[LookupAdapter, AdapterSession]]:
        """Yield one lookup adapter and session. Decrypt credentials only inside open()."""


@dataclass(frozen=True)
class RecoveryConfig:
    lookup_timeout_s: float = 20
    commit_retries: int = 6
    backoff_s: tuple[float, ...] = (0.2, 0.5, 1, 2, 4, 8)
    # VERIFY: must be >= the executor send_timeout so a healthy executor is never raced.
    grace_ms: int = _DEFAULT_GRACE_MS
    max_concurrency: int = 8
    confirm_delay_s: float = 5
    confirm_lookups: int = 2
    # VERIFY: Hyperliquid lookup weight is 22 (userAbstraction 20 + orderStatus 2).
    max_legs_per_run: int = _DEFAULT_MAX_LEGS_PER_RUN
    unmapped_cooldown_ms: int = 300_000


class RecoveryResult(StrEnum):
    RESOLVED_FOUND = "RESOLVED_FOUND"
    RESOLVED_REFUSED = "RESOLVED_REFUSED"
    RESOLVED_NOT_PLACED = "RESOLVED_NOT_PLACED"
    TOO_EARLY = "TOO_EARLY"
    STILL_UNCLEAR = "STILL_UNCLEAR"
    LOOKUP_FAILED = "LOOKUP_FAILED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    CONFLICT = "CONFLICT"
    FOUND_UNMAPPED = "FOUND_UNMAPPED"
    SKIPPED_NO_SPEC = "SKIPPED_NO_SPEC"
    WRITE_FAILED = "WRITE_FAILED"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
    DEFERRED_LIMIT = "DEFERRED_LIMIT"
    DEFERRED_RATE_LIMIT = "DEFERRED_RATE_LIMIT"
    COOLDOWN = "COOLDOWN"
    NEEDS_REVIEW_RECORDED = "NEEDS_REVIEW_RECORDED"
    KIND_NOT_SUPPORTED = "KIND_NOT_SUPPORTED"


@dataclass(frozen=True)
class RecoveryItem:
    leg_id: UUID
    result: RecoveryResult
    error_class: str | None = None


@dataclass(frozen=True)
class RecoveryReport:
    legs: tuple[RecoveryItem, ...]


class _WriteOutcome:
    def __init__(
        self,
        leg: Leg | None,
        result: RecoveryResult | None,
        error_class: str | None = None,
    ) -> None:
        self.leg = leg
        self.result = result
        self.error_class = error_class


class RecoveryJob:
    """Resolve stuck attempts by client-order-id lookup. Never edits a leg except
    through apply_event and the machine. Never imports or calls place_order.
    OPEN and CLOSE attempts are recovered the same way. Other kinds stay
    KIND_NOT_SUPPORTED.
    """

    def __init__(
        self,
        repo: EngineRepository,
        provider: LookupSessionProvider,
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

    async def run_once(self) -> RecoveryReport:
        listed = await self._repo.list_open_attempts_for_recovery()
        now = self._clock.now_ms()
        open_ids = {item.leg.leg_id for item in listed}
        self._drop_closed(open_ids)
        kind_cache: dict[tuple[str, UUID], RequestType | BaseException] = {}
        blocked: dict[UUID, RecoveryItem] = {}
        open_items: list[OpenAttempt] = []
        for item in listed:
            kind_or_error = await self._cached_kind(item.user_id, item.request_id, kind_cache)
            if isinstance(kind_or_error, BaseException):
                blocked[item.leg.leg_id] = self._done(
                    item.leg,
                    item.leg.attempts[-1].attempt_no,
                    RecoveryResult.LOOKUP_FAILED,
                    type(kind_or_error).__name__,
                )
                continue
            if kind_or_error not in {RequestType.OPEN, RequestType.CLOSE}:
                blocked[item.leg.leg_id] = self._done(
                    item.leg,
                    item.leg.attempts[-1].attempt_no,
                    RecoveryResult.KIND_NOT_SUPPORTED,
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
        reports: dict[UUID, RecoveryItem] = dict(blocked)
        reports.update(
            {
                item.leg.leg_id: RecoveryItem(
                    leg_id=item.leg.leg_id, result=RecoveryResult.COOLDOWN
                )
                for item in cooling
            }
        )
        reports.update(
            {
                item.leg.leg_id: RecoveryItem(
                    leg_id=item.leg.leg_id, result=RecoveryResult.DEFERRED_LIMIT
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
                    logger.info(
                        "leg %s error %s", item.leg.leg_id, type(exc).__name__
                    )
                    result = RecoveryItem(
                        leg_id=item.leg.leg_id,
                        result=RecoveryResult.UNEXPECTED_ERROR,
                        error_class=type(exc).__name__,
                    )
                reports[item.leg.leg_id] = result
                self._remember_result(item.leg.leg_id, result.result)

        if selected:
            await asyncio.gather(*(run_one(item) for item in selected))

        ordered_ids = [item.leg.leg_id for item in cooling]
        ordered_ids.extend(item.leg.leg_id for item in eligible)
        ordered_ids.extend(blocked)
        return RecoveryReport(legs=tuple(reports[leg_id] for leg_id in ordered_ids))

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

    def _remember_result(self, leg_id: UUID, result: RecoveryResult) -> None:
        if result is RecoveryResult.KIND_NOT_SUPPORTED:
            return
        if result is RecoveryResult.FOUND_UNMAPPED:
            self._cooldown_until_ms[leg_id] = (
                self._clock.now_ms() + self._config.unmapped_cooldown_ms
            )
            return
        self._cooldown_until_ms.pop(leg_id, None)

    async def run_loop(self, interval_s: float, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("recovery error %s", type(exc).__name__)
            if stop_event.is_set():
                break
            await self._sleeper.sleep(interval_s)

    async def _recover_leg(
        self, item: OpenAttempt, rate_limited: asyncio.Event
    ) -> RecoveryItem:
        started = item.leg
        last = started.attempts[-1]
        now = self._clock.now_ms()
        if (
            started.status is LegStatus.SENDING
            and now < last.not_before_lookup_ms + self._config.grace_ms
        ):
            return self._done(started, last.attempt_no, RecoveryResult.TOO_EARLY)

        try:
            spec = await self._repo.get_order_spec(item.user_id, started.leg_id)
        except NotFound:
            return self._done(started, last.attempt_no, RecoveryResult.SKIPPED_NO_SPEC)

        if rate_limited.is_set():
            return self._done(
                started, last.attempt_no, RecoveryResult.DEFERRED_RATE_LIMIT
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
                RecoveryResult.PROVIDER_UNAVAILABLE,
                type(exc).__name__,
            )

        try:
            if (
                session.account_ref != started.account_ref
                or session.exchange_code != started.exchange_code
            ):
                return self._done(
                    started, last.attempt_no, RecoveryResult.PROVIDER_UNAVAILABLE
                )
            return await self._lookup_and_apply(
                item, started, spec.instrument, adapter, session, rate_limited
            )
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", started.leg_id, type(exc).__name__)

    async def _lookup_and_apply(
        self,
        item: OpenAttempt,
        started: Leg,
        instrument: Instrument,
        adapter: LookupAdapter,
        session: AdapterSession,
        rate_limited: asyncio.Event,
    ) -> RecoveryItem:
        last = started.attempts[-1]
        found = await self._lookup(
            started, last.attempt_no, adapter, session, instrument, last.client_order_id
        )
        if isinstance(found, RecoveryItem):
            if found.error_class == RateLimited.__name__:
                rate_limited.set()
            return found

        if found is not None:
            current = await self._reread(item.user_id, started)
            if isinstance(current, RecoveryItem):
                return current
            return await self._apply_found(current, found)

        current_now = self._clock.now_ms()
        if started.status is LegStatus.UNCLEAR and current_now < _unclear_ready_at(started):
            current = await self._reread(item.user_id, started)
            if isinstance(current, RecoveryItem):
                return current
            return self._done(current, last.attempt_no, RecoveryResult.STILL_UNCLEAR)

        confirmed = await self._confirm_absent(
            item, started, instrument, adapter, session, rate_limited
        )
        if isinstance(confirmed, RecoveryItem):
            return confirmed
        if confirmed is not None:
            current = await self._reread(item.user_id, started)
            if isinstance(current, RecoveryItem):
                return current
            return await self._apply_found(current, confirmed)

        current = await self._reread(item.user_id, started)
        if isinstance(current, RecoveryItem):
            return current
        return await self._apply_not_found(current)

    async def _confirm_absent(
        self,
        item: OpenAttempt,
        started: Leg,
        instrument: Instrument,
        adapter: LookupAdapter,
        session: AdapterSession,
        rate_limited: asyncio.Event,
    ) -> ExchangeOrder | None | RecoveryItem:
        last = started.attempts[-1]
        remaining = self._config.confirm_lookups - 1
        while remaining > 0:
            await self._sleeper.sleep(self._config.confirm_delay_s)
            now = self._clock.now_ms()
            if started.status is LegStatus.UNCLEAR and now < _unclear_ready_at(started):
                current = await self._reread(item.user_id, started)
                if isinstance(current, RecoveryItem):
                    return current
                return self._done(current, last.attempt_no, RecoveryResult.STILL_UNCLEAR)
            if rate_limited.is_set():
                return self._done(
                    started, last.attempt_no, RecoveryResult.DEFERRED_RATE_LIMIT
                )
            found = await self._lookup(
                started,
                last.attempt_no,
                adapter,
                session,
                instrument,
                last.client_order_id,
            )
            if isinstance(found, RecoveryItem):
                if found.error_class == RateLimited.__name__:
                    rate_limited.set()
                return found
            if found is not None:
                return found
            remaining -= 1
        return None

    async def _lookup(
        self,
        leg: Leg,
        attempt_no: int,
        adapter: LookupAdapter,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None | RecoveryItem:
        try:
            return await asyncio.wait_for(
                adapter.get_order_by_client_id(session, instrument, client_order_id),
                timeout=self._config.lookup_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(
                leg,
                attempt_no,
                RecoveryResult.LOOKUP_FAILED,
                type(exc).__name__,
            )

    async def _reread(self, user_id: str, started: Leg) -> Leg | RecoveryItem:
        current = await self._repo.get_leg(user_id, started.leg_id)
        if current.last_sequence != started.last_sequence:
            return self._done(
                current, started.attempts[-1].attempt_no, RecoveryResult.CONFLICT
            )
        return current

    async def _apply_found(self, leg: Leg, order: ExchangeOrder) -> RecoveryItem:
        last = leg.attempts[-1]
        mapped = _map_found(leg, order)
        if mapped is None:
            return self._done(leg, last.attempt_no, RecoveryResult.FOUND_UNMAPPED)
        written = await self._commit(leg, mapped)
        if written.result is not None:
            return self._done(
                leg, last.attempt_no, written.result, written.error_class
            )
        stored = written.leg
        if stored is not None and stored.status is LegStatus.NEEDS_REVIEW:
            return self._done(leg, last.attempt_no, RecoveryResult.NEEDS_REVIEW_RECORDED)
        result = (
            RecoveryResult.RESOLVED_REFUSED
            if isinstance(mapped, (LookupRejected, AdapterRejected))
            else RecoveryResult.RESOLVED_FOUND
        )
        return self._done(leg, last.attempt_no, result)

    async def _apply_not_found(self, leg: Leg) -> RecoveryItem:
        last = leg.attempts[-1]
        now = self._clock.now_ms()
        if leg.status is LegStatus.UNCLEAR:
            if now < _unclear_ready_at(leg):
                return self._done(leg, last.attempt_no, RecoveryResult.STILL_UNCLEAR)
            event: EngineEvent = LookupNotFound(
                sequence=leg.last_sequence + 1,
                attempt_no=last.attempt_no,
                now_ms=now,
            )
            written = await self._commit(leg, event)
            if written.result is not None:
                return self._done(
                    leg, last.attempt_no, written.result, written.error_class
                )
            return self._done(leg, last.attempt_no, RecoveryResult.RESOLVED_NOT_PLACED)

        unclear = AdapterUnclear(
            sequence=leg.last_sequence + 1,
            attempt_no=last.attempt_no,
            conclusive_after_ms=last.not_before_lookup_ms,
        )
        first = await self._commit(leg, unclear)
        if first.result is not None or first.leg is None:
            return self._done(
                leg,
                last.attempt_no,
                first.result or RecoveryResult.WRITE_FAILED,
                first.error_class,
            )
        moved = first.leg
        missing = LookupNotFound(
            sequence=moved.last_sequence + 1,
            attempt_no=last.attempt_no,
            now_ms=self._clock.now_ms(),
        )
        second = await self._commit(moved, missing)
        if second.result is not None:
            return self._done(
                moved, last.attempt_no, second.result, second.error_class
            )
        return self._done(moved, last.attempt_no, RecoveryResult.RESOLVED_NOT_PLACED)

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
                            None, RecoveryResult.WRITE_FAILED, StorageBusy.__name__
                        )
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except (EventConflict, IllegalTransition) as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, RecoveryResult.CONFLICT, type(exc).__name__
                    )
                except StorageIntegrityError as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return _WriteOutcome(
                        None, RecoveryResult.WRITE_FAILED, type(exc).__name__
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
        result: RecoveryResult,
        error_class: str | None = None,
    ) -> RecoveryItem:
        logger.info(
            "leg %s attempt %s result %s",
            leg.leg_id,
            attempt_no,
            result.value,
        )
        return RecoveryItem(leg_id=leg.leg_id, result=result, error_class=error_class)


def _unclear_ready_at(leg: Leg) -> int:
    last = leg.attempts[-1]
    conclusive = last.conclusive_after_ms
    if conclusive is None:
        return last.not_before_lookup_ms
    return max(conclusive, last.not_before_lookup_ms)


def _client_id_matches(order: ExchangeOrder, client_order_id: str) -> bool:
    return order.client_order_id is None or order.client_order_id == client_order_id


class FoundLookupKind(StrEnum):
    """How a looked-up order agrees with one attempt. Shared with re-send."""

    REJECTED = "REJECTED"
    PLACED = "PLACED"
    UNMAPPED = "UNMAPPED"


@dataclass(frozen=True)
class FoundLookup:
    kind: FoundLookupKind
    order_status: OrderStatus | None = None
    filled_quantity: Decimal | None = None
    exchange_order_id: str | None = None


def classify_found_order(leg: Leg, order: ExchangeOrder, client_order_id: str) -> FoundLookup:
    """Classify a found order for one client id. None of these results is a send."""
    if not _client_id_matches(order, client_order_id):
        return FoundLookup(FoundLookupKind.UNMAPPED)
    status = order.status
    filled = order.filled_quantity
    if status is OrderStatus.REJECTED and filled == 0:
        return FoundLookup(FoundLookupKind.REJECTED)
    if status is OrderStatus.EXPIRED:
        status = OrderStatus.CANCELLED
    oid = order.exchange_order_id
    overfill = filled > leg.quantity and status in PLACED_ORDER_STATUSES
    consistent = fill_matches_status(status, filled, leg.quantity)
    if status in PLACED_ORDER_STATUSES and oid is not None and (consistent or overfill):
        return FoundLookup(FoundLookupKind.PLACED, status, filled, oid)
    return FoundLookup(FoundLookupKind.UNMAPPED)


def _map_found(leg: Leg, order: ExchangeOrder) -> EngineEvent | None:
    last = leg.attempts[-1]
    found = classify_found_order(leg, order, last.client_order_id)
    if found.kind is FoundLookupKind.REJECTED:
        if leg.status is LegStatus.UNCLEAR:
            return LookupRejected(
                sequence=leg.last_sequence + 1,
                attempt_no=last.attempt_no,
                reason=_REJECTED_ON_LOOKUP,
            )
        if leg.status is LegStatus.SENDING:
            return AdapterRejected(
                sequence=leg.last_sequence + 1,
                attempt_no=last.attempt_no,
                reason=_REJECTED_ON_LOOKUP,
            )
        return None
    if found.kind is FoundLookupKind.PLACED:
        status = found.order_status
        filled = found.filled_quantity
        oid = found.exchange_order_id
        if status is None or filled is None or oid is None:
            return None
        if leg.status is LegStatus.UNCLEAR:
            return LookupFound(
                sequence=leg.last_sequence + 1,
                attempt_no=last.attempt_no,
                order_status=status,
                filled_quantity=filled,
                exchange_order_id=oid,
            )
        if leg.status is LegStatus.SENDING:
            return AdapterPlaced(
                sequence=leg.last_sequence + 1,
                attempt_no=last.attempt_no,
                order_status=status,
                filled_quantity=filled,
                exchange_order_id=oid,
            )
    return None
