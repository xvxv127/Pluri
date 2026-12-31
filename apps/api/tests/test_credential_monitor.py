"""Credential audit monitor. Memory store. No network."""

from __future__ import annotations

import logging
import re
from dataclasses import fields
from uuid import UUID, uuid4

import pytest
from tests.credentials.store_contract import SCHEMA, USER, sealed

from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.monitor import (
    CONNECT_LIMIT,
    DECRYPT_VOLUME_LIMIT,
    INVALIDATION_LIMIT,
    WINDOW_S,
    CredentialMonitor,
    InMemorySecurityAlertSink,
    MonitorCounts,
    SecurityAlertKind,
)
from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.watch.models import Severity

_NOW = 1_700_000_000_000
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")


class Clock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class FailingAmbiguousStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner

    async def list_ambiguous_accounts(self, limit: int) -> list[object]:
        del limit
        raise RuntimeError("ambiguous detector failed")

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


class FailingAuditStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner
        self.fail = True

    async def audit_counts(self, since_ms: int) -> list[object]:
        if self.fail:
            raise RuntimeError("audit read failed")
        return await self.inner.audit_counts(since_ms)

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


class BrokenCountStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner

    async def audit_counts(self, since_ms: int) -> list[object]:
        del since_ms
        return [object()]

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


class ShortReadFailsStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner
        self.calls = 0

    async def audit_counts(self, since_ms: int) -> list[object]:
        self.calls += 1
        if self.calls % 2 == 1:
            raise RuntimeError("short audit read failed")
        return await self.inner.audit_counts(since_ms)

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


def _hidden(blob: str, *values: str) -> None:
    for value in values:
        if value:
            assert value not in blob
    assert _OX_HEX.search(blob) is None


def _assert_int_counts(counts: MonitorCounts) -> None:
    for item in fields(counts):
        assert type(getattr(counts, item.name)) is int


async def _account(
    store: InMemoryCredentialStore, ref: str = "acct-1", venue: str = "venue-1"
) -> UUID:
    return await store.create_account(
        USER, ref, "hyperliquid", venue, ExchangeEnvironment.TESTNET, None, _NOW
    )


def _monitor(
    store: object, sink: InMemorySecurityAlertSink, clock: Clock
) -> CredentialMonitor:
    return CredentialMonitor(store, sink, clock)  # type: ignore[arg-type]


async def test_non_worker_session_open_fires_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(store, sink, clock)
    quiet = await monitor.run_once()
    assert quiet.alerts_sent == 0
    store._write_audit(
        clock.now, "USER", USER, "SESSION_OPEN", USER, account_id, uuid4(), None
    )
    first = await monitor.run_once()
    assert first.alerts_sent == 1
    assert sink.alerts[0].kind is SecurityAlertKind.DECRYPT_FROM_NON_WORKER
    assert sink.alerts[0].severity is Severity.HIGH
    second = await monitor.run_once()
    assert second.alerts_sent == 0
    assert second.suppressed == 1
    clock.now += WINDOW_S * 1000
    store._write_audit(
        clock.now, "USER", USER, "SESSION_OPEN", USER, account_id, uuid4(), None
    )
    third = await monitor.run_once()
    assert third.alerts_sent == 1
    _assert_int_counts(first)
    rendered = (
        repr(monitor)
        + str(monitor)
        + repr(sink.alerts[0])
        + str(sink.alerts[0])
        + caplog.text
    )
    _hidden(rendered, str(account_id), USER)
    assert "acct-1" not in rendered
    assert "venue-1" not in rendered


async def test_ambiguous_active_fires_at_threshold() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    record_id = uuid4()
    await store.put(USER, account_id, record_id, sealed(), SCHEMA, _NOW)
    await store.activate(record_id, None, _NOW + 1)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(store, sink, clock)
    quiet = await monitor.run_once()
    assert all(item.kind is not SecurityAlertKind.AMBIGUOUS_ACTIVE for item in sink.alerts)
    assert quiet.alerts_sent == 0
    store.force_zero_active_for_test(account_id)
    fired = await monitor.run_once()
    assert fired.alerts_sent == 1
    assert sink.alerts[-1].kind is SecurityAlertKind.AMBIGUOUS_ACTIVE
    again = await monitor.run_once()
    assert again.suppressed == 1


async def test_decrypt_volume_fires_only_over_the_limit() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    for _ in range(DECRYPT_VOLUME_LIMIT):
        store._write_audit(
            clock.now, "WORKER", None, "SESSION_OPEN", USER, account_id, uuid4(), None
        )
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(store, sink, clock)
    quiet = await monitor.run_once()
    assert quiet.alerts_sent == 0
    store._write_audit(
        clock.now, "WORKER", None, "SESSION_OPEN", USER, account_id, uuid4(), None
    )
    fired = await monitor.run_once()
    assert fired.alerts_sent == 1
    assert sink.alerts[0].kind is SecurityAlertKind.DECRYPT_VOLUME_HIGH
    assert sink.alerts[0].severity is Severity.MEDIUM
    assert sink.alerts[0].count == DECRYPT_VOLUME_LIMIT + 1


async def test_repeated_invalidation_fires_at_the_limit() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(store, sink, clock)
    for version in range(1, INVALIDATION_LIMIT):
        record_id = uuid4()
        await store.put(USER, account_id, record_id, sealed(version), SCHEMA, clock.now)
        await store.invalidate(record_id, "GATE_FAILED", clock.now)
        clock.now += 1
    quiet = await monitor.run_once()
    assert all(
        item.kind is not SecurityAlertKind.REPEATED_INVALIDATION for item in sink.alerts
    )
    assert quiet.alerts_sent == 0
    record_id = uuid4()
    await store.put(
        USER, account_id, record_id, sealed(INVALIDATION_LIMIT), SCHEMA, clock.now
    )
    await store.invalidate(record_id, "GATE_FAILED", clock.now)
    fired = await monitor.run_once()
    assert any(item.kind is SecurityAlertKind.REPEATED_INVALIDATION for item in sink.alerts)
    assert fired.alerts_sent >= 1


