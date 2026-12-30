"""Seal and open must not leak secrets, keys, ciphertext, nonces, or ids."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest
from tests.test_credentials_support import (
    context,
    hyperliquid_secrets,
    pair,
    secret_values,
)

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.envelope import SealedSecret
from pluri_api.credentials.errors import DecryptionFailed

_SRC = Path(__file__).resolve().parents[1] / "src" / "pluri_api" / "credentials"


def _forbidden(sealed: SealedSecret, ctx: CredentialContext) -> list[str]:
    secrets = hyperliquid_secrets()
    values = secret_values(secrets)
    values.extend(
        [
            sealed.ciphertext.hex(),
            sealed.nonce.hex(),
            sealed.wrapped_dek.hex(),
            ctx.user_id,
            ctx.account_id,
            ctx.record_id,
        ]
    )
    return values


def test_repr_logs_and_output_hide_secrets(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    _service, cipher, opener = pair()
    ctx = context()
    secrets = hyperliquid_secrets()
    sealed = cipher.seal_secret(secrets, ctx)
    opened = opener.open_secret(sealed, ctx)
    assert set(opened) == set(secrets)
    rendered = " ".join(
        [
            repr(sealed),
            str(sealed),
            repr(ctx),
            str(ctx),
            repr(cipher),
            repr(opener),
        ]
    )
    with pytest.raises(DecryptionFailed) as caught:
        opener.open_secret(sealed, context(user_id="user-other"))
    rendered += f" {caught.value} {caught.value!r}"
    captured = capsys.readouterr()
    blob = rendered + caplog.text + captured.out + captured.err
    for item in _forbidden(sealed, ctx):
        assert item not in blob


def test_new_source_files_have_no_print_or_unexpected_logging() -> None:
    for path in sorted(_SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print"
            if isinstance(node, ast.Attribute) and node.attr in {
                "debug",
                "info",
                "warning",
                "error",
                "exception",
                "critical",
                "log",
            }:
                if isinstance(node.value, ast.Name) and node.value.id in {
                    "logging",
                    "logger",
                    "log",
                }:
                    if path.name == "session_provider.py" and node.attr == "warning":
                        continue
                    if path.name == "jobs.py" and node.attr == "error":
                        continue
                    raise AssertionError("unexpected logging call")
