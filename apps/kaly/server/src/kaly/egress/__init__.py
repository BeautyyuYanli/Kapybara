"""Harness-agnostic standalone EgressGate and homogeneous M:N Channel Message Router."""

from __future__ import annotations

from .gate import (
    EgressGate,
    ExecutionStepResult,
    FirstLineFilterState,
    StagedDraft,
    TurnEgressState,
    TurnStreamFilter,
)
from .router import (
    ActorRef,
    BlockedThreadInfo,
    DeliverInput,
    DeliveryResult,
    MessageContent,
    MessageRouter,
    PostCommitNotification,
    build_thread_event_notifications,
    serialize_channel_message,
    serialize_thread_event,
)

__all__ = [
    "ActorRef",
    "BlockedThreadInfo",
    "DeliverInput",
    "DeliveryResult",
    "EgressGate",
    "ExecutionStepResult",
    "FirstLineFilterState",
    "MessageContent",
    "MessageRouter",
    "PostCommitNotification",
    "StagedDraft",
    "TurnEgressState",
    "TurnStreamFilter",
    "build_thread_event_notifications",
    "serialize_channel_message",
    "serialize_thread_event",
]
