"""Pydantic v2 request DTOs for Kaly HTTP API v3 (Design 05 §1)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kaly.machine.backend import RequestedForkFidelity
from kaly.storage.models import (
    MachineAccessMode,
    MachineOwnershipMode,
    MountPermissions,
    SwitchboardPriority,
    TombstoneScopeType,
)

# ---------------------------------------------------------------------------
# ResourceGroup DTOs
# ---------------------------------------------------------------------------


class CreateResourceGroupRequest(BaseModel):
    """Request payload for ``POST /v3/resource-groups``."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(default="default", min_length=1)
    resource_group_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetireResourceGroupRequest(BaseModel):
    """Optional request payload for ``POST /v3/resource-groups/{group_id}/retire``."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


# ---------------------------------------------------------------------------
# Thread & Integrated Switchboard DTOs (D1 / D2 / D7)
# ---------------------------------------------------------------------------


class MessageContentInput(BaseModel):
    """Structured Switchboard inbox content payload."""

    text: str = ""
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class SwitchboardSourceInput(BaseModel):
    """Source binding payload for ``POST /v3/threads/{id}/sources`` or initial sources."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    display_name: str | None = None
    writable: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class SwitchboardInboxEnqueueRequest(BaseModel):
    """Locked protocol boundary for ``POST /v3/threads/{id}/inbox`` (D2)."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(default="direct:default", min_length=1)
    priority: SwitchboardPriority = "normal"
    content: MessageContentInput | str = Field(default_factory=MessageContentInput)
    sender: str | None = None
    idempotency_key: str | None = None
    external_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def resolved_text_and_attachments(self) -> tuple[str, list[dict[str, Any]]]:
        if isinstance(self.content, str):
            return self.content, []
        return self.content.text, [dict(a) for a in self.content.attachments]


class WithdrawInputRequest(BaseModel):
    """Request payload for ``POST /v3/threads/{id}/withdraw``."""

    model_config = ConfigDict(extra="forbid")

    inbox_id: str | None = Field(default=None, min_length=1)
    external_message_id: str | None = Field(default=None, min_length=1)
    message_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _require_identifier(self) -> WithdrawInputRequest:
        if self.inbox_id is None and self.external_message_id is None and self.message_id is None:
            raise ValueError(
                "withdraw requires at least one of 'inbox_id', "
                "'external_message_id', or 'message_id'"
            )
        return self

    def resolved_external_message_id(self) -> str | None:
        return self.external_message_id or self.message_id


class MountMachineRequest(BaseModel):
    """Request payload for ``POST /v3/threads/{id}/machines``."""

    model_config = ConfigDict(extra="forbid")

    machine_id: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    is_default: bool = False
    permissions: MountPermissions = "rw"


class CreateThreadRequest(BaseModel):
    """Request payload for ``POST /v3/threads``."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    resource_group_id: str = Field(min_length=1)
    thread_id: str | None = None
    profile_id: str | None = None
    inline_runtime_config: dict[str, Any] | None = Field(default=None, alias="runtime_config")
    metadata: dict[str, Any] = Field(default_factory=dict)
    sources: list[SwitchboardSourceInput] = Field(default_factory=list)
    machine_mounts: list[MountMachineRequest] = Field(default_factory=list)


class CancelThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{id}/cancel``."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["cooperative", "force"] = "cooperative"
    reason: str | None = None


class ThreadSignalRequest(BaseModel):
    """Optional request payload for ``compact`` and ``reset-context`` endpoints."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = None
    payload: dict[str, Any] | None = None


class ArchiveThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{id}/archive``."""

    model_config = ConfigDict(extra="forbid")

    retire_exclusive_machines: bool = False
    reason: str | None = None


# ---------------------------------------------------------------------------
# Machine & Snapshot DTOs (Tier-1 OpenSOL, D5 / D8)
# ---------------------------------------------------------------------------


class MachineSourceFromMachineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["machine"]
    machine_id: str = Field(min_length=1)
    fidelity: RequestedForkFidelity = "auto"


class MachineSourceFromSnapshotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["snapshot"]
    snapshot_id: str = Field(min_length=1)


MachineSourceInput = Annotated[
    MachineSourceFromMachineInput | MachineSourceFromSnapshotInput,
    Field(discriminator="kind"),
]


class CreateMachineRequest(BaseModel):
    """Request payload for ``POST /v3/resource-groups/{group_id}/machines``."""

    model_config = ConfigDict(extra="forbid")

    backend_type: str = Field(min_length=1)
    ownership_mode: MachineOwnershipMode = "managed"
    source: MachineSourceInput | None = None
    access_mode: MachineAccessMode = "concurrent"
    keep_awake_seconds: int | None = Field(default=None, ge=0)
    machine_id: str | None = None
    options: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ForkMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/fork``."""

    model_config = ConfigDict(extra="forbid")

    fidelity: RequestedForkFidelity = "auto"
    target_resource_group_id: str | None = None
    keep_awake_seconds: int | None = Field(default=None, ge=0)
    machine_id: str | None = None


class ExecMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/exec``."""

    model_config = ConfigDict(extra="forbid")

    cmd: str | list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    keep_awake_seconds: int | None = Field(default=None, ge=0)
    max_output_bytes: int = Field(default=1_048_576, ge=1)


class KeepAwakeMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/keep-awake``."""

    model_config = ConfigDict(extra="forbid")

    duration_seconds: int = Field(ge=0)


class MachineFilesReadRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/files/read``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    offset: int | None = Field(default=None, ge=0)
    limit: int | None = Field(default=None, ge=1)


class MachineFilesWriteRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/files/write``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    content: str
    create_dirs: bool = True


class CreateSnapshotRequest(BaseModel):
    """Optional request payload for ``POST /v3/machines/{machine_id}/snapshots``."""

    model_config = ConfigDict(extra="forbid")

    fidelity: RequestedForkFidelity = "auto"
    label: str | None = None
    metadata: dict[str, Any] | None = None


class RetireMachineRequest(BaseModel):
    """Optional request payload for ``POST /v3/machines/{machine_id}/retire``."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


# ---------------------------------------------------------------------------
# Governance DTOs
# ---------------------------------------------------------------------------


class CreateRevocationsRequest(BaseModel):
    """Request payload for ``POST /v3/revocations``."""

    model_config = ConfigDict(extra="forbid")

    resource_group_ids: list[str] = Field(default_factory=list)
    thread_ids: list[str] = Field(default_factory=list)
    reason: str = "revoked"


class CreateTombstoneRequest(BaseModel):
    """Request payload for ``POST /v3/tombstones``."""

    model_config = ConfigDict(extra="forbid")

    scope_type: TombstoneScopeType
    scope_id: str = Field(min_length=1)
    reason: str | None = None


__all__ = [
    "ArchiveThreadRequest",
    "CancelThreadRequest",
    "CreateMachineRequest",
    "CreateResourceGroupRequest",
    "CreateRevocationsRequest",
    "CreateSnapshotRequest",
    "CreateThreadRequest",
    "CreateTombstoneRequest",
    "ExecMachineRequest",
    "ForkMachineRequest",
    "KeepAwakeMachineRequest",
    "MachineFilesReadRequest",
    "MachineFilesWriteRequest",
    "MachineSourceFromMachineInput",
    "MachineSourceFromSnapshotInput",
    "MachineSourceInput",
    "MessageContentInput",
    "MountMachineRequest",
    "RetireMachineRequest",
    "RetireResourceGroupRequest",
    "SwitchboardInboxEnqueueRequest",
    "SwitchboardSourceInput",
    "ThreadSignalRequest",
    "WithdrawInputRequest",
]
