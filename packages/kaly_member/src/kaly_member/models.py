"""Pure Member Plane Pydantic v2 wire models and SDK exception hierarchy."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MemberDeltaKind = Literal["text_delta", "reset", "abort"]
MemberCallbackMode = Literal["wake", "all"]
MemberCallbackTrigger = Literal["wake", "message"]
PriorityHint = Literal["low", "normal", "high"]


class KalyMemberError(Exception):
    """Base exception for ``kaly_member`` SDK errors."""


class KalyMemberTransportError(KalyMemberError):
    """Raised when network/transport communication with Kaly Gateway fails."""


class KalyMemberHTTPError(KalyMemberError):
    """Structured non-2xx HTTP error returned by Kaly Gateway ``/v3/member/*``."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(f"HTTP {status_code} ({code}): {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}


class WebhookVerificationError(KalyMemberError):
    """Raised when an inbound Kaly webhook signature, timestamp, or payload is invalid."""


class ActorRef(BaseModel):
    """Actor-neutral member identity reference."""

    kind: str
    id: str
    display_name: str | None = None

    def compact(self) -> str:
        """Return canonical ``kind:id`` identifier."""
        return f"{self.kind}:{self.id}"


class MessageContent(BaseModel):
    """Structured message body containing clean text and optional attachments."""

    text: str = ""
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class MessageEnvelope(BaseModel):
    """Canonical Member-pure Channel message envelope."""

    model_config = ConfigDict(populate_by_name=True)

    message_id: str
    channel_id: str
    seq: int
    idempotency_key: str | None = None
    from_actor: ActorRef = Field(alias="from")
    to: list[str] = Field(default_factory=list)
    reply_to: str | None = None
    stream_id: str | None = None
    hop_count: int = 0
    woken_members: list[str] = Field(default_factory=list)
    content: MessageContent = Field(default_factory=MessageContent)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ChannelMemberSummary(BaseModel):
    """Member entry in a Channel roster."""

    actor_kind: str
    actor_id: str
    role: str
    auto_wake: bool
    last_consumed_seq: int = 0

    def compact(self) -> str:
        """Return canonical ``actor_kind:actor_id`` identifier."""
        return f"{self.actor_kind}:{self.actor_id}"


class JoinedChannel(BaseModel):
    """Member-pure Channel listing projection."""

    channel_id: str
    status: str
    dispatch_policy: str
    default_responder: str | None = None
    role: str
    auto_wake: bool
    last_consumed_seq: int = 0
    last_seq: int = 0
    created_at: str
    updated_at: str
    archived_at: str | None = None


class ChannelDetail(JoinedChannel):
    """Member-pure Channel detail including its active member roster."""

    members: list[ChannelMemberSummary] = Field(default_factory=list)


class SendMessageResponse(BaseModel):
    """Response returned by ``POST /v3/member/channels/{channel_id}/messages``."""

    message: MessageEnvelope
    message_id: str
    channel_id: str
    seq: int
    created: bool
    woken_members: list[str] = Field(default_factory=list)


class MemberCallbackConfig(BaseModel):
    """Registered webhook callback configuration for the authenticated member."""

    actor_kind: str
    actor_id: str
    target_url: str
    mode: MemberCallbackMode
    channel_ids: list[str] | None = None
    created_at: str
    updated_at: str


class WebhookEventEnvelope(BaseModel):
    """Signed webhook payload posted by Kaly Worker ``MemberCallbackWorker``."""

    delivery_id: str
    message_id: str
    channel_id: str
    seq: int
    event_type: str
    trigger: MemberCallbackTrigger
    member: ActorRef
    message: MessageEnvelope


class WebhookDispatchResult(BaseModel):
    """Structured outcome of ``MemberClient.dispatch_webhook``."""

    delivery_id: str
    message_id: str
    channel_id: str
    seq: int
    trigger: MemberCallbackTrigger
    duplicate: bool
    handled: bool


__all__ = [
    "ActorRef",
    "ChannelDetail",
    "ChannelMemberSummary",
    "JoinedChannel",
    "KalyMemberError",
    "KalyMemberHTTPError",
    "KalyMemberTransportError",
    "MemberCallbackConfig",
    "MemberCallbackMode",
    "MemberCallbackTrigger",
    "MemberDeltaKind",
    "MessageContent",
    "MessageEnvelope",
    "PriorityHint",
    "SendMessageResponse",
    "WebhookDispatchResult",
    "WebhookEventEnvelope",
    "WebhookVerificationError",
]
