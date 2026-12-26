"""External ``Channel <-> Switchboard v1`` adapter (source producer & ``SwitchboardReplySink``).

Architectural boundary:
- Lives strictly OUTSIDE both ``kaly.switchboard`` and ``kaly.loop`` so neither
  core primitive imports the other.
- ``ChannelSwitchboardAdapter`` translates multi-party ``Channel`` deliveries
  (``woken_members``, ``ambient_delivery``, ``wake_priority``, ``priority_hint``)
  onto ``source_id = "channel:<channel_id>"`` lines in ``Switchboard v1``.
- ``ChannelSwitchboardSink`` implements ``SwitchboardReplySink`` for
  ``sink_kind == "channel"``, forwarding streaming deltas via
  ``publish_channel_delta``, committing replies through
  ``ChannelMemberService.send_message`` (encapsulating ``min_hop_count`` and
  user-only auto ``reply_to``), recording ``auto_wake_blocked`` ``ThreadEvent``s
  when targets are blocked, and building Control-Plane ``execution_step``
  channel fan-out frames.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.egress.router import (
    ActorRef,
    MessageContent,
    MessageRouter,
    build_channel_execution_step_notification,
    build_thread_event_notifications,
)
from kaly.spi.protocols import ActorCallbackSink
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    WRITABLE_CHANNEL_ROLES,
    Channel,
    ChannelMember,
    ChannelMessage,
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardPriority,
    SwitchboardSource,
)
from kaly.storage.redis import PostCommitNotification, RedisClient
from kaly.switchboard.egress import SwitchboardEgressGate
from kaly.switchboard.models import (
    SwitchboardDeltaKind,
    SwitchboardEnqueueInput,
    SwitchboardMessageContent,
    SwitchboardReplyReceipt,
    SwitchboardWakeHook,
)
from kaly.switchboard.service import SwitchboardService

if TYPE_CHECKING:
    from kaly.member.service import ChannelMemberService


def resolve_effective_wake_priority(
    member: ChannelMember,
    *,
    sender_kind: str,
    sender_member: ChannelMember,
    priority_hint: SwitchboardPriority | None,
) -> SwitchboardPriority:
    """Resolve effective ``Switchboard v1`` priority for a woken ``thread`` member.

    - ``priority_hint == "low"`` always downgrades to ``"low"``.
    - ``priority_hint == "high"`` elevates to ``"high"`` ONLY when the sender is
      ``actor_kind == "user"`` or holds ``role == "moderator"``.
    - Otherwise falls back to ``member.wake_priority`` (``"normal" | "high"``).
    """
    if priority_hint == "low":
        return "low"
    if priority_hint == "high" and (sender_kind == "user" or sender_member.role == "moderator"):
        return "high"
    return "high" if member.wake_priority == "high" else "normal"


def _channel_message_metadata(
    msg: ChannelMessage,
    *,
    budget_remaining: int | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = dict(msg.metadata_json)
    meta["channel_id"] = msg.channel_id
    meta["channel_seq"] = msg.seq
    meta["to"] = list(msg.to_members)
    if msg.reply_to is not None:
        meta["reply_to"] = msg.reply_to
    if msg.from_display_name is not None:
        meta["from_display_name"] = msg.from_display_name
    if (
        msg.from_kind != "user"
        and budget_remaining is not None
        and "budget_remaining" not in meta
    ):
        meta["budget_remaining"] = budget_remaining
    return meta


def _channel_sink_context(channel_id: str, msg: ChannelMessage) -> dict[str, Any]:
    return {
        "channel_id": channel_id,
        "trigger_message_id": msg.message_id,
        "trigger_from_kind": msg.from_kind,
        "hop_count": msg.hop_count,
    }


class ChannelSwitchboardAdapter:
    """Bridges ``Channel`` message commits onto ``Switchboard v1`` endpoints."""

    def __init__(self, switchboard: SwitchboardService) -> None:
        self._switchboard = switchboard

    @property
    def switchboard(self) -> SwitchboardService:
        """Underlying standalone ``SwitchboardService``."""
        return self._switchboard

    async def deliver_channel_message(
        self,
        session: AsyncSession,
        *,
        channel: Channel,
        message: ChannelMessage,
        active_members: Sequence[ChannelMember],
        woken_compacts: Sequence[str],
        sender_kind: str,
        sender_member: ChannelMember,
        priority_hint: SwitchboardPriority | None = None,
        remaining_credits_by_compact: Mapping[str, int | None] | None = None,
        now: datetime | None = None,
    ) -> tuple[list[SwitchboardInboxItem], list[PostCommitNotification]]:
        """Enqueue ``message`` (and optional unread context) onto target Switchboard endpoints."""
        sender_compact = f"{message.from_kind}:{message.from_id}"
        woken_set = set(woken_compacts)
        credits_map = remaining_credits_by_compact or {}
        source_id = f"channel:{channel.channel_id}"

        thread_members = sorted(
            (
                m
                for m in active_members
                if m.actor_kind == "thread" and f"{m.actor_kind}:{m.actor_id}" != sender_compact
            ),
            key=lambda m: m.actor_id,
        )

        enqueued_items: list[SwitchboardInboxItem] = []
        notifications: list[PostCommitNotification] = []

        async def _enqueue_channel_msg(
            endpoint_id: str,
            msg: ChannelMessage,
            *,
            priority: SwitchboardPriority,
            invoke_wake_hook: bool,
            budget_remaining: int | None = None,
        ) -> None:
            res = await self._switchboard.enqueue(
                session,
                SwitchboardEnqueueInput(
                    endpoint_id=endpoint_id,
                    source_id=source_id,
                    priority=priority,
                    body_text=msg.body_text,
                    attachments=msg.attachments_json,
                    sender_label=f"{msg.from_kind}:{msg.from_id}",
                    external_message_id=msg.message_id,
                    metadata=_channel_message_metadata(
                        msg, budget_remaining=budget_remaining
                    ),
                    sink_context=_channel_sink_context(channel.channel_id, msg),
                ),
                invoke_wake_hook=invoke_wake_hook,
                now=now,
            )
            enqueued_items.append(res.item)
            if invoke_wake_hook:
                notifications.extend(res.post_commit_events)

        for member in thread_members:
            tid = member.actor_id
            compact = f"thread:{tid}"
            endpoint_id = compact
            is_woken = compact in woken_set

            if not is_woken and member.ambient_delivery != "low":
                continue

            ep = await session.get(SwitchboardEndpoint, endpoint_id)
            if ep is None or ep.status != "active":
                continue

            # Ensure source binding exists for any live ChannelMember row.
            existing_src = await session.get(SwitchboardSource, (endpoint_id, source_id))
            if existing_src is None:
                await self._switchboard.bind_source(
                    session,
                    endpoint_id=endpoint_id,
                    source_id=source_id,
                    writable=member.role in WRITABLE_CHANNEL_ROLES,
                    coalesce_low=True,
                    sink_kind="channel",
                    sink_config={"channel_id": channel.channel_id},
                    allow_channel_prefix=True,
                    now=now,
                )

            if is_woken:
                if member.ambient_delivery == "context_on_wake":
                    unread_rows = list(
                        (
                            await session.execute(
                                select(ChannelMessage)
                                .where(
                                    col(ChannelMessage.channel_id) == channel.channel_id,
                                    col(ChannelMessage.seq) > member.last_consumed_seq,
                                    col(ChannelMessage.seq) < message.seq,
                                    sa.not_(
                                        sa.and_(
                                            col(ChannelMessage.from_kind) == "thread",
                                            col(ChannelMessage.from_id) == tid,
                                        )
                                    ),
                                )
                                .order_by(col(ChannelMessage.seq).asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for ambient_msg in unread_rows:
                        await _enqueue_channel_msg(
                            endpoint_id,
                            ambient_msg,
                            priority="low",
                            invoke_wake_hook=False,
                        )

                eff_priority = resolve_effective_wake_priority(
                    member,
                    sender_kind=sender_kind,
                    sender_member=sender_member,
                    priority_hint=priority_hint,
                )
                await _enqueue_channel_msg(
                    endpoint_id,
                    message,
                    priority=eff_priority,
                    invoke_wake_hook=True,
                    budget_remaining=credits_map.get(compact),
                )
            else:
                # Non-woken member with ambient_delivery == "low".
                await _enqueue_channel_msg(
                    endpoint_id,
                    message,
                    priority="low",
                    invoke_wake_hook=True,
                )

            if message.seq > member.last_consumed_seq:
                await repositories.advance_member_watermark(
                    session,
                    channel_id=channel.channel_id,
                    actor_kind="thread",
                    actor_id=tid,
                    last_consumed_seq=message.seq,
                    now=now,
                )

        return enqueued_items, notifications


def _resolve_channel_id(source: SwitchboardSource) -> str:
    cfg_cid = source.sink_config_json.get("channel_id")
    if isinstance(cfg_cid, str) and cfg_cid.strip():
        return cfg_cid.strip()
    if source.source_id.startswith("channel:"):
        return source.source_id.removeprefix("channel:")
    return source.source_id


def _derive_channel_reply_params(
    *,
    channel_id: str,
    sink_context: Mapping[str, Any],
) -> tuple[int, str | None]:
    """Derive ``(min_hop_count, reply_to)`` from opaque ``sink_context``."""
    raw_min_hop = sink_context.get("min_hop_count")
    min_hop = raw_min_hop if isinstance(raw_min_hop, int) and raw_min_hop >= 0 else 0

    all_items = sink_context.get("all_items")
    source_items = sink_context.get("source_items")
    hop_entries = (
        all_items
        if isinstance(all_items, Sequence) and not isinstance(all_items, (str, bytes))
        else source_items
    )
    if isinstance(hop_entries, Sequence) and not isinstance(hop_entries, (str, bytes)):
        for entry in hop_entries:
            if isinstance(entry, Mapping) and isinstance(entry.get("hop_count"), int):
                min_hop = max(min_hop, int(entry["hop_count"]) + 1)

    if isinstance(sink_context.get("hop_count"), int):
        min_hop = max(min_hop, int(sink_context["hop_count"]) + 1)

    explicit_reply_to = sink_context.get("reply_to")
    if isinstance(explicit_reply_to, str) and explicit_reply_to.strip():
        return min_hop, explicit_reply_to.strip()

    # Auto-fill reply_to ONLY when the latest trigger item on this channel was from a user.
    auto_reply_to: str | None = None
    if isinstance(source_items, Sequence) and not isinstance(source_items, (str, bytes)):
        for entry in reversed(source_items):
            if not isinstance(entry, Mapping) or entry.get("channel_id") != channel_id:
                continue
            if entry.get("trigger_from_kind") == "user":
                mid = entry.get("trigger_message_id")
                if isinstance(mid, str) and mid:
                    auto_reply_to = mid
            break
    elif (
        sink_context.get("channel_id") == channel_id
        and sink_context.get("trigger_from_kind") == "user"
    ):
        mid = sink_context.get("trigger_message_id")
        if isinstance(mid, str) and mid:
            auto_reply_to = mid

    return min_hop, auto_reply_to


class ChannelSwitchboardSink:
    """``SwitchboardReplySink`` + ``ExecutionStepSink`` bridging ``sink_kind='channel'``."""

    def __init__(
        self,
        *,
        member_service: ChannelMemberService,
        redis: RedisClient | None = None,
    ) -> None:
        self._member_service = member_service
        self._redis = redis if redis is not None else member_service.redis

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
        from kaly.member.service import publish_channel_delta

        actor_kind, _, actor_id = endpoint_id.partition(":")
        channel_id = _resolve_channel_id(source)
        return await publish_channel_delta(
            self._redis,
            channel_id=channel_id,
            from_actor=ActorRef(kind=actor_kind or "thread", id=actor_id or endpoint_id),
            stream_id=stream_id,
            kind=kind,
            text=text,
            reason=reason,
            part_index=part_index,
        )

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
        from kaly.member.principal import MemberPrincipal

        actor_kind, _, actor_id = endpoint_id.partition(":")
        channel_id = _resolve_channel_id(source)

        namespace = sink_context.get("namespace")
        if not isinstance(namespace, str) or not namespace:
            ep = await session.get(SwitchboardEndpoint, endpoint_id)
            if ep is None:
                raise NotFoundError(
                    f"SwitchboardEndpoint '{endpoint_id}' not found",
                    details={"endpoint_id": endpoint_id},
                )
            namespace = ep.namespace

        min_hop, reply_to = _derive_channel_reply_params(
            channel_id=channel_id,
            sink_context=sink_context,
        )
        principal = MemberPrincipal(
            namespace=namespace,
            actor_kind=actor_kind or "thread",
            actor_id=actor_id or endpoint_id,
        )
        fencing_pair = (
            (actor_id, expected_fencing_token)
            if actor_kind == "thread" and expected_fencing_token is not None
            else None
        )
        result = await self._member_service.send_message(
            session,
            principal,
            channel_id=channel_id,
            content=MessageContent(text=content.text, attachments=content.attachments),
            to=(),
            reply_to=reply_to,
            stream_id=stream_id,
            idempotency_key=idempotency_key,
            metadata=metadata,
            min_hop_count=min_hop,
            expected_thread_fencing=fencing_pair,
            now=now,
        )

        notifications: list[PostCommitNotification] = list(result.post_commit_events)
        if (
            result.created
            and result.blocked_members
            and actor_kind == "thread"
            and expected_fencing_token is not None
        ):
            blocked_event = await repositories.append_thread_event(
                session,
                thread_id=actor_id,
                expected_token=expected_fencing_token,
                event_type="auto_wake_blocked",
                turn_id=stream_id,
                causation_message_id=result.message.message_id,
                payload_json={
                    "channel_id": channel_id,
                    "blocked_members": [b.to_dict() for b in result.blocked_members],
                },
                now=now,
            )
            notifications.extend(
                build_thread_event_notifications(
                    blocked_event,
                    channel_id=channel_id,
                    causation_message_id=result.message.message_id,
                    turn_id=stream_id,
                )
            )

        return SwitchboardReplyReceipt(
            source_id=source.source_id,
            sink_kind="channel",
            committed_text=content.text,
            external_message_id=result.message.message_id,
            created=result.created,
            details={
                "channel_id": result.message.channel_id,
                "message_id": result.message.message_id,
                "seq": result.message.seq,
                "to": list(result.message.to_members),
                "reply_to": result.message.reply_to,
                "woken_members": list(result.woken_members),
                "blocked_members": [b.to_dict() for b in result.blocked_members],
            },
            post_commit_events=tuple(notifications),
        )

    def build_execution_step_notifications(
        self,
        *,
        endpoint_id: str,
        source: SwitchboardSource,
        event_dict: Mapping[str, Any],
        thread_seq: int,
        turn_id: str | None,
        causation_message_id: str | None,
    ) -> tuple[PostCommitNotification, ...]:
        """Fan out Control-Plane ``execution_step`` frames onto ``channel_stream_key(cid)``."""
        actor_kind, _, actor_id = endpoint_id.partition(":")
        if actor_kind != "thread" or not actor_id:
            return ()
        note = build_channel_execution_step_notification(
            channel_id=_resolve_channel_id(source),
            thread_id=actor_id,
            thread_seq=thread_seq,
            event_dict=event_dict,
            turn_id=turn_id,
            causation_message_id=causation_message_id,
        )
        return (note,) if note is not None else ()


@dataclass(frozen=True, slots=True)
class SwitchboardChannelStack:
    """Wired ``Switchboard v1`` + ``Channel`` router, member service, and egress gate."""

    wake_hook: SwitchboardWakeHook | None
    switchboard: SwitchboardService
    channel_adapter: ChannelSwitchboardAdapter
    router: MessageRouter
    member_service: ChannelMemberService
    channel_sink: ChannelSwitchboardSink
    egress_gate: SwitchboardEgressGate


def build_switchboard_channel_stack(
    *,
    redis: RedisClient | None = None,
    wake_hook: SwitchboardWakeHook | None = None,
    switchboard: SwitchboardService | None = None,
    router: MessageRouter | None = None,
    member_service: ChannelMemberService | None = None,
    max_wake_hops: int = 16,
    auto_wake_idle_reset_seconds: int = 300,
    callback_allowed_hosts: Sequence[str] | None = None,
    actor_callbacks: ActorCallbackSink | None = None,
    max_tracked_turns: int = 1024,
    max_drafts_per_turn: int = 5,
    max_draft_bytes: int = 256 * 1024,
) -> SwitchboardChannelStack:
    """Assemble the canonical ``Switchboard v1 <-> Channel`` runtime stack in one place."""
    from kaly.member.service import ChannelMemberService

    resolved_wake_hook = wake_hook
    if resolved_wake_hook is None and switchboard is None:
        from kaly.loop.wake_hook import ThreadWakeHook

        resolved_wake_hook = ThreadWakeHook()

    resolved_switchboard = (
        switchboard
        if switchboard is not None
        else SwitchboardService(redis=redis, wake_hook=resolved_wake_hook)
    )
    resolved_adapter = ChannelSwitchboardAdapter(resolved_switchboard)
    resolved_router = (
        router
        if router is not None
        else MessageRouter(
            redis,
            max_wake_hops=max_wake_hops,
            auto_wake_idle_reset_seconds=auto_wake_idle_reset_seconds,
            switchboard_adapter=resolved_adapter,
        )
    )
    resolved_member_service = (
        member_service
        if member_service is not None
        else ChannelMemberService(
            router=resolved_router,
            redis=redis,
            callback_allowed_hosts=callback_allowed_hosts,
        )
    )
    channel_sink = ChannelSwitchboardSink(
        member_service=resolved_member_service,
        redis=redis,
    )
    egress_gate = SwitchboardEgressGate(
        redis=redis,
        sinks={"channel": channel_sink},
        actor_callbacks=actor_callbacks,
        max_tracked_turns=max_tracked_turns,
        max_drafts_per_turn=max_drafts_per_turn,
        max_draft_bytes=max_draft_bytes,
    )
    return SwitchboardChannelStack(
        wake_hook=resolved_switchboard.wake_hook,
        switchboard=resolved_switchboard,
        channel_adapter=resolved_adapter,
        router=resolved_router,
        member_service=resolved_member_service,
        channel_sink=channel_sink,
        egress_gate=egress_gate,
    )


__all__ = [
    "ChannelSwitchboardAdapter",
    "ChannelSwitchboardSink",
    "SwitchboardChannelStack",
    "build_switchboard_channel_stack",
    "resolve_effective_wake_priority",
]
