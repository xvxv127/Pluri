"""Pause checks on every send path. SIMULATED fakes only. No network."""

from __future__ import annotations

import logging
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    OTHER_USER,
    USER,
    FakeClock,
    FakeProvider,
    FakeSleeper,
    make_executor,
    make_order,
    pending_exec_leg,
    plan_intent,
    store_action,
)
from tests.engine.recovery_support import (
    LEG as RECOVERY_LEG,
)
from tests.engine.recovery_support import (
    READY,
    LookupProvider,
    ScriptedLookup,
    make_job,
    make_lookup_order,
    seed_unclear,
)
from tests.engine.test_executor_close import _position
from tests.engine.test_recovery_ops import (
    LEG as OPS_LEG,
)
from tests.engine.test_recovery_ops import (
    REQUEST as OPS_REQUEST,
)
from tests.engine.test_recovery_ops import (
    ScriptedOpsRead,
    _seed_unclear,
    make_ops_job,
)
from tests.engine.test_resend import FakePreflight, _seed_rejected
from tests.engine.tracking_support import make_tracker, seed_open
from tests.pause_support import (
    DenyAllGate,
    FirstAllowThenDenyGate,
    FirstAllowThenHangGate,
    HangGate,
    RaisingGate,
    SecondCheckAdvancesClockGate,
)
from tests.test_credentials_support import pair

from pluri_api.credentials.context import context_for_record
from pluri_api.credentials.envelope import EnvelopeOpener
from pluri_api.credentials.fake_key_service import KeyServiceRole
from pluri_api.credentials.memory_store import InMemoryCredentialStore
from pluri_api.credentials.session_provider import CredentialSessionProvider
from pluri_api.domain.enums import (
    ExchangeEnvironment,
    MarginMode,
    OrderStatus,
    RequestType,
)
from pluri_api.domain.models import CancelAllResult, ExchangeOrder, LeverageSetting
from pluri_api.engine.enums import ActorKind, LegStatus, ManualResolution
from pluri_api.engine.executor import ExecutorConfig, ResultCode
from pluri_api.engine.manual import (
    ManualResolutionCode,
    ManualResolutionConfig,
    ManualResolutionService,
)
from pluri_api.engine.memory_repository import InMemoryEngineRepository
from pluri_api.engine.models import Leg
from pluri_api.engine.pause import StorePauseGate
from pluri_api.engine.presend import (
    CancelAllPreSendChecker,
    CancelPreSendChecker,
    ClosePreSendChecker,
    SetLeverageChecker,
)
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.engine.resend import ResendCode, ResendConfig, ResendService
from pluri_api.engine.tracking import TrackingResult
from pluri_api.pause_store import MemoryPauseStore

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa31")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb31")
OTHER_REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa32")
OTHER_LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb32")
KINDS = (
    RequestType.OPEN,
    RequestType.CLOSE,
    RequestType.CANCEL,
    RequestType.CANCEL_ALL,
    RequestType.SET_LEVERAGE,
)


class CountingHandle:
    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.unwraps = 0

    def unwrap_data_key(self, *args: object, **kwargs: object) -> bytes:
        self.unwraps += 1
        return self.inner.unwrap_data_key(*args, **kwargs)  # type: ignore[no-any-return]


