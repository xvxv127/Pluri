from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from pluri_api import __version__


class Settings(BaseSettings):
    """Values come from the environment. Names are listed in .env.example."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_version: str = __version__
    # Comma-separated browser origins. A wildcard is never accepted.
    cors_origins: str = "http://localhost:3000"
    # development, test, or production. Production refuses the fake exchange.
    environment: Literal["development", "test", "production"] = "development"
    # Supabase JWT issuer and JWKS URL. Both must be https. Audience is fixed.
    pluri_supabase_issuer: str = ""
    pluri_supabase_jwks_url: str = ""
    # false by default; the connect route does not exist unless true.
    pluri_connect_enabled: bool = False

    @property
    def allowed_origins(self) -> list[str]:
        origins: list[str] = []
        for part in self.cors_origins.split(","):
            origin = part.strip()
            if origin and origin != "*":
                origins.append(origin)
        return origins
