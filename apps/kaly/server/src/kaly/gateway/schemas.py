"""Pydantic v2 request DTOs for Kaly HTTP API v3.

All schemas reflect Design 05 §1 and maintain 100% wire compatibility with
``apps/kapy/backend/src/kapy/kaly_client/http.py`` and
``apps/kapy/backend/src/kapy/api/proxy_routes.py``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kaly.egress.router import MessageContent
from kaly.machine.backend import RequestedForkFidelity
from kaly.member.service import MemberDeltaKind
from kaly.storage.models import (
    ChannelAmbientDelivery,
    ChannelDispatchPolicy,
    ChannelMemberRole,
    ChannelWakePriority,
    MachineAccessMode,
    MachineOwnershipMode,
    MemberCallbackMode,
    MountPermissions,
    SwitchboardPriority,
    SwitchboardSinkKind,
    TombstoneScopeType,
)

# ---------------------------------------------------------------------------
# ResourceGroup DTOs
# ---------------------------------------------------------------------------


class CreateResourceGroupRequest(BaseModel):
    """Request payload for ``POST /v3/resource-groups``."""

    namespace: str = Field(default="default", min_length=1)
    resource_group_id: str | None = None
    auto_wake_credit_limit: int | None = Field(default=None, ge=0)
    credit_pool_group_id: str | None = None
    auto_wake_paused: bool = False


class UpdateResourceGroupCreditsRequest(BaseModel):
    """Request payload for ``POST /v3/resource-groups/{group_id}/credits``."""

    auto_wake_credit_limit: int | None = Field(default=None, ge=0)
    auto_wake_credits: int | None = Field(default=None, ge=0)
    auto_wake_paused: bool | None = None
    cascade_cancel_running: bool = False


class RetireResourceGroupRequest(BaseModel):
    """Optional request payload for ``POST /v3/resource-groups/{group_id}/retire``."""

    reason: str | None = None


# ---------------------------------------------------------------------------
# Channel & Messaging DTOs
# ---------------------------------------------------------------------------


class ChannelMemberInput(BaseModel):
    """Explicit channel membership entry for create/upsert routes."""

    actor_kind: str = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    role: ChannelMemberRole = "member"
    auto_wake: bool | None = None
    wake_priority: ChannelWakePriority | None = None
    ambient_delivery: ChannelAmbientDelivery | None = None


class CreateChannelRequest(BaseModel):
    """Request payload for ``POST /v3/channels``."""

    resource_group_id: str = Field(min_length=1)
    channel_id: str | None = None
    dispatch_policy: ChannelDispatchPolicy = "targeted"
    members: list[ChannelMemberInput] = Field(default_factory=list)


class PatchChannelRequest(BaseModel):
    """Request payload for ``PATCH /v3/channels/{channel_id}`` (supports ``exclude_unset``)."""

    dispatch_policy: ChannelDispatchPolicy | None = None
    default_responder: str | None = None


class MessageContentInput(BaseModel):
    """Wire-format structured message content."""

    text: str = ""
    attachments: list[dict[str, Any]] = Field(default_factory=list)

    def to_message_content(self) -> MessageContent:
        return MessageContent(text=self.text, attachments=self.attachments)


# ---------------------------------------------------------------------------
# Thread DTOs
# ---------------------------------------------------------------------------


class MountMachineRequest(BaseModel):
    """Request payload for mounting a logical Machine onto a Thread."""

    machine_id: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    is_default: bool = False
    is_execution_host: bool = False
    permissions: MountPermissions = "rw"


class SwitchboardSourceInput(BaseModel):
    """Initial or direct ``Switchboard v1`` source binding descriptor."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    display_name: str | None = None
    writable: bool = True
    coalesce_low: bool = True
    sink_kind: SwitchboardSinkKind = "direct"
    sink_config: dict[str, Any] = Field(default_factory=dict)


class PatchSwitchboardEndpointRequest(BaseModel):
    """Request payload for ``PATCH /v3/switchboard/endpoints/{endpoint_id}``."""

    model_config = ConfigDict(extra="forbid")

    low_max_defer_seconds: int | None = Field(default=None, gt=0)


