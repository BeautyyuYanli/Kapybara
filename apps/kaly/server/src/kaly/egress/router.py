"""Orthogonal M:N homogeneous Channel Message Router and anti-loop delivery engine.

Implements Design 03 §4–5 and LD-11 on top of ``kaly.storage.repositories``:

- **Write-ahead transactional persistence**: ``MessageRouter.deliver`` operates
  strictly inside the caller's ``AsyncSession`` transaction (flush-only, never
  committing) and returns ``DeliveryResult`` carrying ``post_commit_events``.
  Callers commit PostgreSQL first and then invoke
  ``await router.publish_notifications(result)`` so uncommitted ghost events
  never leak over Redis Pub/Sub.
- **Uniform write gate (zero exceptions)**: Every sender (``user``, ``thread``,
  ``external_actor``, etc.) must hold an active ``role IN ('member', 'moderator')``
  membership in ``kaly_channel_members`` for ``channel_id``; otherwise
  ``ForbiddenError(code="channel_write_forbidden")`` is raised before allocating
  a channel sequence number.
- **All-member ``@mention`` resolution**: Explicit ``payload.mentions`` and inline
  ``@<token>`` tokens in ``body_text`` are resolved against active
  ``kaly_channel_members`` (matching exact ``ActorRef.compact()`` or uniquely
  matching bare ``actor_id``; never ``Thread.profile_id``) and persisted in
  ``kaly_channel_messages.mentions``.
- **``auto_wake`` routing & canonical ascending locks**: Eligible wake candidates
  are active (non-archived) ``thread`` members with ``role IN ('member', 'moderator')``,
  ``auto_wake=True``, and ``actor_id != from_id``. Sender fencing (if supplied)
  and all woken Threads are locked in strictly ascending ``thread_id`` order
  after the ``Channel`` lock to eliminate AB-BA deadlocks.
- **Anti-loop credit bucket (LD-11)**: Human ingress (``origin="user"``) resets
  all distinct ``credit_pool_group_id``s (the Channel's group and woken Threads'
  groups) in ascending order without deducting credits. Non-human wakes
  atomically deduct from each woken Thread's ``credit_pool_group_id`` in
  ascending pool order; on ``auto_wake_paused`` or ``auto_wake_exhausted``,
  the primary message stays persisted while wake delivery is skipped and
  recorded in ``DeliveryResult.blocked_threads`` (never injecting synthetic
  system messages into the Channel).
- **Delivery ``when`` semantics**: ``when="now"`` nudges ``steer`` and
  ``when="interrupt"`` nudges ``interrupt`` on ``thread_control_key(tid)``
  (plus ``WAKE_CHANNEL``) without synthesizing ``ControlSignal(kind="cancel")``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import FencingError, ForbiddenError, NotFoundError
from kaly.storage.models import (
    ChannelMember,
    ChannelMessage,
    DeliveryWhen,
    InboxDelivery,
    MessageOrigin,
    ResourceGroup,
    Thread,
    ThreadEvent,
)
from kaly.storage.redis import (
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)

logger = logging.getLogger(__name__)

# Matches @actor_id or @kind:actor_id outside email-like word boundaries.
_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9_])@((?:[A-Za-z0-9_-]+:)?[A-Za-z0-9_.-]+)")
_TRAILING_PUNCTUATION = ".,:;!?)]\"'"
_WRITABLE_ROLES: frozenset[str] = frozenset({"member", "moderator"})
_LOW_BUDGET_HINT_THRESHOLD = 2
_CONTROL_NUDGE_BY_WHEN: Mapping[str, str] = {"now": "steer", "interrupt": "interrupt"}


@dataclass(frozen=True)
class ActorRef:
    """Actor-neutral sender identifier in a ``MessageEnvelope``."""

    kind: str
    id: str
    display_name: str | None = None

    def compact(self) -> str:
        """Return canonical ``kind:id`` string representation."""
        return f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class MessageContent:
    """Structured message payload containing clean body text and managed attachments."""

    text: str = ""
    attachments: Sequence[Mapping[str, Any]] = ()

    def __post_init__(self) -> None:
        normalized = tuple(dict(item) for item in self.attachments)
        object.__setattr__(self, "attachments", normalized)


@dataclass(frozen=True)
class DeliverInput:
    """Validated input envelope for ``MessageRouter.deliver``."""

    channel_id: str
    from_actor: ActorRef
    content: MessageContent = field(default_factory=MessageContent)
    origin: MessageOrigin = "user"
    when: DeliveryWhen = "now"
    idempotency_key: str | None = None
    input_id: str | None = None
    causation_id: str | None = None
    correlation_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    mentions: Sequence[str] = ()
    expected_thread_fencing: tuple[str, int] | None = None


@dataclass(frozen=True)
class BlockedThreadInfo:
    """Record of an eligible wake target skipped due to anti-loop pause or credit exhaustion."""

    thread_id: str
    reason: str
    remaining_credits: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the canonical API v3 / ``auto_wake_blocked`` dictionary."""
        return {
            "thread_id": self.thread_id,
            "reason": self.reason,
            "remaining_credits": self.remaining_credits,
        }


