"""Not-found confirmation, grace, and stale lookups."""

from decimal import Decimal

from pydantic import SecretStr
from tests.engine.executor_support import USER, FakeClock, FakeSleeper, plan_intent
from tests.engine.recovery_support import (
    AFTER_GRACE,
    CONCLUSIVE,
    LEG,
    NOT_BEFORE,
    READY,
    LookupOnlyAdapter,
    LookupProvider,
    ScriptedLookup,
    fake_exchange,
    make_job,
    seed_sending,
    seed_unclear,
)

from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.domain.errors import ExchangeDown
from pluri_api.engine.enums import LegStatus
from pluri_api.engine.recovery import RecoveryResult
from pluri_api.exchanges.fake import FaultKind, FaultPlan
from pluri_api.exchanges.session import AdapterSession


async def test_unclear_not_found_before_ready_does_not_write(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(CONCLUSIVE - 1)
    report = await make_job(repo, LookupProvider(adapter), clock=clock).run_once()
    assert report.legs[0].result is RecoveryResult.STILL_UNCLEAR
    assert len(adapter.lookups) == 1
    assert await repo.get_leg(USER, LEG) == stored
    assert await repo.list_events(USER, LEG) == await repo.list_events(USER, LEG)
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events] == ["AttemptStarted", "AdapterUnclear"]


async def test_unclear_not_found_at_ready_needs_two_lookups(engine_store) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(READY)
    sleeper = FakeSleeper(clock)
    report = await make_job(
        repo, LookupProvider(adapter), clock=clock, sleeper=sleeper
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
    assert len(adapter.lookups) == 2
    assert sleeper.calls[0] == 5
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.NOT_PLACED


async def test_sending_before_grace_is_too_early_with_no_lookup(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_sending(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(NOT_BEFORE + 30_000 - 1)
    report = await make_job(repo, LookupProvider(adapter), clock=clock).run_once()
    assert report.legs[0].result is RecoveryResult.TOO_EARLY
    assert adapter.lookups == []
    assert await repo.get_leg(USER, LEG) == stored


async def test_sending_after_grace_not_found_writes_two_events(engine_store) -> None:
    repo = engine_store.repo
    await seed_sending(repo)
    adapter = ScriptedLookup(result=None)
    clock = FakeClock(AFTER_GRACE)
    report = await make_job(repo, LookupProvider(adapter), clock=clock).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
    assert len(adapter.lookups) == 2
    events = await repo.list_events(USER, LEG)
    assert [row.event_type for row in events] == [
        "AttemptStarted",
        "AdapterUnclear",
        "LookupNotFound",
    ]
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.NOT_PLACED


async def test_stale_lookup_then_found_is_never_not_placed(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    plan = FaultPlan()
    plan.arm("get_order_by_client_id", 1, FaultKind.STALE_LOOKUP, stale_lookups=1)
    exchange = fake_exchange()
    exchange._plan = plan
    session = AdapterSession(
        account_ref="acct-1",
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"api_key": SecretStr("test-only-secret")},
    )
    intent = plan_intent(client_order_id=stored.attempts[-1].client_order_id)
    placed = await exchange.place_order(session, intent)
    assert placed.filled_quantity == Decimal("0")
    lookup = LookupOnlyAdapter(exchange)
    report = await make_job(
        repo, LookupProvider(lookup), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_FOUND
    assert lookup.lookups == 2
    final = await repo.get_leg(USER, LEG)
    assert final.status is LegStatus.OPEN


async def test_second_lookup_error_leaves_the_leg_unchanged(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(queue=[None, ExchangeDown("down")])
    report = await make_job(
        repo, LookupProvider(adapter), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.LOOKUP_FAILED
    assert len(adapter.lookups) == 2
    assert await repo.get_leg(USER, LEG) == stored
