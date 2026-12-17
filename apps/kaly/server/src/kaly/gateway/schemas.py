"""Pydantic v2 request DTOs for Kaly HTTP API v3.

All schemas reflect Design 05 §1 and maintain 100% wire compatibility with
``apps/kapy/backend/src/kapy/kaly_client/http.py`` and
``apps/kapy/backend/src/kapy/api/proxy_routes.py``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kaly.egress.router import ActorRef, MessageContent
from kaly.machine.backend import RequestedForkFidelity
from kaly.storage.models import (
    ChannelDispatchPolicy,
    ChannelMemberRole,
    DeliveryWhen,
    MachineAccessMode,
    MachineOwnershipMode,
    MessageKind,
    MessageOrigin,
    MountPermissions,
    ThreadAddressingMode,
    ThreadChannelRole,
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


def _infer_actor_kind(role: str | None) -> str:
    if role in ("member", "moderator", "direct"):
        return "thread"
    if role == "chat_user":
        return "user"
    return "external"


class ChannelMemberInput(BaseModel):
    """Explicit channel membership entry for create/upsert routes.

    Accepts canonical ``(actor_kind, actor_id, role)`` as well as Kapy proxy
    shorthand ``(member_id, role)``: when ``actor_id`` is omitted, ``member_id``
    is used; when ``actor_kind`` is omitted, it is inferred from ``role``
    (``member|moderator|direct -> "thread"``, ``chat_user -> "user"``,
    ``observer|external_sender -> "external"``).
    """

    actor_kind: str | None = None
    actor_id: str | None = None
    member_id: str | None = None
    role: ChannelMemberRole

    @model_validator(mode="after")
    def _resolve_actor(self) -> ChannelMemberInput:
        resolved_id = self.actor_id or self.member_id
        if not resolved_id:
            raise ValueError("actor_id is required")
        self.actor_id = resolved_id
        if not self.actor_kind:
            self.actor_kind = _infer_actor_kind(self.role)
        return self


class DeleteChannelMemberRequest(BaseModel):
    """Optional JSON body for ``DELETE /v3/channels/{channel_id}/members``."""

    actor_kind: str | None = None
    actor_id: str | None = None
    member_id: str | None = None


class CreateChannelRequest(BaseModel):
    """Request payload for ``POST /v3/channels``."""

    resource_group_id: str = Field(min_length=1)
    channel_id: str | None = None
    dispatch_policy: ChannelDispatchPolicy = "mention_only"
    default_responder: str | None = None
    members: list[ChannelMemberInput] = Field(default_factory=list)


class PatchChannelRequest(BaseModel):
    """Request payload for ``PATCH /v3/channels/{channel_id}`` (supports ``exclude_unset``)."""

    dispatch_policy: ChannelDispatchPolicy | None = None
    default_responder: str | None = None


class ArchiveChannelRequest(BaseModel):
    """Optional request payload for ``POST /v3/channels/{channel_id}/archive``."""

    retire_exclusive_machines: bool = False


class ActorRefInput(BaseModel):
    """Wire-format actor reference inside ``MessageEnvelope``."""

    kind: str = Field(min_length=1)
    id: str = Field(min_length=1)
    display_name: str | None = None

    def to_actor_ref(self) -> ActorRef:
        return ActorRef(kind=self.kind, id=self.id, display_name=self.display_name)


class MessageContentInput(BaseModel):
    """Wire-format structured message content."""

    text: str = ""
    attachments: list[dict[str, Any]] = Field(default_factory=list)

    def to_message_content(self) -> MessageContent:
        return MessageContent(text=self.text, attachments=self.attachments)


def parse_actor_ref(raw: ActorRefInput | dict[str, Any] | str) -> ActorRef:
    """Parse an actor reference from an object or compact ``kind:id`` string."""
    if isinstance(raw, ActorRefInput):
        return raw.to_actor_ref()
    if isinstance(raw, dict):
        return ActorRefInput.model_validate(raw).to_actor_ref()
    if ":" not in raw:
        raise ValueError(f"Actor reference '{raw}' must use 'kind:id' format")
    kind, actor_id = raw.split(":", 1)
    if not kind.strip() or not actor_id.strip():
        raise ValueError(f"Actor reference '{raw}' must have non-empty kind and id")
    return ActorRef(kind=kind.strip(), id=actor_id.strip())


class DeliverMessageRequest(BaseModel):
    """Canonical ``MessageEnvelope`` delivery payload for ``POST /v3/channels/{id}/deliver``.

    Accepts ``from``/``to`` as either structured objects or compact ``"kind:id"``
    strings, and ``content`` as either ``{"text", "attachments"}`` or plain text.
    """

    model_config = ConfigDict(populate_by_name=True)

    from_actor: ActorRefInput | str = Field(
        alias="from",
        default_factory=lambda: ActorRefInput(kind="user", id="anonymous"),
    )
    to_actor: ActorRefInput | str | None = Field(default=None, alias="to")
    content: MessageContentInput | str = Field(default_factory=MessageContentInput)
    message_kind: MessageKind = "chat"
    origin: MessageOrigin = "user"
    when: DeliveryWhen = "now"
    idempotency_key: str | None = None
    input_id: str | None = None
    causation_id: str | None = None
    correlation_id: str | None = None
    target_message_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    mentions: list[str] = Field(default_factory=list)
    target_thread_id: str | None = None

    def resolved_from(self) -> ActorRef:
        return parse_actor_ref(self.from_actor)

    def resolved_to(self) -> ActorRef | None:
        if self.to_actor is None:
            return None
        return parse_actor_ref(self.to_actor)

    def resolved_content(self) -> MessageContent:
        if isinstance(self.content, str):
            return MessageContent(text=self.content)
        return self.content.to_message_content()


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


class CreateThreadRequest(BaseModel):
    """Request payload for ``POST /v3/threads``."""

    model_config = ConfigDict(populate_by_name=True)

    resource_group_id: str | None = None
    channel_id: str | None = None
    channel_role: ThreadChannelRole | None = None
    thread_id: str | None = None
    namespace: str | None = None
    profile_id: str | None = None
    addressing_mode: ThreadAddressingMode = "strict_addressed"
    harness_config: dict[str, Any] | None = Field(default=None, alias="harness")
    inline_runtime_config: dict[str, Any] | None = Field(default=None, alias="runtime_config")
    auto_wake_credit_limit: int | None = Field(default=None, ge=0)
    credit_pool_group_id: str | None = None
    machine_mounts: list[MountMachineRequest] = Field(default_factory=list)


class CancelThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{thread_id}/cancel``."""

    mode: Literal["cooperative", "force"] = "cooperative"
    reason: str | None = None


