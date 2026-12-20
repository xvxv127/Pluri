"""Session provider tests. Memory store and fake key service. No network."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from tests.engine.executor_support import make_executor, make_order, plan_intent, store_action
from tests.test_credentials_support import pair

from pluri_api.credentials.context import CredentialContext, context_for_record
from pluri_api.credentials.envelope import EnvelopeOpener, SealedSecret
from pluri_api.credentials.errors import DecryptionFailed, SessionUnavailable
from pluri_api.credentials.fake_key_service import FakeFault, FakeKeyService, KeyServiceRole
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.session_provider import (
    CredentialSessionProvider,
    HyperliquidRuntimeFactory,
)
from pluri_api.credentials.store import StoredCredentialForSession
from pluri_api.credentials.store_errors import (
    AmbiguousActiveCredential,
    CredentialUnavailable,
)
from pluri_api.domain.enums import ExchangeEnvironment, OrderStatus
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import LegSessionProvider, ResultCode
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.models import Leg
from pluri_api.engine.recovery import LookupSessionProvider
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME
from pluri_api.exchanges.session import AdapterSession

USER = "user-1"
OTHER = "user-2"
NOW = 1_000
SCHEMA = "hyperliquid.agent.v1"
ACCOUNT_REF = "acct-1"
EXCHANGE = "hyperliquid"
VENUE = "0x" + ("ab" * 20)
AGENT_KEY = "test-agent-key-" + ("k" * 24)
TESTNET_ONLY = frozenset({ExchangeEnvironment.TESTNET})


def _clock() -> int:
    return NOW + 50


@dataclass
class FakeRuntime:
    adapter: object
    closed: int = 0

    async def aclose(self) -> None:
        self.closed += 1


@dataclass
class FakeRuntimeFactory:
    builds: int = 0
    runtimes: list[FakeRuntime] = field(default_factory=list)
    adapter: object = field(default_factory=object)

    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> FakeRuntime:
        del exchange_code, environment, external_account_ref
        self.builds += 1
        runtime = FakeRuntime(self.adapter)
        self.runtimes.append(runtime)
        return runtime


class RecordingAdapter:
    """SIMULATED adapter. Records the session it receives."""

    def __init__(self) -> None:
        self.sessions: list[AdapterSession] = []
        self.calls = 0

    async def place_order(self, session: AdapterSession, intent: object) -> object:
        self.calls += 1
        self.sessions.append(session)
        secret = session.secrets[AGENT_SECRET_NAME].get_secret_value()
        assert secret == AGENT_KEY
        return make_order(intent, status=OrderStatus.FILLED, filled=intent.quantity)  # type: ignore[arg-type]

    async def get_order_by_client_id(
        self, session: AdapterSession, instrument: object, client_order_id: str
    ) -> None:
        del instrument, client_order_id
        self.sessions.append(session)
        secret = session.secrets[AGENT_SECRET_NAME].get_secret_value()
        assert secret == AGENT_KEY
        return None


class CountingHandle:
    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.unwraps = 0

    def unwrap_data_key(self, *args: object, **kwargs: object) -> bytes:
        self.unwraps += 1
        return self.inner.unwrap_data_key(*args, **kwargs)  # type: ignore[no-any-return]


class AuditOrderHandle:
    def __init__(self, inner: object, store: InMemoryCredentialStore) -> None:
        self.inner = inner
        self.store = store
        self.saw_audit = False

    def unwrap_data_key(self, *args: object, **kwargs: object) -> bytes:
        actions = [row.action for row in self.store.audit_rows()]
        self.saw_audit = "SESSION_OPEN" in actions
        return self.inner.unwrap_data_key(*args, **kwargs)  # type: ignore[no-any-return]


class StoreDouble:
    def __init__(self, stored: StoredCredentialForSession | BaseException) -> None:
        self.stored = stored

    async def open_for_session(
        self, *args: object, **kwargs: object
    ) -> StoredCredentialForSession:
        del args, kwargs
        if isinstance(self.stored, BaseException):
            raise self.stored
        return self.stored


def _context(account_id: UUID, record_id: UUID) -> CredentialContext:
    return context_for_record(
        USER,
        account_id,
        EXCHANGE,
        ExchangeEnvironment.TESTNET,
        record_id,
        1,
        1,
    )


async def _ready(
    *,
    environment: ExchangeEnvironment = ExchangeEnvironment.TESTNET,
    schema_name: str = SCHEMA,
    secrets: dict[str, SecretStr] | None = None,
    valid_until: int | None = NOW + 10_000,
    activate: bool = True,
) -> tuple[InMemoryCredentialStore, FakeKeyService, UUID, UUID, SealedSecret]:
    store = InMemoryCredentialStore()
    service, cipher, _opener = pair()
    account_id = await store.create_account(
        USER, ACCOUNT_REF, EXCHANGE, VENUE, environment, None, NOW
    )
    record_id = uuid4()
    payload = secrets if secrets is not None else {"agent_private_key": SecretStr(AGENT_KEY)}
    sealed = cipher.seal_secret(payload, _context(account_id, record_id))
    await store.put(USER, account_id, record_id, sealed, schema_name, NOW)
    if activate:
        await store.activate(record_id, valid_until, NOW + 1)
    return store, service, account_id, record_id, sealed


def _provider(
    store: object,
    service: FakeKeyService,
    factory: FakeRuntimeFactory | None = None,
    opener: EnvelopeOpener | None = None,
) -> tuple[CredentialSessionProvider, FakeRuntimeFactory]:
    runtime_factory = factory or FakeRuntimeFactory(adapter=RecordingAdapter())
    session_opener = opener or EnvelopeOpener(service.handle(KeyServiceRole.WORKER))
    provider = CredentialSessionProvider(
        store,  # type: ignore[arg-type]
        session_opener,
        runtime_factory,
        _clock,
    )
    return provider, runtime_factory


def _forbidden(sealed: SealedSecret, account_id: UUID, record_id: UUID) -> list[str]:
    return [
        AGENT_KEY,
        VENUE,
        sealed.ciphertext.hex(),
        sealed.nonce.hex(),
        sealed.wrapped_dek.hex(),
        str(account_id),
        str(record_id),
        USER,
        ACCOUNT_REF,
    ]


def _leg(request_id: UUID, leg_id: UUID, account_ref: str, exchange_code: str) -> Leg:
    return Leg(
        request_id=request_id,
        leg_id=leg_id,
        account_ref=account_ref,
        exchange_code=exchange_code,
        quantity=plan_intent(exchange_code=exchange_code).quantity,
        status=LegStatus.PENDING,
        filled_quantity=Decimal("0"),
    )


async def test_full_path_opens_mapped_session() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    adapter = RecordingAdapter()
    provider, factory = _provider(store, service, FakeRuntimeFactory(adapter=adapter))
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE) as (opened, session):
        assert opened is adapter
        assert session.account_ref == ACCOUNT_REF
        assert session.exchange_code == EXCHANGE
        assert session.environment is ExchangeEnvironment.TESTNET
        assert session.secrets[AGENT_SECRET_NAME].get_secret_value() == AGENT_KEY
    assert factory.builds == 1
    await provider.aclose()


async def test_executor_and_lookup_use_the_same_provider(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, service, account_id, record_id, sealed = await _ready()
    adapter = RecordingAdapter()
    provider, _factory = _provider(store, service, FakeRuntimeFactory(adapter=adapter))
    writer: LegSessionProvider = provider
    lookup: LookupSessionProvider = provider
    assert writer is provider
    assert lookup is provider
    repo = InMemoryEngineRepository()
    request_id = uuid4()
    leg_id = uuid4()
    leg = _leg(request_id, leg_id, ACCOUNT_REF, EXCHANGE)
    await store_action(repo, request_id, (leg,))
    executor = make_executor(repo, provider)  # type: ignore[arg-type]
    caplog.set_level(logging.DEBUG)
    report = await executor.send_leg(USER, leg_id, {leg_id: plan_intent(exchange_code=EXCHANGE)})
    assert report.result is ResultCode.SENT_RECORDED
    assert adapter.calls == 1
    stored_leg = await repo.get_leg(USER, leg_id)
    events = await repo.list_events(USER, leg_id)
    rendered = repr(report) + str(report) + repr(stored_leg) + str(stored_leg) + caplog.text
    for event in events:
        rendered += repr(event) + str(event)
    rendered += repr(provider)
    assert AGENT_KEY not in rendered
    assert sealed.ciphertext.hex() not in rendered
    assert sealed.nonce.hex() not in rendered
    assert sealed.wrapped_dek.hex() not in rendered
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE) as (opened, session):
        found = await opened.get_order_by_client_id(session, None, "abc")  # type: ignore[union-attr]
        assert found is None
    await provider.aclose()


@pytest.mark.parametrize(
    "kind",
    [
        "wrong_user",
        "wrong_account",
        "wrong_exchange",
        "revoked",
        "invalid",
        "pending",
        "missing",
        "two_active",
        "live",
        "expired",
        "unknown_schema",
        "missing_field",
        "extra_field",
        "unavailable",
        "denied",
        "timeout",
        "tampered",
        "moved",
    ],
)
async def test_refusals_are_provider_unavailable(kind: str) -> None:
    store, service, account_id, record_id, sealed = await _ready(
        activate=kind != "pending",
        schema_name="other.schema.v1" if kind == "unknown_schema" else SCHEMA,
        secrets=(
            {"other_field": SecretStr(AGENT_KEY)}
            if kind == "missing_field"
            else (
                {
                    "agent_private_key": SecretStr(AGENT_KEY),
                    "extra": SecretStr("extra-field-value"),
                }
                if kind == "extra_field"
                else None
            )
        ),
        valid_until=NOW if kind == "expired" else NOW + 10_000,
        environment=ExchangeEnvironment.LIVE if kind == "live" else ExchangeEnvironment.TESTNET,
    )
    if kind == "revoked":
        await store.revoke(USER, record_id, NOW + 2, "USER", USER)
    if kind == "invalid":
        await store.invalidate(record_id, "GATE_FAILED", NOW + 2)
    if kind == "two_active":
        store.force_two_active_for_test(account_id)
    if kind == "tampered":
        row = store.credential_row(record_id)
        assert row is not None
        row.ciphertext = bytes([row.ciphertext[0] ^ 1]) + row.ciphertext[1:]
    open_ref = ACCOUNT_REF
    if kind == "moved":
        other_id = await store.create_account(
            USER,
            "acct-2",
            EXCHANGE,
            "0x" + ("cd" * 20),
            ExchangeEnvironment.TESTNET,
            None,
            NOW,
        )
        moved_id = uuid4()
        await store.put(USER, other_id, moved_id, sealed, SCHEMA, NOW + 3)
        await store.activate(moved_id, NOW + 10_000, NOW + 4)
        open_ref = "acct-2"
    if kind in {"unavailable", "denied", "timeout"}:
        service.inject_fault(
            {
                "unavailable": FakeFault.UNAVAILABLE,
                "denied": FakeFault.DENIED,
                "timeout": FakeFault.TIMEOUT,
            }[kind]
        )
    if kind == "missing":
        store = InMemoryCredentialStore()
    user = OTHER if kind == "wrong_user" else USER
    account_ref = "missing" if kind == "wrong_account" else open_ref
    exchange = "other" if kind == "wrong_exchange" else EXCHANGE
    adapter = RecordingAdapter()
    provider, _factory = _provider(store, service, FakeRuntimeFactory(adapter=adapter))
    repo = InMemoryEngineRepository()
    request_id = uuid4()
    leg_id = uuid4()
    leg = _leg(request_id, leg_id, account_ref, exchange)
    await store_action(repo, request_id, (leg,), user_id=user)
    executor = make_executor(repo, provider)  # type: ignore[arg-type]
    report = await executor.send_leg(user, leg_id, {leg_id: plan_intent(exchange_code=exchange)})
    assert report.result is ResultCode.PROVIDER_UNAVAILABLE
    assert adapter.calls == 0
    if kind == "live":
        assert "SESSION_OPEN" not in [row.action for row in store.audit_rows()]
    await provider.aclose()


class BoomFactory:
    async def build(
        self,
        exchange_code: str,
        environment: ExchangeEnvironment,
        external_account_ref: str,
    ) -> FakeRuntime:
        del exchange_code, environment, external_account_ref
        raise RuntimeError("factory down")


async def test_runtime_factory_failure_never_unwraps() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    handle = CountingHandle(service.handle(KeyServiceRole.WORKER))
    provider = CredentialSessionProvider(
        store,
        EnvelopeOpener(handle),  # type: ignore[arg-type]
        BoomFactory(),
        _clock,
    )
    with pytest.raises(SessionUnavailable):
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    assert handle.unwraps == 0
    await provider.aclose()


async def test_session_open_audit_precedes_unwrap() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    handle = AuditOrderHandle(service.handle(KeyServiceRole.WORKER), store)
    provider, _factory = _provider(
        store, service, opener=EnvelopeOpener(handle)  # type: ignore[arg-type]
    )
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE) as (_adapter, _session):
        assert handle.saw_audit is True
    await provider.aclose()


async def test_audit_failure_never_unwraps() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    handle = CountingHandle(service.handle(KeyServiceRole.WORKER))
    store.arm_audit_failure()
    provider, _factory = _provider(
        store, service, opener=EnvelopeOpener(handle)  # type: ignore[arg-type]
    )
    with pytest.raises(SessionUnavailable):
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    assert handle.unwraps == 0
    await provider.aclose()


async def test_decrypt_every_open_and_build_runtime_once() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    handle = CountingHandle(service.handle(KeyServiceRole.WORKER))
    factory = FakeRuntimeFactory(adapter=RecordingAdapter())
    provider, _factory = _provider(
        store, service, factory, opener=EnvelopeOpener(handle)  # type: ignore[arg-type]
    )
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
        pass
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
        pass
    assert handle.unwraps == 2

    async def _one() -> None:
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            await asyncio.sleep(0)

    factory.builds = 0
    provider._runtimes.clear()
    await asyncio.gather(*[_one() for _ in range(20)])
    assert factory.builds == 1
    blob = _walk(provider)
    assert AGENT_KEY not in blob
    assert "SecretStr" not in blob
    await provider.aclose()


def _walk(value: object, depth: int = 0) -> str:
    rendered = repr(type(value).__name__)
    if isinstance(value, SecretStr):
        rendered += value.get_secret_value()
    elif isinstance(value, bytes | bytearray):
        rendered += bytes(value).hex()
    else:
        rendered += repr(value)
    if depth >= 1:
        return rendered
    if isinstance(value, dict):
        for item in value.values():
            rendered += _walk(item, depth + 1)
    elif hasattr(value, "__dict__"):
        for item in vars(value).values():
            rendered += _walk(item, depth + 1)
    return rendered


async def test_exit_drops_session_and_aclose_refuses() -> None:
    store, service, _account_id, _record_id, _sealed = await _ready()
    factory = FakeRuntimeFactory(adapter=RecordingAdapter())
    provider, _factory = _provider(store, service, factory)
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE) as (_adapter, session):
        held = session
    del held
    assert AGENT_KEY not in _walk(provider)
    with pytest.raises(RuntimeError):
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise RuntimeError("boom")
    assert AGENT_KEY not in _walk(provider)

    async def _cancel() -> None:
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _cancel()
    assert AGENT_KEY not in _walk(provider)
    await provider.aclose()
    await provider.aclose()
    assert factory.runtimes[0].closed == 1
    with pytest.raises(SessionUnavailable):
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")


class FailTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        del request
        raise AssertionError("network request sent")

    async def aclose(self) -> None:
        self.closed = True


async def test_hyperliquid_factory_builds_without_network() -> None:
    factory = HyperliquidRuntimeFactory(
        info_transport=FailTransport(),
        exchange_transport=FailTransport(),
        clock_ms=_clock,
    )
    runtime = await factory.build(EXCHANGE, ExchangeEnvironment.TESTNET, VENUE)
    assert runtime.adapter is not None
    await runtime.aclose()
    await runtime.aclose()
    with pytest.raises(CredentialUnavailable):
        await factory.build(EXCHANGE, ExchangeEnvironment.LIVE, VENUE)


async def test_malformed_account_ref_closes_both_clients() -> None:
    info_transport = FailTransport()
    exchange_transport = FailTransport()
    factory = HyperliquidRuntimeFactory(
        info_transport=info_transport,
        exchange_transport=exchange_transport,
        clock_ms=_clock,
    )
    with pytest.raises(Exception) as caught:
        await factory.build(EXCHANGE, ExchangeEnvironment.TESTNET, "not-an-address")
    rendered = repr(caught.value) + str(caught.value)
    assert "not-an-address" not in rendered
    assert VENUE not in rendered
    assert info_transport.closed is True
    assert exchange_transport.closed is True


async def test_helper_context_opens_and_uppercase_uuid_fails() -> None:
    store, service, account_id, record_id, sealed = await _ready()
    while str(account_id).upper() == str(account_id) and str(record_id).upper() == str(
        record_id
    ):
        store, service, account_id, record_id, sealed = await _ready()
    provider, _factory = _provider(store, service)
    async with provider.open(USER, ACCOUNT_REF, EXCHANGE) as (_adapter, session):
        assert session.secrets[AGENT_SECRET_NAME].get_secret_value() == AGENT_KEY
    await provider.aclose()
    opener = EnvelopeOpener(service.handle(KeyServiceRole.WORKER))
    uppercase = CredentialContext(
        user_id=USER,
        account_id=str(account_id).upper(),
        exchange_code=EXCHANGE,
        environment=ExchangeEnvironment.TESTNET,
        record_id=str(record_id).upper(),
        schema_version=1,
        credential_version=1,
    )
    with pytest.raises(DecryptionFailed):
        opener.open_secret(sealed, uppercase)


async def test_ambiguous_active_logs_class_name_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, service, account_id, record_id, sealed = await _ready()
    store.force_two_active_for_test(account_id)
    provider, _factory = _provider(store, service)
    caplog.set_level(logging.WARNING)
    with pytest.raises(AmbiguousActiveCredential):
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert warnings == ["AmbiguousActiveCredential"]
    for item in _forbidden(sealed, account_id, record_id):
        assert item not in "".join(warnings)
    await provider.aclose()


async def test_store_mismatch_and_unknown_errors_are_safe() -> None:
    store, service, account_id, record_id, sealed = await _ready()
    stored = await store.open_for_session(USER, ACCOUNT_REF, EXCHANGE, NOW + 2, TESTNET_ONLY)
    mismatched = replace(stored, user_id=OTHER)
    provider, _factory = _provider(StoreDouble(mismatched), service)
    with pytest.raises(CredentialUnavailable) as caught:
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    rendered = repr(caught.value) + str(caught.value)
    for item in _forbidden(sealed, account_id, record_id):
        assert item not in rendered
    broken, _factory = _provider(StoreDouble(RuntimeError("db down")), service)
    with pytest.raises(SessionUnavailable) as failed:
        async with broken.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    text = repr(failed.value) + str(failed.value)
    assert text == "SessionUnavailable()session unavailable"
    for item in _forbidden(sealed, account_id, record_id):
        assert item not in text
    await provider.aclose()
    await broken.aclose()


async def test_provider_errors_hide_secrets(caplog: pytest.LogCaptureFixture) -> None:
    store, service, account_id, record_id, sealed = await _ready()
    row = store.credential_row(record_id)
    assert row is not None
    row.ciphertext = bytes([row.ciphertext[0] ^ 1]) + row.ciphertext[1:]
    provider, _factory = _provider(store, service)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(DecryptionFailed) as caught:
        async with provider.open(USER, ACCOUNT_REF, EXCHANGE):
            raise AssertionError("yielded")
    rendered = repr(caught.value) + str(caught.value) + caplog.text + repr(provider)
    for item in _forbidden(sealed, account_id, record_id):
        assert item not in rendered
    await provider.aclose()
