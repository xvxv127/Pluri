"""Live adapter check script. No network, no .env.local, and no real key."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from eth_account import Account
from pydantic import SecretStr
from tests.exchanges.hyperliquid.sim_venue import SIMULATED, SimVenue

from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.exchanges.hyperliquid.adapter import AGENT_SECRET_NAME, HyperliquidAdapter
from pluri_api.exchanges.hyperliquid.clock import ClockSkewGuard, ExchangeClockReading
from pluri_api.exchanges.hyperliquid.info_client import HyperliquidNetwork
from pluri_api.exchanges.hyperliquid.instruments import (
    is_valid_price,
    is_valid_size,
    parse_universe,
)
from pluri_api.exchanges.hyperliquid.nonce import NonceManager
from pluri_api.exchanges.session import AdapterSession

_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "check_hyperliquid_adapter_live.py"
)
_META = json.loads(
    (
        Path(__file__).resolve().parent / "fixtures" / "hyperliquid" / "testnet" / "meta.json"
    ).read_text(encoding="utf-8")
)
_MASTER = "0x" + ("11" * 20)
_KEY = "0x" + ("cd" * 32)
_AGENT = Account.from_key(_KEY).address


def _script():
    spec = importlib.util.spec_from_file_location(
        "check_hyperliquid_adapter_live", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self) -> None:
        self.now = int(time.time() * 1000)

    def __call__(self) -> int:
        return self.now


async def _simulated_runtime(module: object, venue: SimVenue, clock: _Clock):
    async def probe() -> ExchangeClockReading:
        return ExchangeClockReading(
            offset_ms=0,
            round_trip_ms=1,
            measured_at_ms=clock(),
        )

    guard = ClockSkewGuard(probe, clock)
    adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        venue,
        exchange_client=venue,
        nonce_manager=NonceManager(clock=clock),
        skew_guard=guard,
        ms_clock=clock,
    )
    session = AdapterSession(
        account_ref="testnet-live-check",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        secrets={AGENT_SECRET_NAME: SecretStr(_KEY)},
    )

    async def close() -> None:
        await adapter.aclose()

    async def pause() -> None:
        return None

    async def sleep(seconds: float) -> None:
        millis = int(seconds * 1000)
        if millis < 1:
            millis = 1
        clock.now += millis

    return module.CheckRuntime(
        adapter=adapter,
        session=session,
        info=venue,
        master=_MASTER,
        probe=probe,
        close=close,
        simulated=True,
        agent_address=_AGENT,
        pause=pause,
        ms_clock=clock,
        sleep=sleep,
        send_count=lambda: venue.action_calls,
    )


def test_redaction_hides_addresses_order_ids_and_mixed_text() -> None:
    module = _script()
    address = "0x" + ("ab" * 20)
    assert module.redact_exchange_text(address) == "<redacted>"
    assert module.redact_exchange_text("oid 1234567") == "oid <redacted>"
    mixed = f"wallet {address} order 998877 left"
    assert module.redact_exchange_text(mixed) == "wallet <redacted> order <redacted> left"
    assert module.redact_exchange_text("margin too low") == "margin too low"


def test_mainnet_network_and_host_are_refused() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="not testnet"):
        module.require_testnet_network(HyperliquidNetwork.MAINNET)
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/info")
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.require_allowed("https://api.hyperliquid.xyz/exchange")


@pytest.mark.asyncio
async def test_dry_run_makes_zero_network_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _script()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    lines: list[object] = []
    code = await module.run_check(["check_hyperliquid_adapter_live.py"], output=lines.append)
    text = "\n".join(str(item) for item in lines)
    assert code == 0
    assert "dry run, nothing sent" in text
    assert "stage 1" in text
    assert "stage 2" in text
    assert "stage 3" in text
    assert "stage 4" in text
    assert "stage 5" in text


@pytest.mark.asyncio
async def test_stage_without_run_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _script()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network call")

    monkeypatch.setattr(socket, "create_connection", boom)
    lines: list[object] = []
    code = await module.run_check(
        ["check_hyperliquid_adapter_live.py", "--stage", "2"],
        output=lines.append,
    )
    assert code == 0
    assert "dry run, nothing sent" in [str(item) for item in lines]


@pytest.mark.asyncio
async def test_order_stages_without_allow_orders_refuse() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        for stage in ("2", "3", "4", "5"):
            lines: list[object] = []
            code = await module.run_check(
                ["check_hyperliquid_adapter_live.py", "--run", "--stage", stage],
                output=lines.append,
                runtime=runtime,
            )
            assert code == 1
            assert any("allow-orders" in str(item) for item in lines)
        assert venue.action_calls == 0
    finally:
        await runtime.close()


def test_plan_lists_what_each_stage_sends() -> None:
    module = _script()
    lines: list[object] = []
    module.print_plan(lines.append)
    text = "\n".join(str(item) for item in lines)
    assert "stage 1 places no order" in text
    assert "BUY GTC limit at mid x 0.80" in text
    assert "BUY MARKET about 12 USD" in text
    assert "SELL MARKET reduce_only" in text
    assert "notional 200 times equity" in text
    assert "throwaway key" in text
    assert "stage 5" in text
    assert "set BTC cross leverage to 5" in text
    assert "restore the starting" in text
    assert "cannot be known offline" in text


def test_client_ids_differ_across_two_runs() -> None:
    module = _script()
    first = module.new_client_id(uuid4(), module._LEG_STAGE2)
    second = module.new_client_id(uuid4(), module._LEG_STAGE2)
    assert first != second
    assert len(first) == 32
    assert len(second) == 32


@pytest.mark.parametrize("mid", [Decimal("100"), Decimal("46027.5"), Decimal("90000")])
def test_btc_price_and_size_are_valid_for_several_mids(mid: Decimal) -> None:
    module = _script()
    btc = next(item for item in parse_universe(_META) if item.instrument.venue_symbol == "BTC")
    price = module.choose_limit_price(mid, btc.sz_decimals, Decimal("0.80"))
    size = module.choose_size(price, btc.sz_decimals)
    assert is_valid_price(price, btc.sz_decimals)
    assert is_valid_size(size, btc.sz_decimals)
    assert size * price >= Decimal("10")
    market_size = module.choose_size(mid, btc.sz_decimals)
    assert is_valid_size(market_size, btc.sz_decimals)
    assert market_size * mid >= Decimal("10")


@pytest.mark.asyncio
async def test_stage3_refuses_when_a_simulated_position_or_order_exists() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._positions["BTC"] = Decimal("0.001")
    runtime = await _simulated_runtime(module, venue, clock)
    lines: list[object] = []
    try:
        code = await module.run_check(
            [
                "check_hyperliquid_adapter_live.py",
                "--run",
                "--allow-orders",
                "--stage",
                "3",
            ],
            output=lines.append,
            runtime=runtime,
        )
    finally:
        await runtime.close()
    text = "\n".join(str(item) for item in lines)
    assert code == 1
    assert "SIMULATED" in text
    assert "stage 3 refused" in text
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_simulated_stages_1_to_3_pass() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        for stage in ("1", "2", "3"):
            lines: list[object] = []
            argv = ["check_hyperliquid_adapter_live.py", "--run", "--stage", stage]
            if stage != "1":
                argv.append("--allow-orders")
            code = await module.run_check(argv, output=lines.append, runtime=runtime)
            text = "\n".join(str(item) for item in lines)
            assert "SIMULATED" in text
            assert code == 0, text
            assert "STAGE PASS" in text
            assert venue.live_orders() == []
        assert venue._positions.get("BTC", Decimal("0")) == 0
    finally:
        await runtime.close()


class _RejectingVenue:
    """SIMULATED stand-in that rejects every order with mixed venue text."""

    def __init__(self, venue: SimVenue) -> None:
        self._venue = venue

    async def post_info(self, request_type: str, **params: object) -> object:
        return await self._venue.post_info(request_type, **params)

    async def post_action(
        self,
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        del action, nonce, signature, expires_after
        return {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {
                            "error": (
                                "Insufficient margin for 0x"
                                + ("ab" * 20)
                                + " oid 1234567"
                            )
                        }
                    ]
                },
            },
        }


@pytest.mark.asyncio
async def test_simulated_stage4_prints_redacted_fake_rejection() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    rejecting = _RejectingVenue(venue)
    runtime = await _simulated_runtime(module, venue, clock)
    runtime.adapter = HyperliquidAdapter(
        HyperliquidNetwork.TESTNET,
        _MASTER,
        rejecting,
        exchange_client=rejecting,
        nonce_manager=NonceManager(clock=clock),
        skew_guard=ClockSkewGuard(runtime.probe, clock),
        ms_clock=clock,
    )
    runtime.info = rejecting
    lines: list[object] = []
    try:
        code = await module.run_check(
            [
                "check_hyperliquid_adapter_live.py",
                "--run",
                "--allow-orders",
                "--stage",
                "4",
            ],
            output=lines.append,
            runtime=runtime,
        )
    finally:
        await runtime.close()
    text = "\n".join(str(item) for item in lines)
    block = _paste_block(text)
    assert "SIMULATED" in block
    assert "InsufficientMargin" in block
    assert "0x" + ("ab" * 20) not in text
    assert code == 0, text


async def _run_simulated(
    module: object,
    runtime: object,
    stage: str,
) -> tuple[int, str]:
    lines: list[object] = []
    argv = ["check_hyperliquid_adapter_live.py", "--run", "--stage", stage]
    if stage != "1":
        argv.append("--allow-orders")
    code = await module.run_check(argv, output=lines.append, runtime=runtime)
    return code, "\n".join(str(item) for item in lines)


def _paste_block(text: str) -> str:
    lines = text.splitlines()
    assert lines[0] == "PASTE"
    assert lines[-1] == "END PASTE"
    assert lines.count("PASTE") == 1
    assert lines.count("END PASTE") == 1
    return "\n".join(lines[1:-1])


@pytest.mark.asyncio
async def test_stage2_normal_cancel_prints_no_manual_check() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    assert code == 0, text
    assert "MANUAL CHECK" not in text
    assert "STAGE PASS" in text


@pytest.mark.asyncio
async def test_stage2_failing_cancel_prints_manual_check() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("cancel failed")

    runtime.adapter.cancel_order = boom
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    assert code == 1
    assert "MANUAL CHECK NEEDED" in text
    assert "FAIL unexpected RuntimeError" in text


@pytest.mark.asyncio
async def test_stage2_drop_reply_is_unclear_and_fails() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    assert code == 1
    assert "MANUAL CHECK NEEDED" in text
    assert "STAGE FAIL" in text


@pytest.mark.asyncio
async def test_stage2_refuses_when_an_open_order_already_exists() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._store("BTC", 0, True, Decimal("0.001"), Decimal("100"), "Gtc", False, None)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    assert code == 1
    assert "stage 2 refused: an open order already exists" in text
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_stage3_buy_drop_reply_is_not_a_passing_final_position() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "3")
    finally:
        await runtime.close()
    assert code == 1
    assert "MANUAL CHECK NEEDED" in text
    assert "PASS final position size" not in text
    assert "STAGE FAIL" in text


@pytest.mark.asyncio
async def test_stage4_unknown_outcome_is_not_counted_as_rejected() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "4")
    finally:
        await runtime.close()
    assert code == 1
    assert "PASS stage 4a rejected" not in text
    assert "FAIL stage 4a rejected" in text
    assert "MANUAL CHECK NEEDED" in text


@pytest.mark.asyncio
async def test_unexpected_runtime_error_in_stage1_and_stage2_hides_secrets() -> None:
    module = _script()
    address = "0x" + ("ab" * 20)
    number = "123456789"
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"wallet {address} order {number}")

    runtime.adapter.list_instruments = boom
    try:
        for stage in ("1", "2"):
            code, text = await _run_simulated(module, runtime, stage)
            assert code == 1
            assert "FAIL unexpected RuntimeError" in text
            assert "Traceback" not in text
            assert address not in text
            assert number not in text
            if stage == "2":
                assert "MANUAL CHECK NEEDED: an order or position may exist" in text
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_stage1_leverage_probe_prints_keys_type_and_value_not_hidden_numbers() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "1")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "activeAssetData BTC keys" in block
    assert "availableToTrade,coin,leverage,markPx,maxTradeSzs,user" in block
    assert "activeAssetData BTC leverage type cross" in block
    assert "activeAssetData BTC leverage value 20" in block
    assert "activeAssetData ETH keys" in block
    assert "activeAssetData ETH leverage type cross" in block
    assert "activeAssetData ETH leverage value 20" in block
    assert "87654321" not in text
    assert "87654322" not in text
    assert "76543210" not in text
    assert "76543211" not in text
    assert "65432109" not in text
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_stage1_active_asset_data_failure_does_not_stop_other_checks() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.info_fail("activeAssetData", after=0)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "1")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "FAIL activeAssetData BTC ExchangeDown" in block
    assert "FAIL activeAssetData ETH ExchangeDown" in block
    assert "hyperliquid exchange is unavailable" not in text
    assert "PASS clock probe offset_ms" in block
    assert "PASS validate_credentials ok" in block
    assert "PASS account mode unified" in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_simulated_stage_output_contains_no_secrets_or_venue_ids() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._next_oid = 88001122
    runtime = await _simulated_runtime(module, venue, clock)
    texts: list[str] = []
    try:
        for stage in ("1", "2", "3", "5"):
            code, text = await _run_simulated(module, runtime, stage)
            assert code == 0, text
            _paste_block(text)
            texts.append(text)
        rejecting = _RejectingVenue(venue)
        runtime.adapter = HyperliquidAdapter(
            HyperliquidNetwork.TESTNET,
            _MASTER,
            rejecting,
            exchange_client=rejecting,
            nonce_manager=NonceManager(clock=clock),
            skew_guard=ClockSkewGuard(runtime.probe, clock),
            ms_clock=clock,
        )
        runtime.info = rejecting
        code, text = await _run_simulated(module, runtime, "4")
        assert code == 0, text
        _paste_block(text)
        texts.append(text)
    finally:
        await runtime.close()
    combined = "\n".join(texts)
    assert _KEY not in combined
    assert _MASTER not in combined
    assert _AGENT not in combined
    for oid in venue.orders:
        assert str(oid) not in combined
    assert "88001122" not in combined


@pytest.mark.asyncio
async def test_drop_reply_stage2_manual_check_is_inside_paste_block() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED" in block
    assert "STAGE FAIL" in block


@pytest.mark.asyncio
async def test_unexpected_runtime_error_is_inside_paste_block() -> None:
    module = _script()
    address = "0x" + ("ab" * 20)
    number = "123456789"
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"wallet {address} order {number}")

    runtime.adapter.list_instruments = boom
    try:
        code, text = await _run_simulated(module, runtime, "1")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "FAIL unexpected RuntimeError" in block
    assert address not in block
    assert number not in block


@pytest.mark.asyncio
async def test_stage2_refuse_line_is_inside_paste_block() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._store("BTC", 0, True, Decimal("0.001"), Decimal("100"), "Gtc", False, None)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "2")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "stage 2 refused" in block


@pytest.mark.asyncio
async def test_run_output_is_only_the_paste_block() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        for stage in ("1", "2", "3", "5"):
            code, text = await _run_simulated(module, runtime, stage)
            assert code == 0, text
            _paste_block(text)
        rejecting = _RejectingVenue(venue)
        runtime.adapter = HyperliquidAdapter(
            HyperliquidNetwork.TESTNET,
            _MASTER,
            rejecting,
            exchange_client=rejecting,
            nonce_manager=NonceManager(clock=clock),
            skew_guard=ClockSkewGuard(runtime.probe, clock),
            ms_clock=clock,
        )
        runtime.info = rejecting
        code, text = await _run_simulated(module, runtime, "4")
        assert code == 0, text
        _paste_block(text)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_dry_run_lists_stage_5() -> None:
    module = _script()
    lines: list[object] = []
    code = await module.run_check(["check_hyperliquid_adapter_live.py"], output=lines.append)
    text = "\n".join(str(item) for item in lines)
    assert code == 0
    assert "stage 5" in text
    assert "set BTC cross leverage to 5" in text
    assert "restore the starting" in text


@pytest.mark.asyncio
async def test_stage5_without_allow_orders_refuses() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    lines: list[object] = []
    try:
        code = await module.run_check(
            ["check_hyperliquid_adapter_live.py", "--run", "--stage", "5"],
            output=lines.append,
            runtime=runtime,
        )
    finally:
        await runtime.close()
    assert code == 1
    assert any("allow-orders" in str(item) for item in lines)
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_simulated_stage5_leverage_round_trip_passes() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "SIMULATED" in block
    assert "updateLeverage reply ok" in block
    assert "PASS BTC leverage is cross 5" in block
    assert "PASS BTC leverage restored 20" in block
    assert "STAGE PASS" in block
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}


@pytest.mark.asyncio
async def test_stage5_refuses_when_btc_leverage_is_not_cross() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_coin_leverage("BTC", "isolated", 20)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "stage 5 refused: BTC leverage is not cross" in block
    assert venue.action_calls == 0
    assert venue.coin_leverage("BTC") == {"type": "isolated", "value": 20}


@pytest.mark.asyncio
async def test_stage5_unknown_outcome_prints_manual_check_and_restores() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    slept: list[float] = []
    inner = runtime.sleep

    async def tracking(seconds: float) -> None:
        slept.append(seconds)
        assert inner is not None
        await inner(seconds)

    runtime.sleep = tracking
    started = clock.now
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "UnknownOutcome" in block
    assert "MANUAL CHECK NEEDED (BTC leverage may have changed)" in block
    assert "waiting for the unclear send to become conclusive" in block
    assert slept
    assert clock.now >= started + 18_000
    assert "stage 5 restore" in block
    assert "PASS BTC leverage restored 20" in block
    assert "STAGE FAIL" in block
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}
    assert venue.action_calls == 2


@pytest.mark.asyncio
async def test_stage5_restore_failure_is_its_own_fail_line() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    original = runtime.adapter.set_leverage
    calls = {"n": 0}

    async def flaky(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("restore failed")
        await original(*args, **kwargs)

    runtime.adapter.set_leverage = flaky
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "PASS BTC leverage is cross 5" in block
    assert "FAIL BTC leverage restored" in block
    assert "MANUAL CHECK NEEDED (BTC leverage may still be at the test value)" in block
    assert "STAGE FAIL" in block
    assert calls["n"] == 2


@pytest.mark.parametrize("blocker", ["order", "position"])
@pytest.mark.asyncio
async def test_stage5_refuses_when_open_order_or_btc_position_exists(blocker: str) -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    if blocker == "order":
        venue._store("BTC", 0, True, Decimal("0.001"), Decimal("100"), "Gtc", False, None)
    else:
        venue._positions["BTC"] = Decimal("0.001")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "stage 5 refused: a BTC position or an open order already exists" in block
    assert venue.action_calls == 0
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}


@pytest.mark.asyncio
async def test_simulated_stage5_output_contains_no_secrets() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert _KEY not in text
    assert _MASTER not in text
    assert _AGENT not in text
    assert "87654321" not in text
    assert "87654322" not in text
    assert "76543210" not in text
    assert "76543211" not in text
    assert "65432109" not in text
    assert "STAGE PASS" in block


@pytest.mark.asyncio
async def test_stage5_unclear_send_that_did_not_apply_skips_restore() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    original = venue.post_action

    async def drop_without_apply(
        action: object,
        nonce: int,
        signature: object,
        expires_after: int | None = None,
    ) -> dict[str, object]:
        before = venue.coin_leverage("BTC")
        try:
            return await original(action, nonce, signature, expires_after)
        except Exception:
            kind = before.get("type")
            value = before.get("value")
            if isinstance(kind, str) and isinstance(value, int):
                venue.set_coin_leverage("BTC", kind, value)
            raise

    venue.post_action = drop_without_apply
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (BTC leverage may have changed)" in block
    assert "waiting for the unclear send to become conclusive" in block
    assert "PASS BTC leverage restored 20" in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 1
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}


@pytest.mark.asyncio
async def test_stage5_rejected_first_set_skips_restore() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("top_level_err")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "ExchangeRejected" in block
    assert "BTC leverage already at start" in block
    assert venue.action_calls == 1
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 20}


@pytest.mark.asyncio
async def test_stage5_starting_leverage_5_uses_test_leverage_4() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.set_coin_leverage("BTC", "cross", 5)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "BTC test leverage 4" in block
    assert "PASS BTC leverage is cross 4" in block
    assert "PASS BTC leverage restored 5" in block
    assert "STAGE PASS" in block
    assert venue.coin_leverage("BTC") == {"type": "cross", "value": 5}


@pytest.mark.asyncio
async def test_stage5_failed_restore_send_prints_manual_check() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    original = runtime.adapter.set_leverage
    calls = {"n": 0}

    async def flaky(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("restore failed")
        await original(*args, **kwargs)

    runtime.adapter.set_leverage = flaky
    try:
        code, text = await _run_simulated(module, runtime, "5")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (BTC leverage may still be at the test value)" in block
    assert "STAGE FAIL" in block
    assert calls["n"] == 2


async def _run_stage6(
    module: object,
    runtime: object,
    *,
    include_website_order: bool = False,
) -> tuple[int, str]:
    lines: list[object] = []
    argv = [
        "check_hyperliquid_adapter_live.py",
        "--run",
        "--allow-orders",
        "--stage",
        "6",
    ]
    if include_website_order:
        argv.append("--include-website-order")
    code = await module.run_check(argv, output=lines.append, runtime=runtime)
    return code, "\n".join(str(item) for item in lines)


@pytest.mark.asyncio
async def test_dry_run_lists_stage_6_and_the_website_order_flag() -> None:
    module = _script()
    lines: list[object] = []
    code = await module.run_check(["check_hyperliquid_adapter_live.py"], output=lines.append)
    text = "\n".join(str(item) for item in lines)
    assert code == 0
    assert "stage 6" in text
    assert "--include-website-order" in text
    assert "cancel_all cancels EVERY open order on the account" in text
    assert "exactly one open website order" in text


@pytest.mark.asyncio
async def test_stage6_without_allow_orders_refuses() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    lines: list[object] = []
    try:
        code = await module.run_check(
            ["check_hyperliquid_adapter_live.py", "--run", "--stage", "6"],
            output=lines.append,
            runtime=runtime,
        )
    finally:
        await runtime.close()
    assert code == 1
    assert any("allow-orders" in str(item) for item in lines)
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_simulated_stage6_happy_path_ends_pass_and_empty_cancel_sends_nothing() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "SIMULATED" in block
    assert "cancel by order id reply ok" in block
    assert "PASS empty cancel_all returns zero items" in block
    assert "PASS empty cancel_all sent nothing" in block
    assert "STAGE PASS" in block
    assert venue.action_calls == 3
    assert venue.live_orders() == []


@pytest.mark.asyncio
async def test_simulated_stage6_with_website_order_cancels_three() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.seed_open_order("BTC", cloid=None, price=Decimal("100"), size=Decimal("0.001"))
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime, include_website_order=True)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "PASS cancel_all item count 3" in block
    assert "PASS exactly one item has client_order_id None 1" in block
    assert "STAGE PASS" in block
    assert venue.action_calls == 3
    assert venue.live_orders() == []


@pytest.mark.parametrize("count", [0, 2])
@pytest.mark.asyncio
async def test_stage6_with_flag_refuses_unless_exactly_one_website_order(count: int) -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    for _ in range(count):
        venue.seed_open_order("BTC", cloid=None, price=Decimal("100"), size=Decimal("0.001"))
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime, include_website_order=True)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "FAIL stage 6: expected exactly one website order" in block
    assert venue.action_calls == 0
    assert len(venue.live_orders()) == count


@pytest.mark.asyncio
async def test_stage6_with_flag_refuses_when_the_one_order_has_a_pluri_client_id() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.seed_open_order(
        "BTC",
        cloid="0x" + ("ab" * 16),
        price=Decimal("100"),
        size=Decimal("0.001"),
    )
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime, include_website_order=True)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "FAIL stage 6: the open order has a Pluri client id" in block
    assert venue.action_calls == 0
    assert len(venue.live_orders()) == 1


@pytest.mark.asyncio
async def test_stage6_without_flag_refuses_when_any_order_exists() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.seed_open_order("BTC", cloid=None, price=Decimal("100"), size=Decimal("0.001"))
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "FAIL stage 6: an open order already exists" in block
    assert venue.action_calls == 0
    assert len(venue.live_orders()) == 1


@pytest.mark.asyncio
async def test_stage6_unclear_placement_prints_manual_check_and_still_cancels() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED" in block
    assert "cancel_all CANCELLED" in block
    assert "STAGE FAIL" in block
    assert venue.live_orders() == []
    assert venue.action_calls == 2


@pytest.mark.asyncio
async def test_stage6_cancel_all_unknown_waits_and_rereads() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply", after=2)
    runtime = await _simulated_runtime(module, venue, clock)
    slept: list[float] = []
    inner = runtime.sleep

    async def tracking(seconds: float) -> None:
        slept.append(seconds)
        assert inner is not None
        await inner(seconds)

    runtime.sleep = tracking
    started = clock.now
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (open orders may remain)" in block
    assert "waiting for the unclear send to become conclusive" in block
    assert slept
    assert clock.now >= started + 18_000
    assert "STAGE FAIL" in block
    assert venue.action_calls == 3


@pytest.mark.asyncio
async def test_stage6_one_rejected_cancel_prints_redacted_reason_and_fails() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("cancel_one_fails", after=2)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "cancel_all REJECTED 1" in block
    assert "cancel_all item REJECTED" in block
    assert "Order was never placed, already canceled, or filled." in block
    assert "STAGE FAIL" in block
    assert len(venue.live_orders()) == 1


@pytest.mark.asyncio
async def test_simulated_stage6_output_contains_no_secrets_prices_or_sizes() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._next_oid = 88001122
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_stage6(module, runtime)
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert _KEY not in text
    assert _MASTER not in text
    assert _AGENT not in text
    assert "88001122" not in text
    for oid in venue.orders:
        assert str(oid) not in text
    btc = next(item for item in parse_universe(_META) if item.instrument.venue_symbol == "BTC")
    mid = venue.mid("BTC")
    near = module.choose_limit_price(mid, btc.sz_decimals, Decimal("0.80"))
    far = module.choose_limit_price(mid, btc.sz_decimals, Decimal("0.79"))
    near_size = module.choose_size(near, btc.sz_decimals)
    far_size = module.choose_size(far, btc.sz_decimals)
    for value in (mid, near, far, near_size, far_size):
        assert str(value) not in text
    assert "STAGE PASS" in block


@pytest.mark.asyncio
async def test_dry_run_lists_stage_7() -> None:
    module = _script()
    lines: list[object] = []
    code = await module.run_check(["check_hyperliquid_adapter_live.py"], output=lines.append)
    text = "\n".join(str(item) for item in lines)
    assert code == 0
    assert "stage 7" in text
    assert "close_position" in text
    assert "about 24 USD" in text
    assert "never touches an existing ETH position" in text


@pytest.mark.asyncio
async def test_stage7_without_allow_orders_refuses() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    lines: list[object] = []
    try:
        code = await module.run_check(
            ["check_hyperliquid_adapter_live.py", "--run", "--stage", "7"],
            output=lines.append,
            runtime=runtime,
        )
    finally:
        await runtime.close()
    assert code == 1
    assert any("allow-orders" in str(item) for item in lines)
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_simulated_stage7_happy_path_ends_flat() -> None:
    assert SIMULATED is True
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._positions["ETH"] = Decimal("0.01")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "SIMULATED" in block
    assert "PASS BTC long exists" in block
    assert "FILLED" in block
    assert "PASS partial close FILLED" in block
    assert "PASS remaining BTC position is the other half" in block
    assert "PASS full close FILLED" in block
    assert "PASS no BTC position remains" in block
    assert "PASS replay close same exchange order id" in block
    assert "PASS replay close sent nothing" in block
    assert "PASS BTC fill count did not grow" in block
    assert "PASS close_position with max_slippage_bps None refused" in block
    assert "PASS close_position on a flat account refused" in block
    assert "STAGE PASS" in block
    assert venue.action_calls == 3
    assert venue._positions.get("BTC", Decimal("0")) == 0
    assert venue._positions.get("ETH") == Decimal("0.01")


@pytest.mark.asyncio
async def test_stage7_refuses_when_a_btc_position_exists() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._positions["BTC"] = Decimal("0.001")
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "stage 7 refused" in block
    assert venue.action_calls == 0
    assert venue._positions.get("BTC") == Decimal("0.001")


@pytest.mark.asyncio
async def test_stage7_refuses_when_an_open_order_exists() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.seed_open_order("BTC", cloid=None, price=Decimal("100"), size=Decimal("0.001"))
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "stage 7 refused" in block
    assert venue.action_calls == 0
    assert len(venue.live_orders()) == 1


@pytest.mark.asyncio
async def test_stage7_clear_close_reject_runs_cleanup_once() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("top_level_err", after=1)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "ExchangeRejected" in block
    assert "cleanup close status" in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 3
    assert venue._positions.get("BTC", Decimal("0")) == 0


@pytest.mark.asyncio
async def test_stage7_partial_close_drop_reply_manual_check_no_cleanup() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply", after=1)
    runtime = await _simulated_runtime(module, venue, clock)
    slept: list[float] = []
    inner = runtime.sleep

    async def tracking(seconds: float) -> None:
        slept.append(seconds)
        assert inner is not None
        await inner(seconds)

    runtime.sleep = tracking
    started = clock.now
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "waiting for the unclear send to become conclusive" in block
    assert "BTC position after unclear send: present" in block
    assert "cleanup close" not in block
    assert slept
    assert clock.now >= started + 18_000
    assert "STAGE FAIL" in block
    assert venue.action_calls == 2


@pytest.mark.asyncio
async def test_stage7_refusal_steps_pass() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert "PASS close_position with max_slippage_bps None refused" in block
    assert "PASS close_position on a flat account refused" in block
    assert venue.action_calls == 3


@pytest.mark.asyncio
async def test_simulated_stage7_output_contains_no_secrets_prices_or_sizes() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue._next_oid = 88001122
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 0, text
    assert _KEY not in text
    assert _MASTER not in text
    assert _AGENT not in text
    assert "88001122" not in text
    for oid in venue.orders:
        assert str(oid) not in text
    btc = next(item for item in parse_universe(_META) if item.instrument.venue_symbol == "BTC")
    mid = venue.mid("BTC")
    size = module.choose_stage7_size(mid, btc.sz_decimals)
    half = size / 2
    for value in (mid, size, half):
        assert str(value) not in text
    assert "STAGE PASS" in block


@pytest.mark.asyncio
async def test_stage7_unexpected_open_error_manual_check_no_cleanup() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected")

    runtime.adapter.place_order = boom
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "BTC position after unclear send: absent" in block
    assert "cleanup close" not in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 0


@pytest.mark.asyncio
async def test_stage7_unexpected_partial_close_error_manual_check_no_cleanup() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected")

    runtime.adapter.close_position = boom
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "BTC position after unclear send: present" in block
    assert "cleanup close" not in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 1


@pytest.mark.asyncio
async def test_stage7_unexpected_full_close_error_manual_check_no_cleanup() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    original = runtime.adapter.close_position
    calls = {"n": 0}

    async def boom_on_full(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("injected")
        return await original(*args, **kwargs)

    runtime.adapter.close_position = boom_on_full
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "BTC position after unclear send: present" in block
    assert "cleanup close" not in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 2


@pytest.mark.asyncio
async def test_stage7_full_close_drop_reply_reports_absent_position() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    venue.arm("drop_reply", after=2)
    runtime = await _simulated_runtime(module, venue, clock)
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "BTC position after unclear send: absent" in block
    assert "cleanup close" not in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 3


@pytest.mark.asyncio
async def test_stage7_unexpected_replay_error_prints_manual_check() -> None:
    module = _script()
    clock = _Clock()
    venue = SimVenue(clock, agent_address=_AGENT)
    runtime = await _simulated_runtime(module, venue, clock)
    original = runtime.adapter.close_position
    calls = {"n": 0}

    async def boom_on_replay(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("injected")
        return await original(*args, **kwargs)

    runtime.adapter.close_position = boom_on_replay
    try:
        code, text = await _run_simulated(module, runtime, "7")
    finally:
        await runtime.close()
    block = _paste_block(text)
    assert code == 1
    assert "MANUAL CHECK NEEDED (a BTC position may remain)" in block
    assert "cleanup close" not in block
    assert "STAGE FAIL" in block
    assert venue.action_calls == 3
