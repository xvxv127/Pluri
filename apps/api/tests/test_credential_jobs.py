"""Credential jobs. Memory store and fakes. No network."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, fields
from uuid import UUID, uuid4

import pytest
from eth_account import Account
from tests.test_credentials_support import pair

from pluri_api.credentials.activation import PendingCredentialActivator
from pluri_api.credentials.connect_service import ConnectRequest, ConnectService
from pluri_api.credentials.envelope import EnvelopeOpener
from pluri_api.credentials.jobs import (
    LIST_LIMIT,
    MAX_ACTIVATIONS_PER_RUN,
    PENDING_MAX_AGE_MS,
    RETRY_SPACING_MS,
    CredentialJobs,
    ExpiryRunCounts,
    PendingRunCounts,
    PeriodicRunner,
)
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.notices import CredentialNotice, InMemoryNoticeSink, NoticeKind
from pluri_api.credentials.store import ActiveExpiry
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.domain.errors import ExchangeDown
from pluri_api.exchanges.hyperliquid.adapter import AgentApproval, AgentApprovalOutcome
from pluri_api.exchanges.session import AdapterSession

_NOW = 1_700_000_000_000
_DAY_MS = 86_400_000
_USER = "user-1"
_OX_HEX = re.compile(r"(?i)0x[0-9a-f]+")


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


class Clock:
    def __init__(self, now: int = _NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@dataclass
class StubAdapter:
    outcome: AgentApprovalOutcome = AgentApprovalOutcome.APPROVED
    valid_until_ms: int | None = _NOW + 30 * _DAY_MS
    error: BaseException | None = None
    calls: int = 0

    async def check_agent_approval(self, session: AdapterSession) -> AgentApproval:
        del session
        self.calls += 1
        if self.error is not None:
            raise self.error
        until = self.valid_until_ms if self.outcome is AgentApprovalOutcome.APPROVED else None
        return AgentApproval(self.outcome, until)


@dataclass
class StubRuntime:
    adapter: StubAdapter
    closed: int = 0

    async def aclose(self) -> None:
        self.closed += 1


@dataclass
class StubFactory:
    adapter: StubAdapter
    builds: int = 0

    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> StubRuntime:
        del exchange_code, environment, external_account_ref
        self.builds += 1
        return StubRuntime(self.adapter)


class CrashActivator:
    def __init__(self, inner: PendingCredentialActivator, crash_id: UUID) -> None:
        self.inner = inner
        self.crash_id = crash_id

    async def activate_pending(self, credential_id: UUID) -> object:
        if credential_id == self.crash_id:
            raise RuntimeError("activation crashed")
        return await self.inner.activate_pending(credential_id)

    def __repr__(self) -> str:
        return "CrashActivator()"


class CountingExpiryStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner
        self.seen = 0

    async def list_active_expiries(self, limit: int) -> list[ActiveExpiry]:
        rows = await self.inner.list_active_expiries(limit)
        return _CountingList(rows, self)

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


class _CountingList(list[ActiveExpiry]):
    def __init__(self, rows: list[ActiveExpiry], owner: CountingExpiryStore) -> None:
        super().__init__(rows)
        self._owner = owner

    def __iter__(self):
        for item in super().__iter__():
            self._owner.seen += 1
            yield item


def _hidden(blob: str, *values: str) -> None:
    for value in values:
        if value:
            assert value not in blob
        bare = value.removeprefix("0x")
        if len(bare) >= 16:
            assert bare not in blob
    assert _OX_HEX.search(blob) is None


def _assert_int_counts(counts: PendingRunCounts | ExpiryRunCounts) -> None:
    for item in fields(counts):
        value = getattr(counts, item.name)
        assert type(value) is int


async def _connect_pending(
    store: InMemoryCredentialStore,
    cipher: object,
    clock: Clock,
    user: str = _USER,
) -> tuple[UUID, UUID, str, str]:
    service = ConnectService(store, cipher, clock, uuid4)  # type: ignore[arg-type]
    agent_key, _agent = _fresh_key()
    _master_key, master = _fresh_key()
    request = ConnectRequest.model_validate(
        {
            "exchange_code": "hyperliquid",
            "environment": "testnet",
            "master_address": master,
            "agent_private_key": agent_key,
        }
    )
    result = await service.connect(user, request)
    return result.credential_id, result.account_id, agent_key, master


def _jobs(
    store: object,
    opener: EnvelopeOpener,
    factory: StubFactory,
    sink: InMemoryNoticeSink,
    clock: Clock,
    activator: object | None = None,
) -> CredentialJobs:
    worker = (
        PendingCredentialActivator(store, opener, factory, clock)  # type: ignore[arg-type]
        if activator is None
        else activator
    )
    return CredentialJobs(store, worker, sink, clock)  # type: ignore[arg-type]


async def test_pending_job_activates_a_pending_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    credential_id, _account_id, agent_key, master = await _connect_pending(
        store, cipher, clock
    )
    sink = InMemoryNoticeSink()
    factory = StubFactory(StubAdapter())
    jobs = _jobs(store, opener, factory, sink, clock)
    counts = await jobs.run_pending_once()
    assert counts.activated == 1
    assert counts.expired == 0
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "ACTIVE"
    _assert_int_counts(counts)
    _hidden(
        repr(jobs) + str(jobs) + repr(counts) + str(counts) + caplog.text,
        agent_key,
        master,
        str(credential_id),
    )


async def test_retry_later_is_spaced_then_retried() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    credential_id, _account_id, _key, _master = await _connect_pending(store, cipher, clock)
    adapter = StubAdapter(error=ExchangeDown("hyperliquid is unavailable"))
    jobs = _jobs(store, opener, StubFactory(adapter), InMemoryNoticeSink(), clock)
    first = await jobs.run_pending_once()
    assert first.retry_later == 1
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"
    second = await jobs.run_pending_once()
    assert second.skipped_spacing == 1
    assert second.retry_later == 0
    clock.now += RETRY_SPACING_MS
    adapter.error = None
    third = await jobs.run_pending_once()
    assert third.activated == 1
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "ACTIVE"


async def test_pending_run_caps_activations() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    ids: list[UUID] = []
    for index in range(MAX_ACTIVATIONS_PER_RUN + 1):
        credential_id, _account_id, _key, _master = await _connect_pending(
            store, cipher, clock, user=f"user-{index}"
        )
        ids.append(credential_id)
        clock.now += 1
    clock.now = _NOW + 100
    factory = StubFactory(StubAdapter())
    jobs = _jobs(store, opener, factory, InMemoryNoticeSink(), clock)
    counts = await jobs.run_pending_once()
    assert counts.activated == MAX_ACTIVATIONS_PER_RUN
    statuses = [store.credential_row(item).status for item in ids]  # type: ignore[union-attr]
    assert statuses.count("ACTIVE") == MAX_ACTIVATIONS_PER_RUN
    assert statuses.count("PENDING") == 1
    assert factory.builds == MAX_ACTIVATIONS_PER_RUN


async def test_stale_pending_is_expired() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    credential_id, _account_id, _key, _master = await _connect_pending(store, cipher, clock)
    clock.now += PENDING_MAX_AGE_MS + 1
    jobs = _jobs(store, opener, StubFactory(StubAdapter()), InMemoryNoticeSink(), clock)
    counts = await jobs.run_pending_once()
    assert counts.expired == 1
    assert counts.activated == 0
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "INVALID"


async def test_one_activation_crash_does_not_block_others() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    first, _a, _k1, _m1 = await _connect_pending(store, cipher, clock, user="user-a")
    clock.now += 1
    second, _b, _k2, _m2 = await _connect_pending(store, cipher, clock, user="user-b")
    factory = StubFactory(StubAdapter())
    inner = PendingCredentialActivator(store, opener, factory, clock)
    jobs = _jobs(
        store,
        opener,
        factory,
        InMemoryNoticeSink(),
        clock,
        activator=CrashActivator(inner, first),
    )
    counts = await jobs.run_pending_once()
    assert counts.errors == 1
    assert counts.activated == 1
    crashed = store.credential_row(first)
    other = store.credential_row(second)
    assert crashed is not None and crashed.status == "PENDING"
    assert other is not None and other.status == "ACTIVE"


async def _activate_with_expiry(
    store: InMemoryCredentialStore,
    cipher: object,
    clock: Clock,
    until: int | None,
    user: str = _USER,
) -> tuple[UUID, UUID, str, str]:
    credential_id, account_id, agent_key, master = await _connect_pending(
        store, cipher, clock, user=user
    )
    await store.activate(credential_id, until, clock.now)
    return credential_id, account_id, agent_key, master


async def test_expired_active_is_invalidated_and_notified_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    credential_id, account_id, agent_key, master = await _activate_with_expiry(
        store, cipher, clock, clock.now - 1
    )
    sink = InMemoryNoticeSink()
    jobs = _jobs(store, opener, StubFactory(StubAdapter()), sink, clock)
    first = await jobs.run_expiry_once()
    assert first.expired == 1
    assert first.warned == 0
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "INVALID"
    meta = (await store.list_metadata(_USER))[0]
    assert meta.account_status is AccountStatus.AUTH_FAILED
    assert len(sink.notices) == 1
    notice = sink.notices[0]
    assert notice.kind is NoticeKind.AGENT_EXPIRED
    assert notice.credential_id == credential_id
    assert notice.account_id == account_id
    assert notice.dedupe_key == f"{credential_id}:{NoticeKind.AGENT_EXPIRED}:0"
    second = await jobs.run_expiry_once()
    assert second.expired == 0
    assert len(sink.notices) == 1
    _assert_int_counts(first)
    _hidden(
        repr(jobs) + str(sink) + repr(notice) + str(notice) + caplog.text,
        agent_key,
        master,
        str(credential_id),
        str(account_id),
    )


async def test_warning_buckets_are_sent_once_as_the_clock_advances() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    until = _NOW + 14 * _DAY_MS
    credential_id, _account_id, _key, _master = await _activate_with_expiry(
        store, cipher, clock, until
    )
    sink = InMemoryNoticeSink()
    jobs = _jobs(store, opener, StubFactory(StubAdapter()), sink, clock)
    silent = await jobs.run_expiry_once()
    assert silent.warned == 0
    assert sink.notices == []
    expected = (
        (13, 14),
        (10, 14),
        (5, 7),
        (2, 3),
        (0, 1),
    )
    for days_left, bucket in expected:
        clock.now = until - days_left * _DAY_MS - (1 if days_left == 0 else 0)
        if days_left == 0:
            clock.now = until - 1
        first = await jobs.run_expiry_once()
        second = await jobs.run_expiry_once()
        if days_left == 10:
            assert first.warned == 0
        else:
            assert first.warned == 1
        assert second.warned == 0
        assert sink.notices[-1].kind is NoticeKind.AGENT_EXPIRING_SOON
        assert sink.notices[-1].dedupe_key == (
            f"{credential_id}:{NoticeKind.AGENT_EXPIRING_SOON}:{bucket}"
        )
    assert len(sink.notices) == 4
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "ACTIVE"


async def test_failing_sink_is_retried_and_not_remembered() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    until = _NOW + 10 * _DAY_MS
    await _activate_with_expiry(store, cipher, clock, until)
    sink = InMemoryNoticeSink()
    sink.arm_failure()
    jobs = _jobs(store, opener, StubFactory(StubAdapter()), sink, clock)
    first = await jobs.run_expiry_once()
    assert first.notice_failed == 1
    assert first.warned == 0
    assert sink.notices == []
    sink.clear_failure()
    second = await jobs.run_expiry_once()
    assert second.warned == 1
    assert second.notice_failed == 0
    assert len(sink.notices) == 1
    third = await jobs.run_expiry_once()
    assert third.warned == 0
    assert len(sink.notices) == 1


async def test_missing_expiry_is_counted_and_untouched() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    credential_id, _account_id, _key, _master = await _activate_with_expiry(
        store, cipher, clock, None
    )
    sink = InMemoryNoticeSink()
    jobs = _jobs(store, opener, StubFactory(StubAdapter()), sink, clock)
    counts = await jobs.run_expiry_once()
    assert counts.no_expiry == 1
    assert counts.expired == 0
    assert counts.warned == 0
    assert sink.notices == []
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "ACTIVE"
    assert row.agent_valid_until_ms is None


async def test_far_expiry_sends_nothing_and_stops_early() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    clock = Clock()
    await _activate_with_expiry(
        store, cipher, clock, _NOW + 2 * _DAY_MS, user="user-soon"
    )
    clock.now += 1
    await _activate_with_expiry(
        store, cipher, clock, _NOW + 20 * _DAY_MS, user="user-later"
    )
    clock.now += 1
    await _activate_with_expiry(
        store, cipher, clock, _NOW + 40 * _DAY_MS, user="user-far"
    )
    clock.now = _NOW + 10
    counting = CountingExpiryStore(store)
    sink = InMemoryNoticeSink()
    jobs = _jobs(counting, opener, StubFactory(StubAdapter()), sink, clock)
    counts = await jobs.run_expiry_once()
    assert counts.warned == 1
    assert len(sink.notices) == 1
    assert counting.seen == 2
    assert LIST_LIMIT == 200


async def test_runner_repeats_survives_failure_and_stops() -> None:
    stop = asyncio.Event()
    runs = {"n": 0}
    sleeps: list[float] = []

    async def job() -> None:
        runs["n"] += 1
        if runs["n"] == 1:
            raise RuntimeError("job exploded")
        if runs["n"] >= 3:
            stop.set()

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    await PeriodicRunner().run_forever(job, 5.0, stop, sleep=fake_sleep)
    assert runs["n"] == 3
    assert sleeps == [5.0, 5.0]


async def test_runner_never_overlaps_jobs() -> None:
    stop = asyncio.Event()
    current = 0
    peak = 0
    runs = 0

    async def job() -> None:
        nonlocal current, peak, runs
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0)
        current -= 1
        runs += 1
        if runs >= 3:
            stop.set()

    async def fake_sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    await PeriodicRunner().run_forever(job, 0.0, stop, sleep=fake_sleep)
    assert peak == 1
    assert runs == 3


async def test_runner_cancellation_propagates() -> None:
    started = asyncio.Event()

    async def job() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        PeriodicRunner().run_forever(job, 1.0, asyncio.Event())
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_runner_logs_only_the_fixed_failure_word(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    stop = asyncio.Event()

    async def job() -> None:
        stop.set()
        raise RuntimeError("secret-detail-should-not-log")

    await PeriodicRunner().run_forever(job, 1.0, stop, sleep=_noop_sleep)
    assert "JOB_FAILED" in caplog.text
    assert "secret-detail-should-not-log" not in caplog.text
    _hidden(caplog.text + repr(PeriodicRunner()))


async def _noop_sleep(_seconds: float) -> None:
    return None


def test_notice_and_sink_reprs_show_nothing() -> None:
    notice = CredentialNotice(
        kind=NoticeKind.AGENT_EXPIRED,
        user_id="user-1",
        account_id=uuid4(),
        credential_id=uuid4(),
        days_left=0,
        dedupe_key="hidden",
    )
    rendered = repr(notice) + str(notice) + repr(InMemoryNoticeSink())
    assert rendered == "CredentialNotice()CredentialNotice()InMemoryNoticeSink()"
    assert notice.user_id not in rendered
    assert notice.dedupe_key not in rendered
    assert str(notice.account_id) not in rendered