class SwitchboardInboxEnqueueRequest(BaseModel):
    """Request payload for Switchboard and Thread ``/inbox`` enqueue routes."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(default="direct:default", min_length=1)
    priority: SwitchboardPriority = "normal"
    content: MessageContentInput | str = Field(default_factory=MessageContentInput)
    sender: str | None = None
    idempotency_key: str | None = None
    external_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def resolved_content(self) -> MessageContent:
        if isinstance(self.content, str):
            return MessageContent(text=self.content)
        return self.content.to_message_content()


class ChannelMembershipInput(BaseModel):
    """Initial Channel membership attached transactionally during ``POST /v3/threads``."""

    channel_id: str = Field(min_length=1)
    role: ChannelMemberRole = "member"
    auto_wake: bool | None = None
    wake_priority: ChannelWakePriority | None = None
    ambient_delivery: ChannelAmbientDelivery | None = None


class CreateThreadRequest(BaseModel):
    """Request payload for ``POST /v3/threads``."""

    model_config = ConfigDict(populate_by_name=True)

    resource_group_id: str = Field(min_length=1)
    thread_id: str | None = None
    profile_id: str | None = None
    harness_config: dict[str, Any] | None = Field(default=None, alias="harness")
    inline_runtime_config: dict[str, Any] | None = Field(default=None, alias="runtime_config")
    low_max_defer_seconds: int | None = Field(default=None, gt=0)
    sources: list[SwitchboardSourceInput] = Field(default_factory=list)
    channel_memberships: list[ChannelMembershipInput] = Field(default_factory=list)
    machine_mounts: list[MountMachineRequest] = Field(default_factory=list)


class CancelThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{thread_id}/cancel``."""

    mode: Literal["cooperative", "force"] = "cooperative"
    reason: str | None = None


class WithdrawInputRequest(BaseModel):
    """Request payload for ``POST /v3/threads/{id}/withdraw`` and Switchboard ``/withdraw``."""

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


class ThreadSignalRequest(BaseModel):
    """Optional request payload for ``compact`` and ``rebuild-context`` endpoints."""

    reason: str | None = None
    payload: dict[str, Any] | None = None


class ArchiveThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{thread_id}/archive``."""

    retire_exclusive_machines: bool = False


# ---------------------------------------------------------------------------
# Machine & Snapshot DTOs
# ---------------------------------------------------------------------------


class MachineSourceFromMachineInput(BaseModel):
    """Unified creation source deriving directly from an existing Machine."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["machine"]
    machine_id: str = Field(min_length=1)
    fidelity: RequestedForkFidelity = "auto"


class MachineSourceFromSnapshotInput(BaseModel):
    """Unified creation source deriving from an immutable logical Snapshot."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["snapshot"]
    snapshot_id: str = Field(min_length=1)


MachineSourceInput = Annotated[
    MachineSourceFromMachineInput | MachineSourceFromSnapshotInput,
    Field(discriminator="kind"),
]


class CreateMachineRequest(BaseModel):
    """Request payload for ``POST /v3/resource-groups/{group_id}/machines``.

    Uses ``extra="forbid"`` to reject removed legacy fields (such as
    ``allow_cross_group_mount``, ``snapshot_ref``, or ``existing_workspace_ref``)
    with HTTP ``422``.
    """

    model_config = ConfigDict(extra="forbid")

    backend_type: str = Field(min_length=1)
    ownership_mode: MachineOwnershipMode = "managed"
    source: MachineSourceInput | None = None
    access_mode: MachineAccessMode = "concurrent"
    keep_awake_seconds: int | None = Field(default=None, ge=0)
    machine_id: str | None = None
    options: dict[str, Any] | None = None


class ForkMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/fork``."""

    model_config = ConfigDict(extra="forbid")

    fidelity: RequestedForkFidelity = "auto"
    target_resource_group_id: str | None = None
    keep_awake_seconds: int | None = Field(default=None, ge=0)
    machine_id: str | None = None


class ExecMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/exec``."""

    cmd: str | list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    keep_awake_seconds: int | None = Field(default=None, ge=0)


class KeepAwakeMachineRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/keep-awake``."""

    duration_seconds: int = Field(ge=0)


class MachineFilesListRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/files/list``."""

    path: str = "."


class MachineFilesReadRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/files/read``."""

    path: str = Field(min_length=1)
    offset: int | None = Field(default=None, ge=0)
    limit: int | None = Field(default=None, ge=1)


class MachineFilesWriteRequest(BaseModel):
    """Request payload for ``POST /v3/machines/{machine_id}/files/write``."""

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

    reason: str | None = None


