"""Account-state watcher library. Offline fakes only."""

from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest

from pluri_api.domain.errors import ExchangeDown
from pluri_api.exchanges.hyperliquid.info_client import ALLOWED_INFO_TYPES, info_weight
from pluri_api.exchanges.hyperliquid.state_events import parse_staking_summary
from pluri_api.exchanges.hyperliquid.watch_reader import HyperliquidStateReader
from pluri_api.watch.agent_watch import AgentCursor, AgentWatcher
from pluri_api.watch.models import PollStatus, Severity, WatchAccount, WatchEvent, WatchKind
from pluri_api.watch.sinks import InMemoryAlertSink, LoggingAlertSink
from pluri_api.watch.staking_watch import StakingCursor, StakingWatcher
from pluri_api.watch.state_watch import StateCursors, StateWatcher
from pluri_api.watch.vault_watch import VaultCursor, VaultWatcher

_ACCOUNT_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "hyperliquid" / "testnet_account"
)
_LEDGER_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "hyperliquid" / "testnet_ledger"
)
_OWN_AGENT = "0x1111111111111111111111111111111111111111"
_OTHER_AGENT = "0x2222222222222222222222222222222222222222"
_VAULT = "0x3333333333333333333333333333333333330001"
_ACCOUNT = WatchAccount(
    account_ref="acct-state",
    exchange_code="hyperliquid",
    address=_OWN_AGENT,
)
_NOW = 1_797_500_000_000
_SOURCE_FILES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "pluri_api"
    / "exchanges"
    / "hyperliquid"
    / "state_events.py",
    Path(__file__).resolve().parents[1]
    / "src"
    / "pluri_api"
    / "exchanges"
    / "hyperliquid"
    / "watch_reader.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "agent_watch.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "staking_watch.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "vault_watch.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "state_watch.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "state_common.py",
)


def _clock() -> int:
    return _NOW


def _load(folder: Path, name: str) -> object:
    return json.loads((folder / name).read_text(encoding="utf-8"))


def _agent(address: str, valid_until: int = 1_805_283_445_698) -> dict[str, object]:
    return {"name": "watch-agent", "address": address, "validUntil": valid_until}


def _staking(
    delegated: str = "0.0",
    pending: str = "0.0",
    count: object = 0,
) -> dict[str, object]:
    return {
        "delegated": delegated,
        "undelegated": "0.0",
        "totalPendingWithdrawal": pending,
        "nPendingWithdrawals": count,
    }


class _StateReader:
    def __init__(
        self,
        agents: object | None = None,
        staking: object | None = None,
        vaults: object | None = None,
    ) -> None:
        self.agents = [] if agents is None else agents
        self.staking = _staking() if staking is None else staking
        self.vaults = [] if vaults is None else vaults
        self.agent_error: BaseException | None = None
        self.staking_error: BaseException | None = None
        self.vault_error: BaseException | None = None

    async def fetch_agents(self, address: str) -> object:
        del address
        if self.agent_error is not None:
            raise self.agent_error
        return self.agents

    async def fetch_staking(self, address: str) -> object:
        del address
        if self.staking_error is not None:
            raise self.staking_error
        return self.staking

    async def fetch_vaults(self, address: str) -> object:
        del address
        if self.vault_error is not None:
            raise self.vault_error
        return self.vaults


class _FailSink:
    async def emit(self, events: list[WatchEvent]) -> None:
        del events
        raise RuntimeError("sink down")


def _agent_watcher(reader: _StateReader, sink: object | None = None) -> AgentWatcher:
    return AgentWatcher(reader, sink or InMemoryAlertSink(), _clock)


@pytest.mark.asyncio
async def test_only_our_agent_gives_no_event() -> None:
    reader = _StateReader(agents=[_agent(_OWN_AGENT)])
    sink = InMemoryAlertSink()
    result = await _agent_watcher(reader, sink).poll(_ACCOUNT, _OWN_AGENT, AgentCursor())
    assert result.events_emitted == ()
    fixture = _load(_ACCOUNT_FIXTURE, "extraAgents.json")
    assert isinstance(fixture, list)
    reader.agents = [_agent(_OWN_AGENT), fixture[0]]
    mixed = await _agent_watcher(reader, sink).poll(_ACCOUNT, _OWN_AGENT, AgentCursor())
    assert [event.kind for event in mixed.events_emitted] == [WatchKind.AGENT_ADDED]


