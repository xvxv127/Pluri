"""Live-order script helpers. No network, no .env.local, and the script is not run."""

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from pluri_api.exchanges.hyperliquid.instruments import is_valid_price, is_valid_size

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "place_and_cancel_testnet_order.py"


def _script():
    spec = importlib.util.spec_from_file_location("place_and_cancel_testnet_order", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_buy_price_is_about_thirty_percent_below_the_mid_and_valid() -> None:
    module = _script()
    price = module.choose_buy_price(Decimal("46027.5"), 5)
    assert price < Decimal("46027.5")
    assert price <= Decimal("46027.5") * Decimal("0.7")
    assert is_valid_price(price, 5)


def test_size_is_rounded_up_and_notional_is_at_least_eleven() -> None:
    module = _script()
    price = Decimal("32219")
    size = module.choose_size(price, 5)
    assert is_valid_size(size, 5)
    assert size * price >= Decimal("11")
    assert size * price >= Decimal("12")


def test_redaction_hides_an_address() -> None:
    module = _script()
    address = "0x" + "ab" * 20
    assert module.redact_addresses("from " + address) == "from 0x..."


def test_script_refuses_to_send_without_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _script()
    seen: list[bool] = []

    async def _fake_run(send: bool) -> None:
        seen.append(send)

    monkeypatch.setattr(sys, "argv", ["place_and_cancel_testnet_order.py"])
    monkeypatch.setattr(module, "_run", _fake_run)
    module.main()
    assert seen == [False]
    assert module.wants_send(["place_and_cancel_testnet_order.py"]) is False
    assert module.wants_send(["place_and_cancel_testnet_order.py", "--send"]) is True


def test_script_allowlist_is_testnet_only() -> None:
    module = _script()
    assert module.ALLOWED_URLS == frozenset(
        {
            "https://api.hyperliquid-testnet.xyz/info",
            "https://api.hyperliquid-testnet.xyz/exchange",
        }
    )
    with pytest.raises(SystemExit, match="not allowlisted"):
        module._require_allowed("https://api.hyperliquid.xyz/exchange")