async def test_connect_burst_fires_only_over_the_limit() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    for index in range(CONNECT_LIMIT):
        await _account(store, f"acct-{index}", f"venue-{index}")
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(store, sink, clock)
    quiet = await monitor.run_once()
    assert quiet.alerts_sent == 0
    await _account(store, "acct-burst", "venue-burst")
    fired = await monitor.run_once()
    assert fired.alerts_sent == 1
    assert sink.alerts[0].kind is SecurityAlertKind.CONNECT_BURST
    assert sink.alerts[0].account_id is None
    assert sink.alerts[0].count == CONNECT_LIMIT + 1


async def test_failing_sink_is_retried_and_not_remembered() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    store._write_audit(
        clock.now, "OPERATOR", None, "SESSION_OPEN", USER, account_id, uuid4(), None
    )
    sink = InMemorySecurityAlertSink()
    sink.arm_failure()
    monitor = _monitor(store, sink, clock)
    first = await monitor.run_once()
    assert first.alerts_failed == 1
    assert first.alerts_sent == 0
    assert sink.alerts == []
    sink.clear_failure()
    second = await monitor.run_once()
    assert second.alerts_sent == 1
    assert len(sink.alerts) == 1
    third = await monitor.run_once()
    assert third.suppressed == 1
    assert len(sink.alerts) == 1


async def test_one_failing_detector_does_not_stop_the_others() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    store._write_audit(
        clock.now, "USER", USER, "SESSION_OPEN", USER, account_id, uuid4(), None
    )
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(FailingAmbiguousStore(store), sink, clock)
    counts = await monitor.run_once()
    assert counts.alerts_sent == 1
    assert sink.alerts[0].kind is SecurityAlertKind.DECRYPT_FROM_NON_WORKER
    _assert_int_counts(counts)


def test_alert_and_sink_reprs_show_nothing() -> None:
    sink = InMemorySecurityAlertSink()
    rendered = repr(sink) + str(sink)
    assert "InMemorySecurityAlertSink()" in rendered


async def test_monitor_blind_after_three_failed_reads() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    failing = FailingAuditStore(store)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(failing, sink, clock)
    first = await monitor.run_once()
    second = await monitor.run_once()
    assert first.alerts_sent == 0
    assert second.alerts_sent == 0
    assert sink.alerts == []
    assert first.errors == 2
    third = await monitor.run_once()
    assert third.alerts_sent == 1
    assert len(sink.alerts) == 1
    blind = sink.alerts[0]
    assert blind.kind is SecurityAlertKind.MONITOR_BLIND
    assert blind.severity is Severity.HIGH
    assert blind.user_id == "SYSTEM"
    assert blind.account_id is None
    assert blind.count == 3
    assert blind.window_s == 3600
    fourth = await monitor.run_once()
    assert fourth.alerts_sent == 0
    assert fourth.suppressed == 1
    assert len(sink.alerts) == 1
    clock.now += 3600 * 1000
    fifth = await monitor.run_once()
    assert fifth.alerts_sent == 1
    assert sink.alerts[-1].kind is SecurityAlertKind.MONITOR_BLIND
    assert sink.alerts[-1].count == 5
    _assert_int_counts(third)
    _hidden(repr(blind) + str(blind) + repr(third) + str(third), "SYSTEM")


async def test_successful_run_resets_blind_streak() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    failing = FailingAuditStore(store)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(failing, sink, clock)
    await monitor.run_once()
    await monitor.run_once()
    failing.fail = False
    reset = await monitor.run_once()
    assert reset.errors == 0
    failing.fail = True
    await monitor.run_once()
    again = await monitor.run_once()
    assert again.alerts_sent == 0
    assert all(item.kind is not SecurityAlertKind.MONITOR_BLIND for item in sink.alerts)


async def test_failing_sink_retries_monitor_blind() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    failing = FailingAuditStore(store)
    sink = InMemorySecurityAlertSink()
    sink.arm_failure()
    monitor = _monitor(failing, sink, clock)
    await monitor.run_once()
    await monitor.run_once()
    third = await monitor.run_once()
    assert third.alerts_failed == 1
    assert third.alerts_sent == 0
    assert sink.alerts == []
    sink.clear_failure()
    fourth = await monitor.run_once()
    assert fourth.alerts_sent == 1
    assert sink.alerts[0].kind is SecurityAlertKind.MONITOR_BLIND
    assert sink.alerts[0].count == 4


async def test_detector_failure_counts_errors() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(BrokenCountStore(store), sink, clock)
    counts = await monitor.run_once()
    assert counts.errors == 4
    assert counts.alerts_sent == 0
    _assert_int_counts(counts)


async def test_one_failed_read_still_runs_other_detectors() -> None:
    store = InMemoryCredentialStore()
    clock = Clock()
    account_id = await _account(store)
    for version in range(1, INVALIDATION_LIMIT + 1):
        record_id = uuid4()
        await store.put(USER, account_id, record_id, sealed(version), SCHEMA, clock.now)
        await store.invalidate(record_id, "GATE_FAILED", clock.now)
    sink = InMemorySecurityAlertSink()
    monitor = _monitor(ShortReadFailsStore(store), sink, clock)
    counts = await monitor.run_once()
    assert counts.errors == 1
    assert any(item.kind is SecurityAlertKind.REPEATED_INVALIDATION for item in sink.alerts)
    _hidden(repr(counts) + str(counts) + "".join(repr(item) for item in sink.alerts))
