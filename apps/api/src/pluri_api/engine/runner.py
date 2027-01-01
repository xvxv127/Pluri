"""Pick up stored OPEN actions. Does not send, sign, or unwrap."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from pluri_api.engine.freshness import is_fresh_leg
from pluri_api.engine.models import PreflightFailed
from pluri_api.engine.repository import EngineRepository

ClockMs = Callable[[], int]
EXPIRED_UNSENT = "EXPIRED_UNSENT"
_DEFAULT_MAX_AGE_MS = 60_000
_DEFAULT_MAX_PER_RUN = 10


class StoredActionExecutor(Protocol):
    async def execute_stored_action(self, user_id: str, request_id: UUID) -> object: ...


@dataclass(frozen=True)
class RunnerCounts:
    executed: int
    expired: int
    skipped: int
    errors: int


class ActionRunner:
    """One process-local pass over pending OPEN actions."""

    def __init__(
        self,
        repo: EngineRepository,
        executor: StoredActionExecutor,
        clock_ms: ClockMs,
        *,
        max_age_ms: int = _DEFAULT_MAX_AGE_MS,
        max_per_run: int = _DEFAULT_MAX_PER_RUN,
    ) -> None:
        self._repo = repo
        self._executor = executor
        self._clock_ms = clock_ms
        self._max_age_ms = max_age_ms
        self._max_per_run = max_per_run
        self._handling: set[tuple[str, UUID]] = set()

    async def run_once(self) -> RunnerCounts:
        executed = 0
        expired = 0
        skipped = 0
        errors = 0
        try:
            pending = await self._repo.list_pending_open_actions(self._max_per_run)
        except asyncio.CancelledError:
            raise
        except Exception:
            return RunnerCounts(executed=0, expired=0, skipped=0, errors=1)

        for ref in pending:
            key = (ref.user_id, ref.request_id)
            if key in self._handling:
                skipped += 1
                continue
            self._handling.add(key)
            try:
                now_ms = self._clock_ms()
                if now_ms - ref.created_ms > self._max_age_ms:
                    await self._expire(ref.user_id, ref.request_id, now_ms)
                    expired += 1
                else:
                    await self._executor.execute_stored_action(
                        ref.user_id, ref.request_id
                    )
                    executed += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                errors += 1
            finally:
                self._handling.discard(key)
        return RunnerCounts(
            executed=executed, expired=expired, skipped=skipped, errors=errors
        )

    async def _expire(self, user_id: str, request_id: UUID, now_ms: int) -> None:
        _record, action = await self._repo.get_action(user_id, request_id)
        for leg in action.legs:
            if not is_fresh_leg(leg):
                continue
            await self._repo.apply_event(
                leg.leg_id,
                PreflightFailed(
                    sequence=leg.last_sequence + 1, reason=EXPIRED_UNSENT
                ),
                now_ms,
            )
