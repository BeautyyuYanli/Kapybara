"""Three-stage homogeneous Channel Message Router, structured addressing, and fan-out engine.

Implements Design 03 §4–5, LD-5, LD-6, and LD-11 on top of ``kaly.storage.repositories``:

- **Write-ahead transactional persistence**: ``MessageRouter.deliver`` operates
  strictly inside the caller's ``AsyncSession`` transaction (flush-only, never
  committing) and returns ``DeliveryResult`` carrying ``post_commit_events``.
  Callers commit PostgreSQL first and then invoke
  ``await router.publish_notifications(result)`` so uncommitted ghost events
  never leak over Redis Pub/Sub.
- **Stage 1 — Write gate, structured addressing, and ``hop_count`` derivation**:
  Locks ``Channel`` first and verifies namespace isolation
  (``403 cross_namespace_forbidden`` when ``expected_namespace`` is supplied)
  and active writable membership in ``kaly_channel_members``
  (``403 channel_access_forbidden`` for non-members when ``expected_namespace``
  is supplied, ``403 channel_write_forbidden`` for ``observer`` roles or
  low-level non-member writes) before resolving ``idempotency_key`` collisions.
  ``to`` recipients are strictly validated canonical ``kind:id`` members of
  ``channel_id`` (``400 invalid_recipient``, zero free-text Markdown regex
  scanning), and ``reply_to`` must reference an existing message on the same
  ``channel_id`` (``400 invalid_reply_target``). ``hop_count`` is ``0`` for
  ``user`` senders and causally derived from ``reply_to``, ``min_hop_count``,
  and unacknowledged wake messages otherwise.
- **Stage 2 — Attention routing & anti-loop gate (``woken_members``)**:
  Evaluates ``targeted`` (default), ``moderator``, and ``broadcast`` policies
  against active writable ``auto_wake=True`` non-self members. Enforces the
  ``max_wake_hops`` chain cap and ``ResourceGroup`` credit pools (resetting
  pools unconditionally on ``user`` messages, recharging non-paused pools on
  quiet-channel ``hop_count == 0`` root events, and deducting 1 credit per
  non-``user`` candidate in ascending ``(pool_id, member)`` order otherwise).
- **Stage 3 — Message commit & zero-delay parallel fan-out**:
  Persists ``ChannelMessage(to_members, reply_to, stream_id, hop_count,
  woken_members)``, queues the Channel ``live_event`` Redis frame, delegates
  Switchboard-backed ``thread`` deliveries to ``ChannelSwitchboardAdapter``
  (enqueuing prioritized items + optional ``context_on_wake`` unread prefixes
  onto ``Switchboard v1``), and enqueues zero-delay ``MemberCallbackDelivery``
  rows + ``MEMBER_CALLBACK_WAKE_CHANNEL`` nudges for matching non-``thread``
  webhooks.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import (
    BadRequestError,
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
)
from kaly.storage.models import (
    WRITABLE_CHANNEL_ROLES,
    ChannelMember,
    ChannelMessage,
    MemberCallback,
    ResourceGroup,
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardPriority,
    Thread,
    ThreadEvent,
    serialize_thread_event,
)
from kaly.storage.redis import (
    MEMBER_CALLBACK_WAKE_CHANNEL,
    PostCommitNotification,
    RedisClient,
    channel_stream_key,
    publish_notifications_best_effort,
    thread_events_key,
)

if TYPE_CHECKING:
    from kaly.channel_switchboard import ChannelSwitchboardAdapter

logger = logging.getLogger(__name__)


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
    to: Sequence[str] = ()
    reply_to: str | None = None
    stream_id: str | None = None
    priority_hint: SwitchboardPriority | None = None
    idempotency_key: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    min_hop_count: int = 0
    expected_thread_fencing: tuple[str, int] | None = None
    expected_namespace: str | None = None


@dataclass(frozen=True)
class BlockedMemberInfo:
    """Record of an eligible wake target skipped due to hop cap, pause, or credit exhaustion."""

    member: str
    reason: str
    remaining_credits: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the canonical API v3 / ``auto_wake_blocked`` dictionary."""
        return {
            "member": self.member,
            "reason": self.reason,
            "remaining_credits": self.remaining_credits,
        }


