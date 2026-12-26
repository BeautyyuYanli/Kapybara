"""Typed DTOs and formatting helpers for Kaly's Thread-integrated Switchboard."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from kaly.storage.models import (
    SwitchboardInboxItem,
    SwitchboardPriority,
    SwitchboardSource,
    ThreadEvent,
)
from kaly.storage.redis import PostCommitNotification

SwitchboardClaimPhase = Literal["turn_start", "mid_run_steer", "continuation"]
ReplyCommitMethod = Literal["direct_text", "reply_tool"]


@dataclass(frozen=True)
class SwitchboardEnqueueInput:
    """Inbound payload enqueued onto a Thread's Switchboard inbox."""

    thread_id: str
    source_id: str
    body_text: str = ""
    priority: SwitchboardPriority = "normal"
    sender_label: str | None = None
    attachments: Sequence[Mapping[str, Any]] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None
    external_message_id: str | None = None
    auto_bind_source: bool = True


@dataclass(frozen=True)
class SwitchboardEnqueueResult:
    """Result of enqueueing one inbox item plus post-commit Redis notifications."""

    item: SwitchboardInboxItem
    created: bool
    notifications: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class SwitchboardPollResult:
    """Outcome of ``POST /v3/threads/{id}/poll``."""

    woken: bool
    pending_low_count: int
    notifications: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class SwitchboardWithdrawResult:
    """Outcome of withdrawing unconsumed pending inbox items."""

    withdrawn_inbox_ids: tuple[str, ...]
    withdrawn_count: int


@dataclass(frozen=True)
class SwitchboardClaimedBatch:
    """One same-``source_id`` FIFO batch claimed for execution."""

    thread_id: str
    source_id: str
    phase: SwitchboardClaimPhase
    items: tuple[SwitchboardInboxItem, ...]


@dataclass(frozen=True)
class SwitchboardReplyResult:
    """Committed Switchboard reply fact + post-commit Redis notifications."""

    event: ThreadEvent
    source_id: str
    method: ReplyCommitMethod
    text: str
    attachments: tuple[dict[str, Any], ...]
    delivery_id: str | None = None
    notifications: tuple[PostCommitNotification, ...] = ()


def format_switchboard_item_block(item: SwitchboardInboxItem) -> str:
    """Render one ingested Switchboard inbox item into plain timeline framing."""
    parts = [
        f"source: {item.source_id}",
        f"seq: {item.inbox_seq}",
        f"at: {item.arrived_at.isoformat()}",
    ]
    if item.sender_label:
        parts.append(f"from: {item.sender_label}")
    parts.append(f"priority: {item.priority}")
    header = "[" + " | ".join(parts) + "]"
    body = item.body_text or ""
    if item.attachments_json:
        names = [
            str(att.get("name") or att.get("uri") or "attachment")
            for att in item.attachments_json
        ]
        suffix = f"\n[attachments: {', '.join(names)}]"
    else:
        suffix = ""
    return f"{header}\n{body}{suffix}" if body else f"{header}{suffix}"


def format_claimed_batch(batch: SwitchboardClaimedBatch) -> str:
    """Render an entire claimed batch chronologically."""
    return "\n\n".join(format_switchboard_item_block(item) for item in batch.items)


__all__ = [
    "ReplyCommitMethod",
    "SwitchboardClaimPhase",
    "SwitchboardClaimedBatch",
    "SwitchboardEnqueueInput",
    "SwitchboardEnqueueResult",
    "SwitchboardPollResult",
    "SwitchboardReplyResult",
    "SwitchboardSource",
    "SwitchboardWithdrawResult",
    "format_claimed_batch",
    "format_switchboard_item_block",
]
