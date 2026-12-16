"""Startup configuration for the standalone VoltAgent FastAPI service."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

RuntimeMode = Literal["gateway", "worker", "all"]


class VoltAgentSettings(BaseSettings):
    """Process-level runtime settings for apps/voltagent/server.

    VoltAgent owns an independent PostgreSQL database and Redis instance. Static
    model or sandbox provider secrets must never be stored in VoltAgent's
    database or Redis; they are resolved ephemerally in Worker memory via the
    configured SPI plugin.
    """

    model_config = SettingsConfigDict(env_prefix="VOLTAGENT_", extra="ignore")

    mode: RuntimeMode = "all"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    database_url: str = "postgresql+psycopg://voltagent:voltagent@127.0.0.1:5432/voltagent"
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=20, ge=0)
    db_pool_timeout: float = Field(default=30.0, gt=0)
    db_echo: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"
    lease_ttl_seconds: int = Field(default=30, ge=1)
    api_token: SecretStr | None = None
    # Entry point name in group "voltagent.integrations" (e.g. "standalone" or an
    # installed plugin name) or explicit "module.path:factory_callable".
    integration: str = "standalone"