# ---------------------------------------------------------------------------
# Search & Governance DTOs
# ---------------------------------------------------------------------------


class SearchMessagesRequest(BaseModel):
    """Request payload for ``POST /v3/messages/search`` (fail-closed scope)."""

    query: str
    resource_group_ids: list[str] | None = None
    channel_ids: list[str] | None = None
    target_member: str | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class MintMemberTokenRequest(BaseModel):
    """Request payload for ``POST /v3/member-tokens``."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(default="default", min_length=1)
    actor_kind: str = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    display_name: str | None = None
    ttl_seconds: int = Field(default=3600, ge=1)


# ---------------------------------------------------------------------------
# Member Plane DTOs (/v3/member/*)
# ---------------------------------------------------------------------------


class MemberSearchMessagesRequest(BaseModel):
    """Request payload for ``POST /v3/member/messages/search``."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    channel_id: str | None = None
    woken_only: bool = False
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class MemberAckRequest(BaseModel):
    """Request payload for ``POST /v3/member/channels/{channel_id}/ack``."""

    model_config = ConfigDict(extra="forbid")

    last_consumed_seq: int = Field(ge=0)


class MemberEmitDeltaRequest(BaseModel):
    """Request payload for ``POST /v3/member/channels/{channel_id}/deltas``."""

    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(min_length=1)
    kind: MemberDeltaKind
    text: str | None = None
    reason: str | None = None
    part_index: int = Field(default=0, ge=0)


class MemberSendMessageRequest(BaseModel):
    """Request payload for ``POST /v3/member/channels/{channel_id}/messages``."""

    model_config = ConfigDict(extra="forbid")

    content: MessageContentInput | str = Field(default_factory=MessageContentInput)
    to: list[str] = Field(default_factory=list)
    reply_to: str | None = None
    stream_id: str | None = None
    display_name: str | None = None
    idempotency_key: str | None = None
    priority_hint: SwitchboardPriority | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def resolved_content(self) -> MessageContent:
        if isinstance(self.content, str):
            return MessageContent(text=self.content)
        return self.content.to_message_content()


class MemberUpsertCallbackRequest(BaseModel):
    """Request payload for ``PUT /v3/member/callback``."""

    model_config = ConfigDict(extra="forbid")

    target_url: str = Field(min_length=1)
    mode: MemberCallbackMode = "wake"
    channel_ids: list[str] | None = None


class CreateRevocationsRequest(BaseModel):
    """Request payload for ``POST /v3/revocations``."""

    resource_group_ids: list[str] = Field(default_factory=list)
    thread_ids: list[str] = Field(default_factory=list)
    channel_ids: list[str] = Field(default_factory=list)
    reason: str = "revoked"


class CreateTombstoneRequest(BaseModel):
    """Request payload for ``POST /v3/tombstones`` (Stage 3 deletion fence)."""

    scope_type: TombstoneScopeType
    scope_id: str = Field(min_length=1)
    reason: str | None = None


__all__ = [
    "ArchiveThreadRequest",
    "CancelThreadRequest",
    "ChannelMemberInput",
    "ChannelMembershipInput",
    "CreateChannelRequest",
    "CreateMachineRequest",
    "CreateResourceGroupRequest",
    "CreateRevocationsRequest",
    "CreateSnapshotRequest",
    "CreateThreadRequest",
    "CreateTombstoneRequest",
    "ExecMachineRequest",
    "ForkMachineRequest",
    "KeepAwakeMachineRequest",
    "MachineFilesListRequest",
    "MachineFilesReadRequest",
    "MachineFilesWriteRequest",
    "MachineSourceFromMachineInput",
    "MachineSourceFromSnapshotInput",
    "MachineSourceInput",
    "MemberAckRequest",
    "MemberEmitDeltaRequest",
    "MemberSearchMessagesRequest",
    "MemberSendMessageRequest",
    "MemberUpsertCallbackRequest",
    "MessageContentInput",
    "MintMemberTokenRequest",
    "MountMachineRequest",
    "PatchChannelRequest",
    "PatchSwitchboardEndpointRequest",
    "RetireMachineRequest",
    "RetireResourceGroupRequest",
    "SearchMessagesRequest",
    "SwitchboardInboxEnqueueRequest",
    "SwitchboardSourceInput",
    "ThreadSignalRequest",
    "UpdateResourceGroupCreditsRequest",
    "WithdrawInputRequest",
]
