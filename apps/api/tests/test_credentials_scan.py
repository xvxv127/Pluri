"""New credential tests must not contain a 0x plus 64 hex literal."""

import re
from pathlib import Path

_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src" / "pluri_api" / "credentials"


def test_credential_test_files_have_no_0x_64_hex_literal() -> None:
    found: list[str] = []
    paths = [
        *sorted(_TESTS.glob("test_credentials_*.py")),
        *sorted((_TESTS / "credentials").glob("*.py")),
        _TESTS / "credentials_db.py",
        _TESTS / "credentials_outbox_db.py",
        *sorted(_SRC.glob("*.py")),
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if _OX64.search(text):
            found.append(path.name)
    assert found == []
