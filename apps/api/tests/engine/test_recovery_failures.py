"""Lookup failures, never-sends, missing spec, and provider errors."""

import pytest
from tests.engine.executor_support import USER, FakeClock
from tests.engine.recovery_support import (
    LEG,
    READY,
    LookupProvider,
    ScriptedLookup,
    lookup_protocol_has_no_place_order,
    make_job,
    seed_unclear,
)

from pluri_api.domain.errors import (
    AuthFailed,
    ExchangeDown,
    ExchangeRejected,
    InsufficientMargin,
    NotSupported,
    RateLimited,
    UnknownOutcome,
    ValidationFailed,
)
from pluri_api.engine.recovery import LookupAdapter, RecoveryConfig, RecoveryResult
from pluri_api.engine.repository import NotFound


@pytest.mark.parametrize(
    "error",
    [
        ValidationFailed("bad"),
        InsufficientMargin("margin"),
        RateLimited("slow"),
        AuthFailed("auth"),
        ExchangeRejected("no", "X", "text"),
        UnknownOutcome("maybe"),
        ExchangeDown("down"),
        NotSupported("get_order_by_client_id"),
        RuntimeError("boom"),
    ],
)
async def test_lookup_failure_never_changes_the_leg(engine_store, error) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(error=error)
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.LOOKUP_FAILED
    assert report.legs[0].error_class == type(error).__name__
    assert await repo.get_leg(USER, LEG) == stored


async def test_lookup_timeout_is_lookup_failed(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(hang=True)
    report = await make_job(
        repo,
        LookupProvider(adapter),
        clock=FakeClock(READY),
        config=RecoveryConfig(lookup_timeout_s=0.01),
    ).run_once()
    assert report.legs[0].result is RecoveryResult.LOOKUP_FAILED
    assert await repo.get_leg(USER, LEG) == stored


async def test_recovery_never_calls_place_or_cancel(engine_store) -> None:
    repo = engine_store.repo
    await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    report = await make_job(repo, LookupProvider(adapter), clock=FakeClock(READY)).run_once()
    assert report.legs[0].result is RecoveryResult.RESOLVED_NOT_PLACED
    assert lookup_protocol_has_no_place_order()
    assert "place_order" not in getattr(LookupAdapter, "__annotations__", {})
    assert not hasattr(LookupAdapter, "place_order")


async def test_missing_spec_is_skipped(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)

    class MissingSpec:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name: str):
            return getattr(self.inner, name)

        async def get_order_spec(self, user_id: str, leg_id):
            raise NotFound("missing")

    adapter = ScriptedLookup(result=None)
    report = await make_job(
        MissingSpec(repo), LookupProvider(adapter), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.SKIPPED_NO_SPEC
    assert adapter.lookups == []
    assert await repo.get_leg(USER, LEG) == stored


async def test_provider_failure_is_unavailable(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    report = await make_job(
        repo, LookupProvider(adapter, fail=True), clock=FakeClock(READY)
    ).run_once()
    assert report.legs[0].result is RecoveryResult.PROVIDER_UNAVAILABLE
    assert await repo.get_leg(USER, LEG) == stored


async def test_session_mismatch_is_unavailable(engine_store) -> None:
    repo = engine_store.repo
    stored = await seed_unclear(repo)
    adapter = ScriptedLookup(result=None)
    report = await make_job(
        repo,
        LookupProvider(adapter, session_account="other"),
        clock=FakeClock(READY),
    ).run_once()
    assert report.legs[0].result is RecoveryResult.PROVIDER_UNAVAILABLE
    assert adapter.lookups == []
    assert await repo.get_leg(USER, LEG) == stored
