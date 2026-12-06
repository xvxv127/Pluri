from pydantic import Field, SecretStr, field_serializer

from pluri_api.domain.enums import ExchangeEnvironment
from pluri_api.domain.models import DomainModel, Text


class AdapterSession(DomainModel):
    """Credentials for one account on one venue. Dumps and text never include secret values."""

    account_ref: Text
    exchange_code: Text
    environment: ExchangeEnvironment
    secrets: dict[str, SecretStr] = Field(repr=False)

    @field_serializer("secrets")
    def _mask_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: "**********" for name in secrets}

    def __repr__(self) -> str:
        return (
            "AdapterSession("
            f"account_ref={self.account_ref!r}, "
            f"exchange_code={self.exchange_code!r}, "
            f"environment={self.environment.value!r}, "
            "secrets=<hidden>)"
        )

    def __str__(self) -> str:
        return repr(self)
