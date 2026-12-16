"""Configuration settings for ``packages/kapy_integration`` loaded by ``apps/voltagent/server``.

All environment variables use the ``KAPY_INTEGRATION_`` prefix so settings remain
isolated from VoltAgent's core ``VOLTAGENT_*`` settings and Kapy's ``KAPY_*``
control-plane settings. Secret fields use ``pydantic.SecretStr`` so credentials
are masked in ``repr()`` and ``str()``.
"""

from __future__ import annotations

from typing import Any, Literal

import httpx
from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class KapyIntegrationSettings(BaseSettings):
    """Settings consumed by ``kapy_integration`` when selected via ``VOLTAGENT_INTEGRATION=kapy``.

    Invariants:
    - Construction with default environment (including ``internal_token=None``)
      always succeeds so startup discovery and structural validation work
      without secrets present; fail-closed checks run when calling Kapy's
      ``/internal/voltagent/*`` endpoints.
    - URL fields strip leading/trailing whitespace and trailing slashes.
    - Secret and optional string fields strip surrounding whitespace and normalize
      blank/whitespace-only values to ``None``.
    - ``artifact_backend`` normalizes ``"local"`` to ``"local_fs"``.
    - ``http_timeout_seconds`` governs Kapy internal control-plane HTTP calls
      (``/internal/voltagent/*``); ``KapyModelGateway`` and ``S3ArtifactStore``
      use their own dedicated HTTP timeouts.
    """

    model_config = SettingsConfigDict(
        env_prefix="KAPY_INTEGRATION_",
        extra="ignore",
        populate_by_name=True,
    )

    # Kapy internal HTTP control plane
    kapy_base_url: str = Field(
        default="http://127.0.0.1:8001",
        validation_alias=AliasChoices(
            "KAPY_INTEGRATION_BASE_URL",
            "KAPY_INTEGRATION_BACKEND_URL",
            "KAPY_INTEGRATION_KAPY_BASE_URL",
        ),
    )
    internal_token: SecretStr | None = None
    http_timeout_seconds: float = Field(
        default=15.0,
        gt=0.0,
        validation_alias=AliasChoices(
            "KAPY_INTEGRATION_HTTP_TIMEOUT_SECONDS",
            "KAPY_INTEGRATION_TIMEOUT_SECONDS",
        ),
    )
    admission_retry_attempts: int = Field(default=3, ge=1, le=10)
    callback_retry_attempts: int = Field(default=3, ge=1, le=10)

    # ArtifactStore
    artifact_backend: Literal["local_fs", "s3"] = Field(
        default="local_fs",
        validation_alias=AliasChoices(
            "KAPY_INTEGRATION_ARTIFACT_BACKEND",
            "KAPY_INTEGRATION_ARTIFACT_MODE",
        ),
    )
    artifact_data_dir: str = ".voltagent-data"
    artifact_base_url: str = "http://127.0.0.1:8000"
    artifact_signing_secret: SecretStr | None = None
    artifact_url_ttl_seconds: int = Field(default=600, ge=1, le=86400)

    # S3 (used when artifact_backend == "s3")
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_prefix: str = "artifacts"

    # OpenTelemetry (falls back to OTEL_* env vars when None)
    otel_endpoint: str | None = None
    otel_service_name: str | None = None

    @field_validator("kapy_base_url", "artifact_base_url", mode="before")
    @classmethod
    def _normalize_required_url(cls, value: Any) -> Any:
        if isinstance(value, str):
            normalized = value.strip().rstrip("/")
            if not normalized:
                raise ValueError("URL setting must not be empty")
            return normalized
        return value

    @field_validator("s3_endpoint_url", "otel_endpoint", mode="before")
    @classmethod
    def _normalize_optional_url(cls, value: Any) -> Any:
        if isinstance(value, str):
            normalized = value.strip().rstrip("/")
            return normalized or None
        return value

    @field_validator("s3_bucket", "otel_service_name", mode="before")
    @classmethod
    def _empty_str_as_none(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator(
        "internal_token",
        "artifact_signing_secret",
        "s3_access_key_id",
        "s3_secret_access_key",
        mode="before",
    )
    @classmethod
    def _empty_secret_as_none(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip()
            return SecretStr(cleaned) if cleaned else None
        if isinstance(value, SecretStr):
            cleaned = value.get_secret_value().strip()
            return SecretStr(cleaned) if cleaned else None
        return value

    @field_validator("artifact_backend", mode="before")
    @classmethod
    def _normalize_artifact_backend(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned == "local":
                return "local_fs"
            return cleaned
        return value

    def resolve_internal_token(self) -> str | None:
        """Return the normalized internal token string, or ``None`` if unset."""
        return self.internal_token.get_secret_value() if self.internal_token is not None else None

    def build_http_timeout(self) -> httpx.Timeout:
        """Build an ``httpx.Timeout`` for Kapy internal control-plane HTTP calls."""
        connect_pool = min(5.0, self.http_timeout_seconds)
        return httpx.Timeout(
            connect=connect_pool,
            read=self.http_timeout_seconds,
            write=self.http_timeout_seconds,
            pool=connect_pool,
        )


__all__ = ["KapyIntegrationSettings"]
