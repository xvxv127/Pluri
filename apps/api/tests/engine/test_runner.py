"""Order runner over the in-memory repository. No network and no database."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from tests.engine.helpers import close_spec, pending_leg, specs_for_action

from pluri_api.domain.enums import RequestType
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.machine import derive_action_status
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.models import Action, PreflightFailed
from pluri_api.engine.repository import StorageBusy
from pluri_api.engine.runner import EXPIRED_UNSENT, ActionRunner

USER = "user-1"
FINGERPRINT = "fp-1"
NOW = 100_000


class _Clock:
    def __init__(self, now: int = NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Executor:
    def __init__(self, repo: InMemoryEngineRepository) -> None:
        self.repo = repo
        self.calls: list[tuple[str, UUID]] = []
        self.fail_first = False
        self.wait: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def execute_stored_action(self, user_id: str, request_id: UUID) -> object:
        self.calls.append((user_id, request_id))
        self.started.set()
        if self.wait is not None:
            await self.wait.wait()
        if self.fail_first and len(self.calls) == 1:
            raise RuntimeError("executor exploded with secret-detail")
        _record, action = await self.repo.get_action(user_id, request_id)
        for leg in action.legs:
            if leg.status is LegStatus.PENDING:
                await self.repo.apply_event(
                    leg.leg_id,
                    PreflightFailed(sequence=leg.last_sequence + 1, reason="test"),
                    NOW,
                )
        return None


class _ListBoom:
    def __init__(self, inner: InMemoryEngineRepository) -> None:
        self.inner = inner

    async def list_pending_open_actions(self, limit: int):
        del limit
        raise StorageBusy("busy")

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


async def _store(
    repo: InMemoryEngineRepository,
    *,
    request_id: UUID | None = None,
    now_ms: int = NOW,
    kind: RequestType = RequestType.OPEN,
    user: str = USER,
) -> UUID:
    used = request_id or uuid4()
    action = Action(
        request_id=used,
        legs=(pending_leg(request_id=used, leg_id=uuid4()),),
    )
    spec = close_spec() if kind is RequestType.CLOSE else None
    await repo.create_action(
        user,
        action,
        kind,
        FINGERPRINT,
        now_ms,
        specs_for_action(action, spec),
    )
    return used


@pytest.mark.asyncio
async def test_fresh_action_is_executed_once() -> None:
    repo = InMemoryEngineRepository()
    request_id = await _store(repo)
    executor = _Executor(repo)
    runner = ActionRunner(repo, executor, _Clock())
    first = await runner.run_once()
    second = await runner.run_once()
    assert first.executed == 1
    assert first.errors == 0
    assert second.executed == 0
    assert executor.calls == [(USER, request_id)]


@pytest.mark.asyncio
async def test_old_action_is_expired_unsent() -> None:
    repo = InMemoryEngineRepository()
    request_id = await _store(repo, now_ms=NOW - 60_001)
    executor = _Executor(repo)
    runner = ActionRunner(repo, executor, _Clock())
    counts = await runner.run_once()
    assert counts.expired == 1
    assert counts.executed == 0
    assert executor.calls == []
    _record, action = await repo.get_action(USER, request_id)
    assert action.legs[0].status is LegStatus.SKIPPED_INVALID
    events = await repo.list_events(USER, action.legs[0].leg_id)
    assert events[0].payload["reason"] == EXPIRED_UNSENT
    assert derive_action_status(action).value != "PENDING"


@pytest.mark.asyncio
async def test_mixed_ages_in_one_run() -> None:
    repo = InMemoryEngineRepository()
    old_id = await _store(repo, now_ms=NOW - 60_001)
    fresh_id = await _store(repo, now_ms=NOW)
    executor = _Executor(repo)
    counts = await ActionRunner(repo, executor, _Clock()).run_once()
    assert counts.expired == 1
    assert counts.executed == 1
    assert executor.calls == [(USER, fresh_id)]
    _record, old = await repo.get_action(USER, old_id)
    assert old.legs[0].status is LegStatus.SKIPPED_INVALID


@pytest.mark.asyncio
async def test_max_per_run_is_respected() -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, now_ms=NOW)
    await _store(repo, now_ms=NOW + 1)
    await _store(repo, now_ms=NOW + 2)
    executor = _Executor(repo)
    counts = await ActionRunner(repo, executor, _Clock(), max_per_run=2).run_once()
    assert counts.executed == 2
    assert len(executor.calls) == 2


@pytest.mark.asyncio
async def test_executor_error_does_not_stop_the_next_action() -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, now_ms=NOW)
    await _store(repo, now_ms=NOW + 1)
    executor = _Executor(repo)
    executor.fail_first = True
    counts = await ActionRunner(repo, executor, _Clock()).run_once()
    assert counts.errors == 1
    assert counts.executed == 1
    assert "secret-detail" not in repr(counts)
    assert "exploded" not in str(counts)


@pytest.mark.asyncio
async def test_cancelled_error_propagates() -> None:
    repo = InMemoryEngineRepository()
    await _store(repo)

    class _Cancel:
        async def execute_stored_action(self, user_id: str, request_id: UUID) -> object:
            del user_id, request_id
            raise asyncio.CancelledError()

    runner = ActionRunner(repo, _Cancel(), _Clock())
    with pytest.raises(asyncio.CancelledError):
        await runner.run_once()


@pytest.mark.asyncio
async def test_concurrent_runs_execute_each_action_once() -> None:
    repo = InMemoryEngineRepository()
    request_id = await _store(repo)
    executor = _Executor(repo)
    executor.wait = asyncio.Event()
    runner = ActionRunner(repo, executor, _Clock())
    first = asyncio.create_task(runner.run_once())
    await executor.started.wait()
    second = asyncio.create_task(runner.run_once())
    await asyncio.sleep(0)
    executor.wait.set()
    counts_a, counts_b = await asyncio.gather(first, second)
    assert executor.calls == [(USER, request_id)]
    assert counts_a.executed + counts_b.executed == 1
    assert counts_a.skipped + counts_b.skipped == 1


@pytest.mark.asyncio
async def test_listing_error_counts_one_error() -> None:
    repo = InMemoryEngineRepository()
    await _store(repo)
    executor = _Executor(repo)
    counts = await ActionRunner(_ListBoom(repo), executor, _Clock()).run_once()  # type: ignore[arg-type]
    assert counts.errors == 1
    assert counts.executed == 0
    assert executor.calls == []


@pytest.mark.asyncio
async def test_non_open_actions_are_not_executed() -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind=RequestType.CLOSE)
    executor = _Executor(repo)
    counts = await ActionRunner(repo, executor, _Clock()).run_once()
    assert counts.executed == 0
    assert executor.calls == []
    assert await repo.list_pending_open_actions(10) == []