@pytest.mark.asyncio
async def test_other_agent_alerts_once_then_again_after_remove() -> None:
    fixture = _load(_ACCOUNT_FIXTURE, "extraAgents.json")
    assert isinstance(fixture, list)
    reader = _StateReader(agents=[_agent(_OWN_AGENT), fixture[0]])
    sink = InMemoryAlertSink()
    watcher = _agent_watcher(reader, sink)
    cursor = AgentCursor()
    first = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in first.events_emitted] == [WatchKind.AGENT_ADDED]
    assert first.events_emitted[0].severity is Severity.HIGH
    second = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert second.events_emitted == ()
    reader.agents = [_agent(_OWN_AGENT)]
    gone = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert gone.events_emitted == ()
    reader.agents = [_agent(_OWN_AGENT), fixture[0]]
    again = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in again.events_emitted] == [WatchKind.AGENT_ADDED]


@pytest.mark.asyncio
async def test_missing_or_expired_own_agent_is_high() -> None:
    reader = _StateReader(agents=[_agent(_OTHER_AGENT)])
    missing = await _agent_watcher(reader).poll(_ACCOUNT, _OWN_AGENT, AgentCursor())
    kinds = {event.kind for event in missing.events_emitted}
    assert WatchKind.OUR_AGENT_MISSING in kinds
    assert all(
        event.severity is Severity.HIGH
        for event in missing.events_emitted
        if event.kind is WatchKind.OUR_AGENT_MISSING
    )
    reader.agents = [_agent(_OWN_AGENT, valid_until=_NOW)]
    expired = await _agent_watcher(reader).poll(_ACCOUNT, _OWN_AGENT, AgentCursor())
    assert [event.kind for event in expired.events_emitted] == [WatchKind.OUR_AGENT_MISSING]


@pytest.mark.asyncio
async def test_agent_address_compare_is_case_insensitive() -> None:
    reader = _StateReader(agents=[_agent(_OWN_AGENT.upper())])
    result = await _agent_watcher(reader).poll(
        _ACCOUNT,
        _OWN_AGENT.upper(),
        AgentCursor(),
    )
    assert result.events_emitted == ()


@pytest.mark.asyncio
async def test_empty_agent_reply_means_our_agent_is_missing() -> None:
    result = await _agent_watcher(_StateReader(agents=[])).poll(
        _ACCOUNT,
        _OWN_AGENT,
        AgentCursor(),
    )
    assert [event.kind for event in result.events_emitted] == [WatchKind.OUR_AGENT_MISSING]


@pytest.mark.asyncio
async def test_unparseable_agents_leave_reported_keys() -> None:
    reader = _StateReader(agents=[_agent(_OWN_AGENT), _agent(_OTHER_AGENT)])
    watcher = _agent_watcher(reader)
    cursor = AgentCursor()
    await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    before = dict(cursor.reported_keys)
    reader.agents = {"not": "a list"}
    bad_list = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in bad_list.events_emitted] == [WatchKind.STATE_UNPARSEABLE]
    assert cursor.reported_keys == before
    reader.agents = [{"name": "broken", "validUntil": 1}]
    bad_item = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in bad_item.events_emitted] == [WatchKind.STATE_UNPARSEABLE]
    assert cursor.reported_keys == before


@pytest.mark.asyncio
async def test_agent_sink_failure_leaves_cursor_and_rereports() -> None:
    reader = _StateReader(agents=[_agent(_OWN_AGENT), _agent(_OTHER_AGENT)])
    cursor = AgentCursor()
    failed = await AgentWatcher(reader, _FailSink(), _clock).poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert failed.status is PollStatus.SINK_FAILED
    assert cursor.reported_keys == {}
    sink = InMemoryAlertSink()
    again = await AgentWatcher(reader, sink, _clock).poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in again.events_emitted] == [WatchKind.AGENT_ADDED]


