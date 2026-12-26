"""Standalone zero-kernel-dependency Python SDK for Kaly Channel Member Plane."""

from __future__ import annotations

from .auth import MemberCredentials
from .client import MemberClient, MessageContext, MessageHandler
from .coalescer import OutboundReplyStream
from .models import (
    ActorRef,
    ChannelDetail,
    ChannelMemberSummary,
    JoinedChannel,
    KalyMemberError,
    KalyMemberHTTPError,
    KalyMemberTransportError,
    MemberCallbackConfig,
    MemberCallbackMode,
    MemberCallbackTrigger,
    MemberDeltaKind,
    MessageContent,
    MessageEnvelope,
    PriorityHint,
    SendMessageResponse,
    WebhookDispatchResult,
    WebhookEventEnvelope,
    WebhookVerificationError,
)
from .stream import build_member_stream_ws_url, run_member_stream
from .webhook import parse_and_verify_webhook, sign_webhook_payload, verify_webhook_signature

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
    "MemberClient",
    "MemberCredentials",
    "MemberDeltaKind",
    "MessageContent",
    "MessageContext",
    "MessageEnvelope",
    "MessageHandler",
    "OutboundReplyStream",
    "PriorityHint",
    "SendMessageResponse",
    "WebhookDispatchResult",
    "WebhookEventEnvelope",
    "WebhookVerificationError",
    "build_member_stream_ws_url",
    "parse_and_verify_webhook",
    "run_member_stream",
    "sign_webhook_payload",
    "verify_webhook_signature",
]