@dataclass(frozen=True)
class PostCommitNotification:
    """Single Redis Pub/Sub notification queued for publication strictly after PG commit."""

    topic: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class DeliveryResult:
    """Transactional output of ``MessageRouter.deliver`` plus post-commit fan-out payloads."""

    message: ChannelMessage
    created: bool
    deliveries: tuple[InboxDelivery, ...] = ()
    woken_thread_ids: tuple[str, ...] = ()
    blocked_threads: tuple[BlockedThreadInfo, ...] = ()
    budget_hints: dict[str, int] = field(default_factory=dict)
    post_commit_events: tuple[PostCommitNotification, ...] = ()


def serialize_channel_message(msg: ChannelMessage) -> dict[str, Any]:
    """Serialize a persisted ``ChannelMessage`` into the canonical API v3 ``MessageEnvelope``."""
    from_obj: dict[str, Any] = {"kind": msg.from_kind, "id": msg.from_id}
    if msg.from_display_name is not None:
        from_obj["display_name"] = msg.from_display_name

    metadata = dict(msg.metadata_json)
    payload: dict[str, Any] = {
        "message_id": msg.message_id,
        "channel_id": msg.channel_id,
        "seq": msg.seq,
        "idempotency_key": msg.idempotency_key,
        "from": from_obj,
        "origin": msg.origin,
        "causation_id": msg.causation_id,
        "correlation_id": msg.correlation_id,
        "mentions": list(msg.mentions),
        "content": {
            "text": msg.body_text,
            "attachments": [dict(a) for a in msg.attachments_json],
        },
        "metadata": metadata,
        "created_at": msg.created_at.isoformat(),
    }
    if "turn_id" in metadata and metadata["turn_id"] is not None:
        payload["turn_id"] = metadata["turn_id"]
    return payload


def serialize_thread_event(event: ThreadEvent) -> dict[str, Any]:
    """Serialize a persisted ``ThreadEvent`` for HTTP pagination and WebSocket streaming."""
    return {
        "event_id": event.event_id,
        "thread_id": event.thread_id,
        "seq": event.seq,
        "turn_id": event.turn_id,
        "causation_message_id": event.causation_message_id,
        "event_type": event.event_type,
        "payload": dict(event.payload_json),
        "created_at": event.created_at.isoformat(),
    }


async def publish_notifications_best_effort(
    redis: RedisClient | None,
    notifications: Sequence[PostCommitNotification],
) -> None:
    """Publish queued post-commit Redis notifications best-effort, logging any failures."""
    if redis is None or not notifications:
        return
    for note in notifications:
        try:
            await redis.publish_json(note.topic, note.payload)
        except Exception:
            logger.warning(
                "Failed to publish post-commit notification to Redis topic %s",
                note.topic,
                exc_info=True,
            )