@pytest.mark.asyncio
async def test_staking_baseline_increase_decrease_and_repeat() -> None:
    reader = _StateReader(staking=_load(_LEDGER_FIXTURE, "delegatorSummary.json"))
    sink = InMemoryAlertSink()
    watcher = StakingWatcher(reader, sink, _clock)
    cursor = StakingCursor()
    baseline = await watcher.poll(_ACCOUNT, cursor)
    assert baseline.events_emitted == ()
    reader.staking = _staking(delegated="2.0")
    up = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in up.events_emitted] == [WatchKind.STAKING_DELEGATED_UP]
    assert up.events_emitted[0].severity is Severity.MEDIUM
    same = await watcher.poll(_ACCOUNT, cursor)
    assert same.events_emitted == ()
    reader.staking = _staking(delegated="2.0", pending="1.0", count=1)
    pending = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in pending.events_emitted] == [
        WatchKind.STAKING_WITHDRAWAL_PENDING
    ]
    reader.staking = _staking(delegated="1.0", pending="0.0", count=0)
    down = await watcher.poll(_ACCOUNT, cursor)
    assert down.events_emitted == ()


@pytest.mark.asyncio
async def test_staking_bool_or_float_count_is_unparseable() -> None:
    reader = _StateReader(staking=_staking())
    watcher = StakingWatcher(reader, InMemoryAlertSink(), _clock)
    cursor = StakingCursor()
    await watcher.poll(_ACCOUNT, cursor)
    last = cursor.last
    reader.staking = _staking(count=True)
    boolean = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in boolean.events_emitted] == [WatchKind.STATE_UNPARSEABLE]
    assert cursor.last == last
    reader.staking = _staking(count=1.5)
    floated = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in floated.events_emitted] == [WatchKind.STATE_UNPARSEABLE]
    assert cursor.last == last


def test_staking_amounts_stay_decimal() -> None:
    snapshot = parse_staking_summary(_load(_LEDGER_FIXTURE, "delegatorSummary.json"))
    assert snapshot.delegated == Decimal("0.0")
    assert isinstance(snapshot.delegated, Decimal)


@pytest.mark.asyncio
async def test_vault_baseline_new_repeat_and_readd() -> None:
    reader = _StateReader(vaults=_load(_LEDGER_FIXTURE, "userVaultEquities.json"))
    sink = InMemoryAlertSink()
    watcher = VaultWatcher(reader, sink, _clock)
    cursor = VaultCursor()
    baseline = await watcher.poll(_ACCOUNT, cursor)
    assert baseline.events_emitted == ()
    reader.vaults = [{"vaultAddress": _VAULT}]
    first = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in first.events_emitted] == [WatchKind.VAULT_POSITION_NEW]
    assert first.events_emitted[0].severity is Severity.HIGH
    second = await watcher.poll(_ACCOUNT, cursor)
    assert second.events_emitted == ()
    reader.vaults = []
    gone = await watcher.poll(_ACCOUNT, cursor)
    assert gone.events_emitted == ()
    reader.vaults = [{"vaultAddress": _VAULT}]
    again = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in again.events_emitted] == [WatchKind.VAULT_POSITION_NEW]


@pytest.mark.asyncio
async def test_vault_item_without_address_is_unparseable() -> None:
    reader = _StateReader(vaults=[])
    watcher = VaultWatcher(reader, InMemoryAlertSink(), _clock)
    cursor = VaultCursor()
    await watcher.poll(_ACCOUNT, cursor)
    known = dict(cursor.known)
    reader.vaults = [{"equity": "1.0"}]
    result = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in result.events_emitted] == [WatchKind.STATE_UNPARSEABLE]
    assert cursor.known == known
    assert cursor.baselined is True


@pytest.mark.asyncio
async def test_three_read_failures_blind_once_then_reset() -> None:
    reader = _StateReader()
    reader.agent_error = ExchangeDown("state read failed")
    sink = InMemoryAlertSink()
    watcher = AgentWatcher(reader, sink, _clock)
    cursor = AgentCursor()
    assert (await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)).events_emitted == ()
    assert (await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)).events_emitted == ()
    third = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in third.events_emitted] == [WatchKind.WATCH_BLIND]
    reader.agent_error = None
    reader.agents = [_agent(_OWN_AGENT)]
    ok = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert ok.status is PollStatus.OK
    reader.agent_error = ExchangeDown("state read failed")
    assert (await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)).events_emitted == ()
    assert (await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)).events_emitted == ()
    again = await watcher.poll(_ACCOUNT, _OWN_AGENT, cursor)
    assert [event.kind for event in again.events_emitted] == [WatchKind.WATCH_BLIND]


