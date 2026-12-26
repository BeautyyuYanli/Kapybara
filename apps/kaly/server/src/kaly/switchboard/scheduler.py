"""Thread-integrated Switchboard scheduler & committed-reply persistence (D1 / D2 / D3).

Protocol boundary invariant (D2):
- External wire fields (``source_id``, ``priority: low | normal | high``,
  ``arrived_at``, ``inbox_seq``, ``idempotency_key``, ``external_message_id``,
  ``poll``, ``withdraw``) remain stable so richer scheduling policies (e.g.,
  deadline aging, fairness weights, per-source coalescing) can be introduced
  later purely inside this module without changing HTTP or event schemas.

Simplified v1 scheduling rules:
- Strict per-``source_id`` causal FIFO (ascending ``inbox_seq``).
- ``high``: immediate ``kaly:wake`` when idle; mid-run ``"steer"`` nudge when
  running (drains pending ``high`` items + their same-source FIFO prefix).
- ``normal``: immediate ``kaly:wake`` when idle; non-preemptive run-boundary
  queueing when running.
- ``low``: zero immediate wake while idle; drained post-run once no pending
  ``high``/``normal`` items remain, or woken explicitly via ``poll``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    VALID_SWITCHBOARD_PRIORITIES,
    SwitchboardInboxItem,
    SwitchboardSource,
    Thread,
    serialize_thread_event,
)
from kaly.storage.redis import (
    OUTBOUND_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    PostCommitNotification,
    thread_control_key,
    thread_events_key,
)

from .models import (
    ReplyCommitMethod,
    SwitchboardClaimedBatch,
    SwitchboardClaimPhase,
    SwitchboardEnqueueInput,
    SwitchboardEnqueueResult,
    SwitchboardPollResult,
    SwitchboardReplyResult,
    SwitchboardWithdrawResult,
)


def _utcnow(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _is_postgresql(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


async def _lock_thread(session: AsyncSession, thread_id: str) -> Thread:
    stmt = select(Thread).where(col(Thread.thread_id) == thread_id)
    if _is_postgresql(session):
        stmt = stmt.with_for_update()
    thread = (await session.execute(stmt)).scalars().first()
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    return thread


async def _require_active_thread(session: AsyncSession, thread_id: str) -> Thread:
    thread = await _lock_thread(session, thread_id)
    await repositories.assert_not_tombstoned(
        session,
        namespace=thread.namespace,
        resource_group_id=thread.resource_group_id,
    )
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    return thread


# ---------------------------------------------------------------------------
# Source management
# ---------------------------------------------------------------------------


async def list_sources(session: AsyncSession, thread_id: str) -> list[SwitchboardSource]:
    """List all bound ``SwitchboardSource`` lines on ``thread_id``."""
    stmt = (
        select(SwitchboardSource)
        .where(col(SwitchboardSource.thread_id) == thread_id)
        .order_by(col(SwitchboardSource.created_at).asc(), col(SwitchboardSource.source_id).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def bind_source(
    session: AsyncSession,
    *,
    thread_id: str,
    source_id: str,
    display_name: str | None = None,
    writable: bool = True,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> SwitchboardSource:
    """Idempotently bind or update a Switchboard ``source_id`` on ``thread_id``."""
    clean_source = source_id.strip()
    if not clean_source:
        raise BadRequestError("source_id must be a non-empty string")
    await _require_active_thread(session, thread_id)
    ts = _utcnow(now)
    existing = await session.get(SwitchboardSource, (thread_id, clean_source))
    if existing is not None:
        if display_name is not None:
            existing.display_name = display_name.strip() or None
        existing.writable = writable
        if metadata is not None:
            existing.metadata_json = dict(metadata)
        existing.updated_at = ts
        src = existing
    else:
        src = SwitchboardSource(
            thread_id=thread_id,
            source_id=clean_source,
            display_name=(
                display_name.strip()
                if isinstance(display_name, str) and display_name.strip()
                else None
            ),
            writable=writable,
            metadata_json=dict(metadata) if metadata else {},
            created_at=ts,
            updated_at=ts,
        )
        session.add(src)
    await session.flush()
    return src


async def unbind_source(
    session: AsyncSession,
    *,
    thread_id: str,
    source_id: str,
) -> bool:
    """Unbind a ``source_id`` from ``thread_id`` (revoking outbound write access immediately)."""
    clean_source = source_id.strip()
    existing = await session.get(SwitchboardSource, (thread_id, clean_source))
    if existing is None:
        return False
    await session.delete(existing)
    await session.flush()
    return True


# ---------------------------------------------------------------------------
# Inbound enqueue, poll, withdraw
# ---------------------------------------------------------------------------


async def enqueue(
    session: AsyncSession,
    payload: SwitchboardEnqueueInput,
    *,
    now: datetime | None = None,
) -> SwitchboardEnqueueResult:
    """Enqueue an inbound message onto a Thread's Switchboard inbox."""
    if payload.priority not in VALID_SWITCHBOARD_PRIORITIES:
        raise BadRequestError(
            f"Invalid Switchboard priority '{payload.priority}'",
            details={"priority": payload.priority},
        )
    source_id = payload.source_id.strip()
    if not source_id:
        raise BadRequestError("source_id must be a non-empty string")

    thread = await _require_active_thread(session, payload.thread_id)
    ts = _utcnow(now)

    # Idempotency check on (thread_id, idempotency_key)
    if payload.idempotency_key:
        existing = (
            await session.execute(
                select(SwitchboardInboxItem).where(
                    col(SwitchboardInboxItem.thread_id) == payload.thread_id,
                    col(SwitchboardInboxItem.idempotency_key) == payload.idempotency_key,
                )
            )
        ).scalars().first()
        if existing is not None:
            return SwitchboardEnqueueResult(item=existing, created=False, notifications=())

    # Ensure source is bound (auto-binding writable by default when allowed)
    source = await session.get(SwitchboardSource, (payload.thread_id, source_id))
    if source is None:
        if not payload.auto_bind_source:
            raise ForbiddenError(
                f"Source '{source_id}' is not bound on thread '{payload.thread_id}'",
                code="source_not_bound",
                details={"thread_id": payload.thread_id, "source_id": source_id},
            )
        session.add(
            SwitchboardSource(
                thread_id=payload.thread_id,
                source_id=source_id,
                writable=True,
                metadata_json={},
                created_at=ts,
                updated_at=ts,
            )
        )

    thread.last_inbox_seq += 1
    thread.updated_at = ts

    item = SwitchboardInboxItem(
        inbox_id=new_id("inb"),
        thread_id=payload.thread_id,
        inbox_seq=thread.last_inbox_seq,
        source_id=source_id,
        priority=payload.priority,
        arrived_at=ts,
        status="pending",
        idempotency_key=payload.idempotency_key,
        external_message_id=payload.external_message_id,
        sender_label=payload.sender_label,
        body_text=payload.body_text,
        attachments_json=[dict(a) for a in payload.attachments],
        metadata_json=dict(payload.metadata),
        created_at=ts,
    )
    session.add(item)

    notifications: list[PostCommitNotification] = []
    if payload.priority in ("high", "normal"):
        thread.has_pending_work = True
        thread.wake_requested_at = thread.wake_requested_at or ts
        thread.next_wake_at = None
        if thread.status in ("idle", "interrupted"):
            notifications.append(
                PostCommitNotification(
                    topic=WAKE_CHANNEL,
                    payload={"type": "wake", "thread_id": thread.thread_id},
                )
            )
        elif thread.status == "running" and payload.priority == "high":
            notifications.append(
                PostCommitNotification(
                    topic=thread_control_key(thread.thread_id),
                    payload={
                        "type": "steer",
                        "thread_id": thread.thread_id,
                        "source_id": source_id,
                        "inbox_id": item.inbox_id,
                    },
                )
            )

    await session.flush()
    return SwitchboardEnqueueResult(item=item, created=True, notifications=tuple(notifications))


