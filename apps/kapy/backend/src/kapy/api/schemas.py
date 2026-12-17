"""Pydantic schemas strictly for Kapy-owned CRUD and internal SPI endpoints.

Kaly proxy endpoints under ``/api/*`` intentionally pass JSON payloads and
responses through directly without duplicating Kaly DTO models.

PATCH semantics across all ``*Update`` models:
- Omitted fields are excluded by ``model_dump(exclude_unset=True)`` and leave
  stored database values unchanged.
- Explicit ``null`` is permitted only on nullable fields (``base_url``,
  ``api_key_ref``, ``machine_profile_id``, ``opensol_connection_config_json``,
  ``opensol_process_manager_config_json``) to clear them; explicit ``null`` on
  required fields fails schema validation with HTTP ``422``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

OwnershipMode = Literal["managed", "attached"]
DaemonDialMode = Literal["none", "local_uds", "direct_http", "opensol_expose", "ssh_forward"]
AgentHarness = Literal["pydantic_ai", "oar"]
AgentStatus = Literal["active", "archived"]
AdmissionPurpose = Literal["wake", "approved_action", "renew"]


class DaemonDialConfigSchema(BaseModel):
    """Orthogonal Tier-2 guest daemon dialing configuration (zero Landlock fields)."""

    model_config = ConfigDict(extra="forbid")

    mode: DaemonDialMode = "none"
    port: int | None = Field(default=None, ge=0, le=65535)
    control_token: str | None = None
    endpoint_template: str | None = None
    ssh_host: str | None = None
    ssh_user: str | None = None
    ssh_port: int | None = Field(default=None, ge=1, le=65535)
    daemon_binary: str | None = None
    daemon_args: list[str] = Field(default_factory=list)
    oar_sessions_root: str | None = None
    oar_runner_cmd: str | None = None
    enable_files: bool = True
    files_mode: Literal["rw", "ro"] = "rw"
    enable_oar: bool = True
    tls_ca: str | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)


def _assert_non_null_fields(model: BaseModel, non_nullable: tuple[str, ...]) -> None:
    null_fields = [
        name
        for name in non_nullable
        if name in model.model_fields_set and getattr(model, name) is None
    ]
    if null_fields:
        raise ValueError(f"Fields cannot be null: {', '.join(null_fields)}")


# ------------------------------------------------------------------
# Providers
# ------------------------------------------------------------------


class ProviderCreate(BaseModel):
    """Payload to create a Kapy LLM provider configuration."""

    id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    kind: str = Field(min_length=1, max_length=64)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key_ref: str | None = None
    extra_headers_json: dict[str, str] = Field(default_factory=dict)


class ProviderUpdate(BaseModel):
    """Partial update payload for a Kapy LLM provider configuration.

    Omitting ``api_key_ref`` preserves the stored secret; passing ``null`` clears
    it. Explicit ``null`` on ``name``, ``kind``, or ``extra_headers_json`` fails
    validation with ``422``.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    kind: str | None = Field(default=None, min_length=1, max_length=64)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key_ref: str | None = None
    extra_headers_json: dict[str, str] | None = None

    @model_validator(mode="after")
    def _validate_non_null(self) -> ProviderUpdate:
        _assert_non_null_fields(self, ("name", "kind", "extra_headers_json"))
        return self


class ProviderResponse(BaseModel):
    """Redacted provider view returned by ``/api/providers`` (never exposes raw keys)."""

    id: str
    name: str
    kind: str
    base_url: str | None
    api_key_ref: str | None
    has_api_key: bool
    extra_headers_json: dict[str, str]
    updated_at: datetime


# ------------------------------------------------------------------
# Machine Profiles
# ------------------------------------------------------------------


class MachineProfileCreate(BaseModel):
    """Payload to create a three-part orthogonal OpenSOL machine profile template."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    backend: str = Field(min_length=1, max_length=64)
    ownership_mode: OwnershipMode = "managed"
    opensol_config_json: dict[str, Any] = Field(default_factory=dict)
    default_sandbox_spec_json: dict[str, Any] = Field(default_factory=dict)
    opensol_connection_config_json: dict[str, Any] | None = None
    opensol_process_manager_config_json: dict[str, Any] | None = None
    daemon_dial_json: DaemonDialConfigSchema = Field(default_factory=DaemonDialConfigSchema)
    idle_stop_ttl_seconds: int = Field(default=900, ge=0)
    max_keep_awake_seconds: int = Field(default=3600, ge=0)


class MachineProfileUpdate(BaseModel):
    """Partial update payload for a three-part orthogonal OpenSOL machine profile template.

    Passing ``null`` is permitted on nullable composition overrides
    (``opensol_connection_config_json``, ``opensol_process_manager_config_json``);
    omit fields to leave them unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    backend: str | None = Field(default=None, min_length=1, max_length=64)
    ownership_mode: OwnershipMode | None = None
    opensol_config_json: dict[str, Any] | None = None
    default_sandbox_spec_json: dict[str, Any] | None = None
    opensol_connection_config_json: dict[str, Any] | None = None
    opensol_process_manager_config_json: dict[str, Any] | None = None
    daemon_dial_json: DaemonDialConfigSchema | None = None
    idle_stop_ttl_seconds: int | None = Field(default=None, ge=0)
    max_keep_awake_seconds: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_non_null(self) -> MachineProfileUpdate:
        _assert_non_null_fields(
            self,
            (
                "name",
                "backend",
                "ownership_mode",
                "opensol_config_json",
                "default_sandbox_spec_json",
                "daemon_dial_json",
                "idle_stop_ttl_seconds",
                "max_keep_awake_seconds",
            ),
        )
        return self


