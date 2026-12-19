"""Engine live-check script. No network, no .env.local, and no real key."""

from __future__ import annotations

import importlib.util
import re
import socket
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr

from pluri_api.config import Settings
from pluri_api.domain.enums import ExchangeEnvironment, MarginMode
from pluri_api.exchanges.fake import build_fake_exchange
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.session import AdapterSession

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "engine_live_check.py"
_KEY = "0x" + ("cd" * 32)
_ADDRESS = "0x" + ("11" * 20)
_PRICE = Decimal("2000")
_SYMBOL = "FAKE-AAA"
_ACCOUNT = "engine-live-check"
_OX = re.compile(r"(?i)0x[0-9a-f]+")
_LONG = re.compile(r"\d{6,}")
_HEX32 = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def _script():
    spec = importlib.util.spec_from_file_location("engine_live_check", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self) -> None:
        self._now = 1_700_000_000_000

    def now_ms(self) -> int:
        return self._now


class _Sleeper:
    async def sleep(self, seconds: float) -> None:
        del seconds


def _session(account_ref: str = _ACCOUNT) -> AdapterSession:
    return AdapterSession(
        account_ref=account_ref,
        exchange_code="fake",
        environment=ExchangeEnvironment.TESTNET,
        secrets={"fake": SecretStr("simulated")},
    )


async def _runtime(module: object, adapter: object | None = None):
    used = adapter
    if used is None:
        used = build_fake_exchange(True, settings=Settings(environment="test"))
        used.set_price(_SYMBOL, _PRICE)

    async def read_mid() -> Decimal:
        return _PRICE

    async def close() -> None:
        return None

    return module.EngineRuntime(
        adapter=used,
        session=_session(),
        venue_symbol=_SYMBOL,
        read_mid=read_mid,
        sz_decimals=None,
        close=close,
        simulated=True,
    )


def _confirm(module: object, stage: int):
    phrase = module.confirmation_phrase(stage)
    return lambda: phrase


def _scan(text: str) -> None:
    assert _KEY not in text
    assert _ADDRESS not in text
    assert "cd" * 32 not in text
    assert _OX.search(text) is None
    assert _LONG.search(text) is None
    assert _HEX32.search(text) is None
    assert "2000" not in text
    assert "0.006" not in text
    assert "0.011" not in text
    assert "leverage 1" not in text
    assert "leverage 2" not in text


async def _run(module: object, stage: int, runtime: object, lines: list[str]) -> int:
    return await module.run_check(
        ["engine_live_check.py", "--stage", str(stage)],
        output=lines.append,
        runtime=runtime,
        confirm=_confirm(module, stage),
        clock=_Clock(),
        sleeper=_Sleeper(),
    )


def test_allowlist_refuses_mainnet_hosts_and_unknown_accounts() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/info")
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/exchange")
    with pytest.raises(SystemExit, match="not testnet"):
        module.require_testnet_network(HyperliquidNetwork.MAINNET)
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed_account("someone-else")
    module.require_allowed(module.TESTNET_INFO_URL)
    module.require_allowed_account(_ACCOUNT)


def test_max_notional_guard_refuses_above_25() -> None:
    module = _script()
    module.guard_notional(Decimal("25"))
    with pytest.raises(SystemExit, match="max notional"):
        module.guard_notional(Decimal("25.01"))
    with pytest.raises(SystemExit, match="max notional"):
        module.choose_size(Decimal("2000"), Decimal("0.001"), Decimal("30"))


@pytest.mark.asyncio
async def test_stage_refuses_to_run_without_confirmation() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await module.run_check(
        ["engine_live_check.py", "--stage", "1"],
        output=lines.append,
        runtime=runtime,
        confirm=lambda: "no",
        clock=_Clock(),
        sleeper=_Sleeper(),
    )
    text = "\n".join(lines)
    assert code == 1
    assert "refused: confirmation missing" in text
    assert "PASS" not in text
    positions = await runtime.adapter.get_positions(runtime.session)
    assert positions == []
    _scan(text)


