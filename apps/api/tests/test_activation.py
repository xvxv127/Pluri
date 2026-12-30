"""Pending credential activation. Memory store and fakes. No network."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.test_credentials_support import pair

from pluri_api.credentials.activation import ActivationOutcome, PendingCredentialActivator
from pluri_api.credentials.connect_service import ConnectRequest, ConnectService
from pluri_api.credentials.context import CredentialContext, context_for_record
from pluri_api.credentials.envelope import EnvelopeOpener, SealedSecret
from pluri_api.credentials.fake_key_service import FakeFault, FakeKeyService
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.session_provider import HYPERLIQUID_AGENT_SCHEMA
from pluri_api.credentials.store_errors import CredentialStorageBusy
from pluri_api.domain.enums import AccountStatus, ExchangeEnvironment
from pluri_api.domain.errors import ExchangeDown
from pluri_api.exchanges.hyperliquid.adapter import AgentApproval, AgentApprovalOutcome
from pluri_api.exchanges.session import AdapterSession

_NOW = 1_700_000_000_000
_EXPIRY = _NOW + 30 * 86_400_000
_USER = "user-1"
_TESTNET_ONLY = frozenset({ExchangeEnvironment.TESTNET})


def _fresh_key() -> tuple[str, str]:
    account = Account.create()
    key = "0x" + account.key.hex().removeprefix("0x")
    return key, account.address


def _clock() -> int:
    return _NOW


@dataclass
class StubAdapter:
    outcome: AgentApprovalOutcome = AgentApprovalOutcome.APPROVED
    valid_until_ms: int | None = _EXPIRY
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
    runtimes: list[StubRuntime] = field(default_factory=list)

    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> StubRuntime:
        del exchange_code, environment, external_account_ref
        self.builds += 1
        runtime = StubRuntime(self.adapter)
        self.runtimes.append(runtime)
        return runtime


class CountingOpener:
    def __init__(self, inner: EnvelopeOpener) -> None:
        self.inner = inner
        self.opens = 0

    def open_secret(
        self, sealed: SealedSecret, context: CredentialContext
    ) -> dict[str, SecretStr]:
        self.opens += 1
        return self.inner.open_secret(sealed, context)


class BusyStore:
    def __init__(self, inner: InMemoryCredentialStore) -> None:
        self.inner = inner

    async def get_pending(self, credential_id: UUID) -> object:
        del credential_id
        raise CredentialStorageBusy()

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


def _hidden(blob: str, *values: str) -> None:
    for value in values:
        if value:
            assert value not in blob
        bare = value.removeprefix("0x")
        if len(bare) >= 16:
            assert bare not in blob


def _assert_closed(factory: StubFactory) -> None:
    assert factory.builds == len(factory.runtimes)
    assert all(runtime.closed == 1 for runtime in factory.runtimes)


async def _pending_via_connect() -> tuple[
    InMemoryCredentialStore,
    FakeKeyService,
    EnvelopeOpener,
    UUID,
    str,
    str,
    str,
]:
    store = InMemoryCredentialStore()
    keys, cipher, opener = pair()
    service = ConnectService(store, cipher, _clock, uuid4)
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
    result = await service.connect(_USER, request)
    return store, keys, opener, result.credential_id, result.account_id, agent_key, master


def _activator(
    store: object,
    opener: object,
    factory: StubFactory,
) -> PendingCredentialActivator:
    return PendingCredentialActivator(store, opener, factory, _clock)  # type: ignore[arg-type]


async def test_connect_then_activate_opens_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store, _keys, opener, credential_id, _account_id, agent_key, master = (
        await _pending_via_connect()
    )
    adapter = StubAdapter()
    factory = StubFactory(adapter)
    activator = _activator(store, opener, factory)
    outcome = await activator.activate_pending(credential_id)
    assert outcome is ActivationOutcome.ACTIVATED
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "ACTIVE"
    assert row.agent_valid_until_ms == _EXPIRY
    meta = (await store.list_metadata(_USER))[0]
    opened = await store.open_for_session(
        _USER, meta.account_ref, "hyperliquid", _NOW + 1, _TESTNET_ONLY
    )
    assert opened.record_id == credential_id
    assert opened.agent_valid_until_ms == _EXPIRY
    _assert_closed(factory)
    _hidden(
        repr(activator) + str(activator) + str(outcome) + caplog.text,
        agent_key,
        master,
    )


async def test_approval_failures_invalidate_with_reason() -> None:
    cases = (
        (AgentApprovalOutcome.NOT_LISTED, "AGENT_NOT_APPROVED"),
        (AgentApprovalOutcome.EXPIRED, "AGENT_EXPIRED"),
        (AgentApprovalOutcome.NO_EXPIRY_INFO, "AGENT_NO_EXPIRY"),
        (AgentApprovalOutcome.ACCOUNT_MODE_UNSUPPORTED, "ACCOUNT_MODE"),
        (AgentApprovalOutcome.KEY_UNUSABLE, "UNREADABLE"),
    )
    for outcome, reason in cases:
        store, _keys, opener, credential_id, _account_id, _key, _master = (
            await _pending_via_connect()
        )
        factory = StubFactory(StubAdapter(outcome=outcome, valid_until_ms=None))
        result = await _activator(store, opener, factory).activate_pending(credential_id)
        assert result is ActivationOutcome.INVALIDATED
        row = store.credential_row(credential_id)
        assert row is not None
        assert row.status == "INVALID"
        assert any(
            item.action == "INVALIDATE" and item.detail_code == reason
            for item in store.audit_rows()
        )
        _assert_closed(factory)
        meta = (await store.list_metadata(_USER))[0]
        assert meta.account_status is AccountStatus.DISCONNECTED
        assert meta.credential_status == "INVALID"


async def test_main_wallet_key_makes_no_exchange_call() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    agent_key, master = _fresh_key()
    account_id = await store.create_account(
        _USER,
        "acct_direct",
        "hyperliquid",
        master.lower(),
        ExchangeEnvironment.TESTNET,
        None,
        _NOW,
    )
    record_id = uuid4()
    context = context_for_record(
        _USER,
        account_id,
        "hyperliquid",
        ExchangeEnvironment.TESTNET,
        record_id,
        1,
        1,
    )
    sealed = cipher.seal_secret({"agent_private_key": SecretStr(agent_key)}, context)
    await store.put(_USER, account_id, record_id, sealed, HYPERLIQUID_AGENT_SCHEMA, _NOW)
    adapter = StubAdapter()
    factory = StubFactory(adapter)
    outcome = await _activator(store, opener, factory).activate_pending(record_id)
    assert outcome is ActivationOutcome.INVALIDATED
    assert adapter.calls == 0
    assert factory.builds == 0
    row = store.credential_row(record_id)
    assert row is not None
    assert row.status == "INVALID"
    assert any(item.detail_code == "MAIN_WALLET_KEY" for item in store.audit_rows())


async def test_transient_failures_leave_pending() -> None:
    store, keys, opener, credential_id, _account_id, _key, _master = (
        await _pending_via_connect()
    )
    factory = StubFactory(StubAdapter(error=ExchangeDown("hyperliquid is unavailable")))
    outcome = await _activator(store, opener, factory).activate_pending(credential_id)
    assert outcome is ActivationOutcome.RETRY_LATER
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"
    _assert_closed(factory)

    keys.inject_fault(FakeFault.UNAVAILABLE)
    factory2 = StubFactory(StubAdapter())
    later = await _activator(store, opener, factory2).activate_pending(credential_id)
    assert later is ActivationOutcome.RETRY_LATER
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"
    assert factory2.builds == 0

    keys.inject_fault(None)
    busy = BusyStore(store)
    outcome_busy = await _activator(
        busy, opener, StubFactory(StubAdapter())
    ).activate_pending(credential_id)
    assert outcome_busy is ActivationOutcome.RETRY_LATER
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"


async def test_tampered_ciphertext_or_wrong_context_is_unreadable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store, _keys, opener, credential_id, _account_id, agent_key, master = (
        await _pending_via_connect()
    )
    row = store.credential_row(credential_id)
    assert row is not None
    row.ciphertext = row.ciphertext[:-1] + bytes([row.ciphertext[-1] ^ 0x01])
    factory = StubFactory(StubAdapter())
    activator = _activator(store, opener, factory)
    outcome = await activator.activate_pending(credential_id)
    assert outcome is ActivationOutcome.INVALIDATED
    stored = store.credential_row(credential_id)
    assert stored is not None
    assert stored.status == "INVALID"
    assert any(item.detail_code == "UNREADABLE" for item in store.audit_rows())
    assert factory.builds == 0
    _hidden(repr(activator) + str(activator) + caplog.text, agent_key, master)

    store2, _keys2, opener2, credential_id2, _account2, agent_key2, master2 = (
        await _pending_via_connect()
    )
    row2 = store2.credential_row(credential_id2)
    assert row2 is not None
    row2.credential_version = row2.credential_version + 1
    factory2 = StubFactory(StubAdapter())
    activator2 = _activator(store2, opener2, factory2)
    outcome2 = await activator2.activate_pending(credential_id2)
    assert outcome2 is ActivationOutcome.INVALIDATED
    stored2 = store2.credential_row(credential_id2)
    assert stored2 is not None
    assert stored2.status == "INVALID"
    assert any(item.detail_code == "UNREADABLE" for item in store2.audit_rows())
    assert factory2.builds == 0
    _hidden(repr(activator2) + str(activator2) + caplog.text, agent_key2, master2)


async def test_second_call_after_terminal_state_is_nothing() -> None:
    store, _keys, opener, credential_id, _account_id, _key, _master = (
        await _pending_via_connect()
    )
    factory = StubFactory(StubAdapter())
    activator = _activator(store, opener, factory)
    assert await activator.activate_pending(credential_id) is ActivationOutcome.ACTIVATED
    assert await activator.activate_pending(credential_id) is ActivationOutcome.NOTHING_TO_DO
    _assert_closed(factory)

    store2, _keys2, opener2, credential_id2, *_rest = await _pending_via_connect()
    factory2 = StubFactory(StubAdapter(outcome=AgentApprovalOutcome.NOT_LISTED))
    activator2 = _activator(store2, opener2, factory2)
    assert await activator2.activate_pending(credential_id2) is ActivationOutcome.INVALIDATED
    assert await activator2.activate_pending(credential_id2) is ActivationOutcome.NOTHING_TO_DO
    _assert_closed(factory2)


async def test_wrong_environment_or_schema_does_not_open_secret() -> None:
    store = InMemoryCredentialStore()
    _keys, cipher, opener = pair()
    counter = CountingOpener(opener)
    agent_key, _agent = _fresh_key()
    _master_key, master = _fresh_key()

    live_id = await store.create_account(
        _USER,
        "acct_live",
        "hyperliquid",
        master.lower(),
        ExchangeEnvironment.LIVE,
        None,
        _NOW,
    )
    live_record = uuid4()
    live_ctx = context_for_record(
        _USER, live_id, "hyperliquid", ExchangeEnvironment.LIVE, live_record, 1, 1
    )
    live_sealed = cipher.seal_secret({"agent_private_key": SecretStr(agent_key)}, live_ctx)
    await store.put(_USER, live_id, live_record, live_sealed, HYPERLIQUID_AGENT_SCHEMA, _NOW)
    factory = StubFactory(StubAdapter())
    outcome = await _activator(store, counter, factory).activate_pending(live_record)
    assert outcome is ActivationOutcome.INVALIDATED
    assert counter.opens == 0
    assert factory.builds == 0
    assert any(item.detail_code == "ENVIRONMENT_NOT_ALLOWED" for item in store.audit_rows())

    other_id = await store.create_account(
        "user-2",
        "acct_schema",
        "hyperliquid",
        master.lower(),
        ExchangeEnvironment.TESTNET,
        None,
        _NOW,
    )
    other_record = uuid4()
    other_ctx = context_for_record(
        "user-2",
        other_id,
        "hyperliquid",
        ExchangeEnvironment.TESTNET,
        other_record,
        1,
        1,
    )
    other_sealed = cipher.seal_secret({"agent_private_key": SecretStr(agent_key)}, other_ctx)
    await store.put("user-2", other_id, other_record, other_sealed, "other.schema.v1", _NOW)
    outcome2 = await _activator(store, counter, factory).activate_pending(other_record)
    assert outcome2 is ActivationOutcome.INVALIDATED
    assert counter.opens == 0
    assert factory.builds == 0
    assert any(item.detail_code == "SCHEMA_NOT_SUPPORTED" for item in store.audit_rows())


async def test_key_service_timeout_and_denied_leave_pending() -> None:
    store, keys, opener, credential_id, *_rest = await _pending_via_connect()
    keys.inject_fault(FakeFault.TIMEOUT)
    outcome = await _activator(
        store, opener, StubFactory(StubAdapter())
    ).activate_pending(credential_id)
    assert outcome is ActivationOutcome.RETRY_LATER
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"

    keys.inject_fault(FakeFault.DENIED)
    denied = await _activator(
        store, opener, StubFactory(StubAdapter())
    ).activate_pending(credential_id)
    assert denied is ActivationOutcome.RETRY_LATER
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"


async def test_audit_failure_retries_without_opening_secret() -> None:
    store, _keys, opener, credential_id, _account_id, _key, _master = (
        await _pending_via_connect()
    )
    counter = CountingOpener(opener)
    store.arm_audit_failure()
    factory = StubFactory(StubAdapter())
    outcome = await _activator(store, counter, factory).activate_pending(credential_id)
    assert outcome is ActivationOutcome.RETRY_LATER
    assert counter.opens == 0
    assert factory.builds == 0
    row = store.credential_row(credential_id)
    assert row is not None
    assert row.status == "PENDING"


async def test_missing_credential_is_nothing_to_do() -> None:
    store = InMemoryCredentialStore()
    _keys, _cipher, opener = pair()
    factory = StubFactory(StubAdapter())
    outcome = await _activator(store, opener, factory).activate_pending(uuid4())
    assert outcome is ActivationOutcome.NOTHING_TO_DO
    assert factory.builds == 0
