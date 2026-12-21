"""Run the three account-state watchers. One failure does not stop the others."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from pluri_api.watch.agent_watch import AgentCursor, AgentWatcher
from pluri_api.watch.models import PollResult, PollStatus, WatchAccount
from pluri_api.watch.staking_watch import StakingCursor, StakingWatcher
from pluri_api.watch.vault_watch import VaultCursor, VaultWatcher


@dataclass
class StateCursors:
    agent: AgentCursor
    staking: StakingCursor
    vault: VaultCursor


class StateWatcher:
    """Poll agents, staking and vaults for one account."""

    def __init__(
        self,
        agents: AgentWatcher,
        staking: StakingWatcher,
        vaults: VaultWatcher,
    ) -> None:
        self._agents = agents
        self._staking = staking
        self._vaults = vaults

    async def poll_all(
        self,
        account: WatchAccount,
        own_agent_address: str,
        cursors: StateCursors,
    ) -> list[PollResult]:
        results: list[PollResult] = []
        calls = (
            self._agents.poll(account, own_agent_address, cursors.agent),
            self._staking.poll(account, cursors.staking),
            self._vaults.poll(account, cursors.vault),
        )
        for call in calls:
            try:
                results.append(await call)
            except asyncio.CancelledError:
                raise
            except Exception:
                results.append(PollResult(status=PollStatus.READ_FAILED, events_emitted=()))
        return results
