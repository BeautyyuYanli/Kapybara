"""Configuration for packages/kapy_integration loaded inside voltagent-worker."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class KapyIntegrationSettings(BaseSettings):
    """Settings consumed by kapy_integration when selected via VOLTAGENT_INTEGRATION=kapy."""

    model_config = SettingsConfigDict(env_prefix="KAPY_INTEGRATION_", extra="ignore")

    backend_url: str = "http://127.0.0.1:8001"
    internal_token: SecretStr | None = None
    artifact_mode: Literal["local", "s3"] = "local"
    timeout_seconds: float = Field(default=10.0, gt=0)
