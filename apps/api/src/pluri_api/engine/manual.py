"""Record a human decision for a NEEDS_REVIEW or UNCLEAR leg.

This service does not check who may call it. The API stage (E5) must enforce
authorization (operators only in the beta) and must pass the verified actor id.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from pluri_api.domain.enums import RequestType
from pluri_api.engine.enums import ActorKind, LegStatus, ManualResolution
from pluri_api.engine.executor import Clock, Sleeper
from pluri_api.engine.machine import IllegalTransition
from pluri_api.engine.models import Leg, ManualResolved
from pluri_api.engine.repository import (
    EngineRepository,
    EventConflict,
    NotFound,
    StorageBusy,
    StorageIntegrityError,
)
from pluri_api.engine.serialization import event_from_payload

logger = logging.getLogger(__name__)

_ELIGIBLE = frozenset({LegStatus.NEEDS_REVIEW, LegStatus.UNCLEAR})
_ORDER_KINDS = frozenset({RequestType.OPEN, RequestType.CLOSE})
_OPERATION_KINDS = frozenset(
    {RequestType.CANCEL, RequestType.CANCEL_ALL, RequestType.SET_LEVERAGE}
)
_ORDER_RESOLUTIONS = frozenset(
    {ManualResolution.FILLED, ManualResolution.CANCELLED, ManualResolution.NOT_PLACED}
)
_OPERATION_RESOLUTIONS = frozenset(
    {ManualResolution.OPERATION_DONE, ManualResolution.NOT_PLACED}
)


@dataclass(frozen=True)
class ManualResolutionConfig:
    commit_retries: int = 6
    backoff_s: tuple[float, ...] = (0.2, 0.5, 1, 2, 4, 8)


class ManualResolutionCode(StrEnum):
    RESOLVED = "RESOLVED"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    INVALID = "INVALID"
    CONFLICT = "CONFLICT"
    WRITE_FAILED = "WRITE_FAILED"


@dataclass(frozen=True)
class ManualResolutionResult:
    leg: Leg
    code: ManualResolutionCode


class ManualResolutionService:
    """Apply one ManualResolved event. Authorization is the caller's job."""

    def __init__(
        self,
        repo: EngineRepository,
        clock: Clock,
        sleeper: Sleeper,
        config: ManualResolutionConfig,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._sleeper = sleeper
        self._config = config

    async def resolve(
        self,
        user_id: str,
        leg_id: UUID,
        resolution: ManualResolution,
        filled_quantity: Decimal,
        exchange_order_id: str | None,
        note: str,
        actor: str,
        actor_kind: ActorKind,
    ) -> ManualResolutionResult:
        """Resolve one owned leg. Another user's leg raises NotFound."""
        leg = await self._repo.get_leg(user_id, leg_id)
        if await self._identical_repeat(
            user_id,
            leg,
            resolution,
            filled_quantity,
            exchange_order_id,
            note,
            actor,
            actor_kind,
        ):
            return self._done(leg, ManualResolutionCode.RESOLVED, actor_kind)
        if leg.status not in _ELIGIBLE:
            return self._done(leg, ManualResolutionCode.NOT_ELIGIBLE, actor_kind)
        record, _action = await self._repo.get_action(user_id, leg.request_id)
        if not _resolution_allowed(record.kind, resolution):
            return self._done(leg, ManualResolutionCode.INVALID, actor_kind)
        event = ManualResolved(
            sequence=leg.last_sequence + 1,
            resolution=resolution,
            filled_quantity=filled_quantity,
            exchange_order_id=exchange_order_id,
            note=note,
            actor=actor,
            actor_kind=actor_kind,
        )
        stored, code = await self._commit(user_id, leg, event)
        return self._done(stored, code, actor_kind)

    async def _identical_repeat(
        self,
        user_id: str,
        leg: Leg,
        resolution: ManualResolution,
        filled_quantity: Decimal,
        exchange_order_id: str | None,
        note: str,
        actor: str,
        actor_kind: ActorKind,
    ) -> bool:
        events = await self._repo.list_events(user_id, leg.leg_id)
        if not events or events[-1].event_type != "ManualResolved":
            return False
        last = event_from_payload(events[-1].payload)
        if not isinstance(last, ManualResolved):
            return False
        return (
            last.resolution is resolution
            and last.filled_quantity == filled_quantity
            and last.exchange_order_id == exchange_order_id
            and last.note == note
            and last.actor == actor
            and last.actor_kind is actor_kind
        )

    async def _commit(
        self, user_id: str, leg: Leg, event: ManualResolved
    ) -> tuple[Leg, ManualResolutionCode]:
        async def persist() -> tuple[Leg, ManualResolutionCode]:
            retries = self._config.commit_retries
            attempt = 0
            while True:
                try:
                    stored = await self._repo.apply_event(
                        leg.leg_id, event, self._clock.now_ms()
                    )
                    return stored, ManualResolutionCode.RESOLVED
                except StorageBusy:
                    if attempt >= retries:
                        logger.info(
                            "leg %s error %s", leg.leg_id, StorageBusy.__name__
                        )
                        return leg, ManualResolutionCode.WRITE_FAILED
                    await self._sleeper.sleep(self._backoff(attempt))
                    attempt += 1
                except EventConflict as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return await self._current(user_id, leg), ManualResolutionCode.CONFLICT
                except IllegalTransition as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    current = await self._current(user_id, leg)
                    if (
                        current.last_sequence != leg.last_sequence
                        or current.status is not leg.status
                    ):
                        return current, ManualResolutionCode.CONFLICT
                    return leg, ManualResolutionCode.INVALID
                except StorageIntegrityError as exc:
                    logger.info("leg %s error %s", leg.leg_id, type(exc).__name__)
                    return leg, ManualResolutionCode.WRITE_FAILED

        return await asyncio.shield(persist())

    async def _current(self, user_id: str, fallback: Leg) -> Leg:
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
        self, leg: Leg, code: ManualResolutionCode, actor_kind: ActorKind
    ) -> ManualResolutionResult:
        logger.info("leg %s result %s actor_kind %s", leg.leg_id, code.value, actor_kind.value)
        return ManualResolutionResult(leg, code)


def _resolution_allowed(kind: RequestType, resolution: ManualResolution) -> bool:
    if kind in _ORDER_KINDS:
        return resolution in _ORDER_RESOLUTIONS
    if kind in _OPERATION_KINDS:
        return resolution in _OPERATION_RESOLUTIONS
    return False