async def trigger_poll(
    session: AsyncSession,
    thread_id: str,
    *,
    now: datetime | None = None,
) -> SwitchboardPollResult:
    """Explicitly wake an idle Thread to drain pending ``low``-priority inbox items."""
    thread = await _require_active_thread(session, thread_id)
    ts = _utcnow(now)
    pending_low = (
        await session.execute(
            select(sa.func.count())
            .select_from(SwitchboardInboxItem)
            .where(
                col(SwitchboardInboxItem.thread_id) == thread_id,
                col(SwitchboardInboxItem.status) == "pending",
                col(SwitchboardInboxItem.priority) == "low",
            )
        )
    ).scalar_one() or 0
    notifications: list[PostCommitNotification] = []
    woken = False
    if pending_low > 0 and thread.status in ("idle", "interrupted"):
        thread.has_pending_work = True
        thread.wake_requested_at = thread.wake_requested_at or ts
        thread.next_wake_at = None
        thread.updated_at = ts
        woken = True
        notifications.append(
            PostCommitNotification(
                topic=WAKE_CHANNEL,
                payload={"type": "wake", "thread_id": thread_id, "reason": "poll"},
            )
        )
    await session.flush()
    return SwitchboardPollResult(
        woken=woken,
        pending_low_count=pending_low,
        notifications=tuple(notifications),
    )


