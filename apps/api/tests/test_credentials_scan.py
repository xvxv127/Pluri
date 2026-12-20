"""New credential tests must not contain a 0x plus 64 hex literal."""

import re
from pathlib import Path

_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_TESTS = Path(__file__).resolve().parent


def test_credential_test_files_have_no_0x_64_hex_literal() -> None:
    found: list[str] = []
    for path in sorted(_TESTS.glob("test_credentials_*.py")):
        text = path.read_text(encoding="utf-8")
        if _OX64.search(text):
            found.append(path.name)
    assert found == []