class RecordingAdapter:
    """SIMULATED adapter. Send methods fail the test if a pause check is missing."""

    def __init__(
        self,
        *,
        allow_send: bool = False,
        positions: list[object] | None = None,
        open_orders: list[ExchangeOrder] | None = None,
    ) -> None:
        self.allow_send = allow_send
        self.calls = 0
        self.positions = [] if positions is None else positions
        self.open_orders = [] if open_orders is None else open_orders

    def _sent(self) -> None:
        self.calls += 1
        if not self.allow_send:
            raise AssertionError("paused send must not call the adapter")

    async def place_order(self, session: object, intent: object) -> ExchangeOrder:
        del session
        self._sent()
        return make_order(intent, status=OrderStatus.FILLED, filled=intent.quantity)  # type: ignore[arg-type]

    async def close_position(
        self,
        session: object,
        instrument: object,
        quantity: Decimal,
        client_order_id: str,
        **kwargs: object,
    ) -> ExchangeOrder:
        del session, instrument, kwargs
        self._sent()
        return make_order(
            plan_intent(client_order_id=client_order_id, quantity=quantity),
            status=OrderStatus.FILLED,
            filled=quantity,
        )

    async def cancel_order(
        self, session: object, instrument: object, client_order_id: str
    ) -> ExchangeOrder:
        del session, instrument
        self._sent()
        return make_order(
            plan_intent(client_order_id=client_order_id),
            status=OrderStatus.CANCELLED,
            filled=Decimal("0"),
        )

    async def cancel_all(
        self, session: object, instrument: object = None
    ) -> CancelAllResult:
        del session, instrument
        self._sent()
        return CancelAllResult(items=[], local_unresolved=False)

    async def set_leverage(
        self,
        session: object,
        instrument: object,
        leverage: int,
        margin_mode: MarginMode,
    ) -> LeverageSetting:
        del session, instrument
        self._sent()
        return LeverageSetting(leverage=leverage, margin_mode=margin_mode)

    async def get_positions(self, session: object) -> list[object]:
        del session
        return list(self.positions)

    async def get_open_orders(self, session: object) -> list[ExchangeOrder]:
        del session
        return list(self.open_orders)

    async def get_order_by_client_id(
        self, session: object, instrument: object, client_order_id: str
    ) -> ExchangeOrder:
        del session, instrument
        return make_order(
            plan_intent(client_order_id=client_order_id),
            status=OrderStatus.OPEN,
            filled=Decimal("0"),
        )

    async def get_leverage(self, session: object, instrument: object) -> LeverageSetting:
        del session, instrument
        return LeverageSetting(leverage=3, margin_mode=MarginMode.CROSS)


def _open_order() -> ExchangeOrder:
    return make_order(
        plan_intent(client_order_id="target1"),
        status=OrderStatus.OPEN,
        filled=Decimal("0"),
    )


def _adapter_for(kind: RequestType, *, allow_send: bool = False) -> RecordingAdapter:
    if kind is RequestType.CLOSE:
        return RecordingAdapter(allow_send=allow_send, positions=[_position()])
    if kind in {RequestType.CANCEL, RequestType.CANCEL_ALL}:
        return RecordingAdapter(allow_send=allow_send, open_orders=[_open_order()])
    return RecordingAdapter(allow_send=allow_send)


def _checkers() -> dict[str, object]:
    return {
        "presend_checker": ClosePreSendChecker(),
        "cancel_checker": CancelPreSendChecker(),
        "cancel_all_checker": CancelAllPreSendChecker(),
        "leverage_checker": SetLeverageChecker(),
    }


def _leg(
    exchange_code: str = "fake",
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
) -> Leg:
    leg = pending_exec_leg(request_id=request_id, leg_id=leg_id)
    if exchange_code == "fake":
        return leg
    return leg.model_copy(update={"exchange_code": exchange_code})


async def _store(
    repo: InMemoryEngineRepository,
    kind: RequestType,
    user_id: str = USER,
    exchange_code: str = "fake",
    request_id: UUID = REQUEST,
    leg_id: UUID = LEG,
) -> None:
    await store_action(
        repo,
        request_id,
        (_leg(exchange_code, request_id, leg_id),),
        user_id=user_id,
        kind=kind,
    )


async def _send(
    executor,
    kind: RequestType,
    user_id: str = USER,
    exchange_code: str = "fake",
    leg_id: UUID = LEG,
):
    if kind is RequestType.OPEN:
        return await executor.send_leg(
            user_id, leg_id, {leg_id: plan_intent(exchange_code=exchange_code)}
        )
    spec = (
        await executor._repo.get_order_spec(user_id, leg_id)
        if kind is RequestType.CLOSE
        else await executor._repo.get_leg_spec(user_id, leg_id)
    )
    if kind is RequestType.CLOSE:
        return await executor.send_close_leg(user_id, leg_id, spec)
    if kind is RequestType.CANCEL:
        return await executor.send_cancel_leg(user_id, leg_id, spec)
    if kind is RequestType.CANCEL_ALL:
        return await executor.send_cancel_all_leg(user_id, leg_id, spec)
    return await executor.send_set_leverage_leg(user_id, leg_id, spec)


