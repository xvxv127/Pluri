"""Testnet exchange secrets. Nothing in the application imports this yet."""

import os
import re
from pathlib import Path
from typing import Any

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

_API_ROOT = Path(__file__).resolve().parents[2]
_ENV_LOCAL = _API_ROOT / ".env.local"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_PRIVATE_KEY = re.compile(r"0x[0-9a-fA-F]{64}")


class HyperliquidTestnetSecrets(BaseSettings):
    """Testnet master address, agent address, and agent private key.

    Values come from the environment, and from apps/api/.env.local when that
    file exists. The private key is never included in repr or str.
    """

    model_config = SettingsConfigDict(
        env_file=str(_ENV_LOCAL),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    hl_testnet_master_address: str
    hl_testnet_agent_address: str
    hl_testnet_agent_private_key: SecretStr

    @field_validator("hl_testnet_master_address", "hl_testnet_agent_address")
    @classmethod
    def _check_address(cls, value: str) -> str:
        if _ADDRESS.fullmatch(value) is None:
            raise ValueError("must be 0x followed by 40 hex characters")
        return value

    @field_validator("hl_testnet_agent_private_key")
    @classmethod
    def _check_private_key(cls, value: SecretStr) -> SecretStr:
        if _PRIVATE_KEY.fullmatch(value.get_secret_value()) is None:
            raise ValueError("must be 0x followed by 64 hex characters")
        return value

    def __repr__(self) -> str:
        return (
            "HyperliquidTestnetSecrets("
            f"hl_testnet_master_address={self.hl_testnet_master_address!r}, "
            f"hl_testnet_agent_address={self.hl_testnet_agent_address!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _master_address_from_file(path: Path) -> str | None:
    """Return only HL_TESTNET_MASTER_ADDRESS. Other lines are not stored."""
    if not path.is_file():
        return None
    prefix = "HL_TESTNET_MASTER_ADDRESS="
    found: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith(prefix):
            continue
        found = stripped[len(prefix) :].strip().strip('"').strip("'")
    return found


class _MasterAddressSource(PydanticBaseSettingsSource):
    """Read the master address and nothing else. The agent private key is never loaded."""

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        if field_name != "hl_testnet_master_address":
            return None, field_name, False
        if "HL_TESTNET_MASTER_ADDRESS" in os.environ:
            return os.environ["HL_TESTNET_MASTER_ADDRESS"], field_name, False
        return _master_address_from_file(_ENV_LOCAL), field_name, False

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for field_name, field in self.settings_cls.model_fields.items():
            value, key, _is_complex = self.get_field_value(field, field_name)
            if value is not None:
                values[key] = value
        return values


class HyperliquidTestnetMasterAddress(BaseSettings):
    """The testnet master address only. This class has no private-key field."""

    model_config = SettingsConfigDict(
        extra="ignore",
        hide_input_in_errors=True,
    )

    hl_testnet_master_address: str

    @field_validator("hl_testnet_master_address")
    @classmethod
    def _check_address(cls, value: str) -> str:
        if _ADDRESS.fullmatch(value) is None:
            raise ValueError("must be 0x followed by 40 hex characters")
        return value

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, _MasterAddressSource(settings_cls))
