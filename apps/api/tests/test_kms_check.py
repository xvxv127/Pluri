"""KMS check script safety. No network, no AWS, and the script is not run live."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "kms_check.py"
_ARN = "arn:aws:kms:eu-central-1:000000000000:key/test-key-1"


def _script():
    spec = importlib.util.spec_from_file_location("kms_check", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_dry_run_makes_no_aws_call_and_prints_no_arn(monkeypatch, capsys) -> None:
    module = _script()
    monkeypatch.setenv("KMS_CHECK_KEY_ARN", _ARN)
    lines: list[str] = []
    code = module.run_check(["kms_check.py", "--role", "api"], output=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert "no AWS call was made" in text
    assert _ARN not in text
    assert "KMS_CHECK_KEY_ARN" not in text


def test_send_without_confirmation_refuses(monkeypatch) -> None:
    module = _script()
    monkeypatch.setenv("KMS_CHECK_KEY_ARN", _ARN)
    lines: list[str] = []
    code = module.run_check(
        ["kms_check.py", "--send", "--role", "worker"],
        output=lines.append,
        confirm=lambda: "no",
    )
    text = "\n".join(lines)
    assert code == 1
    assert "CONFIRMATION" in text
    assert _ARN not in text


def test_script_source_never_takes_arn_on_the_command_line() -> None:
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "--key-arn" not in text
    assert "KMS_CHECK_KEY_ARN" in text
    assert "YES CHECK KMS WITH A THROWAWAY KEY" in text