async def _credential_provider(
    adapter: RecordingAdapter,
) -> tuple[CredentialSessionProvider, CountingHandle]:
    store = InMemoryCredentialStore()
    service, cipher, _opener = pair()
    account_id = await store.create_account(
        USER,
        "acct-1",
        "hyperliquid",
        "venue-1",
        ExchangeEnvironment.TESTNET,
        None,
        NOW,
    )
    record_id = uuid4()
    sealed = cipher.seal_secret(
        {"agent_private_key": SecretStr("test-agent-key-" + ("k" * 24))},
        context_for_record(
            user_id=USER,
            account_id=account_id,
            exchange_code="hyperliquid",
            environment=ExchangeEnvironment.TESTNET,
            record_id=record_id,
            schema_version=1,
            credential_version=1,
        ),
    )
    await store.put(USER, account_id, record_id, sealed, "hyperliquid.agent.v1", NOW)
    await store.activate(record_id, NOW + 10_000, NOW + 1)
    handle = CountingHandle(service.handle(KeyServiceRole.WORKER))

    class Factory:
        async def build(
            self,
            exchange_code: str,
            environment: ExchangeEnvironment,
            external_account_ref: str,
        ) -> object:
            del exchange_code, environment, external_account_ref

            class Runtime:
                def __init__(self) -> None:
                    self.adapter = adapter

                async def aclose(self) -> None:
                    return None

            return Runtime()

    provider = CredentialSessionProvider(
        store,  # type: ignore[arg-type]
        EnvelopeOpener(handle),  # type: ignore[arg-type]
        Factory(),
        lambda: NOW + 50,
    )
    return provider, handle


@pytest.mark.parametrize("kind", KINDS)
async def test_global_pause_before_session_leaves_pending(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind, exchange_code="hyperliquid")
    adapter = RecordingAdapter()
    provider, handle = await _credential_provider(adapter)
    store = MemoryPauseStore()
    await store.set_global(True, "OPERATOR_PAUSE", "OPERATOR", "op-1", NOW)
    executor = make_executor(
        repo,
        provider,  # type: ignore[arg-type]
        pause_gate=StorePauseGate(store),
        **_checkers(),  # type: ignore[arg-type]
    )
    before = await repo.list_events(USER, LEG)
    report = await _send(executor, kind, exchange_code="hyperliquid")
    assert report.result is ResultCode.PAUSED
    assert report.error_class is None
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.PENDING
    assert await repo.list_events(USER, LEG) == before
    assert handle.unwraps == 0
    assert adapter.calls == 0


@pytest.mark.parametrize("kind", KINDS)
async def test_user_pause_blocks_that_user_only(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind, USER)
    await _store(
        repo, kind, OTHER_USER, request_id=OTHER_REQUEST, leg_id=OTHER_LEG
    )
    store = MemoryPauseStore()
    await store.set_user(USER, True, "USER_PAUSE", "USER", USER, NOW)
    adapter = _adapter_for(kind, allow_send=True)
    provider = FakeProvider(default=adapter)  # type: ignore[arg-type]
    executor = make_executor(
        repo,
        provider,
        pause_gate=StorePauseGate(store),
        **_checkers(),  # type: ignore[arg-type]
    )
    blocked = await _send(executor, kind, USER)
    assert blocked.result is ResultCode.PAUSED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.PENDING
    assert provider.opened == []
    other = await _send(executor, kind, OTHER_USER, leg_id=OTHER_LEG)
    assert other.result is not ResultCode.PAUSED
    assert provider.opened != []


