"""Cancel paths must use the target client id, never the leg's derived id."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from pydantic import SecretStr
from tests.engine.executor_support import (
    NOW,
    USER,
    FakeClock,
    FakeProvider,
    FakeSleeper,
    make_executor,
    pending_exec_leg,
    store_action,
)
from tests.engine.recovery_support import READY, fake_exchange
from tests.engine.test_executor_cancel import TARGET, _place_resting

from pluri_api.domain.enums import ExchangeEnvironment, RequestType
from pluri_api.domain.errors import (
    ExchangeDown,
    ExchangeRejected,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.domain.ids import derive_client_order_id
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.executor import (
    PlaceClass,
    ResultCode,
    classify_cancel_all_error,
    classify_cancel_error,
)
from pluri_api.engine.models import AdapterUnclear, AttemptStarted
from pluri_api.engine.presend import CancelAllPreSendChecker, CancelPreSendChecker
from pluri_api.engine.recovery_ops import OperationRecoveryJob, OpsRecoveryResult
from pluri_api.exchanges.session import AdapterSession

REQUEST = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa13")
LEG = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb13")


class ClientIdRecorder:
    """TEST ONLY. Logs every client id looked up or sent. SIMULATED."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.lookup_ids: list[str] = []
        self.cancel_ids: list[str] = []
        self.cancel_all_calls = 0
        self.open_order_reads = 0

    async def get_order_by_client_id(self, session, instrument, client_order_id):
        self.lookup_ids.append(client_order_id)
        return await self.inner.get_order_by_client_id(session, instrument, client_order_id)

    async def get_open_orders(self, session):
        self.open_order_reads += 1
        return await self.inner.get_open_orders(session)

    async def cancel_order(self, session, instrument, client_order_id):
        self.cancel_ids.append(client_order_id)
        return await self.inner.cancel_order(session, instrument, client_order_id)

    async def cancel_all(self, session, instrument):
        self.cancel_all_calls += 1
        return await self.inner.cancel_all(session, instrument)

    async def place_order(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel paths must not place")

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        raise AssertionError("cancel paths must not close")


class RecorderProvider:
    """SIMULATED session provider for recovery. Credentials never leave this fake."""

    def __init__(self, adapter: ClientIdRecorder) -> None:
        self.adapter = adapter

    @asynccontextmanager
    async def open(
        self, user_id: str, account_ref: str, exchange_code: str
    ) -> AsyncIterator[tuple[ClientIdRecorder, AdapterSession]]:
        del user_id
        session = AdapterSession(
            account_ref=account_ref,
            exchange_code=exchange_code,
            environment=ExchangeEnvironment.TESTNET,
            secrets={"api_key": SecretStr("test-only-secret")},
        )
        yield self.adapter, session


def test_cancel_classifiers_keep_unknown_outcome_unclear() -> None:
    unknown = UnknownOutcome("unclear")
    assert classify_cancel_error(unknown) is PlaceClass.UNCLEAR
    assert classify_cancel_error(ExchangeRejected("no", "X", "hidden")) is PlaceClass.REJECTED
    assert classify_cancel_all_error(unknown) is PlaceClass.UNCLEAR
    assert classify_cancel_all_error(ValidationFailed("bad")) is PlaceClass.NOT_SENT
    assert classify_cancel_all_error(ExchangeDown("down")) is PlaceClass.NOT_SENT
    assert classify_cancel_all_error(RateLimited("slow")) is PlaceClass.NOT_SENT
    assert classify_cancel_all_error(TimeoutError("late")) is PlaceClass.UNCLEAR


async def test_cancel_paths_use_only_the_target_client_id(engine_store) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.CANCEL,
    )
    exchange = fake_exchange()
    await _place_resting(exchange)
    recorder = ClientIdRecorder(exchange)
    derived = derive_client_order_id(REQUEST, LEG, 1)
    report = await make_executor(
        repo,
        FakeProvider(default=recorder),
        cancel_checker=CancelPreSendChecker(),
    ).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert recorder.lookup_ids == [TARGET]
    assert recorder.cancel_ids == [TARGET]
    assert derived not in recorder.lookup_ids
    assert derived not in recorder.cancel_ids

    unclear_request = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa14")
    unclear_leg = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb14")
    await store_action(
        repo,
        unclear_request,
        (pending_exec_leg(request_id=unclear_request, leg_id=unclear_leg),),
        kind=RequestType.CANCEL,
    )
    await repo.apply_event(
        unclear_leg,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim-ids",
        ),
        NOW,
    )
    await repo.apply_event(
        unclear_leg,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )
    recover_exchange = fake_exchange()
    await _place_resting(recover_exchange)
    recover = ClientIdRecorder(recover_exchange)
    clock = FakeClock(READY)
    recovered = await OperationRecoveryJob(
        repo,
        RecorderProvider(recover),
        clock,
        FakeSleeper(clock),
    ).run_once()
    by_id = {item.leg_id: item.result for item in recovered.legs}
    assert by_id[unclear_leg] is OpsRecoveryResult.RESOLVED_NOT_APPLIED
    recover_derived = derive_client_order_id(unclear_request, unclear_leg, 1)
    assert recover.lookup_ids == [TARGET]
    assert recover.cancel_ids == []
    assert recover_derived not in recover.lookup_ids
    assert stored.attempts[-1].client_order_id == derived


