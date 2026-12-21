"""Ledger watcher library. Offline fakes only. SYNTHETIC_FROM_DOCS where noted."""

from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pluri_api.domain.errors import ExchangeDown, ValidationFailed
from pluri_api.exchanges.hyperliquid import ledger_events
from pluri_api.exchanges.hyperliquid.info_client import ALLOWED_INFO_TYPES, info_weight
from pluri_api.exchanges.hyperliquid.ledger_events import parse_ledger_reply
from pluri_api.exchanges.hyperliquid.watch_reader import HyperliquidLedgerReader
from pluri_api.watch.classify import classify
from pluri_api.watch.cursor import LedgerCursor
from pluri_api.watch.models import PollStatus, Severity, WatchAccount, WatchEvent, WatchKind
from pluri_api.watch.sinks import InMemoryAlertSink, LoggingAlertSink
from pluri_api.watch.watcher import LedgerWatcher

_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "hyperliquid"
    / "testnet_ledger"
    / "userNonFundingLedgerUpdates_all.json"
)
_OWN_IN = "0x1111111111111111111111111111111111111111"
_OWN_OUT = "0x3333333333333333333333333333333333330001"
_OTHER = "0x3333333333333333333333333333333333330002"
_ACCOUNT = WatchAccount(
    account_ref="acct-watch",
    exchange_code="hyperliquid",
    address=_OWN_IN,
)
_CONNECT_MS = 1_797_000_000_000
_AFTER_CONNECT_MS = 1_797_500_000_000
_SOURCE_FILES = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "pluri_api"
    / "exchanges"
    / "hyperliquid"
    / "ledger_events.py",
    Path(__file__).resolve().parents[1]
    / "src"
    / "pluri_api"
    / "exchanges"
    / "hyperliquid"
    / "watch_reader.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "models.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "classify.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "cursor.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "sinks.py",
    Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "watch" / "watcher.py",
)


def _clock() -> int:
    return 5_000


def _item(
    kind: str,
    time_ms: int,
    *,
    user: str | None = _OWN_OUT,
    destination: str | None = _OWN_IN,
    usdc: str = "1.0",
    hash_text: str = "hash-a",
) -> dict[str, object]:
    """SYNTHETIC_FROM_DOCS. Not a real exchange reply."""
    delta: dict[str, object] = {"type": kind, "usdc": usdc}
    if user is not None:
        delta["user"] = user
    if destination is not None:
        delta["destination"] = destination
    return {"time": time_ms, "hash": hash_text, "delta": delta}


class _Reader:
    def __init__(self, replies: list[object] | None = None) -> None:
        self.replies = list(replies or [])
        self.starts: list[int] = []
        self.error: BaseException | None = None

    async def fetch(self, address: str, start_ms: int) -> object:
        del address
        self.starts.append(start_ms)
        if self.error is not None:
            raise self.error
        if not self.replies:
            return []
        if len(self.replies) == 1:
            return self.replies[0]
        return self.replies.pop(0)


class _PagingReader:
    def __init__(self, items: list[dict[str, object]], page_limit: int) -> None:
        self.items = items
        self.page_limit = page_limit
        self.starts: list[int] = []

    async def fetch(self, address: str, start_ms: int) -> object:
        del address
        self.starts.append(start_ms)
        matching = [item for item in self.items if int(item["time"]) >= start_ms]
        return matching[: self.page_limit]


class _FailSink:
    async def emit(self, events: list[WatchEvent]) -> None:
        del events
        raise RuntimeError("sink down")


def test_real_fixture_parses_and_classifies_by_direction() -> None:
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    records = parse_ledger_reply(raw)
    assert len(records) == 1
    assert records[0].delta_type == "internalTransfer"
    assert records[0].parse_ok is True
    assert classify(records[0], _OWN_IN) == (WatchKind.TRANSFER_IN, Severity.LOW)
    assert classify(records[0], _OWN_OUT) == (WatchKind.TRANSFER_OUT, Severity.HIGH)
    assert classify(records[0], _OTHER) == (WatchKind.TRANSFER_UNCLEAR, Severity.HIGH)


