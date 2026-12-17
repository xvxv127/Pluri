"""Testnet exchange secrets. Nothing in the application imports this yet."""

import re
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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
