"""Startup configuration for Kaly server across gateway, portless worker, and all modes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

RuntimeMode = Literal["gateway", "worker", "all"]


class KalySettings(BaseSettings):
    """Process-level runtime settings for apps/kaly/server.

    Kaly owns an independent PostgreSQL database and Redis instance. Static
    model or sandbox provider secrets must never be stored in Kaly's
    database or Redis; they are resolved ephemerally in Worker memory via the
    configured SPI plugin.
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
    # Entry point name in group "kaly.integrations" (e.g. "standalone" or an
    # installed plugin name) or explicit "module.path:factory_callable".
    integration: str = "standalone"

    # Worker pool, maintenance, and machine backend settings (additive defaults).
    worker_id: str | None = Field(
        default=None,
        description=(
            "Explicit Worker replica identifier stamped into Thread.lease_owner "
            "(auto-generated when unset)."
        ),
    )
    worker_concurrency: int = Field(
        default=8,
        ge=1,
        description="Maximum concurrent leased Thread turns and Machine RPC dispatches per Worker.",
    )
    worker_poll_interval_seconds: float = Field(
        default=1.5,
        gt=0,
        description=(
            "PostgreSQL fallback sweep interval in seconds backing Redis WAKE_CHANNEL push nudges."
        ),
    )
    worker_drain_grace_seconds: float = Field(
        default=30.0,
        ge=0,
        description=(
            "Seconds to wait for in-flight turns to finish naturally on SIGTERM "
            "before interrupting."
        ),
    )
    worker_health_file: str | None = Field(
        default=None,
        description=(
            "Optional file path updated atomically with UTC heartbeat timestamps "
            "for zero-port Worker HEALTHCHECK."
        ),
    )
    worker_requeue_reaped_threads: bool = Field(
        default=True,
        description=(
            "Whether Leader Lease Reaper marks expired Threads has_pending_work=True "
            "and publishes wake nudges."
        ),
    )
    max_contiguous_runs_per_lease: int = Field(
        default=10,
        ge=1,
        description=(
            "Maximum consecutive Switchboard runs executed inside a single Worker lease "
            "before yielding cleanly for multi-Thread fairness."
        ),
    )
    trajectory_inline_max_bytes: int = Field(
        default=262144,
        ge=1,
        description=(
            "Maximum UTF-8 byte size for storing tool_result outputs inline in "
            "kaly_thread_events before spilling to ArtifactStore or storing a bounded preview."
        ),
    )
    machine_idle_stop_ttl_seconds: int = Field(
        default=900,
        ge=1,
        description=(
            "Inactivity window in seconds before Leader Idle Stopper stops ephemeral "
            "Machines lacking native idle TTL."
        ),
    )
    max_keep_awake_seconds: int = Field(
        default=3600,
        ge=1,
        description=(
            "Upper bound in seconds for any Machine keep-awake lease requested via "
            "Gateway or runtime tools."
        ),
    )
    machine_local_root: str | None = Field(
        default=None,
        description=(
            "Root directory for local OpenSolMachineBackend workspaces "
            "(uses backend default when unset)."
        ),
    )
    machine_oar_sessions_root: str | None = Field(
        default=None,
        description=(
            "Root directory for persisted OAR session directories on local Machines "
            "(uses default when unset)."
        ),
    )
    machine_daemon_binary: str = Field(
        default="kaly-machine",
        description=(
            "Executable name or path of the Go Machine daemon binary "
            "(e.g. a host-packaged binary embedding packages/kaly-machine "
            "such as /usr/local/bin/kapy) used for local Machine control & OAR."
        ),
    )
    machine_daemon_args: str = Field(
        default="",
        description=(
            "Optional shell-tokenized leading subcommand/arguments passed before "
            "daemon flags when launching machine_daemon_binary (e.g. 'daemon' for "
            "'kapy daemon')."
        ),
    )

    # Channel Member Plane, webhook callbacks, and anti-loop settings.
    member_signing_secret: str | None = Field(
        default=None,
        description=(
            "HMAC-SHA256 signing secret for stateless kmt_v1 Member tokens "
            "(falls back to domain-separated HMAC(api_token) or ephemeral process secret)."
        ),
    )
    member_token_max_ttl_seconds: int = Field(
        default=86400,
        ge=1,
        description="Maximum allowed TTL in seconds for POST /v3/member-tokens.",
    )
    member_webhook_secret: str | None = Field(
        default=None,
        description=(
            "In-memory Worker HMAC-SHA256 signing secret for outbound Member webhook callbacks "
            "(never persisted in PostgreSQL or Redis)."
        ),
    )
    member_callback_allowed_hosts: list[str] | None = Field(
        default=None,
        description=(
            "Optional host allowlist for Member webhook target URLs (CSV string or JSON array)."
        ),
    )
    max_wake_hops: int = Field(
        default=16,
        ge=1,
        description="Maximum causal hop_count before automated Channel wakes are capped.",
    )
    auto_wake_idle_reset_seconds: int = Field(
        default=300,
        ge=0,
        description=(
            "Channel quiet period in seconds after which a hop_count=0 root event "
            "recharges non-paused ResourceGroup auto-wake credit pools."
        ),
    )
    member_ws_writable_cache_ttl_seconds: float = Field(
        default=5.0,
        gt=0,
        description=(
            "Per-connection TTL in seconds for WS /v3/member/stream publish_delta "
            "writable-channel authorization cache."
        ),
    )

    @field_validator("member_signing_secret", "member_webhook_secret", mode="before")
    @classmethod
    def _normalize_optional_secret(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return str(value)

    @field_validator("member_callback_allowed_hosts", mode="before")
    @classmethod
    def _parse_allowed_hosts(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed:
                return None
            if trimmed.startswith("["):
                import json

                parsed = json.loads(trimmed)
                if isinstance(parsed, list):
                    return [str(h).strip() for h in parsed if str(h).strip()]
            return [h.strip() for h in trimmed.split(",") if h.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(h).strip() for h in value if str(h).strip()]
        return value
