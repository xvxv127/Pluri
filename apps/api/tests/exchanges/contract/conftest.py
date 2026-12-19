import pytest
from tests.exchanges.contract.hyperliquid_trading_xfail import HYPERLIQUID_TRADING_XFAIL


def pytest_configure(config) -> None:  # type: ignore[no-untyped-def]
    config.addinivalue_line(
        "markers",
        "needs_faults: contract test that needs a simulated fault injector",
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "hyperliquid-trading" not in item.nodeid:
            continue
        reason = HYPERLIQUID_TRADING_XFAIL.get(item.originalname or item.name)
        if reason is None:
            continue
        item.add_marker(pytest.mark.xfail(strict=True, reason=reason))