@dataclass(frozen=True)
class DeliveryResult:
    """Transactional output of ``MessageRouter.deliver`` plus post-commit fan-out payloads."""

    message: ChannelMessage
    created: bool
    deliveries: tuple[SwitchboardInboxItem, ...] = ()
    woken_members: tuple[str, ...] = ()
    blocked_members: tuple[BlockedMemberInfo, ...] = ()
    post_commit_events: tuple[PostCommitNotification, ...] = ()


def serialize_send_message_response(result: DeliveryResult) -> dict[str, Any]:
    """Serialize a ``DeliveryResult`` into the Member Plane ``POST /messages`` response."""
    return {
        "message": serialize_channel_message(result.message),
        "message_id": result.message.message_id,
        "channel_id": result.message.channel_id,
        "seq": result.message.seq,
        "created": result.created,
        "woken_members": list(result.woken_members),
    }


def serialize_channel_message(msg: ChannelMessage) -> dict[str, Any]:
    """Serialize a ``ChannelMessage`` into the canonical Member-pure ``MessageEnvelope``."""
    from_obj: dict[str, Any] = {"kind": msg.from_kind, "id": msg.from_id}
    if msg.from_display_name is not None:
        from_obj["display_name"] = msg.from_display_name

    return {
        "message_id": msg.message_id,
        "channel_id": msg.channel_id,
        "seq": msg.seq,
        "idempotency_key": msg.idempotency_key,
        "from": from_obj,
        "to": list(msg.to_members),
        "reply_to": msg.reply_to,
        "stream_id": msg.stream_id,
        "hop_count": msg.hop_count,
        "woken_members": list(msg.woken_members),
        "content": {
            "text": msg.body_text,
            "attachments": [dict(a) for a in msg.attachments_json],
        },
        "metadata": dict(msg.metadata_json),
        "created_at": msg.created_at.isoformat(),
    }


_PRIVATE_EXECUTION_STEP_TYPES: frozenset[str] = frozenset(
    {"input_ingested", "reply_committed"}
)


