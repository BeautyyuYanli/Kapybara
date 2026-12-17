"""Startup configuration for VoltAgent server across gateway, portless worker, and all modes."""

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
    transportd_binary: str = Field(
        default="voltagent-transportd",
        description=(
            "Executable name or path of the Go Machine transport daemon binary "
            "(e.g. a host-packaged binary embedding packages/voltagent-transportd "
            "such as /usr/local/bin/kapy) used for local Machine control & OAR."
        ),
    )
    transportd_args: str = Field(
        default="",
        description=(
            "Optional shell-tokenized leading subcommand/arguments passed before "
            "daemon flags when launching transportd_binary (e.g. 'daemon' for "
            "'kapy daemon')."
        ),
    )