def build_thread_event_notifications(
    event: ThreadEvent,
    *,
    channel_id: str | None = None,
    causation_message_id: str | None = None,
    turn_id: str | None = None,
) -> list[PostCommitNotification]:
    """Build post-commit Redis notifications for a persisted ``ThreadEvent``.

    Always emits ``live_event`` to ``thread_events_key(event.thread_id)``. When
    ``channel_id`` is provided and ``event.event_type`` is not a private
    ``transcript_*`` event, also fans out ``execution_step`` to
    ``channel_stream_key(channel_id)``.
    """
    effective_turn_id = turn_id if turn_id is not None else event.turn_id
    effective_causation = (
        causation_message_id
        if causation_message_id is not None
        else event.causation_message_id
    )
    serialized = serialize_thread_event(event)
    notes: list[PostCommitNotification] = [
        PostCommitNotification(
            topic=thread_events_key(event.thread_id),
            payload={
                "type": "live_event",
                "thread_id": event.thread_id,
                "seq": event.seq,
                "turn_id": effective_turn_id,
                "event": serialized,
            },
        )
    ]
    if channel_id is not None and not event.event_type.startswith("transcript_"):
        notes.append(
            PostCommitNotification(
                topic=channel_stream_key(channel_id),
                payload={
                    "type": "execution_step",
                    "channel_id": channel_id,
                    "thread_id": event.thread_id,
                    "thread_seq": event.seq,
                    "turn_id": effective_turn_id,
                    "causation_message_id": effective_causation,
                    "event": serialized,
                },
            )
        )
    return notes


def _build_channel_live_frame(msg: ChannelMessage) -> PostCommitNotification:
    serialized = serialize_channel_message(msg)
    frame: dict[str, Any] = {
        "type": "live_event",
        "channel_id": msg.channel_id,
        "seq": msg.seq,
        "event": serialized,
    }
    turn_id = msg.metadata_json.get("turn_id")
    if turn_id is not None:
        frame["turn_id"] = turn_id
    return PostCommitNotification(topic=channel_stream_key(msg.channel_id), payload=frame)


def _normalize_mention_token(raw: str) -> str:
    return raw.strip().lstrip("@").rstrip(_TRAILING_PUNCTUATION)


def _resolve_mentions_against_members(
    *,
    explicit_mentions: Sequence[str],
    body_text: str,
    active_members: Sequence[ChannelMember],
) -> list[str]:
    """Resolve explicit and inline ``@<token>`` mentions against active ``kaly_channel_members``.

    Matches exact ``ActorRef.compact()`` (e.g. ``thread:t_1``, ``user:chat_user``,
    ``external_actor:host``) or a bare ``actor_id`` when uniquely matching a
    single active member on the Channel. Never resolves against ``Thread.profile_id``.
    """
    exact_map: dict[str, str] = {}
    bare_counts: dict[str, int] = {}
    bare_to_compact: dict[str, str] = {}
    for member in active_members:
        compact = f"{member.actor_kind}:{member.actor_id}"
        exact_map[compact] = compact
        bare_counts[member.actor_id] = bare_counts.get(member.actor_id, 0) + 1
        bare_to_compact[member.actor_id] = compact
    unique_bare = {
        actor_id: compact
        for actor_id, compact in bare_to_compact.items()
        if bare_counts.get(actor_id) == 1
    }

    raw_tokens: list[str] = list(explicit_mentions)
    for match in _MENTION_PATTERN.finditer(body_text):
        raw_tokens.append(match.group(1))

    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_tokens:
        token = _normalize_mention_token(raw)
        if not token:
            continue
        matched = exact_map.get(token) or unique_bare.get(token)
        if matched is None or matched in seen:
            continue
        seen.add(matched)
        resolved.append(matched)
    return resolved