@pytest.mark.asyncio
async def test_cancelled_error_propagates() -> None:
    reader = _StateReader()
    reader.agent_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await AgentWatcher(reader, InMemoryAlertSink(), _clock).poll(
            _ACCOUNT,
            _OWN_AGENT,
            AgentCursor(),
        )


@pytest.mark.asyncio
async def test_poll_all_continues_when_one_watcher_fails() -> None:
    reader = _StateReader(
        agents=[_agent(_OWN_AGENT)],
        staking=_load(_LEDGER_FIXTURE, "delegatorSummary.json"),
        vaults=_load(_LEDGER_FIXTURE, "userVaultEquities.json"),
    )
    reader.agent_error = ExchangeDown("state read failed")
    sink = InMemoryAlertSink()
    combined = StateWatcher(
        AgentWatcher(reader, sink, _clock),
        StakingWatcher(reader, sink, _clock),
        VaultWatcher(reader, sink, _clock),
    )
    results = await combined.poll_all(
        _ACCOUNT,
        _OWN_AGENT,
        StateCursors(AgentCursor(), StakingCursor(), VaultCursor()),
    )
    assert [result.status for result in results] == [
        PollStatus.READ_FAILED,
        PollStatus.OK,
        PollStatus.OK,
    ]


@pytest.mark.asyncio
async def test_event_repr_hides_address_name_and_amount() -> None:
    reader = _StateReader(agents=[_agent(_OWN_AGENT), _agent(_OTHER_AGENT)])
    sink = InMemoryAlertSink()
    result = await AgentWatcher(reader, sink, _clock).poll(_ACCOUNT, _OWN_AGENT, AgentCursor())
    event = result.events_emitted[0]
    rendered = f"{event!r} {event.model_dump()}"
    assert _OWN_AGENT not in rendered
    assert _OTHER_AGENT not in rendered
    assert "watch-agent" not in rendered
    staking_reader = _StateReader(staking=_staking())
    staking = StakingWatcher(staking_reader, InMemoryAlertSink(), _clock)
    cursor = StakingCursor()
    await staking.poll(_ACCOUNT, cursor)
    staking_reader.staking = _staking(delegated="9.5")
    changed = await staking.poll(_ACCOUNT, cursor)
    staking_rendered = f"{changed.events_emitted[0]!r} {changed.events_emitted[0].model_dump()}"
    assert "9.5" not in staking_rendered


@pytest.mark.asyncio
async def test_logging_sink_writes_only_kind_and_severity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    event = WatchEvent(
        account_ref="acct-secret",
        kind=WatchKind.AGENT_ADDED,
        severity=Severity.HIGH,
        time_ms=123456,
        event_key="secret-key",
    )
    with caplog.at_level(logging.INFO):
        await LoggingAlertSink().emit([event])
    text = caplog.text
    assert "AGENT_ADDED" in text
    assert "HIGH" in text
    assert "acct-secret" not in text
    assert "secret-key" not in text
    assert "123456" not in text


def test_state_info_types_are_allowed() -> None:
    assert "extraAgents" in ALLOWED_INFO_TYPES
    assert "delegatorSummary" in ALLOWED_INFO_TYPES
    assert "userVaultEquities" in ALLOWED_INFO_TYPES
    assert info_weight("delegatorSummary") == 20
    assert info_weight("userVaultEquities") == 20


def test_new_sources_have_no_float_call() -> None:
    for path in _SOURCE_FILES:
        assert "float(" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_state_reader_wraps_failures_without_details() -> None:
    class _Info:
        async def post_info(self, request_type: str, **params: object) -> object:
            del request_type, params
            raise RuntimeError("secret-detail")

    reader = HyperliquidStateReader(_Info())
    with pytest.raises(ExchangeDown) as caught:
        await reader.fetch_agents(_OWN_AGENT)
    assert "secret-detail" not in str(caught.value)
    assert _OWN_AGENT not in str(caught.value)
    assert str(caught.value) == "state read failed"
