"""Configuration settings and runtime constants for apps/kapy/backend.

All environment variables use the ``KAPY_`` prefix and remain completely
independent of VoltAgent's server settings. Kapy connects to VoltAgent strictly
over external HTTP (``/v3/*``) and WebSocket (``WS /v3/stream``) at
``voltagent_base_url``.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Short-lived in-memory admission credential TTL returned by
# POST /internal/voltagent/wake-admission (20 minutes, inside the 15-30m window).
ADMISSION_CREDENTIAL_TTL_SECONDS: int = 1200


class KapySettings(BaseSettings):
    """Settings for Kapy's standalone FastAPI control plane.

    Reads ``KAPY_*`` environment variables while ignoring unrelated keys so the
    process can coexist in shared local environments without coupling to
    VoltAgent internals.

    Security and runtime invariants:
    - ``web_token``: optional; ``None`` disables ``/api/*`` and ``WS /api/stream``
      authentication for local development.
    - ``internal_token``: required for ``/internal/voltagent/*``; ``None`` fails
      closed (every internal request receives ``401``).
    - ``secret_encryption_key``: optional; when ``None``, raw provider API keys
      fall back to ``plain:`` storage for local dev instead of Fernet ``enc:v1:``.
    - ``voltagent_timeout_seconds``: read/write/pool HTTP timeout for VoltAgent
      requests; TCP connect timeout is fixed at 5.0 seconds in
      ``VoltAgentHTTPClient``.
    - ``cors_origins``: ``CORSMiddleware`` is mounted only when non-empty. Uses
      ``NoDecode`` so ``pydantic-settings`` does not reject comma-separated env
      strings before ``_parse_cors_origins`` runs.
    """

    model_config = SettingsConfigDict(env_prefix="KAPY_", extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    voltagent_base_url: str = "http://127.0.0.1:8000"
    voltagent_api_token: SecretStr | None = None
    voltagent_timeout_seconds: float = Field(default=30.0, gt=0.0)
    database_url: str = "sqlite+aiosqlite:///./kapy.sqlite3"
    web_token: SecretStr | None = None
    internal_token: SecretStr | None = None
    secret_encryption_key: SecretStr | None = None
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("voltagent_base_url", mode="before")
    @classmethod
    def _normalize_base_url(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().rstrip("/")
        return value

    @field_validator(
        "voltagent_api_token",
        "web_token",
        "internal_token",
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