async def test_cancel_all_paths_never_look_up_a_client_id(engine_store) -> None:
    repo = engine_store.repo
    await store_action(
        repo,
        REQUEST,
        (pending_exec_leg(request_id=REQUEST, leg_id=LEG),),
        kind=RequestType.CANCEL_ALL,
    )
    exchange = fake_exchange()
    await _place_resting(exchange)
    recorder = ClientIdRecorder(exchange)
    derived = derive_client_order_id(REQUEST, LEG, 1)
    report = await make_executor(
        repo,
        FakeProvider(default=recorder),
        cancel_all_checker=CancelAllPreSendChecker(),
    ).execute_stored_action(USER, REQUEST)
    assert report.legs[0].result is ResultCode.SENT_RECORDED
    stored = await repo.get_leg(USER, LEG)
    assert stored.status is LegStatus.DONE
    assert recorder.lookup_ids == []
    assert recorder.cancel_ids == []
    assert recorder.cancel_all_calls == 1
    assert recorder.open_order_reads == 1
    assert derived not in recorder.lookup_ids

    unclear_request = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa15")
    unclear_leg = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbb15")
    await store_action(
        repo,
        unclear_request,
        (pending_exec_leg(request_id=unclear_request, leg_id=unclear_leg),),
        kind=RequestType.CANCEL_ALL,
    )
    await repo.apply_event(
        unclear_leg,
        AttemptStarted(
            sequence=1,
            attempt_no=1,
            not_before_lookup_ms=NOW + 1_000,
            claim_id="claim-all",
        ),
        NOW,
    )
    await repo.apply_event(
        unclear_leg,
        AdapterUnclear(sequence=2, attempt_no=1, conclusive_after_ms=NOW + 2_000),
        NOW,
    )
    recover = ClientIdRecorder(fake_exchange())
    clock = FakeClock(READY)
    recovered = await OperationRecoveryJob(
        repo,
        RecorderProvider(recover),
        clock,
        FakeSleeper(clock),
    ).run_once()
    by_id = {item.leg_id: item.result for item in recovered.legs}
    assert by_id[unclear_leg] is OpsRecoveryResult.RESOLVED_DONE
    recover_derived = derive_client_order_id(unclear_request, unclear_leg, 1)
    assert recover.lookup_ids == []
    assert recover.cancel_ids == []
    assert recover.cancel_all_calls == 0
    assert recover.open_order_reads == 1
    assert recover_derived not in recover.lookup_ids
