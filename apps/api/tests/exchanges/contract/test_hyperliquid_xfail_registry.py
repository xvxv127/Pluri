"""Xfail names must match real contract tests. Parsed with ast; modules are not imported."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.exchanges.contract.hyperliquid_trading_xfail import HYPERLIQUID_TRADING_XFAIL

_CONTRACT_DIR = Path(__file__).resolve().parent


def contract_test_names() -> set[str]:
    names: set[str] = set()
    for path in sorted(_CONTRACT_DIR.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                names.add(node.name)
    return names


def missing_xfail_names(xfail: dict[str, str], defined: set[str]) -> list[str]:
    return sorted(name for name in xfail if name not in defined)


def test_hyperliquid_xfail_names_match_contract_tests() -> None:
    defined = contract_test_names()
    missing = missing_xfail_names(HYPERLIQUID_TRADING_XFAIL, defined)
    assert missing == []
    for name, reason in HYPERLIQUID_TRADING_XFAIL.items():
        assert isinstance(reason, str)
        assert reason != ""
        assert name in defined


def test_missing_xfail_name_is_reported() -> None:
    defined = contract_test_names()
    fake = {"test_this_name_does_not_exist": "probe"}
    assert missing_xfail_names(fake, defined) == ["test_this_name_does_not_exist"]