class MessageRouter:
    """Homogeneous M:N Channel bus router enforcing uniform write gating and anti-loop rules.

    ``MessageRouter`` holds only an optional ``RedisClient`` for post-commit
    Pub/Sub fan-out and is completely stateless across requests.
    """

    def __init__(self, redis: RedisClient | None = None) -> None:
        self._redis = redis

    @property
    def redis(self) -> RedisClient | None:
        """Optional ``RedisClient`` used for post-commit Pub/Sub fan-out."""
        return self._redis

    async def deliver(
        self,
        session: AsyncSession,
        payload: DeliverInput,
        *,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Persist a homogeneous Channel message, resolve wakes, enforce credits, and enqueue.

        Operates strictly inside ``session`` (flush-only, never committing).
        Callers must commit ``session`` before invoking
        ``await router.publish_notifications(result)``.

        Raises:
            NotFoundError: Target Channel (or fenced sender Thread) does not exist.
            TombstonedError: Target Channel or woken Thread scope is tombstoned.
            ForbiddenError: Sender is not a writable (``member | moderator``)
                member of ``channel_id`` (``channel_write_forbidden``).
            FencingError: ``expected_thread_fencing`` token no longer matches.
            ConflictError: Target Channel is archived (``channel_retired``) or
                ``idempotency_key`` conflicts across Channels (``duplicate``).
        """
        channel, existing = await repositories.prepare_channel_for_message_append(
            session,
            channel_id=payload.channel_id,
            idempotency_key=payload.idempotency_key,
        )
        if existing is not None:
            return DeliveryResult(message=existing, created=False)

        # 1 query on kaly_channel_members + 1 batch scalar query on member Thread statuses.
        members = await repositories.list_channel_members(session, payload.channel_id)
        member_thread_ids = [m.actor_id for m in members if m.actor_kind == "thread"]
        thread_status_by_id: dict[str, str] = {}
        if member_thread_ids:
            thread_rows = (
                await session.execute(
                    select(
                        col(Thread.thread_id),
                        col(Thread.status),
                    ).where(col(Thread.thread_id).in_(member_thread_ids))
                )
            ).all()
            thread_status_by_id = {tid: status for tid, status in thread_rows}

        # Single in-memory pass:
        # 1. Uniform write gate (zero exceptions)
        # 2. Active member list for @mention resolution
        # 3. Eligible auto_wake candidate Threads
        sender_writable = False
        active_members: list[ChannelMember] = []
        eligible_wake_order: list[str] = []
        eligible_roles_by_tid: dict[str, str] = {}
        self_thread_id = payload.from_actor.id if payload.from_actor.kind == "thread" else None

        for member in members:
            if member.actor_kind == "thread":
                status = thread_status_by_id.get(member.actor_id)
                if status is None or status == "archived":
                    continue
            active_members.append(member)
            if (
                member.actor_kind == payload.from_actor.kind
                and member.actor_id == payload.from_actor.id
                and member.role in _WRITABLE_ROLES
            ):
                sender_writable = True
            if (
                member.actor_kind == "thread"
                and member.role in _WRITABLE_ROLES
                and member.auto_wake
                and member.actor_id != self_thread_id
            ):
                eligible_wake_order.append(member.actor_id)
                eligible_roles_by_tid[member.actor_id] = member.role

        if not sender_writable:
            raise ForbiddenError(
                f"Actor '{payload.from_actor.compact()}' is not a writable member of "
                f"Channel '{payload.channel_id}'",
                code="channel_write_forbidden",
                details={
                    "channel_id": payload.channel_id,
                    "actor_kind": payload.from_actor.kind,
                    "actor_id": payload.from_actor.id,
                },
            )

        resolved_mentions = _resolve_mentions_against_members(
            explicit_mentions=payload.mentions,
            body_text=payload.content.text,
            active_members=active_members,
        )

        # Compute routed wake candidates according to dispatch_policy.
        eligible_set = set(eligible_wake_order)
        mentioned_eligible_tids: list[str] = []
        for compact in resolved_mentions:
            if compact.startswith("thread:"):
                tid = compact.removeprefix("thread:")
                if tid in eligible_set and tid not in mentioned_eligible_tids:
                    mentioned_eligible_tids.append(tid)

        routed_woken_tids: list[str] = []
        if channel.dispatch_policy == "mention_only":
            if mentioned_eligible_tids:
                routed_woken_tids = list(mentioned_eligible_tids)
            elif (
                payload.origin == "user"
                and channel.default_responder is not None
                and channel.default_responder in eligible_set
            ):
                routed_woken_tids = [channel.default_responder]
        elif channel.dispatch_policy == "moderator":
            moderator_tids = [
                tid
                for tid in eligible_wake_order
                if eligible_roles_by_tid.get(tid) == "moderator"
            ]
            mentioned_member_tids = [
                tid
                for tid in mentioned_eligible_tids
                if eligible_roles_by_tid.get(tid) == "member"
            ]
            routed_woken_tids = list(dict.fromkeys([*moderator_tids, *mentioned_member_tids]))
        elif channel.dispatch_policy == "broadcast":
            routed_woken_tids = list(eligible_wake_order)

        # Canonical ascending lock acquisition across sender (if fenced) and woken Threads.
        sender_fencing_tid = (
            payload.expected_thread_fencing[0]
            if payload.expected_thread_fencing is not None
            else None
        )
        lock_tid_set: set[str] = set(routed_woken_tids)
        if sender_fencing_tid is not None:
            lock_tid_set.add(sender_fencing_tid)
        thread_lock_ids = sorted(lock_tid_set)

        locked_threads: dict[str, Thread] = {}
        if thread_lock_ids:
            locked_rows = (
                await session.execute(
                    select(Thread)
                    .where(col(Thread.thread_id).in_(thread_lock_ids))
                    .order_by(col(Thread.thread_id).asc())
                    .with_for_update()
                )
            ).scalars().all()
            locked_threads = {t.thread_id: t for t in locked_rows}

        if payload.expected_thread_fencing is not None:
            fencing_tid, expected_token = payload.expected_thread_fencing
            sender_thread = locked_threads.get(fencing_tid)
            if sender_thread is None:
                raise NotFoundError(
                    f"Thread '{fencing_tid}' not found", details={"thread_id": fencing_tid}
                )
            if sender_thread.fencing_token != expected_token:
                raise FencingError(
                    f"Thread '{fencing_tid}' fencing token mismatch: "
                    f"expected {expected_token}, actual {sender_thread.fencing_token}",
                    details={
                        "thread_id": fencing_tid,
                        "expected_token": expected_token,
                        "actual_token": sender_thread.fencing_token,
                    },
                )

        # Filter out any woken Thread that transitioned to archived concurrently before locking.
        active_routed_tids = [
            tid
            for tid in routed_woken_tids
            if tid in locked_threads and locked_threads[tid].status != "archived"
        ]

        append_res = await repositories.insert_channel_message_locked(
            session,
            channel=channel,
            from_kind=payload.from_actor.kind,
            from_id=payload.from_actor.id,
            from_display_name=payload.from_actor.display_name,
            body_text=payload.content.text,
            origin=payload.origin,
            idempotency_key=payload.idempotency_key,
            causation_id=payload.causation_id,
            correlation_id=payload.correlation_id,
            mentions=resolved_mentions,
            attachments_json=payload.content.attachments,
            metadata_json=payload.metadata,
            now=now,
        )
        primary = append_res.message
        notifications: list[PostCommitNotification] = [_build_channel_live_frame(primary)]

        # Resolve credit_pool_group_id for all touched ResourceGroups to update in ascending order.
        touched_rg_ids = {channel.resource_group_id} | {
            locked_threads[tid].resource_group_id for tid in active_routed_tids
        }
        pool_by_rg: dict[str, str] = {}
        if touched_rg_ids:
            rg_pool_rows = (
                await session.execute(
                    select(
                        col(ResourceGroup.resource_group_id),
                        col(ResourceGroup.credit_pool_group_id),
                    ).where(col(ResourceGroup.resource_group_id).in_(sorted(touched_rg_ids)))
                )
            ).all()
            pool_by_rg = {rg_id: pool_id for rg_id, pool_id in rg_pool_rows}

        blocked_by_tid: dict[str, BlockedThreadInfo] = {}
        budget_hints: dict[str, int] = {}

        if payload.origin == "user":
            distinct_pools = sorted(
                {pool_by_rg.get(rg_id, rg_id) for rg_id in touched_rg_ids}
            )
            for pool_id in distinct_pools:
                await repositories.reset_auto_wake_credits(session, pool_id, now=now)
        else:
            # Decrement credits in ascending credit_pool_group_id order to prevent pool deadlocks.
            tids_by_pool = sorted(
                active_routed_tids,
                key=lambda tid: (
                    pool_by_rg.get(
                        locked_threads[tid].resource_group_id,
                        locked_threads[tid].resource_group_id,
                    ),
                    tid,
                ),
            )
            for tid in tids_by_pool:
                target_rg_id = locked_threads[tid].resource_group_id
                credit_res = await repositories.decrement_auto_wake_credit(
                    session, target_rg_id, now=now
                )
                if not credit_res.allowed:
                    blocked_by_tid[tid] = BlockedThreadInfo(
                        thread_id=tid,
                        reason=credit_res.reason or "auto_wake_exhausted",
                        remaining_credits=credit_res.remaining_credits,
                    )
                    continue
                if (
                    credit_res.remaining_credits is not None
                    and credit_res.remaining_credits <= _LOW_BUDGET_HINT_THRESHOLD
                ):
                    budget_hints[tid] = credit_res.remaining_credits

        deliveries: list[InboxDelivery] = []
        woken_thread_ids: list[str] = []
        blocked_threads: list[BlockedThreadInfo] = []
        checked_tombstone_rgs: set[str] = {channel.resource_group_id}

        for tid in active_routed_tids:
            if tid in blocked_by_tid:
                blocked_threads.append(blocked_by_tid[tid])
                continue
            target_thread = locked_threads[tid]
            need_tombstone_check = target_thread.resource_group_id not in checked_tombstone_rgs
            delivery = await repositories.enqueue_inbox_delivery_locked(
                session,
                thread=target_thread,
                channel_message_id=primary.message_id,
                input_id=payload.input_id,
                when=payload.when,
                check_tombstone=need_tombstone_check,
                now=now,
            )
            checked_tombstone_rgs.add(target_thread.resource_group_id)
            deliveries.append(delivery)
            woken_thread_ids.append(tid)

            notifications.append(
                PostCommitNotification(
                    topic=WAKE_CHANNEL,
                    payload={
                        "type": "wake",
                        "thread_id": tid,
                        "channel_id": payload.channel_id,
                        "message_id": primary.message_id,
                    },
                )
            )
            nudge_kind = _CONTROL_NUDGE_BY_WHEN.get(payload.when)
            if nudge_kind is not None:
                notifications.append(
                    PostCommitNotification(
                        topic=thread_control_key(tid),
                        payload={
                            "type": nudge_kind,
                            "thread_id": tid,
                            "channel_id": payload.channel_id,
                            "message_id": primary.message_id,
                            "delivery_id": delivery.delivery_id,
                        },
                    )
                )

        return DeliveryResult(
            message=primary,
            created=True,
            deliveries=tuple(deliveries),
            woken_thread_ids=tuple(woken_thread_ids),
            blocked_threads=tuple(blocked_threads),
            budget_hints=budget_hints,
            post_commit_events=tuple(notifications),
        )

    async def publish_notifications(self, result: DeliveryResult) -> None:
        """Publish all queued post-commit Redis notifications best-effort.

        Must be invoked ONLY after the caller has committed PostgreSQL. Redis
        failures are logged and never raised so committed state is unaffected.
        """
        await publish_notifications_best_effort(self._redis, result.post_commit_events)


__all__ = [
    "ActorRef",
    "BlockedThreadInfo",
    "DeliverInput",
    "DeliveryResult",
    "MessageContent",
    "MessageRouter",
    "PostCommitNotification",
    "build_thread_event_notifications",
    "publish_notifications_best_effort",
    "serialize_channel_message",
    "serialize_thread_event",
]