async def withdraw(
    session: AsyncSession,
    *,
    thread_id: str,
    inbox_id: str | None = None,
    external_message_id: str | None = None,
    now: datetime | None = None,
) -> SwitchboardWithdrawResult:
    """Mark matching unconsumed ``pending`` inbox items as ``withdrawn``."""
    if not inbox_id and not external_message_id:
        raise BadRequestError("withdraw requires inbox_id or external_message_id")
    thread = await _require_active_thread(session, thread_id)
    ts = _utcnow(now)

    stmt = select(SwitchboardInboxItem).where(
        col(SwitchboardInboxItem.thread_id) == thread_id,
        col(SwitchboardInboxItem.status) == "pending",
    )
    if inbox_id:
        stmt = stmt.where(col(SwitchboardInboxItem.inbox_id) == inbox_id)
    else:
        stmt = stmt.where(col(SwitchboardInboxItem.external_message_id) == external_message_id)

    matches = list((await session.execute(stmt)).scalars().all())
    ids: list[str] = []
    for item in matches:
        item.status = "withdrawn"
        item.consumed_at = ts
        ids.append(item.inbox_id)

    if ids:
        await _sync_thread_pending_flag(session, thread, now=ts)
    await session.flush()
    return SwitchboardWithdrawResult(withdrawn_inbox_ids=tuple(ids), withdrawn_count=len(ids))


async def drop_pending_items(
    session: AsyncSession,
    *,
    thread_id: str,
    reason: str,
    now: datetime | None = None,
) -> list[SwitchboardInboxItem]:
    """Mark all pending inbox items on ``thread_id`` as ``dropped``."""
    ts = _utcnow(now)
    stmt = (
        select(SwitchboardInboxItem)
        .where(
            col(SwitchboardInboxItem.thread_id) == thread_id,
            col(SwitchboardInboxItem.status) == "pending",
        )
        .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
    )
    items = list((await session.execute(stmt)).scalars().all())
    for item in items:
        item.status = "dropped"
        item.drop_reason = reason
        item.consumed_at = ts
    await session.flush()
    return items


async def has_pending_items(
    session: AsyncSession,
    thread_id: str,
    *,
    include_low: bool = True,
) -> bool:
    """Return ``True`` if ``thread_id`` still has unconsumed pending inbox items."""
    stmt = (
        select(sa.func.count())
        .select_from(SwitchboardInboxItem)
        .where(
            col(SwitchboardInboxItem.thread_id) == thread_id,
            col(SwitchboardInboxItem.status) == "pending",
        )
    )
    if not include_low:
        stmt = stmt.where(col(SwitchboardInboxItem.priority).in_(("high", "normal")))
    count = (await session.execute(stmt)).scalar_one() or 0
    return count > 0


async def _sync_thread_pending_flag(
    session: AsyncSession,
    thread: Thread,
    *,
    now: datetime,
) -> None:
    if not await has_pending_items(session, thread.thread_id, include_low=False):
        thread.has_pending_work = False
        thread.wake_requested_at = None
        thread.updated_at = now


# ---------------------------------------------------------------------------
# Worker claiming (fenced)
# ---------------------------------------------------------------------------


async def claim_mid_run_steer(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    now: datetime | None = None,
) -> SwitchboardClaimedBatch | None:
    """Claim pending ``high`` items on one source + its unconsumed same-source FIFO prefix."""
    await repositories._assert_fenced_thread(session, thread_id, expected_token)
    high_items = list(
        (
            await session.execute(
                select(SwitchboardInboxItem)
                .where(
                    col(SwitchboardInboxItem.thread_id) == thread_id,
                    col(SwitchboardInboxItem.status) == "pending",
                    col(SwitchboardInboxItem.priority) == "high",
                )
                .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
            )
        )
        .scalars()
        .all()
    )
    if not high_items:
        return None

    target_source = high_items[0].source_id
    max_high_seq = max(it.inbox_seq for it in high_items if it.source_id == target_source)

    prefix_items = list(
        (
            await session.execute(
                select(SwitchboardInboxItem)
                .where(
                    col(SwitchboardInboxItem.thread_id) == thread_id,
                    col(SwitchboardInboxItem.source_id) == target_source,
                    col(SwitchboardInboxItem.status) == "pending",
                    col(SwitchboardInboxItem.inbox_seq) <= max_high_seq,
                )
                .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
            )
        )
        .scalars()
        .all()
    )
    ts = _utcnow(now)
    for item in prefix_items:
        item.status = "consumed"
        item.consumed_at = ts
    await session.flush()
    return SwitchboardClaimedBatch(
        thread_id=thread_id,
        source_id=target_source,
        phase="mid_run_steer",
        items=tuple(prefix_items),
    )


