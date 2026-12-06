from pathlib import Path


def test_domain_source_does_not_call_float() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "pluri_api" / "domain"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "float(" in text:
            offenders.append(str(path))
    assert offenders == []
