"""Cold-contract N:1 Channel Message Router and anti-loop delivery engine.

Implements Design 03 §4–5 and LD-11 on top of ``voltagent.storage.repositories``:

- **Write-ahead transactional persistence**: ``MessageRouter.deliver`` operates
  strictly inside the caller's ``AsyncSession`` transaction (flush-only, never
  committing) and returns ``DeliveryResult`` carrying ``post_commit_events``.
  Callers commit PostgreSQL first and then invoke
  ``await router.publish_notifications(result)`` so uncommitted ghost events
  never leak over Redis Pub/Sub.
- **No stale ORM identity-map reads**: Pre-validation and candidate resolution
  use scalar column selects rather than loading unlocked ORM entities into the
  ``AsyncSession`` identity map prior to ``FOR UPDATE`` locks inside
  ``voltagent.storage.repositories``.
- **No self-echo & role isolation**: Targeted deliveries (``to_kind="thread"``
  or ``target_thread_id``) reach any active same-channel Thread (``member``,
  ``moderator``, or ``direct``) and reject ``archived`` targets with
  ``ConflictError(..., code="target_archived")``. Channel-wide deliveries
  (``to_kind="channel"``) verify ``to.id == channel_id``, consider only active
  ``member | moderator`` Threads, and apply ``mention_only`` / ``moderator`` /
  ``broadcast`` dispatch policies; ``direct`` Threads never wake on
  channel-wide traffic.
- **Anti-loop credit bucket (LD-11)**: Human ingress (``origin="user"``) resets
  the channel group's credit pool to ``auto_wake_credit_limit`` without
  deducting credits. Non-human wakes atomically deduct from each woken Thread's
  ``credit_pool_group_id``; on ``auto_wake_paused`` or ``auto_wake_exhausted``,
  the primary message stays persisted while wake delivery is skipped and a
  durable ``message_kind="system"`` notice is recorded.
- **Delivery ``when`` semantics**: ``when="now"`` nudges ``steer`` and
  ``when="interrupt"`` nudges ``interrupt`` on ``thread_control_key(tid)``
  (plus ``WAKE_CHANNEL``) without synthesizing ``ControlSignal(kind="cancel")``,
  which has turn-abort semantics rather than in-turn interrupt-and-merge.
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

from voltagent.storage import repositories
from voltagent.storage.errors import ConflictError, NotFoundError
from voltagent.storage.models import (
    Channel,
    ChannelMessage,
    DeliveryWhen,
    InboxDelivery,
    MessageKind,
    MessageOrigin,
    Thread,
    ThreadEvent,
)
from voltagent.storage.redis import (
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    thread_control_key,
)

logger = logging.getLogger(__name__)

# Matches @token or @thread:id outside email-like word boundaries.
_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9_])@((?:thread:)?[A-Za-z0-9_.-]+)")
_TRAILING_PUNCTUATION = ".,:;!?)]\"'"
_ELIGIBLE_CHANNEL_WIDE_ROLES: frozenset[str] = frozenset({"member", "moderator"})
_LOW_BUDGET_HINT_THRESHOLD = 2
_CONTROL_NUDGE_BY_WHEN: Mapping[str, str] = {"now": "steer", "interrupt": "interrupt"}


@dataclass(frozen=True)
class ActorRef:
    """Actor-neutral sender or recipient identifier in a ``MessageEnvelope``."""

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
    to_actor: ActorRef | None = None
    content: MessageContent = field(default_factory=MessageContent)
    message_kind: MessageKind = "chat"
    origin: MessageOrigin = "user"
    when: DeliveryWhen = "now"
    idempotency_key: str | None = None
    input_id: str | None = None
    causation_id: str | None = None
    correlation_id: str | None = None
    target_message_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    mentions: Sequence[str] = ()
    target_thread_id: str | None = None
    expected_thread_fencing: tuple[str, int] | None = None
    mirror_source_channel_id: str | None = None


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
    mirror_message: ChannelMessage | None = None
    deliveries: tuple[InboxDelivery, ...] = ()
    woken_thread_ids: tuple[str, ...] = ()
    system_notices: tuple[ChannelMessage, ...] = ()
    budget_hints: dict[str, int] = field(default_factory=dict)
    post_commit_events: tuple[PostCommitNotification, ...] = ()


@dataclass(frozen=True)
class _ThreadTarget:
    """Scalar Thread projection used for wake routing without polluting the ORM identity map."""

    thread_id: str
    resource_group_id: str
    profile_id: str | None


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
        "message_kind": msg.message_kind,
        "from": from_obj,
        "to": {"kind": msg.to_kind, "id": msg.to_id},
        "origin": msg.origin,
        "causation_id": msg.causation_id,
        "correlation_id": msg.correlation_id,
        "target_message_id": msg.target_message_id,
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


def _build_channel_live_frame(msg: ChannelMessage) -> PostCommitNotification:
    serialized = serialize_channel_message(msg)
    frame: dict[str, Any] = {
        "type": "live_event",
        "channel_id": msg.channel_id,
        "seq": msg.seq,
        "message_kind": msg.message_kind,
        "event": serialized,
    }
    turn_id = msg.metadata_json.get("turn_id")
    if turn_id is not None:
        frame["turn_id"] = turn_id
    return PostCommitNotification(topic=channel_stream_key(msg.channel_id), payload=frame)


def _normalize_mention_token(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").rstrip(_TRAILING_PUNCTUATION)
    if cleaned.startswith("thread:"):
        cleaned = cleaned.removeprefix("thread:")
    return cleaned


def _extract_mentions(
    *,
    explicit_mentions: Sequence[str],
    body_text: str,
    eligible_threads: Mapping[str, _ThreadTarget | Thread],
    self_thread_id: str | None,
) -> list[str]:
    """Resolve explicit and inline ``@<token>`` mentions to active eligible Thread IDs.

    Matches either an exact ``thread_id`` (with or without ``thread:`` prefix)
    or a ``profile_id`` that is strictly unique among active eligible Threads
    on the Channel. Preserves first-seen order and filters out self-echo.
    """
    profile_counts: dict[str, int] = {}
    profile_to_tid: dict[str, str] = {}
    for tid, thread in eligible_threads.items():
        if thread.profile_id:
            profile_counts[thread.profile_id] = profile_counts.get(thread.profile_id, 0) + 1
            profile_to_tid[thread.profile_id] = tid
    unique_profiles = {
        pid: tid for pid, tid in profile_to_tid.items() if profile_counts.get(pid) == 1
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
        matched_tid: str | None = None
        if token in eligible_threads:
            matched_tid = token
        elif token in unique_profiles:
            matched_tid = unique_profiles[token]
        if matched_tid is None or matched_tid == self_thread_id or matched_tid in seen:
            continue
        seen.add(matched_tid)
        resolved.append(matched_tid)
    return resolved


class MessageRouter:
    """Scoped N:1 Channel bus router enforcing cold-contract delivery and anti-loop rules.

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
        """Persist a message, resolve wake targets, enforce credits, and enqueue deliveries.

        Operates strictly inside ``session`` (flush-only, never committing).
        Callers must commit ``session`` before invoking
        ``await router.publish_notifications(result)``.

        Raises:
            NotFoundError: Target Channel or explicit target Thread does not exist.
            TombstonedError: Target Channel or mirror source scope is tombstoned.
            ForbiddenError: Cross-namespace mirroring violation.
            FencingError: ``expected_thread_fencing`` token no longer matches.
            ConflictError: Target Channel is archived (``channel_retired``),
                targeted Thread is archived (``target_archived``), targeted
                Thread does not belong to ``channel_id`` or channel-wide
                ``to.id != channel_id`` (``invalid_state``), or
                ``idempotency_key`` conflicts across Channels (``duplicate``).
        """
        to_actor, targeted_thread_id = self._resolve_recipient(payload)

        # Pre-validate targeted Thread using scalar selects (never loading ORM
        # entities before repositories acquire FOR UPDATE locks) so an invalid
        # or archived target fails before allocating a channel seq. Skip on
        # idempotency replay so retries after archiving still return the record.
        is_replay = False
        if payload.idempotency_key is not None:
            existing_idemp = (
                await session.execute(
                    select(col(ChannelMessage.channel_id)).where(
                        col(ChannelMessage.idempotency_key) == payload.idempotency_key
                    )
                )
            ).scalar_one_or_none()
            is_replay = existing_idemp == payload.channel_id

        preloaded_target: _ThreadTarget | None = None
        if targeted_thread_id is not None and not is_replay:
            ch_row = (
                await session.execute(
                    select(
                        col(Channel.namespace),
                        col(Channel.resource_group_id),
                        col(Channel.status),
                    ).where(col(Channel.channel_id) == payload.channel_id)
                )
            ).one_or_none()
            if ch_row is None:
                raise NotFoundError(
                    f"Channel '{payload.channel_id}' not found",
                    details={"channel_id": payload.channel_id},
                )
            ch_namespace, ch_rg_id, ch_status = ch_row
            await repositories.assert_not_tombstoned(
                session,
                namespace=ch_namespace,
                resource_group_id=ch_rg_id,
            )
            if ch_status != "active":
                raise ConflictError(
                    f"Channel '{payload.channel_id}' is archived",
                    code="channel_retired",
                    details={"channel_id": payload.channel_id},
                )
            preloaded_target = await self._validate_targeted_thread(
                session,
                channel_id=payload.channel_id,
                target_thread_id=targeted_thread_id,
            )

        append_res = await repositories.append_channel_message(
            session,
            channel_id=payload.channel_id,
            message_kind=payload.message_kind,
            from_kind=payload.from_actor.kind,
            from_id=payload.from_actor.id,
            from_display_name=payload.from_actor.display_name,
            to_kind=to_actor.kind,
            to_id=to_actor.id,
            body_text=payload.content.text,
            origin=payload.origin,
            idempotency_key=payload.idempotency_key,
            causation_id=payload.causation_id,
            correlation_id=payload.correlation_id,
            target_message_id=payload.target_message_id,
            attachments_json=payload.content.attachments,
            metadata_json=payload.metadata,
            expected_thread_fencing=payload.expected_thread_fencing,
            mirror_source_channel_id=payload.mirror_source_channel_id,
            now=now,
        )

        if not append_res.created:
            return DeliveryResult(
                message=append_res.message,
                created=False,
                mirror_message=append_res.mirror_message,
            )

        primary = append_res.message
        mirror = append_res.mirror_message
        notifications: list[PostCommitNotification] = [_build_channel_live_frame(primary)]
        if mirror is not None:
            notifications.append(_build_channel_live_frame(mirror))

        channel_meta = (
            await session.execute(
                select(
                    col(Channel.resource_group_id),
                    col(Channel.dispatch_policy),
                    col(Channel.default_responder),
                ).where(col(Channel.channel_id) == payload.channel_id)
            )
        ).one_or_none()
        if channel_meta is None:  # pragma: no cover - locked and verified above
            raise NotFoundError(
                f"Channel '{payload.channel_id}' not found",
                details={"channel_id": payload.channel_id},
            )
        channel_rg_id, dispatch_policy, default_responder = channel_meta

        self_thread_id = payload.from_actor.id if payload.from_actor.kind == "thread" else None
        candidate_threads = await self._resolve_wake_candidates(
            session,
            channel_id=payload.channel_id,
            dispatch_policy=dispatch_policy,
            default_responder=default_responder,
            payload=payload,
            to_actor=to_actor,
            targeted_thread_id=targeted_thread_id,
            preloaded_target=preloaded_target,
            self_thread_id=self_thread_id,
        )

        # Human ingress resets the channel group's auto-wake credit pool (LD-11).
        if payload.origin == "user":
            await repositories.reset_auto_wake_credits(session, channel_rg_id, now=now)

        deliveries: list[InboxDelivery] = []
        woken_thread_ids: list[str] = []
        system_notices: list[ChannelMessage] = []
        budget_hints: dict[str, int] = {}

        for target_thread in candidate_threads:
            tid = target_thread.thread_id
            if payload.origin != "user":
                credit_res = await repositories.decrement_auto_wake_credit(
                    session, target_thread.resource_group_id, now=now
                )
                if not credit_res.allowed:
                    reason = credit_res.reason or "auto_wake_exhausted"
                    notice_res = await repositories.append_channel_message(
                        session,
                        channel_id=payload.channel_id,
                        message_kind="system",
                        from_kind="system",
                        from_id="router",
                        to_kind="channel",
                        to_id=payload.channel_id,
                        origin="automation",
                        causation_id=primary.message_id,
                        correlation_id=payload.correlation_id,
                        body_text=f"Auto-wake blocked for thread '{tid}': {reason}",
                        metadata_json={
                            "event": reason,
                            "target_thread_id": tid,
                            "remaining_credits": credit_res.remaining_credits,
                            "causation_message_id": primary.message_id,
                        },
                        now=now,
                    )
                    system_notices.append(notice_res.message)
                    notifications.append(_build_channel_live_frame(notice_res.message))
                    continue

                if (
                    credit_res.remaining_credits is not None
                    and credit_res.remaining_credits <= _LOW_BUDGET_HINT_THRESHOLD
                ):
                    budget_hints[tid] = credit_res.remaining_credits

            delivery = await repositories.enqueue_inbox_delivery(
                session,
                target_thread_id=tid,
                channel_message_id=primary.message_id,
                delivery_kind="message",
                input_id=payload.input_id,
                when=payload.when,
                now=now,
            )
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
            # In-turn "now"/"interrupt" delivery nudges thread_control_key without
            # synthesizing ControlSignal(kind="cancel"), which aborts the turn.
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
            mirror_message=mirror,
            deliveries=tuple(deliveries),
            woken_thread_ids=tuple(woken_thread_ids),
            system_notices=tuple(system_notices),
            budget_hints=budget_hints,
            post_commit_events=tuple(notifications),
        )

    async def publish_notifications(self, result: DeliveryResult) -> None:
        """Publish all queued post-commit Redis notifications best-effort.

        Must be invoked ONLY after the caller has committed PostgreSQL. Redis
        failures are logged and never raised so committed state is unaffected.
        """
        await publish_notifications_best_effort(self._redis, result.post_commit_events)

    def _resolve_recipient(self, payload: DeliverInput) -> tuple[ActorRef, str | None]:
        """Resolve canonical ``to_actor`` and optional targeted ``thread_id``."""
        if payload.to_actor is not None:
            to_actor = payload.to_actor
            if to_actor.kind == "channel" and to_actor.id != payload.channel_id:
                raise ConflictError(
                    f"Recipient channel '{to_actor.id}' does not match "
                    f"target channel '{payload.channel_id}'",
                    code="invalid_state",
                    details={"channel_id": payload.channel_id, "to_id": to_actor.id},
                )
            if to_actor.kind == "thread":
                if payload.target_thread_id is not None and payload.target_thread_id != to_actor.id:
                    raise ConflictError(
                        "target_thread_id conflicts with to.id",
                        code="invalid_state",
                        details={
                            "to_id": to_actor.id,
                            "target_thread_id": payload.target_thread_id,
                        },
                    )
                return to_actor, to_actor.id
            if payload.target_thread_id is not None:
                return to_actor, payload.target_thread_id
            return to_actor, None

        if payload.target_thread_id is not None:
            return ActorRef(kind="thread", id=payload.target_thread_id), payload.target_thread_id
        return ActorRef(kind="channel", id=payload.channel_id), None

    async def _validate_targeted_thread(
        self,
        session: AsyncSession,
        *,
        channel_id: str,
        target_thread_id: str,
    ) -> _ThreadTarget:
        row = (
            await session.execute(
                select(
                    col(Thread.resource_group_id),
                    col(Thread.channel_id),
                    col(Thread.profile_id),
                    col(Thread.status),
                ).where(col(Thread.thread_id) == target_thread_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError(
                f"Thread '{target_thread_id}' not found",
                details={"thread_id": target_thread_id},
            )
        rg_id, thread_channel_id, profile_id, status = row
        if thread_channel_id != channel_id:
            raise ConflictError(
                f"Thread '{target_thread_id}' belongs to Channel '{thread_channel_id}', "
                f"not '{channel_id}'",
                code="invalid_state",
                details={
                    "thread_id": target_thread_id,
                    "channel_id": channel_id,
                    "thread_channel_id": thread_channel_id,
                },
            )
        if status == "archived":
            raise ConflictError(
                f"Thread '{target_thread_id}' is archived",
                code="target_archived",
                details={"thread_id": target_thread_id},
            )
        return _ThreadTarget(
            thread_id=target_thread_id, resource_group_id=rg_id, profile_id=profile_id
        )

    async def _resolve_wake_candidates(
        self,
        session: AsyncSession,
        *,
        channel_id: str,
        dispatch_policy: str,
        default_responder: str | None,
        payload: DeliverInput,
        to_actor: ActorRef,
        targeted_thread_id: str | None,
        preloaded_target: _ThreadTarget | None,
        self_thread_id: str | None,
    ) -> list[_ThreadTarget]:
        """Compute the ordered list of active Threads to wake for this delivery."""
        if targeted_thread_id is not None:
            target = preloaded_target or await self._validate_targeted_thread(
                session,
                channel_id=channel_id,
                target_thread_id=targeted_thread_id,
            )
            if target.thread_id == self_thread_id:
                return []
            return [target]

        if to_actor.kind != "channel":
            return []

        members = await repositories.list_channel_members(session, channel_id)
        eligible_roles_by_tid: dict[str, str] = {
            m.actor_id: m.role
            for m in members
            if m.actor_kind == "thread" and m.role in _ELIGIBLE_CHANNEL_WIDE_ROLES
        }
        if not eligible_roles_by_tid:
            return []

        # Use scalar columns so Thread ORM instances are not cached before
        # enqueue_inbox_delivery acquires FOR UPDATE locks.
        thread_rows = (
            await session.execute(
                select(
                    col(Thread.thread_id),
                    col(Thread.resource_group_id),
                    col(Thread.profile_id),
                ).where(
                    col(Thread.thread_id).in_(list(eligible_roles_by_tid.keys())),
                    col(Thread.channel_id) == channel_id,
                    col(Thread.status) != "archived",
                )
            )
        ).all()
        threads_by_id: dict[str, _ThreadTarget] = {
            tid: _ThreadTarget(thread_id=tid, resource_group_id=rg_id, profile_id=pid)
            for tid, rg_id, pid in thread_rows
        }
        # Preserve member registration order deterministically.
        ordered_eligible: dict[str, _ThreadTarget] = {
            m.actor_id: threads_by_id[m.actor_id]
            for m in members
            if m.actor_kind == "thread" and m.actor_id in threads_by_id
        }
        if not ordered_eligible:
            return []

        mentioned_tids = _extract_mentions(
            explicit_mentions=payload.mentions,
            body_text=payload.content.text,
            eligible_threads=ordered_eligible,
            self_thread_id=self_thread_id,
        )

        if dispatch_policy == "mention_only":
            if mentioned_tids:
                return [ordered_eligible[tid] for tid in mentioned_tids]
            if (
                payload.origin == "user"
                and default_responder is not None
                and default_responder in ordered_eligible
                and default_responder != self_thread_id
            ):
                return [ordered_eligible[default_responder]]
            return []

        if dispatch_policy == "moderator":
            sender_is_moderator = (
                self_thread_id is not None
                and eligible_roles_by_tid.get(self_thread_id) == "moderator"
            )
            if sender_is_moderator and mentioned_tids:
                return [ordered_eligible[tid] for tid in mentioned_tids]
            return [
                thread
                for tid, thread in ordered_eligible.items()
                if eligible_roles_by_tid.get(tid) == "moderator" and tid != self_thread_id
            ]

        if dispatch_policy == "broadcast":
            return [thread for tid, thread in ordered_eligible.items() if tid != self_thread_id]

        return []


__all__ = [
    "ActorRef",
    "DeliverInput",
    "DeliveryResult",
    "MessageContent",
    "MessageRouter",
    "PostCommitNotification",
    "publish_notifications_best_effort",
    "serialize_channel_message",
    "serialize_thread_event",
]
