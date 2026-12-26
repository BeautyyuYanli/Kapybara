"""Pydantic v2 request and response DTOs for Kapy's HTTP/SSE APIs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


class ProviderCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    kind: str = Field(min_length=1, max_length=64)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key_ref: str | None = None
    extra_headers_json: dict[str, str] = Field(default_factory=dict)


class ProviderUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    kind: str | None = Field(default=None, min_length=1, max_length=64)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key_ref: str | None = None
    extra_headers_json: dict[str, str] | None = None


class ProviderResponse(BaseModel):
    id: str
    name: str
    kind: str
    base_url: str | None
    api_key_ref: str | None
    has_api_key: bool
    extra_headers_json: dict[str, str]
    updated_at: datetime


# ---------------------------------------------------------------------------
# Tier-1 OpenSOL Machine Profiles (zero daemon_dial)
# ---------------------------------------------------------------------------


class MachineProfileCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    backend: str = Field(min_length=1, max_length=64)
    ownership_mode: Literal["managed", "attached"] = "managed"
    opensol_config_json: dict[str, Any] = Field(default_factory=dict)
    default_sandbox_spec_json: dict[str, Any] = Field(default_factory=dict)
    opensol_connection_config_json: dict[str, Any] | None = None
    opensol_process_manager_config_json: dict[str, Any] | None = None
    idle_stop_ttl_seconds: int = Field(default=900, ge=0)
    max_keep_awake_seconds: int = Field(default=3600, ge=0)


class MachineProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    backend: str | None = Field(default=None, min_length=1, max_length=64)
    ownership_mode: Literal["managed", "attached"] | None = None
    opensol_config_json: dict[str, Any] | None = None
    default_sandbox_spec_json: dict[str, Any] | None = None
    opensol_connection_config_json: dict[str, Any] | None = None
    opensol_process_manager_config_json: dict[str, Any] | None = None
    idle_stop_ttl_seconds: int | None = Field(default=None, ge=0)
    max_keep_awake_seconds: int | None = Field(default=None, ge=0)


class MachineProfileResponse(BaseModel):
    id: str
    name: str
    backend: str
    ownership_mode: str
    opensol_config_json: dict[str, Any]
    default_sandbox_spec_json: dict[str, Any]
    opensol_connection_config_json: dict[str, Any] | None
    opensol_process_manager_config_json: dict[str, Any] | None
    idle_stop_ttl_seconds: int
    max_keep_awake_seconds: int
    updated_at: datetime


# ---------------------------------------------------------------------------
# Agents (zero harness)
# ---------------------------------------------------------------------------


class AgentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    provider_id: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=255)
    machine_profile_id: str | None = Field(default=None, max_length=128)
    system_prompt: str = ""
    tool_policies_json: dict[str, Any] = Field(default_factory=dict)
    mcp_servers_json: list[dict[str, Any]] = Field(default_factory=list)
    status: Literal["active", "archived"] = "active"


class AgentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    provider_id: str | None = Field(default=None, min_length=1, max_length=128)
    model: str | None = Field(default=None, min_length=1, max_length=255)
    machine_profile_id: str | None = Field(default=None, max_length=128)
    system_prompt: str | None = None
    tool_policies_json: dict[str, Any] | None = None
    mcp_servers_json: list[dict[str, Any]] | None = None
    status: Literal["active", "archived"] | None = None


class AgentResponse(BaseModel):
    id: str
    name: str
    provider_id: str
    model: str
    machine_profile_id: str | None
    system_prompt: str
    tool_policies_json: dict[str, Any]
    mcp_servers_json: list[dict[str, Any]]
    active_snapshot_hash: str
    status: str
    updated_at: datetime


# ---------------------------------------------------------------------------
# Host-Owned Rooms, Members & Messages
# ---------------------------------------------------------------------------


class RoomCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="Untitled Room", min_length=1, max_length=255)
    dispatch_policy: Literal["targeted", "broadcast"] = "targeted"
    max_hops: int = Field(default=4, ge=0, le=32)
    agent_ids: list[str] = Field(default_factory=list)


class RoomUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=255)
    dispatch_policy: Literal["targeted", "broadcast"] | None = None
    default_member_id: str | None = None
    max_hops: int | None = Field(default=None, ge=0, le=32)
    auto_wake_paused: bool | None = None


class RoomAddMemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, max_length=255)
    auto_wake: bool = True
    machine_mounts: list[dict[str, Any]] = Field(default_factory=list)


class RoomPostMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body_text: str = ""
    target_member_ids: list[str] = Field(default_factory=list)
    reply_to_message_id: str | None = None
    priority: Literal["low", "normal", "high"] = "normal"
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    sender_name: str = "You"


class ThreadMountMachineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    is_default: bool = False
    permissions: Literal["rw", "ro"] = "rw"


class ThreadCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["cooperative", "force"] = "cooperative"
    reason: str | None = None


class ThreadSignalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


class ThreadArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retire_exclusive_machines: bool = False


class RoomArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


# ---------------------------------------------------------------------------
# Internal Kaly SPI DTOs (/internal/kaly/*)
# ---------------------------------------------------------------------------


class WakeAdmissionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    namespace: str = "default"
    resource_group_id: str
    thread_id: str
    profile_id: str | None = None
    last_config_hash: str | None = None
    purpose: Literal["wake", "renew"] = "wake"


class WakeAdmissionResponse(BaseModel):
    config_hash: str
    runtime_config: dict[str, Any]
    ephemeral_credentials: dict[str, Any]
    expires_at_epoch: float
    snapshot_ref: str | None = None
