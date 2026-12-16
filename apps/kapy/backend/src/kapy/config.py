"""Configuration for apps/kapy/backend."""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class KapySettings(BaseSettings):
    """Settings for Kapy's standalone FastAPI backend.

    Connects to apps/voltagent/server exclusively via external HTTP (/v3/*) and
    WebSocket (WS /v3/stream) at voltagent_base_url, and optionally owns an
    independent database (database_url).
    """

    model_config = SettingsConfigDict(env_prefix="KAPY_", extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    voltagent_base_url: str = "http://127.0.0.1:8000"
    voltagent_api_token: SecretStr | None = None
    database_url: str | None = None
    web_token: SecretStr | None = None
    internal_token: SecretStr | None = None