@pytest.mark.asyncio
async def test_stage1_passes_on_the_fake_and_output_is_clean() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await _run(module, 1, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 1" in text
    assert "status FILLED" in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage2_passes_on_the_fake() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await _run(module, 2, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 2" in text
    assert "tracker UNCHANGED" in text
    assert "status CANCELLED" in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage3_passes_on_the_fake() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await _run(module, 3, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 3" in text
    assert "PRESEND_REFUSED" in text
    assert "OPEN_ORDERS" in text
    assert "NO_OPEN_ORDERS" in text
    assert "OPEN_ORDERS branch was not exercised live" not in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage3_with_a_position_reports_open_orders_not_exercised() -> None:
    module = _script()
    runtime = await _runtime(module)
    assert await _run(module, 1, runtime, []) == 0
    lines: list[str] = []
    code = await _run(module, 3, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 3" in text
    assert "POSITION_OPEN" in text
    assert "OPEN_ORDERS branch was not exercised live" in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage4_passes_on_the_fake() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await _run(module, 4, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 4" in text
    live = await runtime.adapter.get_leverage(
        runtime.session,
        (await runtime.adapter.list_instruments(runtime.session))[0],
    )
    assert live.margin_mode is MarginMode.CROSS
    _scan(text)


@pytest.mark.asyncio
async def test_stage5_closes_a_fake_position() -> None:
    module = _script()
    runtime = await _runtime(module)
    open_lines: list[str] = []
    assert await _run(module, 1, runtime, open_lines) == 0
    lines: list[str] = []
    code = await _run(module, 5, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "PASS stage 5" in text
    assert "status FILLED" in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage5_flat_account_is_presend_refused() -> None:
    module = _script()
    lines: list[str] = []
    runtime = await _runtime(module)
    code = await _run(module, 5, runtime, lines)
    text = "\n".join(lines)
    assert code == 0
    assert "NO_POSITION" in text
    assert "already flat" in text
    _scan(text)


class _OpenInsteadOfFill:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def place_order(self, session, intent):
        changed = intent.model_copy(
            update={
                "order_type": intent.order_type.__class__.LIMIT,
                "time_in_force": intent.time_in_force.__class__.GTC,
                "limit_price": Decimal("1000"),
                "max_slippage_bps": None,
            }
        )
        return await self._inner.place_order(session, changed)


@pytest.mark.asyncio
async def test_stage1_fails_and_stops_when_open_does_not_fill() -> None:
    module = _script()
    inner = build_fake_exchange(True, settings=Settings(environment="test"))
    inner.set_price(_SYMBOL, _PRICE)
    runtime = await _runtime(module, _OpenInsteadOfFill(inner))
    lines: list[str] = []
    code = await _run(module, 1, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "PASS stage 1" not in text
    assert "after-open recovery" not in text
    _scan(text)


class _NoCancel:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def cancel_order(self, *args, **kwargs):
        del args, kwargs
        raise RuntimeError("simulated cancel failure")


@pytest.mark.asyncio
async def test_stage2_fails_and_stops_when_cancel_does_not_finish() -> None:
    module = _script()
    inner = build_fake_exchange(True, settings=Settings(environment="test"))
    inner.set_price(_SYMBOL, _PRICE)
    runtime = await _runtime(module, _NoCancel(inner))
    lines: list[str] = []
    code = await _run(module, 2, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "PASS stage 2" not in text
    _scan(text)


class _FillInsteadOfRest:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def place_order(self, session, intent):
        changed = intent.model_copy(
            update={
                "order_type": intent.order_type.__class__.MARKET,
                "time_in_force": intent.time_in_force.__class__.IOC,
                "limit_price": None,
                "max_slippage_bps": 100,
            }
        )
        return await self._inner.place_order(session, changed)


@pytest.mark.asyncio
async def test_stage3_fails_and_stops_when_open_does_not_rest() -> None:
    module = _script()
    inner = build_fake_exchange(True, settings=Settings(environment="test"))
    inner.set_price(_SYMBOL, _PRICE)
    runtime = await _runtime(module, _FillInsteadOfRest(inner))
    lines: list[str] = []
    code = await _run(module, 3, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "PASS stage 3" not in text
    assert "CANCEL_ALL" not in text
    _scan(text)


class _IgnoreSetLeverage:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def set_leverage(self, *args, **kwargs):
        del args, kwargs
        return None


@pytest.mark.asyncio
async def test_stage4_fails_and_stops_when_leverage_does_not_change() -> None:
    module = _script()
    inner = build_fake_exchange(True, settings=Settings(environment="test"))
    inner.set_price(_SYMBOL, _PRICE)
    runtime = await _runtime(module, _IgnoreSetLeverage(inner))
    lines: list[str] = []
    code = await _run(module, 4, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "PASS stage 4" not in text
    _scan(text)


class _NoClose:
    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def close_position(self, *args, **kwargs):
        del args, kwargs
        raise RuntimeError("simulated close failure")


@pytest.mark.asyncio
async def test_stage5_fails_and_stops_when_close_does_not_fill() -> None:
    module = _script()
    inner = build_fake_exchange(True, settings=Settings(environment="test"))
    inner.set_price(_SYMBOL, _PRICE)
    opener = await _runtime(module, inner)
    assert await _run(module, 1, opener, []) == 0
    runtime = await _runtime(module, _NoClose(inner))
    lines: list[str] = []
    code = await _run(module, 5, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "PASS stage 5" not in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage4_refuses_when_a_position_exists() -> None:
    module = _script()
    runtime = await _runtime(module)
    assert await _run(module, 1, runtime, []) == 0
    lines: list[str] = []
    code = await _run(module, 4, runtime, lines)
    text = "\n".join(lines)
    assert code == 1
    assert "STAGE FAIL" in text
    assert "run stage 5 first" in text
    _scan(text)


@pytest.mark.asyncio
async def test_stage4_refuses_when_an_order_exists() -> None:
    module = _script()
    runtime = await _runtime(module)
    lines_open: list[str] = []
    # Place a resting order through stage 2's first step by running a custom open.
    adapter = runtime.adapter
    instrument = (await adapter.list_instruments(runtime.session))[0]
    from pluri_api.domain.enums import OrderSide, OrderType, TimeInForce
    from pluri_api.domain.models import OrderIntent

    await adapter.place_order(
        runtime.session,
        OrderIntent.model_validate(
            {
                "client_order_id": "ab" * 16,
                "instrument": instrument,
                "order_side": OrderSide.BUY,
                "order_type": OrderType.LIMIT,
                "quantity": Decimal("0.011"),
                "limit_price": Decimal("1000"),
                "time_in_force": TimeInForce.GTC,
                "reduce_only": False,
            }
        ),
    )
    code = await _run(module, 4, runtime, lines_open)
    text = "\n".join(lines_open)
    assert code == 1
    assert "STAGE FAIL" in text
    _scan(text)


def test_script_source_has_no_private_key() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert re.search(r"(?i)0x[0-9a-f]{64}", text) is None


def test_offline_tests_do_not_open_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network is forbidden")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    module = _script()
    module.require_allowed(module.TESTNET_INFO_URL)
