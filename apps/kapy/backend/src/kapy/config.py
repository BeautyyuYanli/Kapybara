"""Configuration settings and runtime constants for ``apps/kapy/backend``.

All environment variables use the ``KAPY_`` prefix and remain completely
independent of Kaly's server settings. Kapy connects to Kaly strictly over
external HTTP (``/v3/*``), SSE (``GET /v3/threads/{id}/stream``), and signed
HTTP webhooks (``/internal/kaly/*``).
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Short-lived in-memory admission credential TTL returned by
# POST /internal/kaly/wake-admission (20 minutes, inside the 15-30m window).
ADMISSION_CREDENTIAL_TTL_SECONDS: int = 1200


class KapySettings(BaseSettings):
    """Settings for Kapy's standalone full-stack host backend."""

    model_config = SettingsConfigDict(env_prefix="KAPY_", extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    kaly_base_url: str = "http://127.0.0.1:8000"
    kaly_api_token: SecretStr | None = None
    kaly_timeout_seconds: float = Field(default=30.0, gt=0.0)
    database_url: str = "sqlite+aiosqlite:///./kapy.sqlite3"
    web_token: SecretStr | None = None
    internal_token: SecretStr | None = None
    callback_secret: SecretStr | None = None
    secret_encryption_key: SecretStr | None = None
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("kaly_base_url", mode="before")
    @classmethod
    def _normalize_base_url(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().rstrip("/")
        return value

    @field_validator(
        "kaly_api_token",
        "web_token",
        "internal_token",
        "callback_secret",
        "secret_encryption_key",
        mode="before",
    )
    @classmethod
    def _empty_secret_as_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            return None
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, list | tuple | set):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                if not isinstance(parsed, list):
                    raise ValueError("KAPY_CORS_ORIGINS JSON value must be a list of strings")
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in raw.split(",") if item.strip()]
        raise ValueError("KAPY_CORS_ORIGINS must be a list or comma-separated string")
