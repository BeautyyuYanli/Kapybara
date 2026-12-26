"""Startup configuration for Kaly server across gateway, portless worker, and all modes."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RuntimeMode = Literal["gateway", "worker", "all"]
ArtifactBackend = Literal["local_fs", "s3"]


class KalySettings(BaseSettings):
    """Process-level runtime settings for ``apps/kaly/server``.

    Kaly owns an independent PostgreSQL logical database (``kaly``, 13 tables)
    and Redis instance (used strictly for lightweight nudges and SSE fan-out —
    never synchronous RPC or binary payloads). Static provider/sandbox secrets
    are never persisted in PG or Redis.
    """

    model_config = SettingsConfigDict(env_prefix="KALY_", extra="ignore")

    mode: RuntimeMode = "all"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    database_url: str = "postgresql+psycopg://kaly:kaly@127.0.0.1:5432/kaly"
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=20, ge=0)
    db_pool_timeout: float = Field(default=30.0, gt=0)
    db_echo: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"
    lease_ttl_seconds: int = Field(default=30, ge=1)
    api_token: SecretStr | None = None

    # Optional Python entry-point SPI override ("standalone" / "builtin" or
    # "<entry_point_name>" / "<module.path:factory>").
    integration: str = "standalone"

    # Config-driven built-in adapters (zero custom host package required, D9).
    admission_url: str | None = Field(
        default=None,
        description="Optional HTTP URL for built-in HttpAdmissionProvider.",
    )
    admission_token: SecretStr | None = Field(
        default=None,
        description="Optional shared token sent to KALY_ADMISSION_URL.",
    )
    admission_timeout_seconds: float = Field(default=10.0, gt=0)
    profile_manifest_path: str | None = Field(
        default=None,
        description=(
            "Optional YAML/JSON manifest for FileAdmissionProvider when admission_url is unset."
        ),
    )

    callback_url: str | None = Field(
        default=None,
        description=(
            "Optional HTTP webhook URL for built-in WebhookActorCallbackSink / "
            "OutboundCallbackWorker."
        ),
    )
    callback_secret: SecretStr | None = Field(
        default=None,
        description="Optional in-memory HMAC-SHA256 signing secret for outbound callbacks.",
    )
    callback_allowed_hosts: list[str] | None = Field(
        default=None,
        description="Optional host allowlist for outbound callback URLs (CSV or JSON array).",
    )
    callback_timeout_seconds: float = Field(default=15.0, gt=0)
    outbound_callback_concurrency: int = Field(default=8, ge=1)
    outbound_callback_max_attempts: int = Field(default=6, ge=1)
    outbound_callback_poll_interval_seconds: float = Field(default=2.0, gt=0)

    artifact_backend: ArtifactBackend = "local_fs"
    artifact_data_dir: str = "/var/lib/kaly/artifacts"
    artifact_base_url: str = "http://127.0.0.1:8000"
    artifact_signing_secret: SecretStr | None = None
    artifact_s3_bucket: str | None = None
    artifact_s3_endpoint_url: str | None = None
    artifact_s3_region: str = "us-east-1"

    # SSE streaming settings (LD-1 / D4).
    sse_keepalive_seconds: float = Field(default=15.0, gt=0)
    sse_queue_size: int = Field(default=256, ge=16)

    # Worker pool, maintenance, and Tier-1 OpenSOL machine settings.
    worker_id: str | None = None
    worker_concurrency: int = Field(default=8, ge=1)
    worker_poll_interval_seconds: float = Field(default=1.5, gt=0)
    worker_drain_grace_seconds: float = Field(default=30.0, ge=0)
    worker_health_file: str | None = None
    worker_requeue_reaped_threads: bool = True
    max_contiguous_runs_per_lease: int = Field(default=10, ge=1)
    trajectory_inline_max_bytes: int = Field(default=262144, ge=1)
    machine_idle_stop_ttl_seconds: int = Field(default=900, ge=1)
    max_keep_awake_seconds: int = Field(default=3600, ge=1)
    checkpoint_cold_ttl_hours: int = Field(default=168, ge=1)
    machine_local_root: str | None = None

    @field_validator("admission_url", "callback_url", "profile_manifest_path", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return str(value)

    @field_validator("callback_allowed_hosts", mode="before")
    @classmethod
    def _parse_allowed_hosts(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed:
                return None
            if trimmed.startswith("["):
                parsed = json.loads(trimmed)
                if isinstance(parsed, list):
                    return [str(h).strip() for h in parsed if str(h).strip()]
            return [h.strip() for h in trimmed.split(",") if h.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(h).strip() for h in value if str(h).strip()]
        return value