async def claim_next_run_batch(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    allow_low: bool = True,
    phase: SwitchboardClaimPhase = "turn_start",
    now: datetime | None = None,
) -> SwitchboardClaimedBatch | None:
    """Claim the next single-``source_id`` FIFO batch (``high``/``normal`` first, then ``low``)."""
    await repositories._assert_fenced_thread(session, thread_id, expected_token)
    pending = list(
        (
            await session.execute(
                select(SwitchboardInboxItem)
                .where(
                    col(SwitchboardInboxItem.thread_id) == thread_id,
                    col(SwitchboardInboxItem.status) == "pending",
                )
                .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
            )
        )
        .scalars()
        .all()
    )
    if not pending:
        return None

    # Prefer sources with pending high/normal items (high before normal, then oldest inbox_seq).
    urgent = [it for it in pending if it.priority in ("high", "normal")]
    if urgent:
        high_only = [it for it in urgent if it.priority == "high"]
        chosen = high_only[0] if high_only else urgent[0]
        target_source = chosen.source_id
        max_urgent_seq = max(it.inbox_seq for it in urgent if it.source_id == target_source)
        batch_items = [
            it
            for it in pending
            if it.source_id == target_source and it.inbox_seq <= max_urgent_seq
        ]
    elif allow_low:
        target_source = pending[0].source_id
        batch_items = [it for it in pending if it.source_id == target_source]
    else:
        return None

    ts = _utcnow(now)
    for item in batch_items:
        item.status = "consumed"
        item.consumed_at = ts
    await session.flush()
    return SwitchboardClaimedBatch(
        thread_id=thread_id,
        source_id=target_source,
        phase=phase,
        items=tuple(batch_items),
    )


# ---------------------------------------------------------------------------
# Committed Reply (Scheme 2 + Durable Outbox, D3-B)
# ---------------------------------------------------------------------------


async def commit_reply(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    source_id: str,
    text: str,
    method: ReplyCommitMethod,
    attachments: Sequence[Mapping[str, Any]] = (),
    enqueue_callback: bool = True,
    now: datetime | None = None,
) -> SwitchboardReplyResult:
    """Validate writable ``source_id``, append ``reply_committed`` + Outbox row atomically."""
    clean_source = source_id.strip()
    source = await session.get(SwitchboardSource, (thread_id, clean_source))
    if source is None:
        raise ForbiddenError(
            f"Source '{clean_source}' is not bound on thread '{thread_id}'",
            code="source_not_bound",
            details={"thread_id": thread_id, "source_id": clean_source},
        )
    if not source.writable:
        raise ForbiddenError(
            f"Source '{clean_source}' is read-only on thread '{thread_id}'",
            code="source_write_forbidden",
            details={"thread_id": thread_id, "source_id": clean_source},
        )

    attachments_list = [dict(a) for a in attachments]
    payload: dict[str, Any] = {
        "turn_id": turn_id,
        "source_id": clean_source,
        "method": method,
        "text": text,
        "attachments": attachments_list,
    }
    ev, delivery = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="reply_committed",
        turn_id=turn_id,
        payload_json=payload,
        enqueue_callback=enqueue_callback,
        now=now,
    )

    notifications: list[PostCommitNotification] = [
        PostCommitNotification(
            topic=thread_events_key(thread_id),
            payload={"type": "live_event", "event": serialize_thread_event(ev)},
        )
    ]
    if delivery is not None:
        notifications.append(
            PostCommitNotification(topic=OUTBOUND_CALLBACK_WAKE_CHANNEL, payload={"type": "wake"})
        )

    return SwitchboardReplyResult(
        event=ev,
        source_id=clean_source,
        method=method,
        text=text,
        attachments=tuple(attachments_list),
        delivery_id=delivery.delivery_id if delivery is not None else None,
        notifications=tuple(notifications),
    )


__all__ = [
    "bind_source",
    "claim_mid_run_steer",
    "claim_next_run_batch",
    "commit_reply",
    "drop_pending_items",
    "enqueue",
    "has_pending_items",
    "list_sources",
    "trigger_poll",
    "unbind_source",
    "withdraw",
]
