"""Security outbox migration text checks. No database."""

import re
from pathlib import Path

_OX64 = re.compile(r"(?i)(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_MIGRATION_NAME = "20261231120000_security_outbox.sql"
_MIGRATIONS = Path(__file__).resolve().parents[3] / "supabase" / "migrations"


def _migration_text() -> str:
    path = _MIGRATIONS / _MIGRATION_NAME
    assert path.is_file()
    return path.read_text(encoding="utf-8")


def test_security_outbox_migration_exists_and_sorts_after_existing() -> None:
    path = _MIGRATIONS / _MIGRATION_NAME
    assert path.is_file()
    names = sorted(item.name for item in _MIGRATIONS.glob("*.sql"))
    assert _MIGRATION_NAME in names
    others = [name for name in names if name != _MIGRATION_NAME]
    assert others
    assert all(_MIGRATION_NAME > name for name in others)
    assert names[-1] == _MIGRATION_NAME


def test_security_outbox_migration_text_guards() -> None:
    text = _migration_text()
    assert re.search(r"(?i)\bDROP\s+TABLE\b", text) is None
    assert "dedupe_key text NOT NULL" in text
    assert "UNIQUE (dedupe_key)" in text
    assert "ALTER TABLE security_outbox ENABLE ROW LEVEL SECURITY" in text
    assert "REVOKE ALL ON TABLE security_outbox FROM anon" in text
    assert "REVOKE ALL ON TABLE security_outbox FROM authenticated" in text
    assert _OX64.search(text) is None
    guard = text.split("CREATE FUNCTION security_outbox_guard_update()")[1].split(
        "CREATE TRIGGER security_outbox_guard_update"
    )[0]
    assert (
        "IF OLD.status = 'SENT' THEN" in guard
        and "RAISE EXCEPTION 'security_outbox sent rows are immutable'" in guard
    )
