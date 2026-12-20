"""Shared pause-store contract. Memory always. Postgres in CI."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from pluri_api.pause_errors import PauseInvalidInput, PauseStateUnknown
from pluri_api.pause_store import PauseStore

NOW = 2_000
USER = "user-1"
OTHER = "user-2"


async def run_pause_store_contract(
    store: PauseStore,
    drop_global: Callable[[], Awaitable[None] | None],
) -> None:
    state = await store.get_state(USER)
    assert state.global_paused is False
    assert state.user_paused is False
    assert state.global_reason == "INITIAL"

    await store.set_global(True, "OPERATOR_PAUSE", "OPERATOR", "op-1", NOW)
    paused = await store.get_state(USER)
    assert paused.global_paused is True
    assert paused.global_reason == "OPERATOR_PAUSE"
    await store.set_global(False, "OPERATOR_RESUME", "OPERATOR", "op-1", NOW + 1)
    resumed = await store.get_state(USER)
    assert resumed.global_paused is False

    await store.set_user(USER, True, "USER_PAUSE", "USER", USER, NOW + 2)
    user_paused = await store.get_state(USER)
    other = await store.get_state(OTHER)
    assert user_paused.user_paused is True
    assert user_paused.user_reason == "USER_PAUSE"
    assert other.user_paused is False
    await store.set_user(USER, False, "USER_RESUME", "USER", USER, NOW + 3)
    assert (await store.get_state(USER)).user_paused is False

    events = await store.list_events()
    actors = {(item.scope, item.paused, item.reason_code, item.actor_kind) for item in events}
    assert ("GLOBAL", True, "OPERATOR_PAUSE", "OPERATOR") in actors
    assert ("USER", True, "USER_PAUSE", "USER") in actors

    with pytest.raises(PauseInvalidInput):
        await store.set_global(True, "free text", "OPERATOR", "op-1", NOW + 4)
    with pytest.raises(PauseInvalidInput):
        await store.set_user(USER, True, "bad-reason", "USER", USER, NOW + 5)

    maybe = drop_global()
    if maybe is not None:
        await maybe
    with pytest.raises(PauseStateUnknown):
        await store.get_state(USER)
