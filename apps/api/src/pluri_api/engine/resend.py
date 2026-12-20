"""Explicit re-send of a failed leg. Never sends except through the executor.

This service does not check who may call it. The API stage (E5) must enforce
authorization and must pass the verified user id.

An empty lookup is not proof that an old attempt was never placed. It only
lets re-send continue for an attempt the engine already concluded: REJECTED
means the exchange said no, NOT_SENT means the send was proven never to have
left, and NOT_PLACED means recovery already recorded two empty lookups.

The PreflightChecker must use fresh instrument data. A stale or cached rule
set must not be used. Reason codes are short fixed strings.

If the claim does not start after ResendRequested is committed
(RESENT_NOT_STARTED), the leg stays PENDING and resend() refuses it
(NOT_RESENDABLE). It must NOT be sent later by a plain execute without
repeating the lookups of all previous attempts and the fresh preflight.
E5/scheduler must provide a retry path that does both, or an operator must
review. Not built yet.

Only OPEN actions may be re-sent. A failed CLOSE is never re-sent. The user
sends a new close action with a fresh position snapshot. ResendService keeps
refusing CLOSE with KIND_NOT_SUPPORTED.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pluri_api.domain.enums import RequestType
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.domain.models import ExchangeOrder, Instrument
from pluri_api.engine.enums import AttemptState, LegStatus
from pluri_api.engine.executor import (
    Clock,
    Executor,
    LegSessionProvider,
    ResultCode,
    Sleeper,
)
from pluri_api.engine.machine import RESENDABLE_STATUSES, IllegalTransition
from pluri_api.engine.models import Leg, LookupFound, ResendRequested
from pluri_api.engine.pause import PauseDecision, PauseGate
from pluri_api.engine.recovery import FoundLookupKind, classify_found_order
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.engine.specs import PLACEHOLDER_CLIENT_ORDER_ID, OrderSpec
from pluri_api.exchanges.session import AdapterSession

logger = logging.getLogger(__name__)

_LIVE_ATTEMPTS = frozenset({AttemptState.SENDING, AttemptState.UNCLEAR})
_IN_PROGRESS_AFTER_RESEND = frozenset(
    {
        LegStatus.PENDING,
        LegStatus.SENDING,
        LegStatus.UNCLEAR,
        LegStatus.OPEN,
        LegStatus.PARTIALLY_FILLED,
        LegStatus.FILLED,
        LegStatus.REJECTED,
        LegStatus.NOT_PLACED,
        LegStatus.CANCELLED,
        LegStatus.FAILED_NOT_SENT,
        LegStatus.NEEDS_REVIEW,
    }
)


class LookupAdapter(Protocol):
    async def get_order_by_client_id(
        self,
        session: AdapterSession,
        instrument: Instrument,
        client_order_id: str,
    ) -> ExchangeOrder | None:
        """Look up one order by client id. This protocol cannot send."""


class PreflightChecker(Protocol):
    async def check(self, spec: OrderSpec, session: AdapterSession) -> PreflightResult:
        """Check the stored spec against fresh instrument data."""


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    reason_code: str


@dataclass(frozen=True)
class ResendConfig:
    max_attempts: int = 3
    lookup_timeout_s: float = 20
    commit_retries: int = 6
    backoff_s: tuple[float, ...] = (0.2, 0.5, 1, 2, 4, 8)
    pause_check_timeout_s: float = 2.0


class ResendCode(StrEnum):
    NOT_RESENDABLE = "NOT_RESENDABLE"
    TOO_MANY_ATTEMPTS = "TOO_MANY_ATTEMPTS"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    BLOCKED_LOOKUP_FAILED = "BLOCKED_LOOKUP_FAILED"
    BLOCKED_ORDER_FOUND = "BLOCKED_ORDER_FOUND"
    PREFLIGHT_REFUSED = "PREFLIGHT_REFUSED"
    CONFLICT = "CONFLICT"
    ALREADY_IN_PROGRESS = "ALREADY_IN_PROGRESS"
    WRITE_FAILED = "WRITE_FAILED"
    RESENT_SENT = "RESENT_SENT"
    RESENT_REFUSED = "RESENT_REFUSED"
    RESENT_NOT_SENT = "RESENT_NOT_SENT"
    RESENT_UNCLEAR = "RESENT_UNCLEAR"
    RESENT_NOT_STARTED = "RESENT_NOT_STARTED"
    RESENT_OUTCOME_NOT_RECORDED = "RESENT_OUTCOME_NOT_RECORDED"
    RESENT_CLAIMED_BY_OTHER = "RESENT_CLAIMED_BY_OTHER"
    KIND_NOT_SUPPORTED = "KIND_NOT_SUPPORTED"
    PAUSED = "PAUSED"


@dataclass(frozen=True)
class ResendResult:
    leg: Leg
    code: ResendCode
    reason_code: str | None = None


_EXECUTOR_CODES = {
    ResultCode.SENT_RECORDED: ResendCode.RESENT_SENT,
    ResultCode.REFUSED_RECORDED: ResendCode.RESENT_REFUSED,
    ResultCode.NOT_SENT_RECORDED: ResendCode.RESENT_NOT_SENT,
    ResultCode.UNCLEAR_RECORDED: ResendCode.RESENT_UNCLEAR,
    ResultCode.NOT_STARTED_STORAGE: ResendCode.RESENT_NOT_STARTED,
    ResultCode.OUTCOME_NOT_RECORDED: ResendCode.RESENT_OUTCOME_NOT_RECORDED,
    ResultCode.CLAIMED_BY_OTHER: ResendCode.RESENT_CLAIMED_BY_OTHER,
    ResultCode.PROVIDER_UNAVAILABLE: ResendCode.RESENT_NOT_STARTED,
    ResultCode.SKIPPED_NOT_PENDING: ResendCode.ALREADY_IN_PROGRESS,
    ResultCode.INTENT_MISMATCH: ResendCode.WRITE_FAILED,
    ResultCode.UNEXPECTED_ERROR: ResendCode.RESENT_NOT_STARTED,
    ResultCode.KIND_NOT_SUPPORTED: ResendCode.KIND_NOT_SUPPORTED,
    ResultCode.PAUSED: ResendCode.PAUSED,
}


class ResendService:
    """Re-send one failed leg with the original stored spec."""

    def __init__(
        self,
        repo: EngineRepository,
        executor: Executor,
        provider: LegSessionProvider,
        preflight: PreflightChecker,
        clock: Clock,
        sleeper: Sleeper,
        config: ResendConfig,
        *,
        pause_gate: PauseGate,
    ) -> None:
        self._repo = repo
        self._executor = executor
        self._provider = provider
        self._preflight = preflight
        self._clock = clock
        self._sleeper = sleeper
        self._config = config
        self._pause_gate = pause_gate
        if self._config.pause_check_timeout_s <= 0:
            raise ValueError("pause_check_timeout_s must be positive")

    async def resend(self, user_id: str, leg_id: UUID) -> ResendResult:
        """Re-send one owned failed leg. Another user's leg raises NotFound."""
        decision = await self._read_pause(user_id)
        if not decision.allowed:
            leg = await self._repo.get_leg(user_id, leg_id)
            logger.info("result %s", ResendCode.PAUSED.value)
            return ResendResult(leg, ResendCode.PAUSED)
        leg = await self._repo.get_leg(user_id, leg_id)
        kind_block = await self._refuse_unless_open(user_id, leg)
        if kind_block is not None:
            return kind_block
        blocked = self._eligibility(leg)
        if blocked is not None:
            return self._done(leg, blocked)
        if len(leg.attempts) >= self._config.max_attempts:
            return self._done(leg, ResendCode.TOO_MANY_ATTEMPTS)
        spec = await self._repo.get_order_spec(user_id, leg_id)
        try:
            session_cm = self._provider.open(user_id, leg.account_ref, leg.exchange_code)
            adapter, session = await session_cm.__aenter__()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(leg, ResendCode.PROVIDER_UNAVAILABLE)
        try:
            lookup_block = await self._lookup_previous(leg, spec, adapter, session)
            if lookup_block is not None:
                return lookup_block
            preflight_block = await self._preflight_spec(leg, spec, session)
            if preflight_block is not None:
                return preflight_block
        finally:
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception as exc:
                logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
        current = await self._repo.get_leg(user_id, leg_id)
        if current.last_sequence != leg.last_sequence or current.status is not leg.status:
            return self._done(current, ResendCode.CONFLICT)
        requested = ResendRequested(
            sequence=current.last_sequence + 1,
            attempt_no=current.attempts[-1].attempt_no,
            now_ms=self._clock.now_ms(),
        )
        stored, write_code = await self._commit_request(user_id, current, requested)
        if write_code is not None:
            return self._done(stored, write_code)
        return await self._send(user_id, stored, spec)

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

    async def _refuse_unless_open(self, user_id: str, leg: Leg) -> ResendResult | None:
        """Fail closed unless the stored action is OPEN. No lookup, session or write."""
        try:
            record, _action = await self._repo.get_action(user_id, leg.request_id)
        except (NotFound, StorageBusy, StorageIntegrityError) as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(leg, ResendCode.WRITE_FAILED, type(exc).__name__)
        if record.kind is not RequestType.OPEN:
            return self._done(leg, ResendCode.KIND_NOT_SUPPORTED)
        return None

    def _eligibility(self, leg: Leg) -> ResendCode | None:
        if leg.status not in RESENDABLE_STATUSES:
            return ResendCode.NOT_RESENDABLE
        if not leg.attempts:
            return ResendCode.NOT_RESENDABLE
        if leg.attempts[-1].state in _LIVE_ATTEMPTS:
            return ResendCode.NOT_RESENDABLE
        return None

    async def _lookup_previous(
        self,
        leg: Leg,
        spec: OrderSpec,
        adapter: object,
        session: AdapterSession,
    ) -> ResendResult | None:
        lookup = getattr(adapter, "get_order_by_client_id", None)
        if lookup is None:
            return self._done(leg, ResendCode.BLOCKED_LOOKUP_FAILED)
        for attempt in leg.attempts:
            client_order_id = derive_client_order_id(
                leg.request_id, leg.leg_id, attempt.attempt_no
            )
            try:
                found = await asyncio.wait_for(
                    lookup(session, spec.instrument, client_order_id),
                    timeout=self._config.lookup_timeout_s,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                return self._done(leg, ResendCode.BLOCKED_LOOKUP_FAILED)
            if found is None:
                continue
            classified = classify_found_order(leg, found, client_order_id)
            if classified.kind is FoundLookupKind.REJECTED:
                continue
            if classified.kind is FoundLookupKind.PLACED:
                return await self._record_found_order(leg, attempt.attempt_no, classified)
            return self._done(leg, ResendCode.BLOCKED_ORDER_FOUND)
        return None

    async def _record_found_order(
        self, leg: Leg, attempt_no: int, classified
    ) -> ResendResult:
        status = classified.order_status
        filled = classified.filled_quantity
        oid = classified.exchange_order_id
        if status is None or filled is None or oid is None:
            return self._done(leg, ResendCode.BLOCKED_ORDER_FOUND)
        event = LookupFound(
            sequence=leg.last_sequence + 1,
            attempt_no=attempt_no,
            order_status=status,
            filled_quantity=filled,
            exchange_order_id=oid,
        )
        stored, write_code = await self._commit_event(leg, event)
        if write_code is ResendCode.WRITE_FAILED:
            return self._done(leg, ResendCode.WRITE_FAILED)
        current = stored if stored is not None else leg
        return self._done(current, ResendCode.BLOCKED_ORDER_FOUND)

    async def _preflight_spec(
        self, leg: Leg, spec: OrderSpec, session: AdapterSession
    ) -> ResendResult | None:
        try:
            result = await self._preflight.check(spec, session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
            return self._done(leg, ResendCode.PREFLIGHT_REFUSED, "CHECK_FAILED")
        if not result.ok:
            return self._done(leg, ResendCode.PREFLIGHT_REFUSED, result.reason_code)
        return None

    async def _commit_request(
        self, user_id: str, leg: Leg, event: ResendRequested
    ) -> tuple[Leg, ResendCode | None]:
        stored, write_code = await self._commit_event(leg, event)
        if write_code is None and stored is not None:
            return stored, None
        if write_code is ResendCode.WRITE_FAILED:
            return leg, ResendCode.WRITE_FAILED
        current = await self._safe_leg(user_id, leg)
        if current.status in _IN_PROGRESS_AFTER_RESEND and current.status is not leg.status:
            return current, ResendCode.ALREADY_IN_PROGRESS
        if current.last_sequence != leg.last_sequence:
            return current, ResendCode.ALREADY_IN_PROGRESS
        return current, ResendCode.CONFLICT

    async def _commit_event(
        self, leg: Leg, event: ResendRequested | LookupFound
    ) -> tuple[Leg | None, ResendCode | None]:
        async def persist() -> tuple[Leg | None, ResendCode | None]:
            retries = self._config.commit_retries
            attempt = 0
            while True:
                try:
                    stored = await self._repo.apply_event(
                        leg.leg_id, event, self._clock.now_ms()
                    )
                    return stored, None
                except StorageBusy:
                    if attempt >= retries:
                        logger.info("leg %s error %s", leg.leg_id, StorageBusy.__name__)
                        return None, ResendCode.WRITE_FAILED
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except (EventConflict, IllegalTransition) as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return None, ResendCode.CONFLICT
                except StorageIntegrityError as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return None, ResendCode.WRITE_FAILED

        return await asyncio.shield(persist())

    async def _send(self, user_id: str, leg: Leg, spec: OrderSpec) -> ResendResult:
        plan = {leg.leg_id: spec.to_intent(PLACEHOLDER_CLIENT_ORDER_ID)}

        async def send() -> ResendResult:
            report = await self._executor.send_leg(user_id, leg.leg_id, plan)
            code = _EXECUTOR_CODES.get(report.result, ResendCode.RESENT_NOT_STARTED)
            stored = await self._safe_leg(user_id, report.leg)
            return self._done(stored, code)

        return await asyncio.shield(send())

    async def _safe_leg(self, user_id: str, fallback: Leg) -> Leg:
        try:
            return await self._repo.get_leg(user_id, fallback.leg_id)
        except (NotFound, StorageBusy, StorageIntegrityError):
            return fallback

    def _backoff(self, attempt: int) -> float:
        steps = self._config.backoff_s
        if attempt < len(steps):
            return steps[attempt]
        return steps[-1]

    def _done(
        self, leg: Leg, code: ResendCode, reason_code: str | None = None
    ) -> ResendResult:
        logger.info("leg %s result %s", leg.leg_id, code.value)
        return ResendResult(leg, code, reason_code)