@pytest.mark.parametrize("kind", KINDS)
async def test_unreadable_gate_behaves_as_paused(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    provider = FakeProvider(default=RecordingAdapter())  # type: ignore[arg-type]
    executor = make_executor(
        repo,
        provider,
        pause_gate=RaisingGate(),
        **_checkers(),  # type: ignore[arg-type]
    )
    report = await _send(executor, kind)
    assert report.result is ResultCode.PAUSED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.PENDING
    assert provider.opened == []


@pytest.mark.parametrize("kind", KINDS)
async def test_pause_between_check_and_send_is_not_sent(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    adapter = _adapter_for(kind)
    provider = FakeProvider(default=adapter)  # type: ignore[arg-type]
    gate = FirstAllowThenDenyGate()
    executor = make_executor(
        repo,
        provider,
        pause_gate=gate,
        **_checkers(),  # type: ignore[arg-type]
    )
    report = await _send(executor, kind)
    assert report.result is ResultCode.NOT_SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FAILED_NOT_SENT
    assert stored.attempts[-1].reason == "Paused"
    assert adapter.calls == 0
    assert gate.calls == 2


@pytest.mark.parametrize("kind", KINDS)
async def test_slow_pre_send_pause_read_is_started_too_late(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    adapter = _adapter_for(kind, allow_send=True)
    provider = FakeProvider(default=adapter)  # type: ignore[arg-type]
    clock = FakeClock(NOW)
    gate = SecondCheckAdvancesClockGate(clock, ExecutorConfig().start_slack_ms + 1)
    executor = make_executor(
        repo,
        provider,
        clock=clock,
        pause_gate=gate,
        **_checkers(),  # type: ignore[arg-type]
    )
    report = await _send(executor, kind)
    assert report.result is ResultCode.NOT_SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FAILED_NOT_SENT
    assert stored.attempts[-1].reason == "StartedTooLate"
    assert adapter.calls == 0
    assert gate.calls == 2


@pytest.mark.parametrize("kind", KINDS)
async def test_hanging_pre_session_gate_is_paused(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    provider = FakeProvider(default=RecordingAdapter())  # type: ignore[arg-type]
    executor = make_executor(
        repo,
        provider,
        config=ExecutorConfig(pause_check_timeout_s=0.05),
        pause_gate=HangGate(),
        **_checkers(),  # type: ignore[arg-type]
    )
    before = await repo.list_events(USER, LEG)
    report = await _send(executor, kind)
    assert report.result is ResultCode.PAUSED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.PENDING
    assert await repo.list_events(USER, LEG) == before
    assert provider.opened == []


@pytest.mark.parametrize("kind", KINDS)
async def test_hanging_pre_send_gate_is_not_sent(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    adapter = _adapter_for(kind)
    provider = FakeProvider(default=adapter)  # type: ignore[arg-type]
    gate = FirstAllowThenHangGate()
    executor = make_executor(
        repo,
        provider,
        config=ExecutorConfig(pause_check_timeout_s=0.05),
        pause_gate=gate,
        **_checkers(),  # type: ignore[arg-type]
    )
    report = await _send(executor, kind)
    assert report.result is ResultCode.NOT_SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.FAILED_NOT_SENT
    assert stored.attempts[-1].reason == "Paused"
    assert adapter.calls == 0
    assert gate.calls == 2


@pytest.mark.parametrize("kind", KINDS)
async def test_unpause_lets_the_same_pending_leg_send(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    store = MemoryPauseStore()
    await store.set_global(True, "OPERATOR_PAUSE", "OPERATOR", "op-1", NOW)
    adapter = _adapter_for(kind, allow_send=True)
    provider = FakeProvider(default=adapter)  # type: ignore[arg-type]
    executor = make_executor(
        repo,
        provider,
        pause_gate=StorePauseGate(store),
        **_checkers(),  # type: ignore[arg-type]
    )
    paused = await _send(executor, kind)
    assert paused.result is ResultCode.PAUSED
    await store.set_global(False, "OPERATOR_RESUME", "OPERATOR", "op-1", NOW + 1)
    sent = await _send(executor, kind)
    assert sent.result is not ResultCode.PAUSED
    assert (await repo.get_leg(USER, LEG)).status is not LegStatus.PENDING


@pytest.mark.parametrize("kind", KINDS)
async def test_paused_never_marks_a_leg_failed(kind: RequestType) -> None:
    repo = InMemoryEngineRepository()
    await _store(repo, kind)
    executor = make_executor(
        repo,
        FakeProvider(default=RecordingAdapter()),  # type: ignore[arg-type]
        pause_gate=DenyAllGate(),
        **_checkers(),  # type: ignore[arg-type]
    )
    report = await _send(executor, kind)
    assert report.result is ResultCode.PAUSED
    assert (await repo.get_leg(USER, LEG)).status is LegStatus.PENDING


async def test_resend_paused_performs_no_lookup() -> None:
    repo = InMemoryEngineRepository()
    adapter, _leg = await _seed_rejected(repo)
    provider = FakeProvider(default=adapter)
    clock = FakeClock(NOW)
    service = ResendService(
        repo,
        make_executor(repo, provider, clock=clock),
        provider,
        FakePreflight(),
        clock,
        FakeSleeper(),
        ResendConfig(),
        pause_gate=DenyAllGate(),
    )
    before = await repo.list_events(USER, RECOVERY_LEG)
    result = await service.resend(USER, RECOVERY_LEG)
    assert result.code is ResendCode.PAUSED
    assert adapter.lookup.lookups == []
    assert provider.opened == []
    assert await repo.list_events(USER, RECOVERY_LEG) == before


async def test_reads_still_run_while_globally_paused() -> None:
    pause = MemoryPauseStore()
    await pause.set_global(True, "OPERATOR_PAUSE", "OPERATOR", "op-1", NOW)
    assert (await StorePauseGate(pause).check(USER)).allowed is False

    repo = InMemoryEngineRepository()
    started = await seed_unclear(repo)
    lookup = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=started.attempts[-1].client_order_id,
            status=OrderStatus.OPEN,
            filled=Decimal("0"),
        )
    )
    recovered = await make_job(
        repo, LookupProvider(lookup), clock=FakeClock(READY)
    ).run_once()
    assert recovered.legs[0].result is RecoveryResult.RESOLVED_FOUND

    track_repo = InMemoryEngineRepository()
    opened = await seed_open(track_repo)
    track = ScriptedLookup(
        result=make_lookup_order(
            client_order_id=opened.attempts[-1].client_order_id,
            status=OrderStatus.PARTIALLY_FILLED,
            filled=Decimal("0.4"),
        )
    )
    tracked = await make_tracker(track_repo, LookupProvider(track)).run_once()
    assert tracked.legs[0].result is TrackingResult.FILL_RECORDED

    ops_repo = InMemoryEngineRepository()
    await _seed_unclear(ops_repo, RequestType.CANCEL, OPS_REQUEST, OPS_LEG)
    ops = await make_ops_job(
        ops_repo,
        ScriptedOpsRead(
            found=make_lookup_order(
                client_order_id="target1",
                status=OrderStatus.CANCELLED,
                filled=Decimal("0"),
            )
        ),
        clock=FakeClock(READY),
    ).run_once()
    assert ops.legs[0].result is not None

    manual_repo = InMemoryEngineRepository()
    await seed_unclear(manual_repo)
    resolved = await ManualResolutionService(
        manual_repo,
        FakeClock(NOW),
        FakeSleeper(),
        ManualResolutionConfig(),
    ).resolve(
        USER,
        RECOVERY_LEG,
        ManualResolution.NOT_PLACED,
        Decimal("0"),
        None,
        "checked-by-hand",
        "op1",
        ActorKind.OPERATOR,
    )
    assert resolved.code is ManualResolutionCode.RESOLVED

    adapter = RecordingAdapter()
    provider, handle = await _credential_provider(adapter)
    async with provider.open(USER, "acct-1", "hyperliquid"):
        pass
    assert handle.unwraps == 1


async def test_pause_logs_and_reprs_carry_no_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = MemoryPauseStore()
    await store.set_global(True, "OPERATOR_PAUSE", "OPERATOR", "op-secret", NOW)
    gate = StorePauseGate(store)
    decision = await gate.check(USER)
    state = await store.get_state(USER)
    blob = " ".join(
        [
            repr(decision),
            repr(state),
            repr(gate),
            " ".join(record.getMessage() for record in caplog.records),
        ]
    )
    for value in (USER, "op-secret", "OPERATOR_PAUSE"):
        assert value not in blob
