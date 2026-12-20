"""Hand-run AWS KMS check with a throwaway key. The application never imports this.

Dry run by default. Real calls need --send and the typed confirmation. The key
ARN comes only from KMS_CHECK_KEY_ARN. The script never prints an ARN, key,
id, context, or AWS message. CI never runs this.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

_API_ROOT = Path(__file__).resolve().parents[1]
_SRC = _API_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from pluri_api.credentials.context import context_for_record  # noqa: E402
from pluri_api.credentials.crypto import DataKey, seal  # noqa: E402
from pluri_api.credentials.crypto import open as open_aead  # noqa: E402
from pluri_api.credentials.errors import KeyServiceDenied  # noqa: E402
from pluri_api.credentials.kms_key_service import (  # noqa: E402
    InvalidKmsConfig,
    KmsConfig,
    KmsKeyRewrapper,
    KmsKeyUnwrapper,
    KmsKeyWrapper,
    default_kms_client,
)
from pluri_api.domain.enums import ExchangeEnvironment  # noqa: E402

CONFIRM_PHRASE = "YES CHECK KMS WITH A THROWAWAY KEY"
ENV_KEY_ARN = "KMS_CHECK_KEY_ARN"
CHECK_FILE = Path(tempfile.gettempdir()) / "pluri-kms-check.json"
ROLES = ("api", "worker", "rotation")

Output = Callable[[object], None]
Confirm = Callable[[], str]


def _emit(output: Output | None, line: str) -> None:
    printer = print if output is None else output
    printer(line)


def _step(output: Output | None, name: str, status: str, reason: str | None = None) -> None:
    if reason is None:
        _emit(output, f"{name}: {status}")
        return
    _emit(output, f"{name}: {status} {reason}")


def _context():
    return context_for_record(
        user_id="kms-check-user",
        account_id="kms-check-account",
        exchange_code="hyperliquid",
        environment=ExchangeEnvironment.TESTNET,
        record_id="kms-check-record",
        schema_version=1,
        credential_version=1,
    )


def _config_from_env() -> KmsConfig:
    arn = os.environ.get(ENV_KEY_ARN, "")
    return KmsConfig(key_arns={1: arn}, current_version=1)


def _write_check_file(payload: dict[str, str | int]) -> None:
    CHECK_FILE.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")


def _read_check_file() -> dict[str, object]:
    loaded = json.loads(CHECK_FILE.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("bad check file")
    return loaded


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _unb64(value: object) -> bytes:
    if not isinstance(value, str) or value == "":
        raise ValueError("bad check file")
    return base64.b64decode(value.encode("ascii"), validate=True)


def run_check(
    argv: list[str],
    *,
    output: Output | None = None,
    confirm: Confirm | None = None,
) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--role", choices=ROLES, required=True)
    args = parser.parse_args(argv[1:])

    if not args.send:
        _step(output, "dry-run", "OK")
        _step(output, f"role-{args.role}", "OK")
        _emit(output, "no AWS call was made")
        return 0

    ask = confirm if confirm is not None else (lambda: input())
    _emit(output, f"type {CONFIRM_PHRASE} to continue")
    answer = ask()
    if not isinstance(answer, str) or answer.strip() != CONFIRM_PHRASE:
        _step(output, "confirm", "FAIL", "CONFIRMATION")
        return 1

    try:
        config = _config_from_env()
    except InvalidKmsConfig:
        _step(output, "config", "FAIL", "BAD_CONFIG")
        return 1

    try:
        if args.role == "api":
            return _run_api(config, output)
        if args.role == "worker":
            return _run_worker(config, output)
        return _run_rotation(config, output)
    except Exception:
        _step(output, "check", "FAIL", "UNEXPECTED")
        return 1


def _run_api(config: KmsConfig, output: Output | None) -> int:
    wrapper = KmsKeyWrapper(config)
    generated = wrapper.generate_data_key(_context())
    _step(output, "generate", "OK")
    dummy = os.urandom(32)
    nonce, ciphertext = seal(dummy, DataKey(generated.plaintext_dek), _context().to_aad())
    _write_check_file(
        {
            "wrapped_dek_b64": _b64(generated.wrapped_dek),
            "nonce_b64": _b64(nonce),
            "ciphertext_b64": _b64(ciphertext),
            "master_key_version": generated.master_key_version,
        }
    )
    _step(output, "seal-dummy", "OK")
    client = default_kms_client(config)
    try:
        client.decrypt(  # type: ignore[attr-defined]
            CiphertextBlob=generated.wrapped_dek,
            KeyId=config.key_arns[1],
            EncryptionContext={},
        )
    except Exception as exc:
        mapped_denied = _looks_denied(exc)
        if mapped_denied:
            _step(output, "api-decrypt-denied", "PASS")
            return 0
        _step(output, "api-decrypt-denied", "FAIL", "NOT_DENIED")
        return 1
    _step(output, "api-decrypt-denied", "FAIL", "NOT_DENIED")
    return 1


def _run_worker(config: KmsConfig, output: Output | None) -> int:
    payload = _read_check_file()
    wrapped = _unb64(payload.get("wrapped_dek_b64"))
    nonce = _unb64(payload.get("nonce_b64"))
    ciphertext = _unb64(payload.get("ciphertext_b64"))
    version = payload.get("master_key_version")
    if not isinstance(version, int):
        _step(output, "unwrap", "FAIL", "BAD_FILE")
        return 1
    unwrapper = KmsKeyUnwrapper(config)
    dek = unwrapper.unwrap_data_key(wrapped, config.key_arns[version], version, _context())
    opened = open_aead(ciphertext, nonce, dek, _context().to_aad())
    if len(opened) != 32:
        _step(output, "unwrap", "FAIL", "DUMMY")
        return 1
    _step(output, "unwrap", "OK")
    client = default_kms_client(config)
    try:
        client.generate_data_key(  # type: ignore[attr-defined]
            KeyId=config.key_arns[1],
            KeySpec="AES_256",
        )
    except Exception as exc:
        if _looks_denied(exc):
            _step(output, "worker-generate-denied", "PASS")
            return 0
        _step(output, "worker-generate-denied", "FAIL", "NOT_DENIED")
        return 1
    _step(output, "worker-generate-denied", "FAIL", "NOT_DENIED")
    return 1


def _run_rotation(config: KmsConfig, output: Output | None) -> int:
    payload = _read_check_file()
    wrapped = _unb64(payload.get("wrapped_dek_b64"))
    version = payload.get("master_key_version")
    if not isinstance(version, int):
        _step(output, "rewrap", "FAIL", "BAD_FILE")
        return 1
    rewrapper = KmsKeyRewrapper(config)
    new_blob, new_version = rewrapper.rewrap_data_key(
        wrapped,
        config.key_arns[version],
        version,
        version,
        _context(),
    )
    payload["wrapped_dek_b64"] = _b64(new_blob)
    payload["master_key_version"] = new_version
    _write_check_file({key: payload[key] for key in payload})  # type: ignore[misc]
    _step(output, "rewrap", "OK")
    return 0


def _looks_denied(exc: BaseException) -> bool:
    if isinstance(exc, KeyServiceDenied):
        return True
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    error = response.get("Error")
    if not isinstance(error, dict):
        return False
    return error.get("Code") == "AccessDeniedException"


def main() -> None:
    raise SystemExit(run_check(sys.argv))


if __name__ == "__main__":
    main()
