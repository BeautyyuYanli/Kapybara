"""Core data models, protocols, formatting, and serializers for ``Switchboard v1``.

Isolation invariant:
- ``kaly.switchboard`` is a standalone runtime primitive with ZERO imports of
  ``kaly.loop``, ``kaly.member``, ``kaly.egress``, or ``Channel`` models.
- Producers (e.g. ``ChannelSwitchboardAdapter`` or direct Control Plane callers)
  and consumers (e.g. ``ThreadLoopRunner``) integrate exclusively through
  ``SwitchboardWakeHook``, ``SwitchboardReplySink``, and the value types below.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from kaly.storage.models import (
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardPriority,
    SwitchboardSource,
)
from kaly.storage.redis import PostCommitNotification

SwitchboardDeltaKind = Literal["text_delta", "reset", "abort"]
SwitchboardClaimPhase = Literal["turn_start", "mid_run_steer"]
PostCommitCallback = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class SwitchboardMessageContent:
    """Structured message payload carried across ``Switchboard v1`` egress sinks."""

    text: str = ""
    attachments: Sequence[Mapping[str, Any]] = ()

    def __post_init__(self) -> None:
        normalized = tuple(dict(item) for item in self.attachments)
        object.__setattr__(self, "attachments", normalized)


@dataclass(frozen=True)
class SwitchboardEnqueueInput:
    """Validated inbound message request for ``Switchboard v1`` scheduling."""

    endpoint_id: str
    source_id: str
    priority: SwitchboardPriority = "normal"
    body_text: str = ""
    attachments: Sequence[Mapping[str, Any]] = ()
    sender_label: str | None = None
    idempotency_key: str | None = None
    external_message_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    sink_context: Mapping[str, Any] = field(default_factory=dict)
    expected_namespace: str | None = None
    auto_bind_direct: bool = False
    auto_bind_display_name: str | None = None


@dataclass(frozen=True)
class SwitchboardScheduleState:
    """Snapshot of pending ``Priority × Timeline`` work on a ``SwitchboardEndpoint``."""

    has_immediate_work: bool
    next_due_at: datetime | None
    pending_total: int
    pending_low_count: int


@dataclass(frozen=True)
class SwitchboardEnqueueResult:
    """Transactional output of enqueuing one item into ``kaly_switchboard_inbox``."""

    item: SwitchboardInboxItem
    created: bool
    schedule: SwitchboardScheduleState | None = None
    post_commit_events: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class SwitchboardWithdrawResult:
    """Transactional output of withdrawing pending inbox items."""

    endpoint_id: str
    withdrawn_count: int
    schedule: SwitchboardScheduleState
    post_commit_events: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class SwitchboardPollResult:
    """Transactional output of explicitly polling an endpoint for pending ``low`` work."""

    endpoint_id: str
    woken: bool
    pending_low_count: int
    post_commit_events: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class SwitchboardClaimedItem:
    """Single consumed inbox item annotated with Law 1 & Law 4 timeline metadata."""

    inbox_id: str
    inbox_seq: int
    source_id: str
    priority: SwitchboardPriority
    arrived_at: datetime
    due_at: datetime | None
    deferred_out_of_order: bool
    prior_max_inbox_seq: int | None
    external_message_id: str | None
    sender_label: str | None
    body_text: str
    attachments: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    sink_context: dict[str, Any] = field(default_factory=dict)

    def to_event_item_dict(self) -> dict[str, Any]:
        """Serialize into the canonical ``input_ingested.items[]`` trajectory contract."""
        return {
            "inbox_id": self.inbox_id,
            "inbox_seq": self.inbox_seq,
            "arrived_at": self.arrived_at.isoformat(),
            "deferred_out_of_order": self.deferred_out_of_order,
            "prior_max_inbox_seq": self.prior_max_inbox_seq,
            "priority": self.priority,
            "external_message_id": self.external_message_id,
            "sender": self.sender_label,
            "text": self.body_text,
            "attachments": [dict(a) for a in self.attachments],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SwitchboardClaimedBatch:
    """Single-source batch claimed from ``Switchboard v1`` in strict ``inbox_seq ASC`` order."""

    endpoint_id: str
    source_id: str
    phase: SwitchboardClaimPhase
    items: tuple[SwitchboardClaimedItem, ...]
    rendered_blocks: tuple[str, ...]
    has_more_immediate: bool
    next_due_at: datetime | None

    @property
    def rendered_text(self) -> str:
        """Combined prompt text rendered for all items in this batch."""
        return "\n\n".join(self.rendered_blocks)

    @property
    def last_external_message_id(self) -> str | None:
        """Most recent non-null ``external_message_id`` in this batch, if any."""
        for item in reversed(self.items):
            if item.external_message_id:
                return item.external_message_id
        return None


@dataclass(frozen=True)
class SwitchboardReplyReceipt:
    """Outcome returned by a ``SwitchboardReplySink.on_reply`` commit.

    Carries ``committed_text`` (the exact reply body persisted by the sink) plus
    post-commit Redis notifications and callbacks that callers publish ONLY
    after committing the enclosing PostgreSQL transaction.
    """

    source_id: str
    sink_kind: str
    committed_text: str = ""
    external_message_id: str | None = None
    created: bool = True
    details: dict[str, Any] = field(default_factory=dict)
    post_commit_events: tuple[PostCommitNotification, ...] = ()
    post_commit_callbacks: tuple[PostCommitCallback, ...] = ()


@runtime_checkable
class SwitchboardWakeHook(Protocol):
    """Consumer-side scheduling hook invoked inside the caller's DB transaction.

    Implementations MUST operate strictly flush-only inside ``session`` (never
    committing) and return any post-commit Redis wake/steer notifications to be
    published after the caller commits PostgreSQL.
    """

    async def on_schedule_updated(
        self,
        session: AsyncSession,
        endpoint: SwitchboardEndpoint,
        *,
        has_immediate_work: bool,
        next_due_at: datetime | None,
        steer_running: bool,
        now: datetime,
    ) -> Sequence[PostCommitNotification]:
        """Persist consumer wake state and return post-commit Redis notifications."""
        ...


@runtime_checkable
class SwitchboardReplySink(Protocol):
    """Pluggable outbound sink handling streaming deltas and committed replies.

    ``on_delta`` MUST perform zero PostgreSQL writes (best-effort ephemeral
    streaming only). ``on_reply`` MUST operate flush-only inside ``session``
    (never committing) and return post-commit notifications/callbacks on
    ``SwitchboardReplyReceipt``.
    """

    async def on_delta(
        self,
        endpoint_id: str,
        source: SwitchboardSource,
        *,
        stream_id: str,
        part_index: int,
        kind: SwitchboardDeltaKind,
        text: str | None = None,
        reason: str | None = None,
    ) -> bool:
        """Forward an ephemeral streaming delta (zero PostgreSQL writes)."""
        ...

    async def on_reply(
        self,
        session: AsyncSession,
        endpoint_id: str,
        source: SwitchboardSource,
        *,
        stream_id: str,
        content: SwitchboardMessageContent,
        sink_context: Mapping[str, Any],
        idempotency_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        expected_fencing_token: int | None = None,
        now: datetime | None = None,
    ) -> SwitchboardReplyReceipt:
        """Persist a formal reply inside ``session`` (flush-only) and return its receipt."""
        ...


@runtime_checkable
class ExecutionStepSink(Protocol):
    """Optional sink extension building downstream Control-Plane ``execution_step`` frames.

    Sinks implementing this protocol (for example ``ChannelSwitchboardSink``)
    receive already-serialized ``ThreadEvent`` dicts and return any downstream
    Redis notifications (suppressing private trajectory records such as
    ``input_ingested`` and ``reply_committed``).
    """

    def build_execution_step_notifications(
        self,
        *,
        endpoint_id: str,
        source: SwitchboardSource,
        event_dict: Mapping[str, Any],
        thread_seq: int,
        turn_id: str | None,
        causation_message_id: str | None,
    ) -> Sequence[PostCommitNotification]:
        """Build downstream ``execution_step`` notifications for ``event_dict``."""
        ...


# ---------------------------------------------------------------------------
# Formatting & Serialization Helpers
# ---------------------------------------------------------------------------


def _compact_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def format_switchboard_item_block(
    item: SwitchboardClaimedItem | Mapping[str, Any],
    *,
    source_id: str | None = None,
) -> str:
    """Format a claimed item or ``input_ingested.items[]`` dict with Law 1/4 framing."""
    if isinstance(item, SwitchboardClaimedItem):
        resolved_source_id = source_id or item.source_id
        inbox_seq: Any = item.inbox_seq
        arrived_at_str = item.arrived_at.isoformat()
        deferred_out_of_order = item.deferred_out_of_order
        prior_max_inbox_seq = item.prior_max_inbox_seq
        sender_label: str | None = item.sender_label
        priority: str | None = item.priority
        external_message_id: str | None = item.external_message_id
        metadata: Mapping[str, Any] = item.metadata
        body_text = item.body_text
        attachments: Sequence[Mapping[str, Any]] = item.attachments
    else:
        resolved_source_id = source_id or str(item.get("source_id") or "")
        inbox_seq = item.get("inbox_seq")
        raw_arrived = item.get("arrived_at")
        arrived_at_str = (
            raw_arrived.isoformat()
            if isinstance(raw_arrived, datetime)
            else str(raw_arrived or "")
        )
        deferred_out_of_order = bool(item.get("deferred_out_of_order"))
        raw_prior = item.get("prior_max_inbox_seq")
        prior_max_inbox_seq = raw_prior if isinstance(raw_prior, int) else None
        raw_sender = item.get("sender")
        sender_label = raw_sender if isinstance(raw_sender, str) and raw_sender else None
        raw_priority = item.get("priority")
        priority = raw_priority if isinstance(raw_priority, str) and raw_priority else None
        raw_ext_id = item.get("external_message_id")
        external_message_id = (
            raw_ext_id if isinstance(raw_ext_id, str) and raw_ext_id else None
        )
        raw_meta = item.get("metadata")
        metadata = raw_meta if isinstance(raw_meta, Mapping) else {}
        body_text = str(item.get("text") or "")
        raw_atts = item.get("attachments")
        attachments = (
            [dict(a) for a in raw_atts if isinstance(a, Mapping)]
            if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
            else ()
        )

    if deferred_out_of_order and prior_max_inbox_seq is not None:
        at_segment = (
            f"at: {arrived_at_str} "
            f"(DEFERRED: occurred before already-processed seq <= {prior_max_inbox_seq})"
        )
    else:
        at_segment = f"at: {arrived_at_str}" if arrived_at_str else ""

    header_parts: list[str] = [f"source: {resolved_source_id}"]
    if inbox_seq is not None:
        header_parts.append(f"seq: {inbox_seq}")
    if at_segment:
        header_parts.append(at_segment)
    if sender_label:
        header_parts.append(f"from: {sender_label}")
    if priority:
        header_parts.append(f"priority: {priority}")
    if external_message_id:
        header_parts.append(f"message_id: {external_message_id}")

    raw_reply_to = metadata.get("reply_to")
    if isinstance(raw_reply_to, str) and raw_reply_to:
        header_parts.append(f"reply_to: {raw_reply_to}")
    raw_to = metadata.get("to")
    if isinstance(raw_to, Sequence) and not isinstance(raw_to, (str, bytes)):
        to_clean = [x for x in raw_to if isinstance(x, str) and x]
        if to_clean:
            header_parts.append(f"to: {', '.join(to_clean)}")

    lines = [f"[{' | '.join(header_parts)}]"]
    budget_left = metadata.get("budget_remaining")
    if isinstance(budget_left, int) and not isinstance(budget_left, bool) and budget_left <= 2:
        lines.append(f"[budget: {budget_left} auto-wakes left]")
    if body_text:
        lines.append(body_text)
    if attachments:
        lines.append(f"[attachments: {_compact_json(list(attachments))}]")
    return "\n".join(lines)


def serialize_switchboard_source(source: SwitchboardSource) -> dict[str, Any]:
    """Serialize a ``SwitchboardSource`` row for HTTP Control Plane and tool responses."""
    return {
        "endpoint_id": source.endpoint_id,
        "source_id": source.source_id,
        "display_name": source.display_name,
        "writable": source.writable,
        "coalesce_low": source.coalesce_low,
        "sink_kind": source.sink_kind,
        "sink_config": dict(source.sink_config_json),
        "created_at": source.created_at.isoformat(),
        "updated_at": source.updated_at.isoformat(),
    }


def serialize_switchboard_endpoint(
    endpoint: SwitchboardEndpoint,
    sources: Sequence[SwitchboardSource] = (),
) -> dict[str, Any]:
    """Serialize a ``SwitchboardEndpoint`` together with its bound ``sources``."""
    return {
        "endpoint_id": endpoint.endpoint_id,
        "namespace": endpoint.namespace,
        "resource_group_id": endpoint.resource_group_id,
        "consumer_kind": endpoint.consumer_kind,
        "consumer_id": endpoint.consumer_id,
        "status": endpoint.status,
        "protocol_version": endpoint.protocol_version,
        "last_inbox_seq": endpoint.last_inbox_seq,
        "max_consumed_inbox_seq": endpoint.max_consumed_inbox_seq,
        "low_max_defer_seconds": endpoint.low_max_defer_seconds,
        "sources": [serialize_switchboard_source(s) for s in sources],
        "created_at": endpoint.created_at.isoformat(),
        "updated_at": endpoint.updated_at.isoformat(),
        "retired_at": endpoint.retired_at.isoformat() if endpoint.retired_at is not None else None,
    }


def serialize_switchboard_inbox_item(item: SwitchboardInboxItem) -> dict[str, Any]:
    """Serialize a ``SwitchboardInboxItem`` row for HTTP enqueue responses."""
    return {
        "inbox_id": item.inbox_id,
        "inbox_seq": item.inbox_seq,
        "endpoint_id": item.endpoint_id,
        "source_id": item.source_id,
        "priority": item.priority,
        "arrived_at": item.arrived_at.isoformat(),
        "due_at": item.due_at.isoformat() if item.due_at is not None else None,
        "status": item.status,
        "idempotency_key": item.idempotency_key,
        "external_message_id": item.external_message_id,
        "sender": item.sender_label,
        "drop_reason": item.drop_reason,
        "consumed_at": (
            item.consumed_at.isoformat() if item.consumed_at is not None else None
        ),
    }


__all__ = [
    "ExecutionStepSink",
    "PostCommitCallback",
    "PostCommitNotification",
    "SwitchboardClaimPhase",
    "SwitchboardClaimedBatch",
    "SwitchboardClaimedItem",
    "SwitchboardDeltaKind",
    "SwitchboardEnqueueInput",
    "SwitchboardEnqueueResult",
    "SwitchboardMessageContent",
    "SwitchboardPollResult",
    "SwitchboardReplyReceipt",
    "SwitchboardReplySink",
    "SwitchboardScheduleState",
    "SwitchboardWakeHook",
    "SwitchboardWithdrawResult",
    "format_switchboard_item_block",
    "serialize_switchboard_endpoint",
    "serialize_switchboard_inbox_item",
    "serialize_switchboard_source",
]
