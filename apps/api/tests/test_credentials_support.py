"""Shared helpers for credential tests. Keys are built in code."""

from pydantic import SecretStr

from pluri_api.credentials.context import CredentialContext
from pluri_api.credentials.envelope import EnvelopeCipher, EnvelopeOpener
from pluri_api.credentials.fake_key_service import FakeKeyService, KeyServiceRole
from pluri_api.domain.enums import ExchangeEnvironment


def agent_key() -> str:
    return "0x" + ("cd" * 32)


def master_address() -> str:
    return "0x" + ("ab" * 20)


def hyperliquid_secrets() -> dict[str, SecretStr]:
    return {
        "hl_testnet_agent_private_key": SecretStr(agent_key()),
        "master_address": SecretStr(master_address()),
    }


def api_key_secrets() -> dict[str, SecretStr]:
    return {
        "api_key": SecretStr("venue-key-" + ("k" * 24)),
        "api_secret": SecretStr("venue-secret-" + ("s" * 24)),
        "passphrase": SecretStr("venue-pass-" + ("p" * 16)),
    }


def context(**overrides: object) -> CredentialContext:
    values: dict[str, object] = {
        "user_id": "user-1",
        "account_id": "account-1",
        "exchange_code": "hyperliquid",
        "environment": ExchangeEnvironment.TESTNET,
        "record_id": "record-1",
        "schema_version": 1,
        "credential_version": 1,
    }
    values.update(overrides)
    return CredentialContext(**values)  # type: ignore[arg-type]


def pair() -> tuple[FakeKeyService, EnvelopeCipher, EnvelopeOpener]:
    service = FakeKeyService()
    cipher = EnvelopeCipher(service.handle(KeyServiceRole.API))
    opener = EnvelopeOpener(service.handle(KeyServiceRole.WORKER))
    return service, cipher, opener


def secret_values(secrets: dict[str, SecretStr]) -> list[str]:
    return [item.get_secret_value() for item in secrets.values()]
