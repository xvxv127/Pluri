"""Ledger capture builders, sanitizer, and printed summary. No network."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "capture_hyperliquid_ledger.py"
_MASTER = "0x" + ("ab" * 20)
_DEST = "0x" + ("cd" * 20)
_VAULT = "0x" + ("ef" * 20)
_HASH = "0x" + ("34" * 32)
_AMOUNT = "123.45"
_DELTA_TYPES = (
    "deposit",
    "withdraw",
    "internalTransfer",
    "subAccountTransfer",
    "spotTransfer",
    "vaultCreate",
    "vaultDeposit",
    "vaultWithdraw",
    "vaultDistribution",
    "vaultLeaderCommission",
    "liquidation",
    "rewardsClaim",
    "accountClassTransfer",
    "spotGenesis",
    "accountActivationGas",
    "perpDexClassTransfer",
    "deployGasAuction",
)


def _script():
    spec = importlib.util.spec_from_file_location("capture_hyperliquid_ledger", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _item(kind: str, time_ms: int) -> dict[str, object]:
    return {
        "time": time_ms,
        "hash": _HASH,
        "delta": {
            "type": kind,
            "user": _MASTER,
            "destination": _DEST,
            "vault": _VAULT,
            "usdc": _AMOUNT,
            "coin": "USDC",
        },
    }


def _full_ledger() -> list[dict[str, object]]:
    return [_item(kind, 1_000 + index) for index, kind in enumerate(_DELTA_TYPES)]


def test_request_builders_match_the_planned_bodies() -> None:
    module = _script()
    start_ms = 1_700_000_000_000
    planned = module.ledger_requests(_MASTER, start_ms)
    names = [name for name, _body in planned]
    bodies = [body for _name, body in planned]
    assert names == [
        "userNonFundingLedgerUpdates_all",
        "userNonFundingLedgerUpdates_30d",
        "userVaultEquities",
        "delegations",
        "delegatorSummary",
        "delegatorHistory",
    ]
    assert bodies[0] == {
        "type": "userNonFundingLedgerUpdates",
        "user": _MASTER,
        "startTime": 0,
    }
    assert bodies[1] == {
        "type": "userNonFundingLedgerUpdates",
        "user": _MASTER,
        "startTime": start_ms,
    }
    assert set(bodies[0]) == set(bodies[1])
    assert "endTime" not in bodies[0]
    assert "endTime" not in bodies[1]
    assert bodies[0]["startTime"] != bodies[1]["startTime"]
    for body in bodies[2:]:
        assert set(body) == {"type", "user"}
        assert body["user"] == _MASTER


def test_sanitizer_replaces_addresses_and_hashes_and_the_guard_accepts() -> None:
    module = _script()
    sanitized = module.placeholder_hashes(
        module.account_capture.sanitize_account_payload(_full_ledger(), _MASTER, set())
    )
    rendered = json.dumps(sanitized)
    assert _MASTER.lower() not in rendered.lower()
    assert _DEST.lower() not in rendered.lower()
    assert _VAULT.lower() not in rendered.lower()
    assert _HASH.lower() not in rendered.lower()
    assert _AMOUNT in rendered
    assert "USDC" in rendered
    assert module.account_capture.forbidden_tokens(rendered, _MASTER) == []
    assert module.account_capture.final_guard_finds_secret(rendered, _MASTER) is False
    assert {item["delta"]["type"] for item in sanitized} == set(_DELTA_TYPES)
    assert re.search(r"(?i)0x[0-9a-f]{64}", rendered) is None


def test_placeholder_hashes_are_stable_and_cover_keys() -> None:
    module = _script()
    first = "0x" + ("0" * 60) + "00ab"
    second = "0x" + ("0" * 60) + "00cd"
    payload = {
        first.upper(): first,
        "again": first.lower(),
        "other": second,
        "nested": [{"hash": first}],
    }
    replaced = module.placeholder_hashes(payload)
    assert "<hash-00ab>" in replaced
    assert replaced["<hash-00ab>"] == "<hash-00ab>"
    assert replaced["again"] == "<hash-00ab>"
    assert replaced["other"] == "<hash-00cd>"
    assert replaced["nested"][0]["hash"] == "<hash-00ab>"
    rendered = json.dumps(replaced)
    assert re.search(r"(?i)0x[0-9a-f]{64}", rendered) is None
    assert module.account_capture.final_guard_finds_secret(rendered, _MASTER) is False
    assert module.account_capture.final_guard_finds_secret(_MASTER, _MASTER) is True
    assert module.account_capture.final_guard_finds_secret("0x" + ("ab" * 32), _MASTER) is True


def test_writer_refuses_a_payload_that_still_holds_a_real_address(tmp_path: Path) -> None:
    module = _script()
    leaked = json.dumps({"user": _MASTER})
    with pytest.raises(module.account_capture.SanitizedOutputRefused) as caught:
        module.account_capture.write_sanitized_capture(
            tmp_path, [("userNonFundingLedgerUpdates_all", leaked)], "{}\n", _MASTER
        )
    assert list(tmp_path.iterdir()) == []
    assert _MASTER.lower() not in str(caught.value).lower()


def test_ledger_summary_counts_types_limit_and_time_order() -> None:
    module = _script()
    counted = module.ledger_summary(
        [_item("deposit", 10), _item("withdraw", 20), _item("deposit", 30)]
    )
    assert counted == [
        "at-limit: no",
        "delta types: deposit 2, withdraw 1",
        "order: ascending",
    ]
    descending = module.ledger_summary([_item("deposit", 30), _item("withdraw", 20)])
    assert "order: descending" in descending
    mixed = module.ledger_summary(
        [_item("deposit", 10), _item("withdraw", 30), _item("deposit", 20)]
    )
    assert "order: mixed" in mixed
    empty = module.ledger_summary([])
    assert empty == ["at-limit: no", "delta types: none", "order: ascending"]
    at_limit = module.ledger_summary([_item("deposit", index) for index in range(500)])
    assert at_limit[0] == "at-limit: yes"


def test_unexpected_shape_does_not_crash() -> None:
    module = _script()
    assert module.ledger_summary({"delta": "no"}) == ["shape: unexpected"]
    assert module.ledger_summary(["not-an-item"]) == ["shape: unexpected"]
    assert module.ledger_summary([{"time": 1}]) == ["shape: unexpected"]
    assert module.other_summary({"vault": "x"}) == ["shape: unexpected"]
    assert module.other_summary(["x"]) == ["shape: unexpected"]
    assert module.summary_lines("delegations", 200, "nope")[-1] == "shape: unexpected"


def test_non_allowlisted_url_is_refused() -> None:
    module = _script()
    with pytest.raises(SystemExit, match="not allowlisted"):
        module.account_capture._require_allowed("https://api.hyperliquid.xyz/info")


def test_script_refuses_any_command_line_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _script()
    monkeypatch.setattr(sys, "argv", ["capture_hyperliquid_ledger.py", "--send"])
    with pytest.raises(SystemExit, match="takes no arguments"):
        module.main()


def test_printed_summary_omits_addresses_hashes_and_amounts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _script()
    payload = _full_ledger()
    for line in module.summary_lines("userNonFundingLedgerUpdates_all", 200, payload):
        print(line)
    for line in module.summary_lines(
        "userVaultEquities",
        200,
        [{"vaultAddress": _VAULT, "equity": _AMOUNT}],
    ):
        print(line)
    text = capsys.readouterr().out
    assert _MASTER.lower() not in text.lower()
    assert _DEST.lower() not in text.lower()
    assert _VAULT.lower() not in text.lower()
    assert _HASH.lower() not in text.lower()
    assert _AMOUNT not in text
    assert "deposit 1" in text
    assert "keys: equity, vaultAddress" in text
