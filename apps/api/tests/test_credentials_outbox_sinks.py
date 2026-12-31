"""Outbox sinks. Memory store only. No network."""

from __future__ import annotations

from uuid import uuid4

import pytest

from pluri_api.credentials.memory_outbox import InMemoryOutboxStore
from pluri_api.credentials.monitor import SecurityAlert, SecurityAlertKind
from pluri_api.credentials.notices import CredentialNotice, NoticeKind
from pluri_api.credentials.outbox import OutboxAlertSink, OutboxNoticeSink
from pluri_api.watch.models import Severity

NOW = 2_000


class Clock:
    def __init__(self, now: int = NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def _notice(*, days_left: int | None = 7) -> CredentialNotice:
    return CredentialNotice(
        kind=NoticeKind.AGENT_EXPIRING_SOON,
        user_id="user-1",
        account_id=uuid4(),
        credential_id=uuid4(),
        days_left=days_left,
        dedupe_key="notice-sink-1",
    )


def _alert() -> SecurityAlert:
    return SecurityAlert(
        kind=SecurityAlertKind.CONNECT_BURST,
        severity=Severity.HIGH,
        user_id="user-1",
        account_id=uuid4(),
        count=11,
        window_s=3600,
        dedupe_key="alert-sink-1",
    )


async def test_notice_sink_maps_allowed_fields_only() -> None:
    store = InMemoryOutboxStore()
    sink = OutboxNoticeSink(store, Clock())
    notice = _notice()
    await sink.send(notice)
    due = await store.list_due(NOW, 10)
    assert len(due) == 1
    item = due[0]
    assert item.kind == "NOTICE"
    assert item.dedupe_key == notice.dedupe_key
    assert item.user_id == notice.user_id
    assert item.payload_kind == "AGENT_EXPIRING_SOON"
    assert item.severity is None
    assert item.detail == {"days_left": 7}
    assert "account_id" not in item.detail
    assert str(notice.account_id) not in item.detail.values()
    assert item.status == "PENDING"


async def test_notice_sink_omits_days_left_when_absent() -> None:
    store = InMemoryOutboxStore()
    sink = OutboxNoticeSink(store, Clock())
    await sink.send(_notice(days_left=None))
    item = (await store.list_due(NOW, 1))[0]
    assert item.detail == {}


async def test_alert_sink_maps_allowed_fields_only() -> None:
    store = InMemoryOutboxStore()
    sink = OutboxAlertSink(store, Clock())
    alert = _alert()
    await sink.send(alert)
    item = (await store.list_due(NOW, 1))[0]
    assert item.kind == "ALERT"
    assert item.dedupe_key == alert.dedupe_key
    assert item.user_id == alert.user_id
    assert item.payload_kind == "CONNECT_BURST"
    assert item.severity == "HIGH"
    assert item.detail == {"count": 11, "window_s": 3600}
    assert set(item.detail) == {"count", "window_s"}
    assert str(alert.account_id) not in str(item.detail)


async def test_repeat_sink_call_is_success() -> None:
    store = InMemoryOutboxStore()
    notices = OutboxNoticeSink(store, Clock())
    alerts = OutboxAlertSink(store, Clock())
    notice = _notice()
    alert = _alert()
    await notices.send(notice)
    await notices.send(notice)
    await alerts.send(alert)
    await alerts.send(alert)
    due = await store.list_due(NOW, 10)
    assert len(due) == 2


async def test_store_failure_raises_from_sinks() -> None:
    store = InMemoryOutboxStore()
    store.arm_failure()
    notices = OutboxNoticeSink(store, Clock())
    alerts = OutboxAlertSink(store, Clock())
    with pytest.raises(RuntimeError, match="outbox store failed"):
        await notices.send(_notice())
    with pytest.raises(RuntimeError, match="outbox store failed"):
        await alerts.send(_alert())
    store.clear_failure()
    assert await store.list_due(NOW, 10) == []