class WithdrawInputRequest(BaseModel):
    """Request payload for ``POST /v3/threads/{thread_id}/withdraw``."""

    input_id: str = Field(min_length=1)


class ThreadSignalRequest(BaseModel):
    """Optional request payload for ``compact`` and ``rebuild-context`` endpoints."""

    reason: str | None = None
    payload: dict[str, Any] | None = None


class ArchiveThreadRequest(BaseModel):
    """Optional request payload for ``POST /v3/threads/{thread_id}/archive``.

    Supports both canonical ``archive_channel_if_last`` and Kapy alias
    ``cascade_channel``; when ``cascade_channel`` is explicitly supplied it
    takes precedence over ``archive_channel_if_last``.
    """

    archive_channel_if_last: bool = False
    cascade_channel: bool | None = None
    retire_exclusive_machines: bool = False

    def should_archive_channel_if_last(self) -> bool:
        if self.cascade_channel is not None:
            return self.cascade_channel
        return self.archive_channel_if_last


class ResolvePendingActionRequest(BaseModel):
    """Optional request payload for ``/actions/{action_id}/{approve,deny,cancel}``."""

    override_args: dict[str, Any] | None = None
    answered_by: str | None = None
    reason: str | None = None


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
    ``snapshot_ref`` or ``existing_workspace_ref``) with HTTP ``422``.
    """

    model_config = ConfigDict(extra="forbid")

    backend_type: str = Field(min_length=1)
    ownership_mode: MachineOwnershipMode = "managed"
    source: MachineSourceInput | None = None
    access_mode: MachineAccessMode = "concurrent"
    allow_cross_group_mount: bool = False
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
    allow_cross_group_mount: bool = False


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
    message_kinds: list[str] = Field(default_factory=list)
    resource_group_ids: list[str] | None = None
    channel_ids: list[str] | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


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
    "ActorRefInput",
    "ArchiveChannelRequest",
    "ArchiveThreadRequest",
    "CancelThreadRequest",
    "ChannelMemberInput",
    "CreateChannelRequest",
    "CreateMachineRequest",
    "CreateResourceGroupRequest",
    "CreateRevocationsRequest",
    "CreateSnapshotRequest",
    "CreateThreadRequest",
    "CreateTombstoneRequest",
    "DeleteChannelMemberRequest",
    "DeliverMessageRequest",
    "ExecMachineRequest",
    "ForkMachineRequest",
    "KeepAwakeMachineRequest",
    "MachineFilesListRequest",
    "MachineFilesReadRequest",
    "MachineFilesWriteRequest",
    "MachineSourceFromMachineInput",
    "MachineSourceFromSnapshotInput",
    "MachineSourceInput",
    "MessageContentInput",
    "MountMachineRequest",
    "PatchChannelRequest",
    "ResolvePendingActionRequest",
    "RetireMachineRequest",
    "RetireResourceGroupRequest",
    "SearchMessagesRequest",
    "ThreadSignalRequest",
    "UpdateResourceGroupCreditsRequest",
    "WithdrawInputRequest",
    "parse_actor_ref",
]