@pytest.mark.parametrize(
    ("kind", "user", "destination", "expected"),
    [
        ("internalTransfer", _OWN_OUT, _OWN_IN, (WatchKind.TRANSFER_OUT, Severity.HIGH)),
        ("internalTransfer", _OWN_IN, _OWN_OUT, (WatchKind.TRANSFER_IN, Severity.LOW)),
        ("internalTransfer", None, _OWN_IN, (WatchKind.TRANSFER_UNCLEAR, Severity.HIGH)),
        ("spotTransfer", _OWN_OUT, _OWN_IN, (WatchKind.SPOT_TRANSFER_OUT, Severity.HIGH)),
        ("spotTransfer", _OWN_IN, _OWN_OUT, (WatchKind.SPOT_TRANSFER_IN, Severity.LOW)),
        ("spotTransfer", _OWN_OUT, None, (WatchKind.TRANSFER_UNCLEAR, Severity.HIGH)),
        ("subAccountTransfer", _OWN_OUT, _OWN_IN, (WatchKind.SUB_ACCOUNT_OUT, Severity.MEDIUM)),
        ("subAccountTransfer", _OWN_IN, _OWN_OUT, (WatchKind.SUB_ACCOUNT_IN, Severity.LOW)),
        ("subAccountTransfer", None, None, (WatchKind.TRANSFER_UNCLEAR, Severity.HIGH)),
        ("withdraw", _OWN_OUT, _OWN_IN, (WatchKind.WITHDRAWAL, Severity.HIGH)),
        ("deposit", _OWN_OUT, _OWN_IN, (WatchKind.DEPOSIT, Severity.LOW)),
        ("vaultCreate", _OWN_OUT, _OWN_IN, (WatchKind.VAULT_DEPOSIT, Severity.HIGH)),
        ("vaultDeposit", _OWN_OUT, _OWN_IN, (WatchKind.VAULT_DEPOSIT, Severity.HIGH)),
        ("vaultWithdraw", _OWN_OUT, _OWN_IN, (WatchKind.VAULT_WITHDRAW, Severity.MEDIUM)),
        ("vaultDistribution", _OWN_OUT, _OWN_IN, (WatchKind.VAULT_OTHER, Severity.LOW)),
        ("vaultLeaderCommission", _OWN_OUT, _OWN_IN, (WatchKind.VAULT_OTHER, Severity.LOW)),
        ("liquidation", _OWN_OUT, _OWN_IN, (WatchKind.LIQUIDATION, Severity.MEDIUM)),
        ("rewardsClaim", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("spotGenesis", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("accountActivationGas", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("deployGasAuction", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("accountClassTransfer", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("perpDexClassTransfer", _OWN_OUT, _OWN_IN, (WatchKind.BOOKKEEPING, Severity.LOW)),
        ("notARealType", _OWN_OUT, _OWN_IN, (WatchKind.UNKNOWN_TYPE, Severity.HIGH)),
    ],
)
def test_synthetic_from_docs_classify_table(
    kind: str,
    user: str | None,
    destination: str | None,
    expected: tuple[WatchKind, Severity],
) -> None:
    record = parse_ledger_reply([_item(kind, 10, user=user, destination=destination)])[0]
    assert classify(record, _OWN_OUT) == expected


def test_unparseable_item_does_not_hide_the_others() -> None:
    raw = [
        {"hash": "x"},
        _item("deposit", 11, hash_text="ok"),
        {"time": 12, "delta": {"usdc": "1"}},
        _item("deposit", 13, usdc="not-a-number", hash_text="bad-amount"),
    ]
    records = parse_ledger_reply(raw)
    assert [record.parse_ok for record in records] == [False, True, False, False]
    assert classify(records[0], _OWN_IN) == (WatchKind.UNPARSEABLE, Severity.HIGH)
    assert classify(records[1], _OWN_IN) == (WatchKind.DEPOSIT, Severity.LOW)
    assert classify(records[3], _OWN_IN) == (WatchKind.UNPARSEABLE, Severity.HIGH)


def test_non_list_reply_fails_closed() -> None:
    with pytest.raises(ValidationFailed):
        parse_ledger_reply({"delta": "no"})


def test_event_repr_and_dump_hide_address_hash_and_amount() -> None:
    record = parse_ledger_reply(json.loads(_FIXTURE.read_text(encoding="utf-8")))[0]
    kind, severity = classify(record, _OWN_IN)
    event = WatchEvent(
        account_ref="acct-watch",
        kind=kind,
        severity=severity,
        time_ms=record.time_ms,
        event_key=record.item_digest,
    )
    rendered = f"{event!r} {event.model_dump()}"
    assert _OWN_IN not in rendered
    assert _OWN_OUT not in rendered
    assert record.hash not in rendered
    assert str(record.usdc) not in rendered
    assert "1000.0" not in rendered
    assert record.item_digest in rendered
    stripped = rendered.replace(event.event_key, "")
    assert record.item_digest not in stripped


@pytest.mark.asyncio
async def test_non_list_reply_is_read_failed() -> None:
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(_Reader([{"not": "a list"}]), sink, _clock)
    cursor = LedgerCursor(since_ms=1)
    result = await watcher.poll(_ACCOUNT, cursor)
    assert result.status is PollStatus.READ_FAILED
    assert sink.events == []
    assert cursor.since_ms == 1


@pytest.mark.asyncio
async def test_baseline_and_repeat_and_boundary() -> None:
    items = [
        _item("deposit", 10, hash_text="old"),
        _item("deposit", 20, hash_text="edge"),
        _item("withdraw", 20, hash_text="edge-2"),
        _item("deposit", 30, hash_text="new"),
    ]
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(_Reader([items]), sink, _clock)
    cursor = LedgerCursor(since_ms=20)
    first = await watcher.poll(_ACCOUNT, cursor)
    kinds = [event.kind for event in first.events_emitted]
    assert WatchKind.DEPOSIT in kinds
    assert WatchKind.WITHDRAWAL in kinds
    assert len(first.events_emitted) == 3
    second = await watcher.poll(_ACCOUNT, cursor)
    assert second.events_emitted == ()
    assert cursor.since_ms == 30


@given(order=st.permutations([0, 1, 2]))
def test_reordered_replies_give_the_same_events(order: list[int]) -> None:
    items = [
        _item("deposit", 30, hash_text="a"),
        _item("withdraw", 40, hash_text="b"),
        _item("liquidation", 50, hash_text="c"),
    ]
    shuffled = [items[index] for index in order]

    async def run() -> set[WatchKind]:
        sink = InMemoryAlertSink()
        watcher = LedgerWatcher(_Reader([shuffled]), sink, _clock)
        result = await watcher.poll(_ACCOUNT, LedgerCursor(since_ms=1))
        return {event.kind for event in result.events_emitted}

    assert asyncio.run(run()) == {
        WatchKind.DEPOSIT,
        WatchKind.WITHDRAWAL,
        WatchKind.LIQUIDATION,
    }


@pytest.mark.asyncio
async def test_paging_across_several_pages() -> None:
    items = [_item("deposit", 10 + index, hash_text=f"h{index}") for index in range(7)]
    reader = _PagingReader(items, page_limit=3)
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(reader, sink, _clock, page_limit=3)
    result = await watcher.poll(_ACCOUNT, LedgerCursor(since_ms=10))
    assert result.status is PollStatus.OK
    kinds = [event.kind for event in result.events_emitted]
    assert kinds.count(WatchKind.DEPOSIT) == 7
    assert kinds.count(WatchKind.PAGE_FULL) == 1
    assert reader.starts[0] == 10
    assert len(reader.starts) >= 3


@pytest.mark.asyncio
async def test_paging_stuck_and_limit() -> None:
    stuck_items = [_item("deposit", 10, hash_text=f"s{index}") for index in range(3)]
    stuck_sink = InMemoryAlertSink()
    stuck = LedgerWatcher(_PagingReader(stuck_items, 3), stuck_sink, _clock, page_limit=3)
    cursor = LedgerCursor(since_ms=10)
    first = await stuck.poll(_ACCOUNT, cursor)
    assert WatchKind.PAGING_STUCK in {event.kind for event in first.events_emitted}
    second = await stuck.poll(_ACCOUNT, cursor)
    assert WatchKind.PAGING_STUCK not in {event.kind for event in second.events_emitted}

    limit_items = [_item("deposit", 10 + index, hash_text=f"p{index}") for index in range(9)]
    limit_sink = InMemoryAlertSink()
    limited = LedgerWatcher(
        _PagingReader(limit_items, 3),
        limit_sink,
        _clock,
        page_limit=3,
        max_pages=2,
    )
    limited_result = await limited.poll(_ACCOUNT, LedgerCursor(since_ms=10))
    assert WatchKind.PAGING_LIMIT in {event.kind for event in limited_result.events_emitted}


@pytest.mark.asyncio
async def test_sink_failure_leaves_cursor_and_resends() -> None:
    items = [_item("deposit", 30, hash_text="once")]
    reader = _Reader([items])
    watcher = LedgerWatcher(reader, _FailSink(), _clock)
    cursor = LedgerCursor(since_ms=1)
    failed = await watcher.poll(_ACCOUNT, cursor)
    assert failed.status is PollStatus.SINK_FAILED
    assert cursor.since_ms == 1
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(reader, sink, _clock)
    again = await watcher.poll(_ACCOUNT, cursor)
    assert again.status is PollStatus.OK
    assert len(again.events_emitted) == 1


@pytest.mark.asyncio
async def test_reader_failures_blind_once_then_reset() -> None:
    reader = _Reader([[]])
    reader.error = ExchangeDown("ledger read failed")
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(reader, sink, _clock, blind_after=3)
    cursor = LedgerCursor(since_ms=1)
    assert (await watcher.poll(_ACCOUNT, cursor)).events_emitted == ()
    assert (await watcher.poll(_ACCOUNT, cursor)).events_emitted == ()
    third = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in third.events_emitted] == [WatchKind.WATCH_BLIND]
    fourth = await watcher.poll(_ACCOUNT, cursor)
    assert fourth.events_emitted == ()
    reader.error = None
    reader.replies = [[]]
    ok = await watcher.poll(_ACCOUNT, cursor)
    assert ok.status is PollStatus.OK
    reader.error = ExchangeDown("ledger read failed")
    assert (await watcher.poll(_ACCOUNT, cursor)).events_emitted == ()
    assert (await watcher.poll(_ACCOUNT, cursor)).events_emitted == ()
    again = await watcher.poll(_ACCOUNT, cursor)
    assert [event.kind for event in again.events_emitted] == [WatchKind.WATCH_BLIND]


@pytest.mark.asyncio
async def test_cancelled_error_propagates() -> None:
    reader = _Reader()
    reader.error = asyncio.CancelledError()
    watcher = LedgerWatcher(reader, InMemoryAlertSink(), _clock)
    with pytest.raises(asyncio.CancelledError):
        await watcher.poll(_ACCOUNT, LedgerCursor(since_ms=1))

    class _CancelSink:
        async def emit(self, events: list[WatchEvent]) -> None:
            del events
            raise asyncio.CancelledError

    reader = _Reader([[_item("deposit", 30)]])
    watcher = LedgerWatcher(reader, _CancelSink(), _clock)
    with pytest.raises(asyncio.CancelledError):
        await watcher.poll(_ACCOUNT, LedgerCursor(since_ms=1))


@pytest.mark.asyncio
async def test_logging_sink_writes_only_kind_and_severity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    event = WatchEvent(
        account_ref="acct-secret",
        kind=WatchKind.DEPOSIT,
        severity=Severity.LOW,
        time_ms=123456,
        event_key="secret-key",
    )
    with caplog.at_level(logging.INFO):
        await LoggingAlertSink().emit([event])
    text = caplog.text
    assert "DEPOSIT" in text
    assert "LOW" in text
    assert "acct-secret" not in text
    assert "secret-key" not in text
    assert "123456" not in text


def test_ledger_info_type_is_allowed_and_unknown_is_refused() -> None:
    assert "userNonFundingLedgerUpdates" in ALLOWED_INFO_TYPES
    assert info_weight("userNonFundingLedgerUpdates") == 20
    with pytest.raises(ValidationFailed):
        info_weight("notARealInfoType")


def test_new_sources_have_no_float_call() -> None:
    for path in _SOURCE_FILES:
        assert "float(" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_reader_wraps_failures_without_details() -> None:
    class _Info:
        async def post_info(self, request_type: str, **params: object) -> object:
            del request_type, params
            raise RuntimeError("secret-detail")

    reader = HyperliquidLedgerReader(_Info())
    with pytest.raises(ExchangeDown) as caught:
        await reader.fetch(_OWN_IN, 1)
    assert "secret-detail" not in str(caught.value)
    assert _OWN_IN not in str(caught.value)


def test_usdc_stays_decimal() -> None:
    record = parse_ledger_reply([_item("deposit", 1, usdc="1.25")])[0]
    assert record.usdc == Decimal("1.25")


async def _poll(
    reply: object,
    cursor: LedgerCursor | None = None,
    account: WatchAccount | None = None,
    page_limit: int = 500,
) -> tuple[object, LedgerCursor, InMemoryAlertSink]:
    sink = InMemoryAlertSink()
    watcher = LedgerWatcher(_Reader([reply]), sink, _clock, page_limit=page_limit)
    used = cursor or LedgerCursor(since_ms=_CONNECT_MS)
    result = await watcher.poll(account or _ACCOUNT, used)
    return result, used, sink


@pytest.mark.asyncio
async def test_missing_time_is_reported_once() -> None:
    reply = [{"hash": "missing-time", "delta": {"type": "deposit", "usdc": "1.0"}}]
    first, cursor, _sink = await _poll(reply)
    assert [event.kind for event in first.events_emitted] == [WatchKind.UNPARSEABLE]
    assert first.events_emitted[0].severity is Severity.HIGH
    second, _cursor, _sink = await _poll(reply, cursor)
    assert second.events_emitted == ()


@pytest.mark.asyncio
async def test_non_object_items_are_reported_once_each() -> None:
    reply = ["bad-string", 7, ["bad-list"], None]
    first, cursor, _sink = await _poll(reply)
    assert [event.kind for event in first.events_emitted] == [WatchKind.UNPARSEABLE] * 4
    assert all(event.severity is Severity.HIGH for event in first.events_emitted)
    assert len({event.event_key for event in first.events_emitted}) == 4
    second, _cursor, _sink = await _poll(reply, cursor)
    assert second.events_emitted == ()


@pytest.mark.asyncio
async def test_two_malformed_items_with_the_same_time_are_both_reported() -> None:
    reply = [
        {"time": _AFTER_CONNECT_MS, "hash": "one"},
        {"time": _AFTER_CONNECT_MS, "delta": {"usdc": "1.0"}},
    ]
    result, _cursor, _sink = await _poll(reply)
    assert [event.kind for event in result.events_emitted] == [
        WatchKind.UNPARSEABLE,
        WatchKind.UNPARSEABLE,
    ]
    assert result.events_emitted[0].event_key != result.events_emitted[1].event_key


@pytest.mark.asyncio
async def test_same_hash_time_and_type_with_different_amounts_are_both_reported() -> None:
    reply = [
        _item("withdraw", _AFTER_CONNECT_MS, usdc="5.0", hash_text="same"),
        _item("withdraw", _AFTER_CONNECT_MS, usdc="700.0", hash_text="same"),
    ]
    first, cursor, _sink = await _poll(reply)
    assert [event.kind for event in first.events_emitted] == [
        WatchKind.WITHDRAWAL,
        WatchKind.WITHDRAWAL,
    ]
    assert all(event.severity is Severity.HIGH for event in first.events_emitted)
    assert first.events_emitted[0].event_key != first.events_emitted[1].event_key
    second, _cursor, _sink = await _poll(reply, cursor)
    assert second.events_emitted == ()


@pytest.mark.asyncio
async def test_exact_duplicate_item_in_one_reply_is_one_event() -> None:
    item = _item("deposit", _AFTER_CONNECT_MS, hash_text="dup")
    result, _cursor, _sink = await _poll([item, item])
    assert [event.kind for event in result.events_emitted] == [WatchKind.DEPOSIT]


@pytest.mark.asyncio
async def test_real_fixture_poll_still_classifies_by_direction() -> None:
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    incoming, _cursor, _sink = await _poll(raw)
    assert [event.kind for event in incoming.events_emitted] == [WatchKind.TRANSFER_IN]
    outgoing_account = WatchAccount(
        account_ref="acct-watch-out",
        exchange_code="hyperliquid",
        address=_OWN_OUT,
    )
    outgoing, _cursor, _sink = await _poll(raw, account=outgoing_account)
    assert [event.kind for event in outgoing.events_emitted] == [WatchKind.TRANSFER_OUT]


@pytest.mark.asyncio
async def test_unplaced_seen_is_bounded() -> None:
    cursor = LedgerCursor(since_ms=_CONNECT_MS)
    for batch in range(11):
        reply = [{"n": batch * 100 + index} for index in range(100)]
        result, cursor, _sink = await _poll(reply, cursor)
        assert result.status is PollStatus.OK
        assert len(cursor.unplaced_seen) <= 1000
    assert len(cursor.unplaced_seen) == 1000


@pytest.mark.asyncio
async def test_time_unknown_item_uses_the_clock() -> None:
    result, _cursor, _sink = await _poll([{"no": "time"}])
    assert result.events_emitted[0].time_ms == _clock()
    assert result.events_emitted[0].time_ms != 0


@pytest.mark.asyncio
async def test_sink_failure_leaves_unplaced_seen_unchanged() -> None:
    reply = [{"no": "time"}]
    cursor = LedgerCursor(since_ms=_CONNECT_MS)
    watcher = LedgerWatcher(_Reader([reply]), _FailSink(), _clock)
    failed = await watcher.poll(_ACCOUNT, cursor)
    assert failed.status is PollStatus.SINK_FAILED
    assert cursor.unplaced_seen == {}
    result, cursor, _sink = await _poll(reply, cursor)
    assert [event.kind for event in result.events_emitted] == [WatchKind.UNPARSEABLE]
    assert len(cursor.unplaced_seen) == 1


@pytest.mark.asyncio
async def test_full_page_emits_page_full_until_order_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = [
        _item("deposit", _AFTER_CONNECT_MS, hash_text="full-a"),
        _item("deposit", _AFTER_CONNECT_MS + 1, hash_text="full-b"),
    ]
    first, _cursor, _sink = await _poll(reply, page_limit=2)
    kinds = [event.kind for event in first.events_emitted]
    assert kinds.count(WatchKind.DEPOSIT) == 2
    assert kinds.count(WatchKind.PAGE_FULL) == 1
    assert all(
        event.severity is Severity.HIGH
        for event in first.events_emitted
        if event.kind is WatchKind.PAGE_FULL
    )

    monkeypatch.setattr(ledger_events, "LEDGER_ORDER_CONFIRMED", True)
    confirmed, _cursor, _sink = await _poll(reply, page_limit=2)
    confirmed_kinds = [event.kind for event in confirmed.events_emitted]
    assert WatchKind.PAGE_FULL not in confirmed_kinds
    assert confirmed_kinds.count(WatchKind.DEPOSIT) == 2


@pytest.mark.asyncio
async def test_polled_event_repr_hides_raw_item_text() -> None:
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    record = parse_ledger_reply(raw)[0]
    result, _cursor, _sink = await _poll(raw)
    event = result.events_emitted[0]
    rendered = f"{event!r} {event.model_dump()}"
    assert _OWN_IN not in rendered
    assert _OWN_OUT not in rendered
    assert record.hash not in rendered
    assert str(record.usdc) not in rendered
    assert record.item_digest in rendered
    stripped = rendered.replace(event.event_key, "")
    assert record.item_digest not in stripped