def build_channel_execution_step_notification(
    *,
    channel_id: str,
    thread_id: str,
    thread_seq: int,
    event_dict: Mapping[str, Any],
    turn_id: str | None = None,
    causation_message_id: str | None = None,
) -> PostCommitNotification | None:
    """Build a Control-Plane ``execution_step`` Channel frame unless ``event_dict`` is private.

    Suppresses private Thread trajectory events (``input_ingested``,
    ``reply_committed``, and legacy ``transcript_*``) so they remain strictly on
    ``thread_events_key(thread_id)`` and never leak onto Channel streams.
    """
    event_type = str(event_dict.get("event_type") or "")
    if event_type in _PRIVATE_EXECUTION_STEP_TYPES or event_type.startswith("transcript_"):
        return None
    return PostCommitNotification(
        topic=channel_stream_key(channel_id),
        payload={
            "type": "execution_step",
            "channel_id": channel_id,
            "thread_id": thread_id,
            "thread_seq": thread_seq,
            "turn_id": turn_id,
            "causation_message_id": causation_message_id,
            "event": dict(event_dict),
        },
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
    ``input_ingested`` / ``reply_committed`` / ``transcript_*`` event, also fans
    out ``execution_step`` to ``channel_stream_key(channel_id)`` (consumed
    exclusively by Control Plane ``WS /v3/stream`` subscribers with
    ``include_execution_steps=True``).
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
    if channel_id is not None:
        step_note = build_channel_execution_step_notification(
            channel_id=channel_id,
            thread_id=event.thread_id,
            thread_seq=event.seq,
            event_dict=serialized,
            turn_id=effective_turn_id,
            causation_message_id=effective_causation,
        )
        if step_note is not None:
            notes.append(step_note)
    return notes


def _build_channel_live_frame(msg: ChannelMessage) -> PostCommitNotification:
    """Build the Member-pure ``live_event`` Redis frame for a committed ``ChannelMessage``."""
    return PostCommitNotification(
        topic=channel_stream_key(msg.channel_id),
        payload={
            "type": "live_event",
            "channel_id": msg.channel_id,
            "seq": msg.seq,
            "event": serialize_channel_message(msg),
        },
    )


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _validate_structured_recipients(
    *,
    channel_id: str,
    raw_recipients: Sequence[str],
    active_by_compact: Mapping[str, ChannelMember],
) -> list[str]:
    """Deduplicate and validate canonical ``kind:id`` recipients against active members."""
    validated: list[str] = []
    seen: set[str] = set()
    for raw in raw_recipients:
        cleaned = raw.strip()
        kind, sep, actor_id = cleaned.partition(":")
        if not sep or not kind or not actor_id or cleaned not in active_by_compact:
            raise BadRequestError(
                f"Recipient '{raw}' is not an active member of Channel '{channel_id}'",
                code="invalid_recipient",
                details={"channel_id": channel_id, "recipient": raw},
            )
        if cleaned not in seen:
            seen.add(cleaned)
            validated.append(cleaned)
    return validated


class MessageRouter:
    """Three-stage Channel bus router enforcing structured addressing and anti-loop rules.

    ``MessageRouter`` holds only an optional ``RedisClient`` for post-commit
    Pub/Sub fan-out and anti-loop tuning constants; it is completely stateless
    across requests.
    """

    def __init__(
        self,
        redis: RedisClient | None = None,
        *,
        max_wake_hops: int = 16,
        auto_wake_idle_reset_seconds: int = 300,
        switchboard_adapter: ChannelSwitchboardAdapter | None = None,
    ) -> None:
        self._redis = redis
        self._max_wake_hops = max(1, max_wake_hops)
        self._auto_wake_idle_reset_seconds = max(0, auto_wake_idle_reset_seconds)
        self._switchboard_adapter = switchboard_adapter

    def _get_switchboard_adapter(self) -> ChannelSwitchboardAdapter:
        if self._switchboard_adapter is None:
            from kaly.channel_switchboard import ChannelSwitchboardAdapter
            from kaly.switchboard.service import SwitchboardService

            self._switchboard_adapter = ChannelSwitchboardAdapter(
                SwitchboardService(redis=self._redis)
            )
        return self._switchboard_adapter

    @property
    def redis(self) -> RedisClient | None:
        """Optional ``RedisClient`` used for post-commit Pub/Sub fan-out."""
        return self._redis

    @property
    def max_wake_hops(self) -> int:
        """Maximum causal wake chain depth before subsequent auto-wakes are blocked."""
        return self._max_wake_hops

    @property
    def auto_wake_idle_reset_seconds(self) -> int:
        """Channel quiet window in seconds before a root event recharges non-paused pools."""
        return self._auto_wake_idle_reset_seconds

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
            ForbiddenError: Channel belongs to a different namespace than
                ``expected_namespace`` (``cross_namespace_forbidden``), sender
                is not a member of ``channel_id`` (``channel_access_forbidden``
                when ``expected_namespace`` is supplied, else
                ``channel_write_forbidden``), or sender lacks a writable
                ``member | moderator`` role (``channel_write_forbidden``).
            BadRequestError: ``to`` contains a non-member or non-canonical entry
                (``invalid_recipient``), or ``reply_to`` does not belong to
                ``channel_id`` (``invalid_reply_target``).
            FencingError: ``expected_thread_fencing`` token no longer matches.
            ConflictError: Target Channel is archived (``channel_retired``) or
                ``idempotency_key`` conflicts across Channels (``duplicate``).
        """
        effective_now = _ensure_utc(now) if now is not None else datetime.now(UTC)

        # Stage 1: Lock Channel, verify namespace/tombstones, then sender membership/write access
        # BEFORE resolving idempotency_key so unauthorized callers never probe cross-channel keys.
        channel, _ = await repositories.prepare_channel_for_message_append(
            session,
            channel_id=payload.channel_id,
            idempotency_key=None,
            expected_namespace=payload.expected_namespace,
            require_active=False,
        )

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

        sender_compact = payload.from_actor.compact()
        active_members: list[ChannelMember] = []
        active_by_compact: dict[str, ChannelMember] = {}
        eligible_wake_order: list[str] = []
        eligible_roles: dict[str, str] = {}

        for member in members:
            if member.actor_kind == "thread":
                status = thread_status_by_id.get(member.actor_id)
                if status is None or status == "archived":
                    continue
            compact = f"{member.actor_kind}:{member.actor_id}"
            active_members.append(member)
            active_by_compact[compact] = member
            if (
                member.role in WRITABLE_CHANNEL_ROLES
                and member.auto_wake
                and compact != sender_compact
            ):
                eligible_wake_order.append(compact)
                eligible_roles[compact] = member.role

        sender_member = active_by_compact.get(sender_compact)
        if sender_member is None:
            error_code = (
                "channel_access_forbidden"
                if payload.expected_namespace is not None
                else "channel_write_forbidden"
            )
            raise ForbiddenError(
                f"Actor '{sender_compact}' is not a member of Channel '{payload.channel_id}'",
                code=error_code,
                details={
                    "channel_id": payload.channel_id,
                    "actor_kind": payload.from_actor.kind,
                    "actor_id": payload.from_actor.id,
                },
            )
        if sender_member.role not in WRITABLE_CHANNEL_ROLES:
            raise ForbiddenError(
                f"Actor '{sender_compact}' does not have write access to "
                f"Channel '{payload.channel_id}'",
                code="channel_write_forbidden",
                details={
                    "channel_id": payload.channel_id,
                    "actor_kind": payload.from_actor.kind,
                    "actor_id": payload.from_actor.id,
                    "role": sender_member.role,
                },
            )

        if payload.idempotency_key is not None:
            existing = await repositories.find_channel_message_by_idempotency_key(
                session,
                channel_id=payload.channel_id,
                idempotency_key=payload.idempotency_key,
            )
            if existing is not None:
                return DeliveryResult(
                    message=existing,
                    created=False,
                    woken_members=tuple(existing.woken_members),
                )

        if channel.status != "active":
            raise ConflictError(
                f"Channel '{payload.channel_id}' is archived",
                code="channel_retired",
                details={"channel_id": payload.channel_id},
            )

        prev_channel_updated_at = _ensure_utc(channel.updated_at)

        validated_to = _validate_structured_recipients(
            channel_id=payload.channel_id,
            raw_recipients=payload.to,
            active_by_compact=active_by_compact,
        )

        parent_msg: ChannelMessage | None = None
        if payload.reply_to is not None:
            parent_msg = await repositories.get_channel_message(session, payload.reply_to)
            if parent_msg is None or parent_msg.channel_id != payload.channel_id:
                raise BadRequestError(
                    f"reply_to message '{payload.reply_to}' not found in "
                    f"Channel '{payload.channel_id}'",
                    code="invalid_reply_target",
                    details={
                        "channel_id": payload.channel_id,
                        "reply_to": payload.reply_to,
                    },
                )

        if payload.from_actor.kind == "user":
            hop_count = 0
        else:
            reply_hop = (parent_msg.hop_count + 1) if parent_msg is not None else 0
            unacked_wake_hop = (
                await session.execute(
                    select(sa.func.max(col(ChannelMessage.hop_count))).where(
                        col(ChannelMessage.channel_id) == payload.channel_id,
                        col(ChannelMessage.seq) > sender_member.last_consumed_seq,
                        col(ChannelMessage.woken_members).contains([sender_compact]),
                    )
                )
            ).scalar_one_or_none()
            hop_count = max(
                reply_hop,
                max(0, payload.min_hop_count),
                (unacked_wake_hop + 1) if unacked_wake_hop is not None else 0,
            )

        # Stage 2: Attention routing (`targeted` | `moderator` | `broadcast`).
        eligible_set = set(eligible_wake_order)
        parent_compact = (
            f"{parent_msg.from_kind}:{parent_msg.from_id}" if parent_msg is not None else None
        )
        explicit_eligible = [c for c in validated_to if c in eligible_set]

        routed_candidates: list[str] = []
        if channel.dispatch_policy == "targeted":
            if validated_to:
                routed_candidates = list(explicit_eligible)
            elif parent_compact is not None:
                if parent_compact in eligible_set:
                    routed_candidates = [parent_compact]
            elif (
                hop_count == 0
                and channel.default_responder is not None
                and channel.default_responder in eligible_set
            ):
                routed_candidates = [channel.default_responder]
        elif channel.dispatch_policy == "moderator":
            moderators = [
                c for c in eligible_wake_order if eligible_roles.get(c) == "moderator"
            ]
            if validated_to:
                explicit_targets = explicit_eligible
            elif parent_compact is not None and parent_compact in eligible_set:
                explicit_targets = [parent_compact]
            else:
                explicit_targets = []
            routed_candidates = list(dict.fromkeys([*moderators, *explicit_targets]))
        elif channel.dispatch_policy == "broadcast":
            routed_candidates = list(eligible_wake_order)

        # Canonical ascending lock acquisition (`Channel -> SwitchboardEndpoint -> Thread`)
        # across sender (if fenced), woken Threads, and `ambient_delivery == "low"` Threads.
        sender_fencing_tid = (
            payload.expected_thread_fencing[0]
            if payload.expected_thread_fencing is not None
            else None
        )
        lock_tid_set: set[str] = {
            c.removeprefix("thread:") for c in routed_candidates if c.startswith("thread:")
        }
        for member in active_members:
            if (
                member.actor_kind == "thread"
                and member.ambient_delivery == "low"
                and f"{member.actor_kind}:{member.actor_id}" != sender_compact
            ):
                lock_tid_set.add(member.actor_id)
        if sender_fencing_tid is not None:
            lock_tid_set.add(sender_fencing_tid)
        thread_lock_ids = sorted(lock_tid_set)

        if thread_lock_ids:
            endpoint_lock_ids = [f"thread:{tid}" for tid in thread_lock_ids]
            await session.execute(
                select(SwitchboardEndpoint)
                .where(col(SwitchboardEndpoint.endpoint_id).in_(endpoint_lock_ids))
                .order_by(col(SwitchboardEndpoint.endpoint_id).asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )

        locked_threads: dict[str, Thread] = {}
        if thread_lock_ids:
            locked_rows = (
                await session.execute(
                    select(Thread)
                    .where(col(Thread.thread_id).in_(thread_lock_ids))
                    .order_by(col(Thread.thread_id).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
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

        # Filter out any routed Thread that transitioned to archived concurrently before locking.
        active_candidates: list[str] = []
        for compact in routed_candidates:
            if compact.startswith("thread:"):
                tid = compact.removeprefix("thread:")
                locked_t = locked_threads.get(tid)
                if locked_t is None or locked_t.status == "archived":
                    continue
            active_candidates.append(compact)

        # Hop cap & ResourceGroup anti-loop credit gate (LD-11).
        blocked_by_compact: dict[str, BlockedMemberInfo] = {}
        remaining_credits_by_compact: dict[str, int | None] = {}

        if hop_count >= self._max_wake_hops:
            for compact in active_candidates:
                blocked_by_compact[compact] = BlockedMemberInfo(
                    member=compact,
                    reason="max_wake_hops_exceeded",
                    remaining_credits=None,
                )
        else:
            candidate_rg_by_compact: dict[str, str | None] = {}
            touched_rg_ids: set[str] = {channel.resource_group_id}
            for compact in active_candidates:
                kind, _, actor_id = compact.partition(":")
                if kind == "user":
                    candidate_rg_by_compact[compact] = None
                elif kind == "thread":
                    rg_id = locked_threads[actor_id].resource_group_id
                    candidate_rg_by_compact[compact] = rg_id
                    touched_rg_ids.add(rg_id)
                else:
                    candidate_rg_by_compact[compact] = channel.resource_group_id

            rg_rows = (
                await session.execute(
                    select(
                        col(ResourceGroup.resource_group_id),
                        col(ResourceGroup.credit_pool_group_id),
                        col(ResourceGroup.auto_wake_paused),
                        col(ResourceGroup.auto_wake_credits),
                    ).where(col(ResourceGroup.resource_group_id).in_(sorted(touched_rg_ids)))
                )
            ).all()
            pool_by_rg = {rg_id: pool_id for rg_id, pool_id, _, _ in rg_rows}
            rg_paused_by_id = {rg_id: paused for rg_id, _, paused, _ in rg_rows}
            rg_credits_by_id = {rg_id: credits for rg_id, _, _, credits in rg_rows}

            missing_pool_ids = sorted(
                {pool_id for pool_id in pool_by_rg.values() if pool_id not in rg_paused_by_id}
            )
            if missing_pool_ids:
                pool_rows = (
                    await session.execute(
                        select(
                            col(ResourceGroup.resource_group_id),
                            col(ResourceGroup.auto_wake_paused),
                            col(ResourceGroup.auto_wake_credits),
                        ).where(col(ResourceGroup.resource_group_id).in_(missing_pool_ids))
                    )
                ).all()
                for pool_id, paused, credits in pool_rows:
                    rg_paused_by_id[pool_id] = paused
                    rg_credits_by_id[pool_id] = credits

            is_user_sender = payload.from_actor.kind == "user"
            is_quiet_channel_root = (
                hop_count == 0
                and (effective_now - prev_channel_updated_at).total_seconds()
                >= self._auto_wake_idle_reset_seconds
            )

            if is_user_sender or is_quiet_channel_root:
                distinct_pools = sorted(
                    {pool_by_rg.get(rg_id, rg_id) for rg_id in touched_rg_ids}
                )
                recharged_by_pool: dict[str, ResourceGroup] = {}
                for pool_id in distinct_pools:
                    recharged_by_pool[pool_id] = await repositories.reset_auto_wake_credits(
                        session,
                        pool_id,
                        respect_paused=not is_user_sender,
                        now=effective_now,
                    )
                if not is_user_sender:
                    # Quiet-channel root events recharge non-paused pools without
                    # bypassing an explicit auto_wake_paused kill switch or a
                    # zero auto_wake_credit_limit.
                    for compact in active_candidates:
                        target_rg_id = candidate_rg_by_compact[compact]
                        if target_rg_id is None:
                            continue
                        pool_id = pool_by_rg.get(target_rg_id, target_rg_id)
                        recharged_rg = recharged_by_pool.get(pool_id)
                        is_paused = (
                            bool(rg_paused_by_id.get(target_rg_id))
                            or bool(rg_paused_by_id.get(pool_id))
                            or (recharged_rg is not None and recharged_rg.auto_wake_paused)
                        )
                        if is_paused:
                            blocked_by_compact[compact] = BlockedMemberInfo(
                                member=compact,
                                reason="auto_wake_paused",
                                remaining_credits=(
                                    recharged_rg.auto_wake_credits
                                    if recharged_rg is not None
                                    else rg_credits_by_id.get(pool_id)
                                ),
                            )
                        elif (
                            recharged_rg is not None
                            and recharged_rg.auto_wake_credit_limit is not None
                            and (recharged_rg.auto_wake_credits or 0) <= 0
                        ):
                            blocked_by_compact[compact] = BlockedMemberInfo(
                                member=compact,
                                reason="auto_wake_exhausted",
                                remaining_credits=0,
                            )
            else:
                non_user_candidates = [
                    c for c in active_candidates if candidate_rg_by_compact[c] is not None
                ]
                ordered_by_pool = sorted(
                    non_user_candidates,
                    key=lambda compact: (
                        pool_by_rg.get(
                            candidate_rg_by_compact[compact] or "",
                            candidate_rg_by_compact[compact] or "",
                        ),
                        compact,
                    ),
                )
                for compact in ordered_by_pool:
                    target_rg_id = candidate_rg_by_compact[compact]
                    assert target_rg_id is not None
                    credit_res = await repositories.decrement_auto_wake_credit(
                        session, target_rg_id, now=effective_now
                    )
                    if not credit_res.allowed:
                        blocked_by_compact[compact] = BlockedMemberInfo(
                            member=compact,
                            reason=credit_res.reason or "auto_wake_exhausted",
                            remaining_credits=credit_res.remaining_credits,
                        )
                    else:
                        remaining_credits_by_compact[compact] = credit_res.remaining_credits

        unblocked_woken_compacts = [
            compact for compact in active_candidates if compact not in blocked_by_compact
        ]
        blocked_members = [
            blocked_by_compact[compact]
            for compact in active_candidates
            if compact in blocked_by_compact
        ]

        # Stage 3: Persist ChannelMessage and enqueue parallel Thread inbox & callback outbox.
        append_res = await repositories.insert_channel_message_locked(
            session,
            channel=channel,
            from_kind=payload.from_actor.kind,
            from_id=payload.from_actor.id,
            from_display_name=payload.from_actor.display_name,
            body_text=payload.content.text,
            to_members=validated_to,
            reply_to=payload.reply_to,
            stream_id=payload.stream_id,
            hop_count=hop_count,
            woken_members=unblocked_woken_compacts,
            idempotency_key=payload.idempotency_key,
            attachments_json=payload.content.attachments,
            metadata_json=payload.metadata,
            now=effective_now,
        )
        primary = append_res.message
        notifications: list[PostCommitNotification] = [_build_channel_live_frame(primary)]

        # Delegate Switchboard-backed thread deliveries to ChannelSwitchboardAdapter.
        adapter = self._get_switchboard_adapter()
        deliveries, sw_notifications = await adapter.deliver_channel_message(
            session,
            channel=channel,
            message=primary,
            active_members=active_members,
            woken_compacts=unblocked_woken_compacts,
            sender_kind=payload.from_actor.kind,
            sender_member=sender_member,
            priority_hint=payload.priority_hint,
            remaining_credits_by_compact=remaining_credits_by_compact,
            now=effective_now,
        )
        notifications.extend(sw_notifications)

        # Zero-delay MemberCallback outbox enqueue for matching non-thread Channel members.
        non_thread_pairs = [
            (m.actor_kind, m.actor_id)
            for m in active_members
            if m.actor_kind != "thread" and f"{m.actor_kind}:{m.actor_id}" != sender_compact
        ]
        if non_thread_pairs:
            cb_rows = (
                await session.execute(
                    select(MemberCallback).where(
                        col(MemberCallback.namespace) == channel.namespace,
                        sa.tuple_(
                            col(MemberCallback.actor_kind),
                            col(MemberCallback.actor_id),
                        ).in_(non_thread_pairs),
                    )
                )
            ).scalars().all()

            unblocked_set = set(unblocked_woken_compacts)
            enqueued_any_callback = False
            for cb in cb_rows:
                if cb.channel_ids is not None and payload.channel_id not in cb.channel_ids:
                    continue
                cb_compact = f"{cb.actor_kind}:{cb.actor_id}"
                if cb.mode == "wake":
                    if cb_compact not in unblocked_set:
                        continue
                    trigger = "wake"
                else:
                    trigger = "message"
                await repositories.enqueue_member_callback_delivery(
                    session,
                    namespace=channel.namespace,
                    actor_kind=cb.actor_kind,
                    actor_id=cb.actor_id,
                    channel_id=payload.channel_id,
                    channel_message_id=primary.message_id,
                    trigger=trigger,
                    now=effective_now,
                )
                enqueued_any_callback = True

            if enqueued_any_callback:
                notifications.append(
                    PostCommitNotification(
                        topic=MEMBER_CALLBACK_WAKE_CHANNEL,
                        payload={
                            "type": "wake",
                            "channel_id": payload.channel_id,
                            "message_id": primary.message_id,
                        },
                    )
                )

        return DeliveryResult(
            message=primary,
            created=True,
            deliveries=tuple(deliveries),
            woken_members=tuple(unblocked_woken_compacts),
            blocked_members=tuple(blocked_members),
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
    "BlockedMemberInfo",
    "DeliverInput",
    "DeliveryResult",
    "MessageContent",
    "MessageRouter",
    "PostCommitNotification",
    "build_channel_execution_step_notification",
    "build_thread_event_notifications",
    "publish_notifications_best_effort",
    "serialize_channel_message",
    "serialize_send_message_response",
    "serialize_thread_event",
]
