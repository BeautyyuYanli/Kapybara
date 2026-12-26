"""4-law ``Priority × Timeline`` scheduler and endpoint/source operations for ``Switchboard v1``.

All functions operate flush-only inside the caller's PostgreSQL ``AsyncSession``
transaction (never calling ``session.commit()``) and return queued
``PostCommitNotification`` payloads for best-effort Redis fan-out strictly
after PostgreSQL commit.

Implements the four ``Priority × Timeline`` laws:
1. Ground-truth monotonic arrival timeline (``inbox_seq``, ``arrived_at``) vs.
   consumption high-water mark (``max_consumed_inbox_seq``).
2. Intra-``source_id`` strict causal FIFO and causal prefix promotion (selecting
   any due/steered trigger item automatically consumes all pending items on that
   ``source_id`` with ``inbox_seq <= trigger.inbox_seq`` in ascending order).
3. Three-tier valve + ``due_at`` deadline aging:
   - ``high``: ``due_at = arrived_at``, immediate wake + mid-run ``steer``.
   - ``normal``: ``due_at = arrived_at``, immediate wake, zero mid-run ``steer``.
   - ``low``: ``due_at = arrived_at + low_max_defer_seconds`` (or ``NULL``);
     ages into ``Tier A`` once ``due_at <= now``; otherwise drained in ``Tier B``
     only when ``Tier A`` is empty.
4. Single-``source_id`` run focus with fair rotation across sources and
   explicit ``DEFERRED`` dual-timestamp annotation on cross-source out-of-order
   consumption.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    VALID_SWITCHBOARD_PRIORITIES,
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardPriority,
    SwitchboardSinkKind,
    SwitchboardSource,
)
from kaly.storage.redis import PostCommitNotification
from kaly.storage.repositories import UNSET, _UnsetType

from .models import (
    SwitchboardClaimedBatch,
    SwitchboardClaimedItem,
    SwitchboardEnqueueInput,
    SwitchboardEnqueueResult,
    SwitchboardPollResult,
    SwitchboardScheduleState,
    SwitchboardWakeHook,
    SwitchboardWithdrawResult,
    format_switchboard_item_block,
)


def _utcnow(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


async def _lock_endpoint(
    session: AsyncSession,
    endpoint_id: str,
    *,
    require_active: bool = False,
    expected_namespace: str | None = None,
) -> SwitchboardEndpoint:
    endpoint = await session.get(
        SwitchboardEndpoint,
        endpoint_id,
        with_for_update=True,
        populate_existing=True,
    )
    if endpoint is None:
        raise NotFoundError(
            f"SwitchboardEndpoint '{endpoint_id}' not found",
            details={"endpoint_id": endpoint_id},
        )
    if expected_namespace is not None and endpoint.namespace != expected_namespace:
        raise ForbiddenError(
            f"Endpoint '{endpoint_id}' does not belong to namespace '{expected_namespace}'",
            code="cross_namespace_forbidden",
            details={"endpoint_id": endpoint_id},
        )
    await repositories.assert_not_tombstoned(
        session,
        namespace=endpoint.namespace,
        resource_group_id=endpoint.resource_group_id,
    )
    if require_active and endpoint.status != "active":
        raise ConflictError(
            f"SwitchboardEndpoint '{endpoint_id}' is retired",
            code="endpoint_retired",
            details={"endpoint_id": endpoint_id, "status": endpoint.status},
        )
    return endpoint


# ---------------------------------------------------------------------------
# Endpoint & Source Management
# ---------------------------------------------------------------------------


async def get_endpoint(
    session: AsyncSession,
    endpoint_id: str,
) -> SwitchboardEndpoint | None:
    """Fetch a ``SwitchboardEndpoint`` by primary key, or ``None`` if absent."""
    return await session.get(SwitchboardEndpoint, endpoint_id)


async def list_sources(
    session: AsyncSession,
    endpoint_id: str,
    *,
    writable_only: bool = False,
) -> list[SwitchboardSource]:
    """List bound ``SwitchboardSource`` lines on ``endpoint_id`` ordered by creation time."""
    stmt = select(SwitchboardSource).where(col(SwitchboardSource.endpoint_id) == endpoint_id)
    if writable_only:
        stmt = stmt.where(col(SwitchboardSource.writable).is_(True))
    stmt = stmt.order_by(col(SwitchboardSource.created_at).asc(), col(SwitchboardSource.source_id))
    return list((await session.execute(stmt)).scalars().all())


async def update_endpoint(
    session: AsyncSession,
    endpoint_id: str,
    *,
    low_max_defer_seconds: int | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> SwitchboardEndpoint:
    """Update ``low_max_defer_seconds`` on an active ``SwitchboardEndpoint``.

    Accepts ``UNSET`` for no-op validation calls (still enforcing active/non-tombstoned
    status via ``_lock_endpoint(..., require_active=True)`` so empty ``PATCH {}``
    requests against retired endpoints consistently fail with ``409 endpoint_retired``).
    """
    if not isinstance(low_max_defer_seconds, _UnsetType):
        repositories.validate_switchboard_defer_seconds(low_max_defer_seconds)
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=True)
    if not isinstance(low_max_defer_seconds, _UnsetType):
        endpoint.low_max_defer_seconds = low_max_defer_seconds
        endpoint.updated_at = _utcnow(now)
        await session.flush()
    return endpoint


async def bind_source(
    session: AsyncSession,
    *,
    endpoint_id: str,
    source_id: str,
    display_name: str | None = None,
    writable: bool = True,
    coalesce_low: bool = True,
    sink_kind: SwitchboardSinkKind = "direct",
    sink_config: Mapping[str, Any] | None = None,
    allow_channel_prefix: bool = False,
    now: datetime | None = None,
) -> SwitchboardSource:
    """Idempotently bind or update a ``source_id`` line on an active ``SwitchboardEndpoint``.

    When ``allow_channel_prefix=False`` (Control Plane direct API):
    - Creating a new ``channel:*`` source fails closed with
      ``BadRequestError(code="invalid_source_id")`` (channel sources are managed by
      Channel membership sync).
    - Direct bindings (new sources or updates to non-channel sources) cannot use
      ``sink_kind="channel"`` (``BadRequestError(code="invalid_sink_kind")``).
    - Updating ``display_name`` or ``coalesce_low`` on an already-bound ``channel:*``
      source succeeds while preserving its ``sink_kind`` and ``writable`` state.
    """
    cleaned_source_id = repositories.validate_switchboard_source_id(
        source_id, allow_channel_prefix=True
    )
    repositories.validate_switchboard_sink_kind(sink_kind, allow_channel_sink=True)

    await _lock_endpoint(session, endpoint_id, require_active=True)
    ts = _utcnow(now)
    existing = await session.get(SwitchboardSource, (endpoint_id, cleaned_source_id))
    if existing is None:
        repositories.validate_switchboard_source_id(
            cleaned_source_id, allow_channel_prefix=allow_channel_prefix
        )
        repositories.validate_switchboard_sink_kind(
            sink_kind, allow_channel_sink=allow_channel_prefix
        )
        source = SwitchboardSource(
            endpoint_id=endpoint_id,
            source_id=cleaned_source_id,
            display_name=display_name,
            writable=writable,
            coalesce_low=coalesce_low,
            sink_kind=sink_kind,
            sink_config_json=dict(sink_config) if sink_config is not None else {},
            created_at=ts,
            updated_at=ts,
        )
        session.add(source)
    else:
        existing.display_name = display_name
        existing.coalesce_low = coalesce_low
        if allow_channel_prefix or existing.sink_kind != "channel":
            repositories.validate_switchboard_sink_kind(
                sink_kind, allow_channel_sink=allow_channel_prefix
            )
            existing.writable = writable
            existing.sink_kind = sink_kind
            if sink_config is not None:
                existing.sink_config_json = dict(sink_config)
        existing.updated_at = ts
        source = existing
    await session.flush()
    return source


async def unbind_source(
    session: AsyncSession,
    *,
    endpoint_id: str,
    source_id: str,
    drop_reason: str = "source_unbound",
    wake_hook: SwitchboardWakeHook | None = None,
    now: datetime | None = None,
) -> tuple[bool, tuple[PostCommitNotification, ...]]:
    """Unbind ``source_id`` from ``endpoint_id``, drop pending items, and resync wake state."""
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=False)
    ts = _utcnow(now)
    removed_count, _ = await repositories.unbind_switchboard_sources_and_drop_pending(
        session,
        source_ids=(source_id,),
        endpoint_ids=(endpoint_id,),
        drop_reason=drop_reason,
    )
    removed = removed_count > 0
    await session.flush()

    notifications: list[PostCommitNotification] = []
    if wake_hook is not None and endpoint.status == "active":
        sched = await compute_schedule_state(session, endpoint_id, now=ts)
        notes = await wake_hook.on_schedule_updated(
            session,
            endpoint,
            has_immediate_work=sched.has_immediate_work,
            next_due_at=sched.next_due_at,
            steer_running=False,
            now=ts,
        )
        notifications.extend(notes)
    return removed, tuple(notifications)


# ---------------------------------------------------------------------------
# Schedule State Inspection & Enqueue / Withdraw / Poll / Drop
# ---------------------------------------------------------------------------


async def compute_schedule_state(
    session: AsyncSession,
    endpoint_id: str,
    *,
    now: datetime | None = None,
) -> SwitchboardScheduleState:
    """Compute remaining immediate work, next future ``due_at``, and pending counts in SQL."""
    has_immediate, next_due, pending_total, pending_low_count = (
        await repositories.compute_switchboard_schedule(session, endpoint_id, now=now)
    )
    return SwitchboardScheduleState(
        has_immediate_work=has_immediate,
        next_due_at=next_due,
        pending_total=pending_total,
        pending_low_count=pending_low_count,
    )


async def enqueue(
    session: AsyncSession,
    payload: SwitchboardEnqueueInput,
    *,
    wake_hook: SwitchboardWakeHook | None = None,
    invoke_wake_hook: bool = True,
    now: datetime | None = None,
) -> SwitchboardEnqueueResult:
    """Enqueue one item onto ``endpoint_id`` enforcing timeline, idempotency, and priority laws.

    Contracts:
    - Operates flush-only inside the caller's transaction; caller commits PG before
      publishing ``result.post_commit_events``.
    - Idempotent replay on ``(endpoint_id, idempotency_key)`` returns ``created=False``
      without incrementing ``last_inbox_seq``, binding sources, or invoking ``wake_hook``.
    - Unbound ``source_id`` auto-binds a writable ``direct`` source ONLY when
      ``payload.auto_bind_direct=True`` and ``not source_id.startswith("channel:")``;
      otherwise fails closed with ``ForbiddenError(code="source_not_bound")``.
    - Callers batching multiple items in one transaction (e.g. ``context_on_wake``
      unread prefixes) may pass ``invoke_wake_hook=False`` on intermediate items and
      ``invoke_wake_hook=True`` on the final item so ``wake_hook`` fires once.
    """
    if payload.priority not in VALID_SWITCHBOARD_PRIORITIES:
        raise BadRequestError(
            f"Invalid Switchboard priority '{payload.priority}'",
            code="invalid_priority",
            details={"priority": payload.priority},
        )
    cleaned_source_id = repositories.validate_switchboard_source_id(
        payload.source_id, allow_channel_prefix=True
    )

    endpoint = await _lock_endpoint(
        session,
        payload.endpoint_id,
        require_active=True,
        expected_namespace=payload.expected_namespace,
    )
    ts = _utcnow(now)

    # Idempotent replay on (endpoint_id, idempotency_key) before mutating sequence or sources.
    if payload.idempotency_key is not None:
        existing = (
            await session.execute(
                select(SwitchboardInboxItem).where(
                    col(SwitchboardInboxItem.endpoint_id) == payload.endpoint_id,
                    col(SwitchboardInboxItem.idempotency_key) == payload.idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return SwitchboardEnqueueResult(item=existing, created=False)

    source = await session.get(SwitchboardSource, (payload.endpoint_id, cleaned_source_id))
    if source is None:
        if payload.auto_bind_direct and not cleaned_source_id.startswith("channel:"):
            source = SwitchboardSource(
                endpoint_id=payload.endpoint_id,
                source_id=cleaned_source_id,
                display_name=payload.auto_bind_display_name,
                writable=True,
                coalesce_low=True,
                sink_kind="direct",
                sink_config_json={},
                created_at=ts,
                updated_at=ts,
            )
            session.add(source)
            await session.flush()
        else:
            raise ForbiddenError(
                f"Source '{cleaned_source_id}' is not bound on endpoint '{payload.endpoint_id}'",
                code="source_not_bound",
                details={
                    "endpoint_id": payload.endpoint_id,
                    "source_id": cleaned_source_id,
                },
            )

    endpoint.last_inbox_seq += 1
    endpoint.updated_at = ts

    if payload.priority in ("high", "normal"):
        due_at: datetime | None = ts
    elif endpoint.low_max_defer_seconds is not None:
        due_at = ts + timedelta(seconds=endpoint.low_max_defer_seconds)
    else:
        due_at = None

    item = SwitchboardInboxItem(
        inbox_id=new_id("inb"),
        endpoint_id=payload.endpoint_id,
        inbox_seq=endpoint.last_inbox_seq,
        source_id=cleaned_source_id,
        priority=payload.priority,
        arrived_at=ts,
        due_at=due_at,
        status="pending",
        idempotency_key=payload.idempotency_key,
        external_message_id=payload.external_message_id,
        sender_label=payload.sender_label,
        body_text=payload.body_text,
        attachments_json=[dict(a) for a in payload.attachments],
        metadata_json=dict(payload.metadata),
        sink_context_json=dict(payload.sink_context),
        drop_reason=None,
        consumed_at=None,
    )
    session.add(item)
    await session.flush()

    sched = await compute_schedule_state(session, payload.endpoint_id, now=ts)
    notifications: list[PostCommitNotification] = []
    if invoke_wake_hook and wake_hook is not None:
        notes = await wake_hook.on_schedule_updated(
            session,
            endpoint,
            has_immediate_work=sched.has_immediate_work,
            next_due_at=sched.next_due_at,
            steer_running=(payload.priority == "high"),
            now=ts,
        )
        notifications.extend(notes)

    return SwitchboardEnqueueResult(
        item=item,
        created=True,
        schedule=sched,
        post_commit_events=tuple(notifications),
    )


async def withdraw(
    session: AsyncSession,
    endpoint_id: str,
    *,
    inbox_id: str | None = None,
    external_message_id: str | None = None,
    wake_hook: SwitchboardWakeHook | None = None,
    now: datetime | None = None,
) -> SwitchboardWithdrawResult:
    """Mark matching pending inbox items ``withdrawn`` and recompute consumer schedule."""
    if not inbox_id and not external_message_id:
        raise BadRequestError(
            "withdraw requires inbox_id or external_message_id",
            code="invalid_withdraw_target",
        )
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=False)
    ts = _utcnow(now)

    conditions: list[Any] = [
        col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
        col(SwitchboardInboxItem.status) == "pending",
    ]
    if inbox_id:
        conditions.append(col(SwitchboardInboxItem.inbox_id) == inbox_id)
    if external_message_id:
        conditions.append(col(SwitchboardInboxItem.external_message_id) == external_message_id)

    res = await session.execute(
        sa.update(SwitchboardInboxItem)
        .where(*conditions)
        .values(status="withdrawn")
        .execution_options(synchronize_session="fetch")
    )
    count = int(res.rowcount or 0)  # type: ignore[attr-defined]
    await session.flush()

    sched = await compute_schedule_state(session, endpoint_id, now=ts)
    notifications: list[PostCommitNotification] = []
    if wake_hook is not None and endpoint.status == "active":
        notes = await wake_hook.on_schedule_updated(
            session,
            endpoint,
            has_immediate_work=sched.has_immediate_work,
            next_due_at=sched.next_due_at,
            steer_running=False,
            now=ts,
        )
        notifications.extend(notes)

    return SwitchboardWithdrawResult(
        endpoint_id=endpoint_id,
        withdrawn_count=count,
        schedule=sched,
        post_commit_events=tuple(notifications),
    )


async def trigger_poll(
    session: AsyncSession,
    endpoint_id: str,
    *,
    wake_hook: SwitchboardWakeHook | None = None,
    now: datetime | None = None,
) -> SwitchboardPollResult:
    """Explicitly wake an endpoint when any pending items (including undue ``low``) exist."""
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=True)
    ts = _utcnow(now)
    sched = await compute_schedule_state(session, endpoint_id, now=ts)
    if sched.pending_total == 0:
        return SwitchboardPollResult(
            endpoint_id=endpoint_id,
            woken=False,
            pending_low_count=0,
        )

    notifications: list[PostCommitNotification] = []
    if wake_hook is not None:
        notes = await wake_hook.on_schedule_updated(
            session,
            endpoint,
            has_immediate_work=True,
            next_due_at=None,
            steer_running=False,
            now=ts,
        )
        notifications.extend(notes)

    return SwitchboardPollResult(
        endpoint_id=endpoint_id,
        woken=True,
        pending_low_count=sched.pending_low_count,
        post_commit_events=tuple(notifications),
    )


async def drop_pending_items(
    session: AsyncSession,
    endpoint_id: str,
    *,
    drop_reason: str,
    source_id: str | None = None,
) -> list[SwitchboardInboxItem]:
    """Mark pending items on ``endpoint_id`` as ``dropped`` with an explicit ``drop_reason``."""
    conditions: list[Any] = [
        col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
        col(SwitchboardInboxItem.status) == "pending",
    ]
    if source_id is not None:
        conditions.append(col(SwitchboardInboxItem.source_id) == source_id)
    update_stmt = (
        sa.update(SwitchboardInboxItem)
        .where(*conditions)
        .values(status="dropped", drop_reason=drop_reason)
        .returning(SwitchboardInboxItem)
    )
    rows = list(
        (
            await session.execute(
                select(SwitchboardInboxItem)
                .from_statement(update_stmt)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    await session.flush()
    return rows


# ---------------------------------------------------------------------------
# 4-Law Priority × Timeline Dequeue Engine
# ---------------------------------------------------------------------------


def _build_claimed_item(
    row: SwitchboardInboxItem,
    *,
    prior_max_consumed_seq: int,
) -> SwitchboardClaimedItem:
    deferred = row.inbox_seq < prior_max_consumed_seq
    priority: SwitchboardPriority = row.priority  # type: ignore[assignment]
    return SwitchboardClaimedItem(
        inbox_id=row.inbox_id,
        inbox_seq=row.inbox_seq,
        source_id=row.source_id,
        priority=priority,
        arrived_at=_ensure_utc(row.arrived_at),
        due_at=_ensure_utc(row.due_at) if row.due_at is not None else None,
        deferred_out_of_order=deferred,
        prior_max_inbox_seq=prior_max_consumed_seq if deferred else None,
        external_message_id=row.external_message_id,
        sender_label=row.sender_label,
        body_text=row.body_text,
        attachments=tuple(dict(a) for a in row.attachments_json),
        metadata=dict(row.metadata_json),
        sink_context=dict(row.sink_context_json),
    )


def _consume_inbox_rows(
    rows: Sequence[SwitchboardInboxItem],
    *,
    prior_max_consumed_seq: int,
    ts: datetime,
) -> tuple[tuple[SwitchboardClaimedItem, ...], tuple[str, ...], int]:
    """Mark locked inbox rows consumed, render prompt blocks, and return updated watermark."""
    claimed_items: list[SwitchboardClaimedItem] = []
    rendered_blocks: list[str] = []
    new_max = prior_max_consumed_seq
    for row in rows:
        row.status = "consumed"
        row.consumed_at = ts
        item = _build_claimed_item(row, prior_max_consumed_seq=prior_max_consumed_seq)
        claimed_items.append(item)
        rendered_blocks.append(format_switchboard_item_block(item))
        if row.inbox_seq > new_max:
            new_max = row.inbox_seq
    return tuple(claimed_items), tuple(rendered_blocks), new_max


async def claim_mid_run_steer(
    session: AsyncSession,
    endpoint_id: str,
    *,
    now: datetime | None = None,
) -> list[SwitchboardClaimedBatch]:
    """Claim pending ``high`` items mid-run with Law 2 intra-source causal prefix promotion.

    - Consumes ONLY ``source_id``s having at least one pending ``priority == "high"``
      item; ``normal`` and ``low`` items on OTHER sources are left untouched.
    - Orders triggered ``source_id``s by ``min(high.inbox_seq) ASC``.
    - For each triggered ``source_id``, consumes ALL pending items (``low``,
      ``normal``, ``high``) on that ``source_id`` with
      ``inbox_seq <= max_high_seq(source_id)`` in ``inbox_seq ASC`` order.
    - Annotates any item with ``inbox_seq < prior_max_consumed_inbox_seq`` as
      ``deferred_out_of_order = True`` and advances ``max_consumed_inbox_seq``.
    """
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=False)
    if endpoint.status != "active":
        return []
    ts = _utcnow(now)

    high_rows = (
        await session.execute(
            select(
                col(SwitchboardInboxItem.source_id),
                col(SwitchboardInboxItem.inbox_seq),
            )
            .where(
                col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                col(SwitchboardInboxItem.status) == "pending",
                col(SwitchboardInboxItem.priority) == "high",
            )
            .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
        )
    ).all()
    if not high_rows:
        return []

    bounds_by_source: dict[str, tuple[int, int]] = {}
    for src_id, seq in high_rows:
        prev = bounds_by_source.get(src_id)
        if prev is None:
            bounds_by_source[src_id] = (seq, seq)
        else:
            bounds_by_source[src_id] = (min(prev[0], seq), max(prev[1], seq))

    ordered_sources = sorted(bounds_by_source.items(), key=lambda entry: entry[1][0])
    batches_raw: list[tuple[str, tuple[SwitchboardClaimedItem, ...], tuple[str, ...]]] = []

    current_max_consumed = endpoint.max_consumed_inbox_seq
    for src_id, (_min_high_seq, max_high_seq) in ordered_sources:
        prefix_rows = list(
            (
                await session.execute(
                    select(SwitchboardInboxItem)
                    .where(
                        col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                        col(SwitchboardInboxItem.source_id) == src_id,
                        col(SwitchboardInboxItem.status) == "pending",
                        col(SwitchboardInboxItem.inbox_seq) <= max_high_seq,
                    )
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        if not prefix_rows:
            continue

        claimed_items, rendered_blocks, current_max_consumed = _consume_inbox_rows(
            prefix_rows,
            prior_max_consumed_seq=current_max_consumed,
            ts=ts,
        )
        batches_raw.append((src_id, claimed_items, rendered_blocks))

    endpoint.max_consumed_inbox_seq = current_max_consumed
    endpoint.updated_at = ts
    await session.flush()

    sched = await compute_schedule_state(session, endpoint_id, now=ts)
    return [
        SwitchboardClaimedBatch(
            endpoint_id=endpoint_id,
            source_id=src_id,
            phase="mid_run_steer",
            items=items,
            rendered_blocks=blocks,
            has_more_immediate=sched.has_immediate_work,
            next_due_at=sched.next_due_at,
        )
        for src_id, items, blocks in batches_raw
    ]


async def claim_next_run_batch(
    session: AsyncSession,
    endpoint_id: str,
    *,
    allow_undue_low: bool = True,
    now: datetime | None = None,
) -> SwitchboardClaimedBatch | None:
    """Claim the next single-source run batch obeying all 4 ``Priority × Timeline`` laws.

    - **Tier A (Due Work)**: selects pending items where
      ``priority IN ('high', 'normal') OR (due_at IS NOT NULL AND due_at <= now)``.
      Picks strictly **1** ``source_id`` ordered by
      ``(has_pending_high DESC, min_due_at ASC, min_inbox_seq ASC)`` and consumes
      its complete causal prefix ``inbox_seq <= max_due_inbox_seq(source_id)``
      in ``inbox_seq ASC`` order.
    - **Tier B (Undue ``low`` Continuation — only when Tier A is empty and
      ``allow_undue_low=True``)**: picks strictly **1** ``source_id`` with oldest
      ``min(inbox_seq) ASC``; consumes all pending ``low`` items on that source
      if ``SwitchboardSource.coalesce_low`` is ``True`` (default), or strictly
      ``LIMIT 1`` oldest ``low`` item when ``coalesce_low`` is ``False``.
    """
    endpoint = await _lock_endpoint(session, endpoint_id, require_active=False)
    if endpoint.status != "active":
        return None
    ts = _utcnow(now)

    # Tier A: Due work (high, normal, or deadline-aged low where due_at <= now).
    due_rows = (
        await session.execute(
            sa.select(
                col(SwitchboardInboxItem.source_id),
                col(SwitchboardInboxItem.priority),
                col(SwitchboardInboxItem.arrived_at),
                col(SwitchboardInboxItem.due_at),
                col(SwitchboardInboxItem.inbox_seq),
            )
            .where(
                col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                col(SwitchboardInboxItem.status) == "pending",
                sa.or_(
                    col(SwitchboardInboxItem.priority).in_(["high", "normal"]),
                    sa.and_(
                        col(SwitchboardInboxItem.due_at).is_not(None),
                        col(SwitchboardInboxItem.due_at) <= ts,
                    ),
                ),
            )
            .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
        )
    ).all()

    selected_rows: list[SwitchboardInboxItem] = []
    chosen_source_id: str | None = None

    if due_rows:
        # Aggregate per source_id: (has_high, min_due_at, min_inbox_seq, max_due_seq)
        stats: dict[str, tuple[bool, datetime, int, int]] = {}
        for src_id, priority, arrived_at, due_at, seq in due_rows:
            eff_due = _ensure_utc(due_at) if due_at is not None else _ensure_utc(arrived_at)
            is_high = priority == "high"
            prev = stats.get(src_id)
            if prev is None:
                stats[src_id] = (is_high, eff_due, seq, seq)
            else:
                stats[src_id] = (
                    prev[0] or is_high,
                    min(prev[1], eff_due),
                    min(prev[2], seq),
                    max(prev[3], seq),
                )

        chosen_source_id, chosen_stat = min(
            stats.items(),
            key=lambda kv: (0 if kv[1][0] else 1, kv[1][1], kv[1][2]),
        )
        max_due_seq = chosen_stat[3]

        # Law 2: Consume ALL pending items on chosen_source_id up to max_due_seq.
        selected_rows = list(
            (
                await session.execute(
                    select(SwitchboardInboxItem)
                    .where(
                        col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                        col(SwitchboardInboxItem.source_id) == chosen_source_id,
                        col(SwitchboardInboxItem.status) == "pending",
                        col(SwitchboardInboxItem.inbox_seq) <= max_due_seq,
                    )
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
    elif allow_undue_low:
        # Tier B: Undue low items only (Tier A is guaranteed empty).
        oldest_low = (
            await session.execute(
                select(
                    col(SwitchboardInboxItem.source_id),
                    col(SwitchboardInboxItem.inbox_seq),
                )
                .where(
                    col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                    col(SwitchboardInboxItem.status) == "pending",
                    col(SwitchboardInboxItem.priority) == "low",
                )
                .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                .limit(1)
            )
        ).one_or_none()
        if oldest_low is None:
            return None

        chosen_source_id = oldest_low[0]
        src_row = await session.get(SwitchboardSource, (endpoint_id, chosen_source_id))
        coalesce_low = src_row.coalesce_low if src_row is not None else True

        low_stmt = (
            select(SwitchboardInboxItem)
            .where(
                col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                col(SwitchboardInboxItem.source_id) == chosen_source_id,
                col(SwitchboardInboxItem.status) == "pending",
                col(SwitchboardInboxItem.priority) == "low",
            )
            .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not coalesce_low:
            low_stmt = low_stmt.limit(1)
        selected_rows = list((await session.execute(low_stmt)).scalars().all())
    else:
        return None

    if not selected_rows or chosen_source_id is None:
        return None

    claimed_items, rendered_blocks, new_max = _consume_inbox_rows(
        selected_rows,
        prior_max_consumed_seq=endpoint.max_consumed_inbox_seq,
        ts=ts,
    )

    endpoint.max_consumed_inbox_seq = new_max
    endpoint.updated_at = ts
    await session.flush()

    sched = await compute_schedule_state(session, endpoint_id, now=ts)
    return SwitchboardClaimedBatch(
        endpoint_id=endpoint_id,
        source_id=chosen_source_id,
        phase="turn_start",
        items=claimed_items,
        rendered_blocks=rendered_blocks,
        has_more_immediate=sched.has_immediate_work,
        next_due_at=sched.next_due_at,
    )


__all__ = [
    "bind_source",
    "claim_mid_run_steer",
    "claim_next_run_batch",
    "compute_schedule_state",
    "drop_pending_items",
    "enqueue",
    "get_endpoint",
    "list_sources",
    "trigger_poll",
    "unbind_source",
    "update_endpoint",
    "withdraw",
]
