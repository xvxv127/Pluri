"""The adapters this suite runs. Add a harness here to cover another exchange."""

from collections.abc import Callable

from tests.exchanges.contract.fake_harness import FakeHarness
from tests.exchanges.contract.harness import ContractHarness
from tests.exchanges.contract.hyperliquid_harness import HyperliquidReadHarness
from tests.exchanges.contract.hyperliquid_trading_harness import HyperliquidTradingHarness

from pluri_api.domain.enums import PositionMode


def _fake_one_way() -> ContractHarness:
    return FakeHarness(PositionMode.ONE_WAY)


def _fake_hedge() -> ContractHarness:
    return FakeHarness(PositionMode.HEDGE)


def _hyperliquid_read() -> ContractHarness:
    return HyperliquidReadHarness()


def _hyperliquid_trading() -> ContractHarness:
    return HyperliquidTradingHarness()


HARNESSES: list[tuple[str, Callable[[], ContractHarness]]] = [
    ("fake", _fake_one_way),
    ("fake-hedge", _fake_hedge),
    ("hyperliquid-read", _hyperliquid_read),
    ("hyperliquid-trading", _hyperliquid_trading),
]