class MachineProfileResponse(BaseModel):
    """Serialized three-part orthogonal OpenSOL machine profile template."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    backend: str
    ownership_mode: str
    opensol_config_json: dict[str, Any]
    default_sandbox_spec_json: dict[str, Any]
    opensol_connection_config_json: dict[str, Any] | None
    opensol_process_manager_config_json: dict[str, Any] | None
    daemon_dial_json: dict[str, Any]
    idle_stop_ttl_seconds: int
    max_keep_awake_seconds: int
    updated_at: datetime


# ------------------------------------------------------------------
# Agents
# ------------------------------------------------------------------


class AgentCreate(BaseModel):
    """Payload to create a Kapy agent preset."""

    id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    provider_id: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=255)
    harness: AgentHarness = "pydantic_ai"
    machine_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    system_prompt: str = ""
    tool_policies_json: dict[str, Any] = Field(default_factory=dict)
    mcp_servers_json: list[dict[str, Any]] = Field(default_factory=list)
    status: AgentStatus = "active"


class AgentUpdate(BaseModel):
    """Partial update payload for a Kapy agent preset.

    Passing ``machine_profile_id: null`` explicitly unbinds the machine profile
    and refreshes ``active_snapshot_hash``; all other fields are non-nullable.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    provider_id: str | None = Field(default=None, min_length=1, max_length=128)
    model: str | None = Field(default=None, min_length=1, max_length=255)
    harness: AgentHarness | None = None
    machine_profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    system_prompt: str | None = None
    tool_policies_json: dict[str, Any] | None = None
    mcp_servers_json: list[dict[str, Any]] | None = None
    status: AgentStatus | None = None

    @model_validator(mode="after")
    def _validate_non_null(self) -> AgentUpdate:
        _assert_non_null_fields(
            self,
            (
                "name",
                "provider_id",
                "model",
                "harness",
                "system_prompt",
                "tool_policies_json",
                "mcp_servers_json",
                "status",
            ),
        )
        return self


class AgentResponse(BaseModel):
    """Serialized Kapy agent preset including deterministic ``active_snapshot_hash``."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    provider_id: str
    model: str
    harness: str
    machine_profile_id: str | None
    system_prompt: str
    tool_policies_json: dict[str, Any]
    mcp_servers_json: list[dict[str, Any]]
    active_snapshot_hash: str
    status: str
    updated_at: datetime


# ------------------------------------------------------------------
# Channel Bookmarks
# ------------------------------------------------------------------


class BookmarkCreate(BaseModel):
    """Payload to create a thin sidebar navigation bookmark for a Kaly Channel."""

    channel_id: str = Field(min_length=1, max_length=128)
    resource_group_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=255)


class BookmarkUpdate(BaseModel):
    """Partial update payload for a channel bookmark (non-nullable fields)."""

    title: str | None = Field(default=None, max_length=255)
    resource_group_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _validate_non_null(self) -> BookmarkUpdate:
        _assert_non_null_fields(self, ("title", "resource_group_id"))
        return self


class BookmarkResponse(BaseModel):
    """Serialized thin sidebar channel bookmark."""

    model_config = ConfigDict(from_attributes=True)

    channel_id: str
    resource_group_id: str
    title: str
    created_at: datetime
    updated_at: datetime


# ------------------------------------------------------------------
# Internal SPI (/internal/kaly/*)
# ------------------------------------------------------------------


class WakeAdmissionRequest(BaseModel):
    """Request sent by ``packages/kapy_integration`` before waking or renewing a Thread."""

    namespace: str = "default"
    resource_group_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    profile_id: str | None = None
    last_config_hash: str | None = None
    purpose: AdmissionPurpose = "wake"


class WakeAdmissionResponse(BaseModel):
    """Effective runtime configuration and short-lived in-memory credentials (LD-6).

    LD-6 credential isolation boundary:
    - ``runtime_config`` contains non-secret execution config:
      ``agent_id``, ``agent_name``, ``model``, ``harness``, ``system_prompt``,
      ``tool_policies``, ``mcp_servers``, ``provider`` (``id``, ``name``,
      ``kind``, ``base_url`` — strictly excluding ``api_key`` and
      ``extra_headers``), and ``machine_profile`` (optional three-part orthogonal
      dict with ``id``, ``profile_id``, ``name``, ``backend``, ``ownership_mode``,
      ``opensol_config``, ``default_sandbox_spec``, ``opensol_connection_config``,
      ``opensol_process_manager_config``, ``daemon_dial``,
      ``idle_stop_ttl_seconds``, ``max_keep_awake_seconds``).
    - ``ephemeral_credentials`` holds Worker-memory-only credentials:
      ``provider_kind``, resolved ``api_key`` (or ``None``), ``base_url``, and
      ``extra_headers``.
    - ``snapshot_ref`` is reserved for SPI compatibility (``None`` unless an
      unmigrated legacy profile stored a ``snapshot_ref`` key, which is stripped
      from ``default_sandbox_spec`` before reaching OpenSOL).
    """

    config_hash: str
    runtime_config: dict[str, Any]
    ephemeral_credentials: dict[str, Any]
    expires_at_epoch: float
    snapshot_ref: str | None = None


class ActorCallbackRequest(BaseModel):
    """Asynchronous ExecutionActor callback event emitted by ``kapy_integration``."""

    event_type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    event_id: str | None = None
    idempotency_key: str | None = None


class ActorCallbackResponse(BaseModel):
    """Idempotent acceptance acknowledgment for actor callback events."""

    status: Literal["accepted"] = "accepted"
    event_type: str
    idempotency_key: str | None = None
