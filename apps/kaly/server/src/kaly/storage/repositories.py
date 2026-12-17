"""Transactional async PostgreSQL repositories for Kaly runtime state.

Every function takes an open SQLAlchemy ``AsyncSession`` and executes within
the caller's transaction boundary (flushing when needed, never committing
implicitly). Callers own commit/rollback boundaries and post-commit Redis
notifications (Write-Ahead Durable Log + Live Fan-Out; Design 03 §3).

Key enforced invariants:
- Single-writer fencing: worker mutations check ``kaly_threads.fencing_token``
  in SQL and raise ``FencingError`` on mismatch. Archiving/retiring a running
  Thread immediately increments ``fencing_token`` and clears lease ownership so
  stale Workers can never resurrect ``archived`` Threads via ``release_lease``.
- Lock ordering: operations touching both ``Channel`` and ``Thread`` consistently
  acquire locks in ``Channel -> Thread`` order (and multi-channel writes lock
  channels in ascending ``channel_id`` order) to avoid deadlocks.
- Single-owner ResourceGroup boundaries: Threads bind immutably to a same-group
  Channel; cross-group Machine mounting requires ``allow_cross_group_mount=True``
  within the same ``namespace``; retiring a borrowing group only detaches
  borrowed mounts without mutating external Machines.
- Anti-loop credit deduction executes atomically against ``credit_pool_group_id``.
- Full-text search requires a non-empty ``message_kinds`` allowlist and explicit
  authorized ``resource_group_ids`` / ``channel_ids`` scope (fail-closed).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel, col, select

from .errors import (
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
    TombstonedError,
)
from .ids import new_id
from .models import (
    VALID_CHANNEL_DISPATCH_POLICIES,
    VALID_CHANNEL_MEMBER_ROLES,
    VALID_CHECKPOINT_LOCALITIES,
    VALID_CHECKPOINT_STATES,
    VALID_CONTROL_SIGNAL_KINDS,
    VALID_DELIVERY_KINDS,
    VALID_DELIVERY_WHEN,
    VALID_HARNESS_TYPES,
    VALID_MACHINE_ACCESS_MODES,
    VALID_MACHINE_OWNERSHIP_MODES,
    VALID_MESSAGE_KINDS,
    VALID_MESSAGE_ORIGINS,
    VALID_MOUNT_PERMISSIONS,
    VALID_PENDING_ACTION_STATUSES,
    VALID_SNAPSHOT_FIDELITIES,
    VALID_THREAD_ADDRESSING_MODES,
    VALID_THREAD_CHANNEL_ROLES,
    VALID_TOMBSTONE_SCOPE_TYPES,
    VALID_TOOL_EFFECT_STATUSES,
    VALID_TOOL_IDEMPOTENCY_CLASSES,
    Channel,
    ChannelDispatchPolicy,
    ChannelMember,
    ChannelMemberRole,
    ChannelMessage,
    CheckpointLocality,
    CheckpointState,
    ControlSignal,
    ControlSignalKind,
    DeliveryKind,
    DeliveryWhen,
    HarnessType,
    InboxDelivery,
    Machine,
    MachineAccessMode,
    MachineOwnershipMode,
    MachineSnapshot,
    MessageKind,
    MessageOrigin,
    MountPermissions,
    PendingAction,
    PendingActionStatus,
    ResourceGroup,
    SnapshotFidelity,
    Thread,
    ThreadAddressingMode,
    ThreadChannelRole,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ThreadStatus,
    Tombstone,
    TombstoneScopeType,
    ToolEffect,
    ToolEffectStatus,
    ToolIdempotencyClass,
)


class _UnsetType:
    """Sentinel distinguishing omitted optional update fields from explicit ``None``."""


UNSET = _UnsetType()


def _utcnow(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now


# ---------------------------------------------------------------------------
# Structured Repository Return Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditDecrementResult:
    """Outcome of an atomic anti-loop auto-wake credit check/deduction."""

    allowed: bool
    remaining_credits: int | None
    reason: str | None = None


@dataclass(frozen=True)
class RetireResourceGroupResult:
    """Summary of Stage 2 synchronous fencing performed on a ResourceGroup."""

    resource_group: ResourceGroup
    archived_channel_ids: tuple[str, ...]
    archived_thread_ids: tuple[str, ...]
    retired_machine_ids: tuple[str, ...]
    cancelled_thread_ids: tuple[str, ...]
    detached_mount_count: int
    invalidated_checkpoint_count: int
    detached_machine_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetireMachineResult:
    """Summary of retiring a single logical Machine."""

    machine: Machine
    detached_thread_ids: tuple[str, ...]
    invalidated_checkpoint_count: int


@dataclass(frozen=True)
class ArchiveChannelResult:
    """Summary of archiving a single Channel and cascading to its Threads."""

    channel: Channel
    archived_thread_ids: tuple[str, ...]
    cancelled_thread_ids: tuple[str, ...]


@dataclass(frozen=True)
class AppendChannelMessageResult:
    """Result of appending a structured message (plus optional cross-channel mirror)."""

    message: ChannelMessage
    created: bool
    mirror_message: ChannelMessage | None = None


# ---------------------------------------------------------------------------
# Shared Internal Helpers
# ---------------------------------------------------------------------------


def _rowcount(result: sa.Result[Any]) -> int:
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def _get_or_404[ModelT: SQLModel](
    session: AsyncSession,
    model: type[ModelT],
    ident: Any,
    *,
    label: str,
    id_field: str,
    for_update: bool = False,
) -> ModelT:
    entity = await session.get(model, ident, with_for_update=for_update)
    if entity is None:
        raise NotFoundError(f"{label} '{ident}' not found", details={id_field: ident})
    return entity


async def _require_active_rg(
    session: AsyncSession,
    resource_group_id: str,
    *,
    expected_namespace: str | None = None,
    action: str = "operate on",
) -> ResourceGroup:
    rg = await _get_or_404(
        session,
        ResourceGroup,
        resource_group_id,
        label="ResourceGroup",
        id_field="resource_group_id",
    )
    if expected_namespace is not None and expected_namespace != rg.namespace:
        raise ForbiddenError(
            f"Namespace '{expected_namespace}' does not match ResourceGroup "
            f"namespace '{rg.namespace}'",
            code="cross_namespace_forbidden",
            details={"namespace": expected_namespace, "expected_namespace": rg.namespace},
        )
    await assert_not_tombstoned(
        session, namespace=rg.namespace, resource_group_id=rg.resource_group_id
    )
    if rg.status != "active":
        raise ConflictError(
            f"Cannot {action} retired ResourceGroup '{resource_group_id}'",
            code="invalid_state",
            details={"resource_group_id": resource_group_id, "status": rg.status},
        )
    return rg


async def _lock_and_verify_fencing(
    session: AsyncSession,
    thread_id: str,
    expected_token: int,
) -> Thread:
    thread = await _get_or_404(
        session,
        Thread,
        thread_id,
        label="Thread",
        id_field="thread_id",
        for_update=True,
    )
    if thread.fencing_token != expected_token:
        raise FencingError(
            f"Thread '{thread_id}' fencing token mismatch: "
            f"expected {expected_token}, actual {thread.fencing_token}",
            details={
                "thread_id": thread_id,
                "expected_token": expected_token,
                "actual_token": thread.fencing_token,
            },
        )
    return thread


async def _raise_fencing_or_not_found(
    session: AsyncSession,
    thread_id: str,
    expected_token: int,
    *,
    verb: str,
) -> NoReturn:
    existing = await _get_or_404(
        session,
        Thread,
        thread_id,
        label="Thread",
        id_field="thread_id",
    )
    raise FencingError(
        f"Cannot {verb} on Thread '{thread_id}' with token {expected_token} "
        f"(actual token={existing.fencing_token}, status='{existing.status}')",
        details={
            "thread_id": thread_id,
            "expected_token": expected_token,
            "actual_token": existing.fencing_token,
            "status": existing.status,
        },
    )


def _archive_threads(
    session: AsyncSession,
    threads: Sequence[Thread],
    *,
    cancel_reason: str,
    ts: datetime,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Transition ``threads`` to ``archived``, fencing any currently running Workers.

    When a Thread is ``running``, emits a ``cancel(mode="force")`` control
    signal, increments ``fencing_token``, and clears lease ownership so an
    in-flight Worker cannot resurrect the archived Thread via ``release_lease``.
    """
    archived_ids: list[str] = []
    cancelled_ids: list[str] = []
    for thread in threads:
        if thread.status == "running":
            session.add(
                ControlSignal(
                    signal_id=new_id("sig"),
                    thread_id=thread.thread_id,
                    kind="cancel",
                    status="pending",
                    payload_json={"mode": "force", "reason": cancel_reason},
                    created_at=ts,
                )
            )
            thread.fencing_token += 1
            thread.lease_owner = None
            thread.lease_expires_at = None
            cancelled_ids.append(thread.thread_id)
        if thread.status != "archived":
            thread.status = "archived"
            thread.has_pending_work = False
            thread.wake_requested_at = None
            thread.next_wake_at = None
            thread.archived_at = thread.archived_at or ts
            thread.updated_at = ts
            archived_ids.append(thread.thread_id)
    return tuple(archived_ids), tuple(cancelled_ids)


async def _invalidate_machine_checkpoints(
    session: AsyncSession,
    *,
    machine_ids: Sequence[str],
    reason: str,
    ts: datetime,
    thread_id: str | None = None,
    clear_host_machine_id: bool = False,
) -> int:
    if not machine_ids:
        return 0
    conditions: list[Any] = [
        col(ThreadCheckpoint.host_machine_id).in_(list(machine_ids)),
        col(ThreadCheckpoint.locality) == "machine_local",
    ]
    if thread_id is not None:
        conditions.append(col(ThreadCheckpoint.thread_id) == thread_id)
    if not clear_host_machine_id:
        conditions.append(col(ThreadCheckpoint.state) != "invalidated")
    values: dict[str, Any] = {
        "state": "invalidated",
        "invalidated_reason": reason,
        "updated_at": ts,
    }
    if clear_host_machine_id:
        values["host_machine_id"] = None
    res = await session.execute(
        sa.update(ThreadCheckpoint)
        .where(*conditions)
        .values(**values)
        .execution_options(synchronize_session="fetch")
    )
    return _rowcount(res)


def _require_valid_choice(value: str, valid: frozenset[str], field_name: str) -> None:
    if value not in valid:
        raise ConflictError(
            f"Invalid {field_name} '{value}'; expected one of {sorted(valid)}",
            code="invalid_state",
            details={"field": field_name, "value": value},
        )


# ---------------------------------------------------------------------------
# Tombstones (Stage 3 Physical Purge Fences)
# ---------------------------------------------------------------------------


async def create_tombstone(
    session: AsyncSession,
    *,
    scope_type: TombstoneScopeType,
    scope_id: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> Tombstone:
    """Idempotently record a ``namespace`` or ``resource_group`` deletion fence.

    Duplicate calls preserve the original ``reason`` and ``created_at``.
    """
    _require_valid_choice(scope_type, VALID_TOMBSTONE_SCOPE_TYPES, "scope_type")
    ts = _utcnow(now)
    insert_stmt = (
        pg_insert(Tombstone)
        .values(
            scope_type=scope_type,
            scope_id=scope_id,
            reason=reason,
            created_at=ts,
            purged_at=None,
        )
        .on_conflict_do_nothing(index_elements=["scope_type", "scope_id"])
    )
    await session.execute(insert_stmt)
    stmt = select(Tombstone).where(
        col(Tombstone.scope_type) == scope_type,
        col(Tombstone.scope_id) == scope_id,
    )
    return (await session.execute(stmt)).scalar_one()


async def find_tombstone(
    session: AsyncSession,
    *,
    namespace: str | None = None,
    resource_group_id: str | None = None,
) -> Tombstone | None:
    """Return the first matching tombstone for ``namespace`` or ``resource_group_id``."""
    conditions: list[Any] = []
    if namespace is not None:
        conditions.append(
            sa.and_(col(Tombstone.scope_type) == "namespace", col(Tombstone.scope_id) == namespace)
        )
    if resource_group_id is not None:
        conditions.append(
            sa.and_(
                col(Tombstone.scope_type) == "resource_group",
                col(Tombstone.scope_id) == resource_group_id,
            )
        )
    if not conditions:
        return None
    stmt = select(Tombstone).where(sa.or_(*conditions)).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def assert_not_tombstoned(
    session: AsyncSession,
    *,
    namespace: str | None = None,
    resource_group_id: str | None = None,
) -> None:
    """Raise ``TombstonedError`` if the given ``namespace`` or ``resource_group_id`` is fenced."""
    tombstone = await find_tombstone(
        session, namespace=namespace, resource_group_id=resource_group_id
    )
    if tombstone is not None:
        raise TombstonedError(
            f"Scope {tombstone.scope_type}:{tombstone.scope_id} is tombstoned",
            details={"scope_type": tombstone.scope_type, "scope_id": tombstone.scope_id},
        )


async def purge_tombstoned_scope(
    session: AsyncSession,
    *,
    scope_type: TombstoneScopeType,
    scope_id: str,
    now: datetime | None = None,
) -> dict[str, int]:
    """Execute Stage 3 physical deletion for an existing tombstone scope.

    Requires the tombstone to exist beforehand (raises ``NotFoundError``
    otherwise) so resurrection is fenced prior to physical deletion. Cleans up
    all owned records, cross-channel ``kaly_channel_members`` entries
    referencing purged Threads, and invalidates any external ``machine_local``
    Checkpoints referencing purged Machines. Stamps ``tombstone.purged_at`` and
    returns per-table deletion counts.
    """
    _require_valid_choice(scope_type, VALID_TOMBSTONE_SCOPE_TYPES, "scope_type")
    tombstone = await _get_or_404(
        session,
        Tombstone,
        (scope_type, scope_id),
        label="Tombstone",
        id_field="scope",
        for_update=True,
    )

    if scope_type == "resource_group":
        rg_ids = [scope_id]
    else:
        rg_ids = list(
            (
                await session.execute(
                    select(col(ResourceGroup.resource_group_id)).where(
                        col(ResourceGroup.namespace) == scope_id
                    )
                )
            )
            .scalars()
            .all()
        )

    counts: dict[str, int] = {
        "pending_actions": 0,
        "tool_effects": 0,
        "thread_checkpoints": 0,
        "thread_events": 0,
        "control_signals": 0,
        "inbox_deliveries": 0,
        "thread_machines": 0,
        "channel_messages": 0,
        "channel_members": 0,
        "threads": 0,
        "channels": 0,
        "machines": 0,
        "snapshots": 0,
        "resource_groups": 0,
    }

    ts = _utcnow(now)
    if rg_ids:
        thread_ids = list(
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(col(Thread.resource_group_id).in_(rg_ids))
                )
            )
            .scalars()
            .all()
        )
        channel_ids = list(
            (
                await session.execute(
                    select(col(Channel.channel_id)).where(
                        col(Channel.resource_group_id).in_(rg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        machine_ids = list(
            (
                await session.execute(
                    select(col(Machine.machine_id)).where(
                        col(Machine.resource_group_id).in_(rg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )

        # Invalidate and unlink any external machine_local checkpoints pointing at purged Machines.
        await _invalidate_machine_checkpoints(
            session,
            machine_ids=machine_ids,
            reason="host_machine_purged",
            ts=ts,
            clear_host_machine_id=True,
        )

        if thread_ids:
            for key, model, col_ref in (
                ("pending_actions", PendingAction, col(PendingAction.thread_id)),
                ("tool_effects", ToolEffect, col(ToolEffect.thread_id)),
                ("thread_checkpoints", ThreadCheckpoint, col(ThreadCheckpoint.thread_id)),
                ("thread_events", ThreadEvent, col(ThreadEvent.thread_id)),
                ("control_signals", ControlSignal, col(ControlSignal.thread_id)),
                ("inbox_deliveries", InboxDelivery, col(InboxDelivery.target_thread_id)),
            ):
                res = await session.execute(
                    sa.delete(model)
                    .where(col_ref.in_(thread_ids))
                    .execution_options(synchronize_session="fetch")
                )
                counts[key] += _rowcount(res)

        mount_predicates: list[Any] = []
        if thread_ids:
            mount_predicates.append(col(ThreadMachine.thread_id).in_(thread_ids))
        if machine_ids:
            mount_predicates.append(col(ThreadMachine.machine_id).in_(machine_ids))
        if mount_predicates:
            res = await session.execute(
                sa.delete(ThreadMachine)
                .where(sa.or_(*mount_predicates))
                .execution_options(synchronize_session="fetch")
            )
            counts["thread_machines"] += _rowcount(res)

        if channel_ids:
            res_msg = await session.execute(
                sa.delete(ChannelMessage)
                .where(col(ChannelMessage.channel_id).in_(channel_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["channel_messages"] += _rowcount(res_msg)

        # Remove both members of purged channels AND cross-channel edges pointing at purged Threads.
        member_predicates: list[Any] = []
        if channel_ids:
            member_predicates.append(col(ChannelMember.channel_id).in_(channel_ids))
        if thread_ids:
            member_predicates.append(
                sa.and_(
                    col(ChannelMember.actor_kind) == "thread",
                    col(ChannelMember.actor_id).in_(thread_ids),
                )
            )
        if member_predicates:
            res_mem = await session.execute(
                sa.delete(ChannelMember)
                .where(sa.or_(*member_predicates))
                .execution_options(synchronize_session="fetch")
            )
            counts["channel_members"] += _rowcount(res_mem)

        if thread_ids:
            res = await session.execute(
                sa.delete(Thread)
                .where(col(Thread.thread_id).in_(thread_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["threads"] += _rowcount(res)

        if channel_ids:
            res = await session.execute(
                sa.delete(Channel)
                .where(col(Channel.channel_id).in_(channel_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["channels"] += _rowcount(res)

        if machine_ids:
            res = await session.execute(
                sa.delete(Machine)
                .where(col(Machine.machine_id).in_(machine_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["machines"] += _rowcount(res)

        res_rg = await session.execute(
            sa.delete(ResourceGroup)
            .where(col(ResourceGroup.resource_group_id).in_(rg_ids))
            .execution_options(synchronize_session="fetch")
        )
        counts["resource_groups"] += _rowcount(res_rg)

    # Always purge logical Snapshots in the tombstoned scope even if RG rows were already gone.
    if scope_type == "namespace":
        snap_pred: Any = col(MachineSnapshot.namespace) == scope_id
    else:
        snap_pred = col(MachineSnapshot.resource_group_id) == scope_id
    res_snap = await session.execute(
        sa.delete(MachineSnapshot)
        .where(snap_pred)
        .execution_options(synchronize_session="fetch")
    )
    counts["snapshots"] += _rowcount(res_snap)

    tombstone.purged_at = ts
    await session.flush()
    return counts


# ---------------------------------------------------------------------------
# ResourceGroups & Anti-Loop Credits
# ---------------------------------------------------------------------------


async def create_resource_group(
    session: AsyncSession,
    *,
    namespace: str = "default",
    resource_group_id: str | None = None,
    auto_wake_credit_limit: int | None = None,
    credit_pool_group_id: str | None = None,
    auto_wake_paused: bool = False,
    now: datetime | None = None,
) -> ResourceGroup:
    """Create a flat logical ResourceGroup after verifying tombstone fences."""
    rg_id = resource_group_id or new_id("rg")
    await assert_not_tombstoned(session, namespace=namespace, resource_group_id=rg_id)
    if auto_wake_credit_limit is not None and auto_wake_credit_limit < 0:
        raise ConflictError(
            "auto_wake_credit_limit must be >= 0 or null",
            code="invalid_state",
            details={"auto_wake_credit_limit": auto_wake_credit_limit},
        )
    ts = _utcnow(now)
    rg = ResourceGroup(
        resource_group_id=rg_id,
        namespace=namespace,
        status="active",
        auto_wake_credit_limit=auto_wake_credit_limit,
        auto_wake_credits=auto_wake_credit_limit,
        credit_pool_group_id=credit_pool_group_id or rg_id,
        auto_wake_paused=auto_wake_paused,
        created_at=ts,
        updated_at=ts,
    )
    session.add(rg)
    await session.flush()
    return rg


async def get_resource_group(
    session: AsyncSession, resource_group_id: str
) -> ResourceGroup | None:
    """Fetch a ResourceGroup by primary key, or ``None`` if absent."""
    return await session.get(ResourceGroup, resource_group_id)


async def update_resource_group_credits(
    session: AsyncSession,
    resource_group_id: str,
    *,
    auto_wake_credit_limit: int | None | _UnsetType = UNSET,
    auto_wake_credits: int | None | _UnsetType = UNSET,
    auto_wake_paused: bool | _UnsetType = UNSET,
    cascade_cancel_running: bool = False,
    now: datetime | None = None,
) -> ResourceGroup:
    """Update credit limit, remaining credits, or emergency kill switch on an active group.

    Side effects & clamping rules:
    - Omitted fields default to ``UNSET`` and are left unchanged; passing
      ``auto_wake_credit_limit=None`` disables the cap and also clears
      ``auto_wake_credits`` unless ``auto_wake_credits`` is explicitly supplied.
    - Updating ``auto_wake_credit_limit`` to an integer initializes ``None``
      credits to the new limit or clamps existing credits to ``<= limit`` unless
      ``auto_wake_credits`` is explicitly supplied.
    - When ``auto_wake_paused`` becomes ``True`` and ``cascade_cancel_running=True``,
      inserts ``cancel(mode="force", reason="auto_wake_paused")`` control signals
      for every currently ``running`` Thread owned by the group.
    """
    rg = await _get_or_404(
        session,
        ResourceGroup,
        resource_group_id,
        label="ResourceGroup",
        id_field="resource_group_id",
        for_update=True,
    )
    if rg.status != "active":
        raise ConflictError(
            f"ResourceGroup '{resource_group_id}' is '{rg.status}'",
            code="invalid_state",
            details={"resource_group_id": resource_group_id, "status": rg.status},
        )

    ts = _utcnow(now)
    if not isinstance(auto_wake_credit_limit, _UnsetType):
        if auto_wake_credit_limit is not None and auto_wake_credit_limit < 0:
            raise ConflictError(
                "auto_wake_credit_limit must be >= 0 or null", code="invalid_state"
            )
        rg.auto_wake_credit_limit = auto_wake_credit_limit
        if auto_wake_credit_limit is None and isinstance(auto_wake_credits, _UnsetType):
            rg.auto_wake_credits = None
        elif auto_wake_credit_limit is not None and isinstance(auto_wake_credits, _UnsetType):
            if rg.auto_wake_credits is None:
                rg.auto_wake_credits = auto_wake_credit_limit
            else:
                rg.auto_wake_credits = min(rg.auto_wake_credits, auto_wake_credit_limit)
    if not isinstance(auto_wake_credits, _UnsetType):
        if auto_wake_credits is not None and auto_wake_credits < 0:
            raise ConflictError("auto_wake_credits must be >= 0 or null", code="invalid_state")
        rg.auto_wake_credits = auto_wake_credits
    if not isinstance(auto_wake_paused, _UnsetType):
        rg.auto_wake_paused = auto_wake_paused
    rg.updated_at = ts

    if rg.auto_wake_paused and cascade_cancel_running:
        running_threads = (
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(
                        col(Thread.resource_group_id) == resource_group_id,
                        col(Thread.status) == "running",
                    )
                )
            )
            .scalars()
            .all()
        )
        for tid in running_threads:
            session.add(
                ControlSignal(
                    signal_id=new_id("sig"),
                    thread_id=tid,
                    kind="cancel",
                    status="pending",
                    payload_json={"mode": "force", "reason": "auto_wake_paused"},
                    created_at=ts,
                )
            )

    await session.flush()
    return rg


async def decrement_auto_wake_credit(
    session: AsyncSession,
    target_resource_group_id: str,
    *,
    now: datetime | None = None,
) -> CreditDecrementResult:
    """Atomically check ``auto_wake_paused`` and decrement ``credit_pool_group_id``.

    Enforces Design 03 §5.2:
    - If either the target group or its credit pool group has ``auto_wake_paused``,
      returns ``allowed=False, reason="auto_wake_paused"``.
    - If the credit pool group has ``auto_wake_credit_limit IS NULL``, skips
      credit deduction and returns ``allowed=True, remaining_credits=None``.
    - Otherwise atomically decrements ``auto_wake_credits`` by 1 when ``> 0`` and
      returns ``allowed=False, reason="auto_wake_exhausted"`` when depleted.
    """
    target_rg = await _get_or_404(
        session,
        ResourceGroup,
        target_resource_group_id,
        label="ResourceGroup",
        id_field="resource_group_id",
    )
    if target_rg.auto_wake_paused:
        return CreditDecrementResult(
            allowed=False,
            remaining_credits=target_rg.auto_wake_credits,
            reason="auto_wake_paused",
        )

    pool_id = target_rg.credit_pool_group_id
    pool_rg = (
        target_rg
        if pool_id == target_rg.resource_group_id
        else await _get_or_404(
            session,
            ResourceGroup,
            pool_id,
            label="Credit pool ResourceGroup",
            id_field="credit_pool_group_id",
        )
    )
    if pool_rg.auto_wake_paused:
        return CreditDecrementResult(
            allowed=False,
            remaining_credits=pool_rg.auto_wake_credits,
            reason="auto_wake_paused",
        )
    if pool_rg.auto_wake_credit_limit is None:
        return CreditDecrementResult(allowed=True, remaining_credits=None, reason=None)

    ts = _utcnow(now)
    update_stmt = (
        sa.update(ResourceGroup)
        .where(
            col(ResourceGroup.resource_group_id) == pool_id,
            col(ResourceGroup.auto_wake_paused).is_(False),
            col(ResourceGroup.auto_wake_credits) > 0,
        )
        .values(
            auto_wake_credits=col(ResourceGroup.auto_wake_credits) - 1,
            updated_at=ts,
        )
        .returning(col(ResourceGroup.auto_wake_credits))
        .execution_options(synchronize_session="fetch")
    )
    remaining = (await session.execute(update_stmt)).scalar_one_or_none()
    if remaining is not None:
        return CreditDecrementResult(allowed=True, remaining_credits=remaining, reason=None)

    await session.refresh(pool_rg)
    reason = "auto_wake_paused" if pool_rg.auto_wake_paused else "auto_wake_exhausted"
    return CreditDecrementResult(
        allowed=False,
        remaining_credits=pool_rg.auto_wake_credits,
        reason=reason,
    )


async def reset_auto_wake_credits(
    session: AsyncSession,
    resource_group_id: str,
    *,
    now: datetime | None = None,
) -> ResourceGroup:
    """Restore ``auto_wake_credits`` to ``auto_wake_credit_limit`` on the group's credit pool."""
    rg = await _get_or_404(
        session,
        ResourceGroup,
        resource_group_id,
        label="ResourceGroup",
        id_field="resource_group_id",
    )
    pool_rg = await _get_or_404(
        session,
        ResourceGroup,
        rg.credit_pool_group_id,
        label="Credit pool ResourceGroup",
        id_field="credit_pool_group_id",
        for_update=True,
    )
    if pool_rg.auto_wake_credit_limit is not None:
        pool_rg.auto_wake_credits = pool_rg.auto_wake_credit_limit
        pool_rg.updated_at = _utcnow(now)
        await session.flush()
    return pool_rg


async def retire_resource_group(
    session: AsyncSession,
    resource_group_id: str,
    *,
    now: datetime | None = None,
) -> RetireResourceGroupResult:
    """Idempotently execute Stage 2 synchronous retirement for a ResourceGroup.

    - Transitions the RG to ``retired``, owned Channels/Threads to ``archived``,
      and owned active Machines to ``retired`` (queued for Worker GC destruction).
    - For currently ``running`` owned Threads, inserts
      ``cancel(mode="force", reason="retired")`` control signals, bumps
      ``fencing_token``, and clears lease fields so stale Workers cannot
      resurrect archived Threads.
    - Force-detaches all mounts on owned Machines (including cross-group borrowers)
      and invalidates any ``locality="machine_local"`` Checkpoints pointing at
      owned Machines.
    - Detaches mounts held by owned Threads on borrowed external Machines without
      mutating those external Machines (single-owner invariant, LD-7 / LD-12).
    """
    rg = await _get_or_404(
        session,
        ResourceGroup,
        resource_group_id,
        label="ResourceGroup",
        id_field="resource_group_id",
        for_update=True,
    )

    ts = _utcnow(now)
    rg.status = "retired"
    if rg.retired_at is None:
        rg.retired_at = ts
    rg.updated_at = ts

    channels = list(
        (
            await session.execute(
                select(Channel)
                .where(col(Channel.resource_group_id) == resource_group_id)
                .order_by(col(Channel.channel_id).asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    archived_channel_ids: list[str] = []
    for ch in channels:
        if ch.status != "archived":
            ch.status = "archived"
            ch.archived_at = ch.archived_at or ts
            ch.updated_at = ts
            archived_channel_ids.append(ch.channel_id)

    threads = list(
        (
            await session.execute(
                select(Thread)
                .where(col(Thread.resource_group_id) == resource_group_id)
                .order_by(col(Thread.thread_id).asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    owned_thread_ids = [t.thread_id for t in threads]
    archived_thread_ids, cancelled_thread_ids = _archive_threads(
        session, threads, cancel_reason="retired", ts=ts
    )

    machines = list(
        (
            await session.execute(
                select(Machine)
                .where(col(Machine.resource_group_id) == resource_group_id)
                .order_by(col(Machine.machine_id).asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    owned_machine_ids = [m.machine_id for m in machines]
    retired_machine_ids: list[str] = []
    detached_machine_ids: list[str] = []
    for machine in machines:
        if machine.status == "active":
            machine.awake_until = None
            machine.updated_at = ts
            if machine.ownership_mode == "attached":
                machine.status = "detached"
                machine.detached_at = machine.detached_at or ts
                machine.next_gc_at = None
                detached_machine_ids.append(machine.machine_id)
            else:
                machine.status = "retired"
                machine.retired_at = machine.retired_at or ts
                machine.next_gc_at = machine.next_gc_at or ts
                retired_machine_ids.append(machine.machine_id)

    detached_mount_count = 0
    mount_predicates: list[Any] = []
    if owned_machine_ids:
        mount_predicates.append(col(ThreadMachine.machine_id).in_(owned_machine_ids))
    if owned_thread_ids:
        mount_predicates.append(col(ThreadMachine.thread_id).in_(owned_thread_ids))
    if mount_predicates:
        del_res = await session.execute(
            sa.delete(ThreadMachine)
            .where(sa.or_(*mount_predicates))
            .execution_options(synchronize_session="fetch")
        )
        detached_mount_count = _rowcount(del_res)

    invalidated_checkpoint_count = 0
    if retired_machine_ids:
        invalidated_checkpoint_count += await _invalidate_machine_checkpoints(
            session,
            machine_ids=retired_machine_ids,
            reason="host_machine_retired",
            ts=ts,
            clear_host_machine_id=True,
        )
    if detached_machine_ids:
        invalidated_checkpoint_count += await _invalidate_machine_checkpoints(
            session,
            machine_ids=detached_machine_ids,
            reason="host_machine_detached",
            ts=ts,
            clear_host_machine_id=True,
        )

    await session.flush()
    return RetireResourceGroupResult(
        resource_group=rg,
        archived_channel_ids=tuple(archived_channel_ids),
        archived_thread_ids=archived_thread_ids,
        retired_machine_ids=tuple(retired_machine_ids),
        detached_machine_ids=tuple(detached_machine_ids),
        cancelled_thread_ids=cancelled_thread_ids,
        detached_mount_count=detached_mount_count,
        invalidated_checkpoint_count=invalidated_checkpoint_count,
    )


# ---------------------------------------------------------------------------
# Machines & Mounts
# ---------------------------------------------------------------------------


async def create_machine(
    session: AsyncSession,
    *,
    resource_group_id: str,
    backend_type: str,
    machine_ref: str,
    machine_id: str | None = None,
    ownership_mode: MachineOwnershipMode = "managed",
    parent_machine_id: str | None = None,
    base_snapshot_id: str | None = None,
    access_mode: MachineAccessMode = "concurrent",
    allow_cross_group_mount: bool = False,
    awake_until: datetime | None = None,
    now: datetime | None = None,
) -> Machine:
    """Register a logical Machine owned by an active, non-tombstoned ResourceGroup."""
    _require_valid_choice(access_mode, VALID_MACHINE_ACCESS_MODES, "access_mode")
    _require_valid_choice(ownership_mode, VALID_MACHINE_OWNERSHIP_MODES, "ownership_mode")
    rg = await _require_active_rg(session, resource_group_id, action="create Machine in")
    ts = _utcnow(now)
    machine = Machine(
        machine_id=machine_id or new_id("m"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        backend_type=backend_type,
        ownership_mode=ownership_mode,
        machine_ref=machine_ref,
        parent_machine_id=parent_machine_id,
        base_snapshot_id=base_snapshot_id,
        access_mode=access_mode,
        allow_cross_group_mount=allow_cross_group_mount,
        status="active",
        last_used_at=ts,
        awake_until=_utcnow(awake_until) if awake_until is not None else None,
        created_at=ts,
        updated_at=ts,
    )
    session.add(machine)
    await session.flush()
    return machine


async def get_machine(session: AsyncSession, machine_id: str) -> Machine | None:
    """Fetch a Machine by primary key, or ``None`` if absent."""
    return await session.get(Machine, machine_id)


async def list_machines(session: AsyncSession, resource_group_id: str) -> list[Machine]:
    """List all Machines owned by ``resource_group_id`` ordered by creation time."""
    stmt = (
        select(Machine)
        .where(col(Machine.resource_group_id) == resource_group_id)
        .order_by(col(Machine.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def update_machine_keep_awake(
    session: AsyncSession,
    machine_id: str,
    *,
    awake_until: datetime | None,
    now: datetime | None = None,
) -> Machine:
    """Set or clear ``awake_until`` on an active Machine and refresh ``last_used_at``."""
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )
    if machine.status != "active":
        raise ConflictError(
            f"Machine '{machine_id}' is '{machine.status}'",
            code="invalid_state",
            details={"machine_id": machine_id, "status": machine.status},
        )
    ts = _utcnow(now)
    machine.awake_until = _utcnow(awake_until) if awake_until is not None else None
    machine.last_used_at = ts
    machine.updated_at = ts
    await session.flush()
    return machine


async def retire_machine(
    session: AsyncSession,
    machine_id: str,
    *,
    now: datetime | None = None,
) -> RetireMachineResult:
    """Idempotently retire (``managed``) or detach (``attached``) a single Machine.

    - ``ownership_mode == "managed"``: transitions ``active -> retired`` and
      queues Worker GC physical destruction (``next_gc_at = now``), without
      regressing an already ``destroyed`` Machine.
    - ``ownership_mode == "attached"``: synchronously transitions
      ``active -> detached`` (``detached_at = now``, ``next_gc_at = None``),
      never queuing physical destruction of the external host.
    - In both modes, force-detaches all mounts (including cross-group borrowers)
      and invalidates any ``locality="machine_local"`` Checkpoints referencing
      ``machine_id`` while preserving ``Thread`` and ``Channel`` liveness.
    """
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )

    ts = _utcnow(now)
    is_attached = machine.ownership_mode == "attached"
    if machine.status == "active":
        machine.awake_until = None
        machine.updated_at = ts
        if is_attached:
            machine.status = "detached"
            machine.detached_at = machine.detached_at or ts
            machine.next_gc_at = None
        else:
            machine.status = "retired"
            machine.retired_at = machine.retired_at or ts
            machine.next_gc_at = machine.next_gc_at or ts

    detached_rows = (
        (
            await session.execute(
                sa.delete(ThreadMachine)
                .where(col(ThreadMachine.machine_id) == machine_id)
                .returning(col(ThreadMachine.thread_id))
                .execution_options(synchronize_session="fetch")
            )
        )
        .scalars()
        .all()
    )

    invalidated_count = await _invalidate_machine_checkpoints(
        session,
        machine_ids=[machine_id],
        reason="host_machine_detached" if is_attached else "host_machine_retired",
        ts=ts,
        clear_host_machine_id=True,
    )
    await session.flush()
    return RetireMachineResult(
        machine=machine,
        detached_thread_ids=tuple(detached_rows),
        invalidated_checkpoint_count=invalidated_count,
    )


async def mark_machine_destroyed(
    session: AsyncSession,
    machine_id: str,
    *,
    now: datetime | None = None,
) -> Machine:
    """Mark a retired Machine physically destroyed after backend confirmation."""
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )
    ts = _utcnow(now)
    machine.status = "destroyed"
    machine.retired_at = machine.retired_at or ts
    machine.destroyed_at = machine.destroyed_at or ts
    machine.next_gc_at = None
    machine.gc_last_error = None
    machine.updated_at = ts
    await session.flush()
    return machine


async def record_machine_gc_failure(
    session: AsyncSession,
    machine_id: str,
    *,
    error: str,
    next_gc_at: datetime,
    now: datetime | None = None,
) -> Machine:
    """Increment GC retry attempts and schedule backoff on a retired Machine."""
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )
    machine.gc_attempts += 1
    machine.gc_last_error = error
    machine.next_gc_at = _utcnow(next_gc_at)
    machine.updated_at = _utcnow(now)
    await session.flush()
    return machine


async def list_machines_due_for_gc(
    session: AsyncSession,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> list[Machine]:
    """Select retired ``managed`` Machines whose ``next_gc_at`` is due using ``SKIP LOCKED``."""
    ts = _utcnow(now)
    stmt = (
        select(Machine)
        .where(
            col(Machine.ownership_mode) == "managed",
            col(Machine.status) == "retired",
            sa.or_(col(Machine.next_gc_at).is_(None), col(Machine.next_gc_at) <= ts),
        )
        .order_by(col(Machine.next_gc_at).asc().nullsfirst())
        .with_for_update(skip_locked=True)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_idle_machines_for_stop(
    session: AsyncSession,
    *,
    backend_types: Sequence[str],
    idle_before: datetime,
    limit: int = 50,
    now: datetime | None = None,
    after_last_used_at: datetime | None = None,
    after_machine_id: str | None = None,
) -> list[Machine]:
    """Select active ``managed`` Machines eligible for the Generalized Worker Idle Stopper."""
    if not backend_types:
        return []
    ts = _utcnow(now)
    cutoff = _utcnow(idle_before)
    conditions: list[Any] = [
        col(Machine.ownership_mode) == "managed",
        col(Machine.status) == "active",
        col(Machine.backend_type).in_(list(backend_types)),
        col(Machine.last_used_at) < cutoff,
        sa.or_(col(Machine.awake_until).is_(None), col(Machine.awake_until) < ts),
    ]
    if after_last_used_at is not None and after_machine_id is not None:
        cursor_ts = _utcnow(after_last_used_at)
        conditions.append(
            sa.or_(
                col(Machine.last_used_at) > cursor_ts,
                sa.and_(
                    col(Machine.last_used_at) == cursor_ts,
                    col(Machine.machine_id) > after_machine_id,
                ),
            )
        )
    stmt = (
        select(Machine)
        .where(*conditions)
        .order_by(col(Machine.last_used_at).asc(), col(Machine.machine_id).asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Logical Snapshots (kaly_snapshots)
# ---------------------------------------------------------------------------


async def create_snapshot_record(
    session: AsyncSession,
    *,
    namespace: str,
    resource_group_id: str,
    backend_type: str,
    snapshot_ref: str,
    actual_fidelity: SnapshotFidelity,
    source_machine_id: str | None = None,
    snapshot_id: str | None = None,
    label: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> MachineSnapshot:
    """Persist an immutable logical Snapshot fork-point record."""
    _require_valid_choice(actual_fidelity, VALID_SNAPSHOT_FIDELITIES, "actual_fidelity")
    await assert_not_tombstoned(
        session, namespace=namespace, resource_group_id=resource_group_id
    )
    ts = _utcnow(now)
    record = MachineSnapshot(
        snapshot_id=snapshot_id or new_id("snap"),
        namespace=namespace,
        resource_group_id=resource_group_id,
        source_machine_id=source_machine_id,
        backend_type=backend_type,
        snapshot_ref=snapshot_ref,
        actual_fidelity=actual_fidelity,
        label=label,
        metadata_json=dict(metadata) if metadata is not None else {},
        created_at=ts,
    )
    session.add(record)
    await session.flush()
    return record


async def get_snapshot_record(
    session: AsyncSession, snapshot_id: str
) -> MachineSnapshot | None:
    """Fetch a logical ``MachineSnapshot`` by ``snapshot_id``, or ``None``."""
    return await session.get(MachineSnapshot, snapshot_id)


async def delete_snapshot_record(session: AsyncSession, snapshot_id: str) -> MachineSnapshot | None:
    """Delete and return a logical ``MachineSnapshot`` record if present, else ``None``."""
    record = await session.get(MachineSnapshot, snapshot_id, with_for_update=True)
    if record is None:
        return None
    await session.delete(record)
    await session.flush()
    return record


async def mount_machine(
    session: AsyncSession,
    *,
    thread_id: str,
    machine_id: str,
    alias: str,
    is_default: bool = False,
    is_execution_host: bool = False,
    permissions: MountPermissions = "rw",
    now: datetime | None = None,
) -> ThreadMachine:
    """Mount a Machine onto a Thread enforcing isolation and execution-host invariants.

    - Same-group isolation by default; cross-group mounting requires
      ``machine.allow_cross_group_mount == True`` AND
      ``thread.namespace == machine.namespace`` (otherwise ``ForbiddenError``).
    - ``is_execution_host=True`` requires ``permissions == "rw"`` and at most one
      execution host mount per Thread.
    - When ``is_default=True``, clears ``is_default`` on any prior default mount
      of ``thread_id``.
    """
    _require_valid_choice(permissions, VALID_MOUNT_PERMISSIONS, "permissions")
    if is_execution_host and permissions != "rw":
        raise ConflictError(
            "Execution host mount requires 'rw' permissions",
            code="invalid_state",
            details={"thread_id": thread_id, "machine_id": machine_id, "permissions": permissions},
        )

    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )

    await assert_not_tombstoned(
        session, namespace=thread.namespace, resource_group_id=thread.resource_group_id
    )
    await assert_not_tombstoned(
        session, namespace=machine.namespace, resource_group_id=machine.resource_group_id
    )
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    if machine.status != "active":
        raise ConflictError(
            f"Machine '{machine_id}' is '{machine.status}'",
            code="invalid_state",
            details={"machine_id": machine_id, "status": machine.status},
        )

    if thread.resource_group_id != machine.resource_group_id:
        if not machine.allow_cross_group_mount or thread.namespace != machine.namespace:
            raise ForbiddenError(
                f"Machine '{machine_id}' cannot be mounted across ResourceGroups onto "
                f"Thread '{thread_id}'",
                code="cross_group_mount_forbidden",
                details={
                    "thread_id": thread_id,
                    "thread_rg": thread.resource_group_id,
                    "thread_namespace": thread.namespace,
                    "machine_id": machine_id,
                    "machine_rg": machine.resource_group_id,
                    "machine_namespace": machine.namespace,
                    "allow_cross_group_mount": machine.allow_cross_group_mount,
                },
            )

    existing_mounts = list(
        (
            await session.execute(
                select(ThreadMachine).where(col(ThreadMachine.thread_id) == thread_id)
            )
        )
        .scalars()
        .all()
    )
    for existing in existing_mounts:
        if existing.machine_id == machine_id:
            raise ConflictError(
                f"Machine '{machine_id}' is already mounted on Thread '{thread_id}'",
                code="duplicate",
                details={"thread_id": thread_id, "machine_id": machine_id},
            )
        if existing.alias == alias:
            raise ConflictError(
                f"Mount alias '{alias}' is already used on Thread '{thread_id}'",
                code="duplicate",
                details={"thread_id": thread_id, "alias": alias},
            )
        if is_execution_host and existing.is_execution_host:
            raise ConflictError(
                f"Thread '{thread_id}' already has an execution host mount",
                code="duplicate",
                details={"thread_id": thread_id, "existing_machine_id": existing.machine_id},
            )

    if is_default:
        for existing in existing_mounts:
            if existing.is_default:
                existing.is_default = False

    mount = ThreadMachine(
        thread_id=thread_id,
        machine_id=machine_id,
        alias=alias,
        is_default=is_default,
        is_execution_host=is_execution_host,
        permissions=permissions,
        mounted_at=_utcnow(now),
    )
    session.add(mount)
    await session.flush()
    return mount


async def unmount_machine(
    session: AsyncSession,
    *,
    thread_id: str,
    machine_id: str,
    now: datetime | None = None,
) -> bool:
    """Detach a Machine mount from a Thread without destroying the Machine.

    If any ``locality="machine_local"`` Checkpoints for ``thread_id`` referenced
    ``machine_id``, marks them ``invalidated`` (``invalidated_reason="host_machine_detached"``)
    so the next wake rebuilds context cleanly.
    """
    del_res = await session.execute(
        sa.delete(ThreadMachine)
        .where(
            col(ThreadMachine.thread_id) == thread_id,
            col(ThreadMachine.machine_id) == machine_id,
        )
        .execution_options(synchronize_session="fetch")
    )
    removed = _rowcount(del_res) > 0
    if removed:
        await _invalidate_machine_checkpoints(
            session,
            machine_ids=[machine_id],
            reason="host_machine_detached",
            ts=_utcnow(now),
            thread_id=thread_id,
            clear_host_machine_id=True,
        )
        await session.flush()
    return removed


async def list_thread_machines(session: AsyncSession, thread_id: str) -> list[ThreadMachine]:
    """List all Machine mounts on a Thread ordered by mount timestamp."""
    stmt = (
        select(ThreadMachine)
        .where(col(ThreadMachine.thread_id) == thread_id)
        .order_by(col(ThreadMachine.mounted_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Channels & Members
# ---------------------------------------------------------------------------


async def create_channel(
    session: AsyncSession,
    *,
    resource_group_id: str,
    channel_id: str | None = None,
    dispatch_policy: ChannelDispatchPolicy = "mention_only",
    default_responder: str | None = None,
    initial_members: Sequence[tuple[str, str, ChannelMemberRole]] = (),
    now: datetime | None = None,
) -> Channel:
    """Create a homogeneous scoped Channel inside an active ResourceGroup."""
    _require_valid_choice(dispatch_policy, VALID_CHANNEL_DISPATCH_POLICIES, "dispatch_policy")
    rg = await _require_active_rg(session, resource_group_id, action="create Channel in")

    ts = _utcnow(now)
    channel = Channel(
        channel_id=channel_id or new_id("ch"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        status="active",
        dispatch_policy=dispatch_policy,
        default_responder=default_responder,
        last_seq=0,
        created_at=ts,
        updated_at=ts,
    )
    session.add(channel)
    await session.flush()

    for actor_kind, actor_id, role in initial_members:
        await upsert_channel_member(
            session,
            channel_id=channel.channel_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            role=role,
            now=ts,
        )
    return channel


async def get_channel(session: AsyncSession, channel_id: str) -> Channel | None:
    """Fetch a Channel by primary key, or ``None`` if absent."""
    return await session.get(Channel, channel_id)


async def update_channel(
    session: AsyncSession,
    channel_id: str,
    *,
    dispatch_policy: ChannelDispatchPolicy | _UnsetType = UNSET,
    default_responder: str | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> Channel:
    """Update dispatch policy or default responder on an active Channel."""
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    if channel.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )
    if not isinstance(dispatch_policy, _UnsetType):
        _require_valid_choice(dispatch_policy, VALID_CHANNEL_DISPATCH_POLICIES, "dispatch_policy")
        channel.dispatch_policy = dispatch_policy
    if not isinstance(default_responder, _UnsetType):
        channel.default_responder = default_responder
    channel.updated_at = _utcnow(now)
    await session.flush()
    return channel


async def archive_channel(
    session: AsyncSession,
    channel_id: str,
    *,
    now: datetime | None = None,
) -> ArchiveChannelResult:
    """Idempotently archive a Channel and cascade-archive its attached Threads.

    Acquires row locks in ``Channel -> Thread`` order, fences any running
    attached Threads, and emits ``cancel(mode="force", reason="channel_archived")``.
    """
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    ts = _utcnow(now)
    if channel.status != "archived":
        channel.status = "archived"
        channel.archived_at = channel.archived_at or ts
        channel.updated_at = ts

    threads = list(
        (
            await session.execute(
                select(Thread)
                .where(col(Thread.channel_id) == channel_id)
                .order_by(col(Thread.thread_id).asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    archived_thread_ids, cancelled_thread_ids = _archive_threads(
        session, threads, cancel_reason="channel_archived", ts=ts
    )

    await session.flush()
    return ArchiveChannelResult(
        channel=channel,
        archived_thread_ids=archived_thread_ids,
        cancelled_thread_ids=cancelled_thread_ids,
    )


async def upsert_channel_member(
    session: AsyncSession,
    *,
    channel_id: str,
    actor_kind: str,
    actor_id: str,
    role: ChannelMemberRole,
    now: datetime | None = None,
) -> ChannelMember:
    """Register or update an explicit member role in ``kaly_channel_members``.

    Enforces channel liveness and Thread ownership boundaries:
    - Thread roles ``member | moderator | direct`` require the Thread to belong
      to ``channel_id``.
    - Cross-channel Thread roles ``external_sender | observer`` require the
      Thread to share ``channel.namespace``.
    """
    _require_valid_choice(role, VALID_CHANNEL_MEMBER_ROLES, "role")
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id"
    )
    if channel.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )
    if actor_kind == "thread":
        thread = await _get_or_404(
            session, Thread, actor_id, label="Thread", id_field="thread_id"
        )
        if role in VALID_THREAD_CHANNEL_ROLES and thread.channel_id != channel_id:
            raise ForbiddenError(
                f"Thread '{actor_id}' belongs to Channel '{thread.channel_id}', not '{channel_id}'",
                code="cross_channel_role_forbidden",
                details={"thread_id": actor_id, "channel_id": channel_id, "role": role},
            )
        if role in ("external_sender", "observer") and thread.namespace != channel.namespace:
            raise ForbiddenError(
                f"Thread '{actor_id}' cannot cross namespace boundaries into '{channel_id}'",
                code="cross_namespace_forbidden",
                details={"thread_id": actor_id, "channel_id": channel_id},
            )

    ts = _utcnow(now)
    insert_stmt = (
        pg_insert(ChannelMember)
        .values(
            channel_id=channel_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            role=role,
            created_at=ts,
            updated_at=ts,
        )
        .on_conflict_do_update(
            index_elements=["channel_id", "actor_kind", "actor_id"],
            set_={"role": role, "updated_at": ts},
        )
        .returning(ChannelMember)
    )
    stmt = (
        select(ChannelMember)
        .from_statement(insert_stmt)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one()


async def remove_channel_member(
    session: AsyncSession,
    *,
    channel_id: str,
    actor_kind: str,
    actor_id: str,
) -> bool:
    """Remove a membership row from ``kaly_channel_members``."""
    res = await session.execute(
        sa.delete(ChannelMember)
        .where(
            col(ChannelMember.channel_id) == channel_id,
            col(ChannelMember.actor_kind) == actor_kind,
            col(ChannelMember.actor_id) == actor_id,
        )
        .execution_options(synchronize_session="fetch")
    )
    return _rowcount(res) > 0


async def list_channel_members(session: AsyncSession, channel_id: str) -> list[ChannelMember]:
    """List all explicit members registered on ``channel_id``."""
    stmt = (
        select(ChannelMember)
        .where(col(ChannelMember.channel_id) == channel_id)
        .order_by(col(ChannelMember.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


async def create_thread(
    session: AsyncSession,
    *,
    resource_group_id: str | None = None,
    channel_id: str | None = None,
    channel_role: ThreadChannelRole | None = None,
    thread_id: str | None = None,
    namespace: str | None = None,
    profile_id: str | None = None,
    addressing_mode: ThreadAddressingMode = "strict_addressed",
    harness_config: Mapping[str, Any] | None = None,
    inline_runtime_config: Mapping[str, Any] | None = None,
    auto_wake_credit_limit: int | None = None,
    credit_pool_group_id: str | None = None,
    now: datetime | None = None,
) -> Thread:
    """Create a Thread bound N:1 to a same-group Channel with an explicit member role.

    Defaults and implicit creation rules:
    - When ``channel_id`` is supplied, ``resource_group_id`` (if also supplied)
      must equal ``channel.resource_group_id``; omitted ``channel_role`` defaults
      to ``"member"``.
    - When ``channel_id`` is omitted, a primary ``Channel`` is created inside
      the target ``ResourceGroup`` (creating a new ``ResourceGroup`` too when
      ``resource_group_id`` is omitted), and omitted ``channel_role`` defaults
      to ``"direct"`` (Design 03 §4.1).
    - ``auto_wake_credit_limit`` and ``credit_pool_group_id`` are applied only
      when implicitly creating a new ``ResourceGroup`` (both ``channel_id`` and
      ``resource_group_id`` omitted).
    - Synchronously inserts the Thread's explicit ``kaly_channel_members``
      row in the same transaction.
    """
    _require_valid_choice(addressing_mode, VALID_THREAD_ADDRESSING_MODES, "addressing_mode")
    ts = _utcnow(now)

    resolved_rg: ResourceGroup
    resolved_channel: Channel
    default_role: ThreadChannelRole

    if channel_id is not None:
        ch = await _get_or_404(
            session, Channel, channel_id, label="Channel", id_field="channel_id"
        )
        if ch.status != "active":
            raise ConflictError(
                f"Channel '{channel_id}' is archived",
                code="channel_retired",
                details={"channel_id": channel_id},
            )
        if resource_group_id is not None and resource_group_id != ch.resource_group_id:
            raise ConflictError(
                "thread.resource_group_id must equal channel.resource_group_id",
                code="invalid_state",
                details={
                    "resource_group_id": resource_group_id,
                    "channel_resource_group_id": ch.resource_group_id,
                },
            )
        resolved_rg = await _require_active_rg(
            session,
            ch.resource_group_id,
            expected_namespace=namespace,
            action="create Thread in",
        )
        resolved_channel = ch
        default_role = "member"
    else:
        if resource_group_id is None:
            resolved_rg = await create_resource_group(
                session,
                namespace=namespace or "default",
                auto_wake_credit_limit=auto_wake_credit_limit,
                credit_pool_group_id=credit_pool_group_id,
                now=ts,
            )
        else:
            resolved_rg = await _require_active_rg(
                session,
                resource_group_id,
                expected_namespace=namespace,
                action="create Thread in",
            )
        resolved_channel = await create_channel(
            session,
            resource_group_id=resolved_rg.resource_group_id,
            now=ts,
        )
        default_role = "direct"

    effective_role: ThreadChannelRole = channel_role if channel_role is not None else default_role
    _require_valid_choice(effective_role, VALID_THREAD_CHANNEL_ROLES, "channel_role")

    tid = thread_id or new_id("th")
    thread = Thread(
        thread_id=tid,
        namespace=resolved_rg.namespace,
        profile_id=profile_id,
        resource_group_id=resolved_rg.resource_group_id,
        channel_id=resolved_channel.channel_id,
        last_consumed_channel_seq=0,
        status="idle",
        has_pending_work=False,
        addressing_mode=addressing_mode,
        harness_config=dict(harness_config) if harness_config is not None else None,
        inline_runtime_config=(
            dict(inline_runtime_config) if inline_runtime_config is not None else None
        ),
        fencing_token=0,
        last_seq=0,
        created_at=ts,
        updated_at=ts,
    )
    session.add(thread)
    await session.flush()

    session.add(
        ChannelMember(
            channel_id=resolved_channel.channel_id,
            actor_kind="thread",
            actor_id=thread.thread_id,
            role=effective_role,
            created_at=ts,
            updated_at=ts,
        )
    )
    await session.flush()
    return thread


async def get_thread(session: AsyncSession, thread_id: str) -> Thread | None:
    """Fetch a Thread by primary key, or ``None`` if absent."""
    return await session.get(Thread, thread_id)


async def update_thread(
    session: AsyncSession,
    thread_id: str,
    *,
    channel_id: str | _UnsetType = UNSET,
    addressing_mode: ThreadAddressingMode | _UnsetType = UNSET,
    profile_id: str | None | _UnsetType = UNSET,
    harness_config: Mapping[str, Any] | None | _UnsetType = UNSET,
    inline_runtime_config: Mapping[str, Any] | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> Thread:
    """Update mutable Thread configuration fields while guarding immutable ``channel_id``."""
    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    if not isinstance(channel_id, _UnsetType) and channel_id != thread.channel_id:
        raise ConflictError(
            "kaly_threads.channel_id is immutable after creation",
            code="immutable_field",
            details={
                "thread_id": thread_id,
                "current_channel_id": thread.channel_id,
                "requested_channel_id": channel_id,
            },
        )
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    if not isinstance(addressing_mode, _UnsetType):
        _require_valid_choice(addressing_mode, VALID_THREAD_ADDRESSING_MODES, "addressing_mode")
        thread.addressing_mode = addressing_mode
    if not isinstance(profile_id, _UnsetType):
        thread.profile_id = profile_id
    if not isinstance(harness_config, _UnsetType):
        thread.harness_config = dict(harness_config) if harness_config is not None else None
    if not isinstance(inline_runtime_config, _UnsetType):
        thread.inline_runtime_config = (
            dict(inline_runtime_config) if inline_runtime_config is not None else None
        )
    thread.updated_at = _utcnow(now)
    await session.flush()
    return thread


async def archive_thread(
    session: AsyncSession,
    thread_id: str,
    *,
    archive_channel_if_last: bool = False,
    now: datetime | None = None,
) -> Thread:
    """Idempotently archive a single Thread without disturbing peer Threads on its Channel.

    If the Thread is currently ``running``, emits a
    ``cancel(mode="force", reason="archived")`` control signal, increments
    ``fencing_token``, and clears its lease fields. When
    ``archive_channel_if_last=True``, acquires locks in ``Channel -> Thread``
    order and archives the owning ``Channel`` if no other non-archived Threads
    remain on it.
    """
    channel: Channel | None = None
    if archive_channel_if_last:
        # Resolve immutable channel_id without locking first, then lock Channel -> Thread.
        ch_id = (
            await session.execute(
                select(col(Thread.channel_id)).where(col(Thread.thread_id) == thread_id)
            )
        ).scalar_one_or_none()
        if ch_id is None:
            raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
        channel = await _get_or_404(
            session, Channel, ch_id, label="Channel", id_field="channel_id", for_update=True
        )

    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    ts = _utcnow(now)
    _archive_threads(session, [thread], cancel_reason="archived", ts=ts)
    await session.flush()

    if channel is not None and channel.status != "archived":
        remaining = (
            await session.execute(
                select(sa.func.count())
                .select_from(Thread)
                .where(
                    col(Thread.channel_id) == channel.channel_id,
                    col(Thread.status) != "archived",
                )
            )
        ).scalar_one()
        if remaining == 0:
            channel.status = "archived"
            channel.archived_at = channel.archived_at or ts
            channel.updated_at = ts
            await session.flush()
    return thread


# ---------------------------------------------------------------------------
# Multi-Replica Claiming, Leasing, Fencing & Reaper
# ---------------------------------------------------------------------------


async def claim_pending_threads(
    session: AsyncSession,
    *,
    worker_id: str,
    batch_size: int = 10,
    lease_ttl_seconds: int = 30,
    now: datetime | None = None,
) -> list[Thread]:
    """Claim pending Threads via ``FOR UPDATE SKIP LOCKED`` and increment ``fencing_token``.

    Matches Design 01 §2.1: selects Threads in ``idle`` or ``interrupted`` state
    with ``has_pending_work = true``, due ``next_wake_at``, and unheld/expired
    lease, ordered by ``wake_requested_at ASC NULLS LAST, created_at ASC``.
    """
    if batch_size <= 0:
        return []
    ts = _utcnow(now)
    expires_at = ts + timedelta(seconds=lease_ttl_seconds)

    stmt = (
        select(Thread)
        .where(
            col(Thread.status).in_(["idle", "interrupted"]),
            col(Thread.has_pending_work).is_(True),
            sa.or_(col(Thread.next_wake_at).is_(None), col(Thread.next_wake_at) <= ts),
            sa.or_(col(Thread.lease_expires_at).is_(None), col(Thread.lease_expires_at) < ts),
        )
        .order_by(col(Thread.wake_requested_at).asc().nullslast(), col(Thread.created_at).asc())
        .with_for_update(skip_locked=True)
        .limit(batch_size)
    )
    claimed = list((await session.execute(stmt)).scalars().all())
    for thread in claimed:
        thread.status = "running"
        thread.lease_owner = worker_id
        thread.lease_expires_at = expires_at
        thread.fencing_token += 1
        thread.updated_at = ts
    await session.flush()
    return claimed


async def renew_lease(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    lease_ttl_seconds: int = 30,
    now: datetime | None = None,
) -> Thread:
    """Renew an active Worker lease guarded by ``fencing_token`` and ``status='running'``."""
    ts = _utcnow(now)
    expires_at = ts + timedelta(seconds=lease_ttl_seconds)
    update_stmt = (
        sa.update(Thread)
        .where(
            col(Thread.thread_id) == thread_id,
            col(Thread.fencing_token) == expected_token,
            col(Thread.status) == "running",
        )
        .values(lease_expires_at=expires_at, updated_at=ts)
        .returning(Thread)
    )
    refreshed = (
        await session.execute(
            select(Thread)
            .from_statement(update_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if refreshed is None:
        await _raise_fencing_or_not_found(
            session, thread_id, expected_token, verb="renew lease"
        )
    return refreshed


async def release_lease(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    status: ThreadStatus = "idle",
    last_consumed_channel_seq: int | None = None,
    last_config_hash: str | None = None,
    has_pending_work: bool | None = None,
    next_wake_at: datetime | None | _UnsetType = UNSET,
    wake_requested_at: datetime | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> Thread:
    """Atomically release a running Thread lease and persist post-turn state under fencing.

    Contract details:
    - Requires ``kaly_threads.status == "running"`` AND
      ``fencing_token == expected_token`` in SQL; raises ``FencingError`` on
      mismatch so a stale Worker can never resurrect an ``archived`` Thread.
    - ``next_wake_at`` and ``wake_requested_at`` use ``UNSET`` to preserve the
      existing column value vs explicit ``None`` to clear the timestamp.
    - Setting ``has_pending_work=False`` automatically clears
      ``wake_requested_at`` to ``None`` unless ``wake_requested_at`` is
      explicitly supplied.
    """
    if status not in ("idle", "interrupted", "archived"):
        raise ConflictError(
            f"release_lease target status must be idle, interrupted, or archived; got '{status}'",
            code="invalid_state",
            details={"status": status},
        )
    ts = _utcnow(now)
    values: dict[str, Any] = {
        "status": status,
        "lease_owner": None,
        "lease_expires_at": None,
        "updated_at": ts,
    }
    if status == "archived":
        values["archived_at"] = sa.func.coalesce(col(Thread.archived_at), ts)
    if last_consumed_channel_seq is not None:
        values["last_consumed_channel_seq"] = last_consumed_channel_seq
    if last_config_hash is not None:
        values["last_config_hash"] = last_config_hash
    if has_pending_work is not None:
        values["has_pending_work"] = has_pending_work
        if not has_pending_work and isinstance(wake_requested_at, _UnsetType):
            values["wake_requested_at"] = None
    if not isinstance(next_wake_at, _UnsetType):
        values["next_wake_at"] = _utcnow(next_wake_at) if next_wake_at is not None else None
    if not isinstance(wake_requested_at, _UnsetType):
        values["wake_requested_at"] = (
            _utcnow(wake_requested_at) if wake_requested_at is not None else None
        )

    update_stmt = (
        sa.update(Thread)
        .where(
            col(Thread.thread_id) == thread_id,
            col(Thread.fencing_token) == expected_token,
            col(Thread.status) == "running",
        )
        .values(**values)
        .returning(Thread)
    )
    refreshed = (
        await session.execute(
            select(Thread)
            .from_statement(update_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if refreshed is None:
        await _raise_fencing_or_not_found(
            session, thread_id, expected_token, verb="release lease"
        )
    return refreshed


async def reap_expired_leases(
    session: AsyncSession,
    *,
    batch_size: int = 50,
    requeue: bool = False,
    now: datetime | None = None,
) -> list[Thread]:
    """Harvest crashed/stalled Worker leases into ``interrupted`` and append audit facts.

    Bumps ``fencing_token`` on each reaped Thread so any recovering stale Worker
    is immediately fenced on its next DB write, clears ``lease_owner``, and
    appends ``worker_lease_expired`` to ``kaly_thread_events``.
    """
    ts = _utcnow(now)
    stmt = (
        select(Thread)
        .where(
            col(Thread.status) == "running",
            col(Thread.lease_expires_at).is_not(None),
            col(Thread.lease_expires_at) < ts,
        )
        .order_by(col(Thread.lease_expires_at).asc())
        .with_for_update(skip_locked=True)
        .limit(batch_size)
    )
    expired_threads = list((await session.execute(stmt)).scalars().all())
    for thread in expired_threads:
        previous_owner = thread.lease_owner
        expired_at = thread.lease_expires_at
        thread.fencing_token += 1
        thread.status = "interrupted"
        thread.lease_owner = None
        thread.lease_expires_at = None
        thread.updated_at = ts
        if requeue:
            thread.has_pending_work = True
            thread.wake_requested_at = thread.wake_requested_at or ts
        thread.last_seq += 1
        session.add(
            ThreadEvent(
                event_id=new_id("evt"),
                thread_id=thread.thread_id,
                seq=thread.last_seq,
                event_type="worker_lease_expired",
                payload_json={
                    "previous_owner": previous_owner,
                    "expired_at": expired_at.isoformat() if expired_at is not None else None,
                },
                created_at=ts,
            )
        )
    await session.flush()
    return expired_threads


# ---------------------------------------------------------------------------
# Fenced Worker State Persistence (Events, Checkpoints, ToolEffects, PendingActions)
# ---------------------------------------------------------------------------


async def append_thread_event(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    event_type: str,
    payload_json: Mapping[str, Any] | None = None,
    turn_id: str | None = None,
    causation_message_id: str | None = None,
    now: datetime | None = None,
) -> ThreadEvent:
    """Append a monotonic event to ``kaly_thread_events`` guarded by ``fencing_token``."""
    thread = await _lock_and_verify_fencing(session, thread_id, expected_token)
    ts = _utcnow(now)
    thread.last_seq += 1
    thread.updated_at = ts
    event = ThreadEvent(
        event_id=new_id("evt"),
        thread_id=thread_id,
        seq=thread.last_seq,
        turn_id=turn_id,
        causation_message_id=causation_message_id,
        event_type=event_type,
        payload_json=dict(payload_json) if payload_json is not None else {},
        created_at=ts,
    )
    session.add(event)
    await session.flush()
    return event


async def list_thread_events(
    session: AsyncSession,
    thread_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
) -> list[ThreadEvent]:
    """Read durable Thread execution events after ``after_seq`` in ascending order."""
    stmt = (
        select(ThreadEvent)
        .where(
            col(ThreadEvent.thread_id) == thread_id,
            col(ThreadEvent.seq) > after_seq,
        )
        .order_by(col(ThreadEvent.seq).asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def save_checkpoint(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    locality: CheckpointLocality = "control_plane",
    harness_type: HarnessType = "pydantic_ai",
    state: CheckpointState = "complete",
    config_hash: str | None = None,
    last_consumed_channel_seq: int | None = None,
    snapshot_payload: Mapping[str, Any] | None = None,
    oar_runtime: str | None = None,
    harness_session_id: str | None = None,
    host_machine_id: str | None = None,
    session_dir: str | None = None,
    invalidated_reason: str | None = None,
    last_machine_state_digest: str | None = None,
    now: datetime | None = None,
) -> ThreadCheckpoint:
    """Persist a fenced Thread Checkpoint and optionally advance ``last_consumed_channel_seq``."""
    _require_valid_choice(locality, VALID_CHECKPOINT_LOCALITIES, "locality")
    _require_valid_choice(harness_type, VALID_HARNESS_TYPES, "harness_type")
    _require_valid_choice(state, VALID_CHECKPOINT_STATES, "state")
    if locality == "control_plane" and host_machine_id is not None:
        raise ConflictError(
            "control_plane checkpoints must have host_machine_id = NULL",
            code="invalid_state",
            details={"locality": locality, "host_machine_id": host_machine_id},
        )

    thread = await _lock_and_verify_fencing(session, thread_id, expected_token)
    max_seq = (
        await session.execute(
            select(sa.func.coalesce(sa.func.max(col(ThreadCheckpoint.checkpoint_seq)), 0)).where(
                col(ThreadCheckpoint.thread_id) == thread_id
            )
        )
    ).scalar_one()
    next_seq = max_seq + 1

    ts = _utcnow(now)
    watermark = (
        last_consumed_channel_seq
        if last_consumed_channel_seq is not None
        else thread.last_consumed_channel_seq
    )
    if last_consumed_channel_seq is not None:
        thread.last_consumed_channel_seq = max(
            thread.last_consumed_channel_seq, last_consumed_channel_seq
        )
    thread.updated_at = ts

    checkpoint = ThreadCheckpoint(
        checkpoint_id=new_id("chk"),
        thread_id=thread_id,
        checkpoint_seq=next_seq,
        locality=locality,
        harness_type=harness_type,
        state=state,
        config_hash=config_hash,
        last_consumed_channel_seq=watermark,
        snapshot_payload=dict(snapshot_payload) if snapshot_payload is not None else None,
        oar_runtime=oar_runtime,
        harness_session_id=harness_session_id,
        host_machine_id=host_machine_id,
        session_dir=session_dir,
        invalidated_reason=invalidated_reason,
        last_machine_state_digest=last_machine_state_digest,
        created_at=ts,
        updated_at=ts,
    )
    session.add(checkpoint)
    await session.flush()
    return checkpoint


async def get_latest_checkpoint(
    session: AsyncSession,
    thread_id: str,
) -> ThreadCheckpoint | None:
    """Return the highest-sequence Checkpoint for ``thread_id``, or ``None``."""
    stmt = (
        select(ThreadCheckpoint)
        .where(col(ThreadCheckpoint.thread_id) == thread_id)
        .order_by(col(ThreadCheckpoint.checkpoint_seq).desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def upsert_tool_effect(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_id: str,
    tool_name: str,
    idempotency_class: ToolIdempotencyClass = "non_idempotent",
    status: ToolEffectStatus = "started",
    turn_id: str | None = None,
    result_summary: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> ToolEffect:
    """Record or transition a two-phase ToolEffect entry under ``fencing_token``."""
    _require_valid_choice(idempotency_class, VALID_TOOL_IDEMPOTENCY_CLASSES, "idempotency_class")
    _require_valid_choice(status, VALID_TOOL_EFFECT_STATUSES, "status")
    await _lock_and_verify_fencing(session, thread_id, expected_token)

    ts = _utcnow(now)
    summary_dict = dict(result_summary) if result_summary is not None else None
    set_values: dict[str, Any] = {
        "status": status,
        "result_summary": summary_dict,
        "updated_at": ts,
    }
    if turn_id is not None:
        set_values["turn_id"] = turn_id
    insert_stmt = (
        pg_insert(ToolEffect)
        .values(
            effect_id=new_id("eff"),
            thread_id=thread_id,
            tool_call_id=tool_call_id,
            turn_id=turn_id,
            tool_name=tool_name,
            idempotency_class=idempotency_class,
            status=status,
            result_summary=summary_dict,
            created_at=ts,
            updated_at=ts,
        )
        .on_conflict_do_update(
            index_elements=["thread_id", "tool_call_id"],
            set_=set_values,
        )
        .returning(ToolEffect)
    )
    stmt = (
        select(ToolEffect)
        .from_statement(insert_stmt)
        .execution_options(populate_existing=True)
    )
    return (await session.execute(stmt)).scalar_one()


async def list_tool_effects(
    session: AsyncSession,
    thread_id: str,
    *,
    status: ToolEffectStatus | None = None,
) -> list[ToolEffect]:
    """List tool effects for ``thread_id``, optionally filtered by status."""
    stmt = select(ToolEffect).where(col(ToolEffect.thread_id) == thread_id)
    if status is not None:
        stmt = stmt.where(col(ToolEffect.status) == status)
    stmt = stmt.order_by(col(ToolEffect.created_at).asc())
    return list((await session.execute(stmt)).scalars().all())


async def create_or_get_pending_action(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_name: str,
    args_hash: str,
    validated_args: Mapping[str, Any],
    turn_id: str | None = None,
    tool_call_id: str | None = None,
    channel_message_id: str | None = None,
    now: datetime | None = None,
) -> tuple[PendingAction, bool]:
    """Create or deduplicate an active ``pending`` approval entry under ``fencing_token``."""
    await _lock_and_verify_fencing(session, thread_id, expected_token)
    existing_stmt = select(PendingAction).where(
        col(PendingAction.thread_id) == thread_id,
        col(PendingAction.tool_name) == tool_name,
        col(PendingAction.args_hash) == args_hash,
        col(PendingAction.status) == "pending",
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        return existing, False

    ts = _utcnow(now)
    action = PendingAction(
        action_id=new_id("act"),
        thread_id=thread_id,
        turn_id=turn_id,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        args_hash=args_hash,
        validated_args=dict(validated_args),
        status="pending",
        channel_message_id=channel_message_id,
        created_at=ts,
        updated_at=ts,
    )
    session.add(action)
    await session.flush()
    return action, True


async def resolve_pending_action(
    session: AsyncSession,
    *,
    action_id: str,
    status: PendingActionStatus,
    override_args: Mapping[str, Any] | None = None,
    answered_by: str | None = None,
    expected_token: int | None = None,
    now: datetime | None = None,
) -> PendingAction:
    """Transition a ``PendingAction`` status (optionally guarded by ``expected_token``)."""
    _require_valid_choice(status, VALID_PENDING_ACTION_STATUSES, "status")
    action = await _get_or_404(
        session,
        PendingAction,
        action_id,
        label="PendingAction",
        id_field="action_id",
        for_update=True,
    )
    if expected_token is not None:
        await _lock_and_verify_fencing(session, action.thread_id, expected_token)
    ts = _utcnow(now)
    action.status = status
    if override_args is not None:
        action.override_args = dict(override_args)
    if answered_by is not None:
        action.answered_by = answered_by
    action.updated_at = ts
    if status != "pending" and action.resolved_at is None:
        action.resolved_at = ts
    await session.flush()
    return action


async def list_pending_actions(
    session: AsyncSession,
    thread_id: str,
    *,
    status: PendingActionStatus | None = None,
) -> list[PendingAction]:
    """List pending actions for ``thread_id``, optionally filtered by status."""
    stmt = select(PendingAction).where(col(PendingAction.thread_id) == thread_id)
    if status is not None:
        stmt = stmt.where(col(PendingAction.status) == status)
    stmt = stmt.order_by(col(PendingAction.created_at).asc())
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Messaging, Inbox Deliveries, Control Signals & Scoped FTS
# ---------------------------------------------------------------------------


async def append_channel_message(
    session: AsyncSession,
    *,
    channel_id: str,
    message_kind: MessageKind,
    from_kind: str,
    from_id: str,
    to_kind: str,
    to_id: str,
    body_text: str = "",
    from_display_name: str | None = None,
    origin: MessageOrigin = "user",
    idempotency_key: str | None = None,
    causation_id: str | None = None,
    correlation_id: str | None = None,
    target_message_id: str | None = None,
    attachments_json: Sequence[Mapping[str, Any]] | None = None,
    metadata_json: Mapping[str, Any] | None = None,
    expected_thread_fencing: tuple[str, int] | None = None,
    mirror_source_channel_id: str | None = None,
    now: datetime | None = None,
) -> AppendChannelMessageResult:
    """Lock the target Channel, allocate monotonic ``seq``, and persist a ChannelMessage.

    Contract details:
    - ``idempotency_key``: retries targeting the same ``channel_id`` return the
      existing message with ``created=False``; reusing a key across different
      Channels raises ``ConflictError(..., code="duplicate")``.
    - Rejects writes to archived Channels (``ConflictError(..., code="channel_retired")``)
      or tombstoned scopes (``TombstonedError``).
    - ``expected_thread_fencing=(thread_id, token)``: locks the sending Thread
      and raises ``FencingError`` if its ``fencing_token`` no longer matches.
    - ``mirror_source_channel_id`` (when distinct from ``channel_id``): locks
      both Channels in ascending ``channel_id`` order, enforces matching
      ``namespace``, and atomically appends a zero-local-wake ``actor_signal``
      record to the source Channel with ``target_message_id = primary.message_id``
      and ``metadata_json`` augmented with ``{"outbound_mirror": True,
      "target_channel_id": channel_id}``.
    """
    _require_valid_choice(message_kind, VALID_MESSAGE_KINDS, "message_kind")
    _require_valid_choice(origin, VALID_MESSAGE_ORIGINS, "origin")

    need_mirror = (
        mirror_source_channel_id is not None and mirror_source_channel_id != channel_id
    )
    lock_ids = sorted({channel_id, mirror_source_channel_id} if need_mirror else {channel_id})
    locked_channels = {
        ch.channel_id: ch
        for ch in (
            await session.execute(
                select(Channel)
                .where(col(Channel.channel_id).in_(lock_ids))
                .order_by(col(Channel.channel_id).asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }

    target_ch = locked_channels.get(channel_id)
    if target_ch is None:
        raise NotFoundError(f"Channel '{channel_id}' not found", details={"channel_id": channel_id})

    if idempotency_key is not None:
        existing = (
            await session.execute(
                select(ChannelMessage).where(
                    col(ChannelMessage.idempotency_key) == idempotency_key
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.channel_id != channel_id:
                raise ConflictError(
                    f"idempotency_key '{idempotency_key}' already exists on another Channel",
                    code="duplicate",
                    details={
                        "idempotency_key": idempotency_key,
                        "existing_channel_id": existing.channel_id,
                    },
                )
            existing_mirror: ChannelMessage | None = None
            if need_mirror and mirror_source_channel_id is not None:
                existing_mirror = (
                    await session.execute(
                        select(ChannelMessage)
                        .where(
                            col(ChannelMessage.channel_id) == mirror_source_channel_id,
                            col(ChannelMessage.target_message_id) == existing.message_id,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
            return AppendChannelMessageResult(
                message=existing, created=False, mirror_message=existing_mirror
            )

    await assert_not_tombstoned(
        session, namespace=target_ch.namespace, resource_group_id=target_ch.resource_group_id
    )
    if target_ch.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )

    source_ch: Channel | None = None
    if need_mirror and mirror_source_channel_id is not None:
        source_ch = locked_channels.get(mirror_source_channel_id)
        if source_ch is None:
            raise NotFoundError(
                f"Mirror source Channel '{mirror_source_channel_id}' not found",
                details={"channel_id": mirror_source_channel_id},
            )
        await assert_not_tombstoned(
            session, namespace=source_ch.namespace, resource_group_id=source_ch.resource_group_id
        )
        if source_ch.status != "active":
            raise ConflictError(
                f"Mirror source Channel '{mirror_source_channel_id}' is archived",
                code="channel_retired",
                details={"channel_id": mirror_source_channel_id},
            )
        if source_ch.namespace != target_ch.namespace:
            raise ForbiddenError(
                "Cross-channel delivery and mirroring require matching namespaces",
                code="cross_namespace_forbidden",
                details={
                    "source_namespace": source_ch.namespace,
                    "target_namespace": target_ch.namespace,
                },
            )

    if expected_thread_fencing is not None:
        fencing_thread_id, expected_token = expected_thread_fencing
        await _lock_and_verify_fencing(session, fencing_thread_id, expected_token)

    ts = _utcnow(now)
    attachments = [dict(a) for a in attachments_json] if attachments_json is not None else []
    metadata = dict(metadata_json) if metadata_json is not None else {}

    target_ch.last_seq += 1
    target_ch.updated_at = ts
    primary = ChannelMessage(
        message_id=new_id("msg"),
        channel_id=target_ch.channel_id,
        seq=target_ch.last_seq,
        idempotency_key=idempotency_key,
        message_kind=message_kind,
        from_kind=from_kind,
        from_id=from_id,
        from_display_name=from_display_name,
        to_kind=to_kind,
        to_id=to_id,
        origin=origin,
        causation_id=causation_id,
        correlation_id=correlation_id,
        target_message_id=target_message_id,
        body_text=body_text,
        attachments_json=attachments,
        metadata_json=metadata,
        created_at=ts,
    )
    session.add(primary)
    await session.flush()

    mirror: ChannelMessage | None = None
    if source_ch is not None:
        source_ch.last_seq += 1
        source_ch.updated_at = ts
        mirror_meta = dict(metadata)
        mirror_meta["outbound_mirror"] = True
        mirror_meta["target_channel_id"] = target_ch.channel_id
        mirror = ChannelMessage(
            message_id=new_id("msg"),
            channel_id=source_ch.channel_id,
            seq=source_ch.last_seq,
            idempotency_key=None,
            message_kind="actor_signal",
            from_kind=from_kind,
            from_id=from_id,
            from_display_name=from_display_name,
            to_kind=to_kind,
            to_id=to_id,
            origin=origin,
            causation_id=causation_id,
            correlation_id=correlation_id,
            target_message_id=primary.message_id,
            body_text=body_text,
            attachments_json=[dict(a) for a in attachments],
            metadata_json=mirror_meta,
            created_at=ts,
        )
        session.add(mirror)
        await session.flush()

    return AppendChannelMessageResult(message=primary, created=True, mirror_message=mirror)


async def list_channel_messages(
    session: AsyncSession,
    channel_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
    message_kinds: Sequence[MessageKind] | None = None,
) -> list[ChannelMessage]:
    """Read durable ChannelMessages after ``after_seq``, enforcing optional ``message_kinds``.

    Passing an empty sequence for ``message_kinds`` fails closed and returns ``[]``.
    """
    stmt = select(ChannelMessage).where(
        col(ChannelMessage.channel_id) == channel_id,
        col(ChannelMessage.seq) > after_seq,
    )
    if message_kinds is not None:
        if len(message_kinds) == 0:
            return []
        for mk in message_kinds:
            _require_valid_choice(mk, VALID_MESSAGE_KINDS, "message_kinds")
        stmt = stmt.where(col(ChannelMessage.message_kind).in_(list(message_kinds)))
    stmt = stmt.order_by(col(ChannelMessage.seq).asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def search_channel_messages(
    session: AsyncSession,
    *,
    query: str,
    message_kinds: Sequence[MessageKind],
    resource_group_ids: Sequence[str] | None = None,
    channel_ids: Sequence[str] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ChannelMessage]:
    """Execute permission-scoped PostgreSQL full-text search across ``kaly_channel_messages``.

    Fail-closed requirements (Design 05 §1.4 / LD-11):
    - ``message_kinds`` MUST be a non-empty list of valid message kinds.
    - At least one non-empty authorization scope (``resource_group_ids`` or
      ``channel_ids``) MUST be supplied.
    """
    if not message_kinds:
        raise ForbiddenError(
            "search_channel_messages requires a non-empty message_kinds allowlist",
            code="invalid_message_kinds",
        )
    for mk in message_kinds:
        if mk not in VALID_MESSAGE_KINDS:
            raise ForbiddenError(
                f"Invalid message_kind '{mk}' in search filter",
                code="invalid_message_kinds",
                details={"message_kind": mk},
            )
    if not resource_group_ids and not channel_ids:
        raise ForbiddenError(
            "search_channel_messages requires authorized resource_group_ids and/or channel_ids",
            code="missing_search_scope",
        )
    cleaned_query = query.strip()
    if not cleaned_query:
        return []

    ts_query = sa.func.plainto_tsquery("simple", cleaned_query)
    rank = sa.func.ts_rank_cd(col(ChannelMessage.search_vector), ts_query)
    stmt = (
        select(ChannelMessage)
        .join(Channel, col(Channel.channel_id) == col(ChannelMessage.channel_id))
        .where(
            col(ChannelMessage.message_kind).in_(list(message_kinds)),
            col(ChannelMessage.search_vector).op("@@")(ts_query),
        )
    )
    if resource_group_ids:
        stmt = stmt.where(col(Channel.resource_group_id).in_(list(resource_group_ids)))
    if channel_ids:
        stmt = stmt.where(col(ChannelMessage.channel_id).in_(list(channel_ids)))
    stmt = (
        stmt.order_by(rank.desc(), col(ChannelMessage.created_at).desc())
        .offset(offset)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def enqueue_inbox_delivery(
    session: AsyncSession,
    *,
    target_thread_id: str,
    channel_message_id: str | None = None,
    action_id: str | None = None,
    delivery_kind: DeliveryKind = "message",
    input_id: str | None = None,
    when: DeliveryWhen = "now",
    priority: int = 0,
    now: datetime | None = None,
) -> InboxDelivery:
    """Insert a lightweight inbox pointer and mark the target Thread as having pending work."""
    _require_valid_choice(delivery_kind, VALID_DELIVERY_KINDS, "delivery_kind")
    _require_valid_choice(when, VALID_DELIVERY_WHEN, "when")

    thread = await _get_or_404(
        session,
        Thread,
        target_thread_id,
        label="Thread",
        id_field="thread_id",
        for_update=True,
    )
    await assert_not_tombstoned(
        session, namespace=thread.namespace, resource_group_id=thread.resource_group_id
    )
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{target_thread_id}' is archived",
            code="target_archived",
            details={"thread_id": target_thread_id},
        )

    ts = _utcnow(now)
    delivery = InboxDelivery(
        delivery_id=new_id("dlv"),
        target_thread_id=target_thread_id,
        channel_message_id=channel_message_id,
        action_id=action_id,
        delivery_kind=delivery_kind,
        input_id=input_id,
        when=when,
        priority=priority,
        status="pending",
        created_at=ts,
    )
    session.add(delivery)
    thread.has_pending_work = True
    thread.wake_requested_at = thread.wake_requested_at or ts
    thread.updated_at = ts
    await session.flush()
    return delivery


async def withdraw_inbox_delivery(
    session: AsyncSession,
    *,
    thread_id: str,
    input_id: str,
) -> int:
    """Withdraw pending inbox items matching ``(thread_id, input_id)`` before consumption."""
    res = await session.execute(
        sa.update(InboxDelivery)
        .where(
            col(InboxDelivery.target_thread_id) == thread_id,
            col(InboxDelivery.input_id) == input_id,
            col(InboxDelivery.status) == "pending",
        )
        .values(status="withdrawn")
        .execution_options(synchronize_session="fetch")
    )
    return _rowcount(res)


async def drop_pending_deliveries(
    session: AsyncSession,
    *,
    thread_id: str,
    drop_reason: str,
    expected_token: int | None = None,
) -> list[InboxDelivery]:
    """Mark all pending deliveries on ``thread_id`` as ``dropped`` with an explicit reason."""
    if expected_token is not None:
        await _lock_and_verify_fencing(session, thread_id, expected_token)
    update_stmt = (
        sa.update(InboxDelivery)
        .where(
            col(InboxDelivery.target_thread_id) == thread_id,
            col(InboxDelivery.status) == "pending",
        )
        .values(status="dropped", drop_reason=drop_reason)
        .returning(InboxDelivery)
    )
    rows = list(
        (
            await session.execute(
                select(InboxDelivery)
                .from_statement(update_stmt)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return rows


async def consume_inbox_deliveries(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    delivery_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> list[InboxDelivery]:
    """Consume pending deliveries for a leased Thread ordered by priority and age.

    Returns items ordered by ``priority DESC, created_at ASC`` so higher
    ``priority`` entries (e.g. approved ``PendingAction`` execution items) run
    before lower-priority messages, with FIFO ordering within the same priority.
    """
    await _lock_and_verify_fencing(session, thread_id, expected_token)
    stmt = select(InboxDelivery).where(
        col(InboxDelivery.target_thread_id) == thread_id,
        col(InboxDelivery.status) == "pending",
    )
    if delivery_ids is not None:
        if not delivery_ids:
            return []
        stmt = stmt.where(col(InboxDelivery.delivery_id).in_(list(delivery_ids)))
    stmt = stmt.order_by(
        col(InboxDelivery.priority).desc(), col(InboxDelivery.created_at).asc()
    ).with_for_update()

    items = list((await session.execute(stmt)).scalars().all())
    ts = _utcnow(now)
    for item in items:
        item.status = "consumed"
        item.consumed_at = ts
    await session.flush()
    return items


async def create_control_signal(
    session: AsyncSession,
    *,
    thread_id: str,
    kind: ControlSignalKind,
    payload_json: Mapping[str, Any] | None = None,
    wake_thread: bool = False,
    now: datetime | None = None,
) -> ControlSignal:
    """Persist a cross-process control signal (cancel/compact/revocation/rebuild)."""
    _require_valid_choice(kind, VALID_CONTROL_SIGNAL_KINDS, "kind")
    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    ts = _utcnow(now)
    signal = ControlSignal(
        signal_id=new_id("sig"),
        thread_id=thread_id,
        kind=kind,
        status="pending",
        payload_json=dict(payload_json) if payload_json is not None else {},
        created_at=ts,
    )
    session.add(signal)
    if wake_thread and thread.status in ("idle", "interrupted"):
        thread.has_pending_work = True
        thread.wake_requested_at = thread.wake_requested_at or ts
        thread.updated_at = ts
    await session.flush()
    return signal


async def consume_control_signals(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    kinds: Sequence[ControlSignalKind] | None = None,
    now: datetime | None = None,
) -> list[ControlSignal]:
    """Consume pending control signals for a leased Thread under ``fencing_token``."""
    await _lock_and_verify_fencing(session, thread_id, expected_token)
    stmt = select(ControlSignal).where(
        col(ControlSignal.thread_id) == thread_id,
        col(ControlSignal.status) == "pending",
    )
    if kinds is not None:
        if not kinds:
            return []
        stmt = stmt.where(col(ControlSignal.kind).in_(list(kinds)))
    stmt = stmt.order_by(col(ControlSignal.created_at).asc()).with_for_update()
    signals = list((await session.execute(stmt)).scalars().all())
    ts = _utcnow(now)
    for sig in signals:
        sig.status = "consumed"
        sig.consumed_at = ts
    await session.flush()
    return signals


__all__ = [
    "UNSET",
    "AppendChannelMessageResult",
    "ArchiveChannelResult",
    "CreditDecrementResult",
    "RetireMachineResult",
    "RetireResourceGroupResult",
    "append_channel_message",
    "append_thread_event",
    "archive_channel",
    "archive_thread",
    "assert_not_tombstoned",
    "claim_pending_threads",
    "consume_control_signals",
    "consume_inbox_deliveries",
    "create_channel",
    "create_control_signal",
    "create_machine",
    "create_or_get_pending_action",
    "create_resource_group",
    "create_snapshot_record",
    "create_thread",
    "create_tombstone",
    "decrement_auto_wake_credit",
    "delete_snapshot_record",
    "drop_pending_deliveries",
    "enqueue_inbox_delivery",
    "find_tombstone",
    "get_channel",
    "get_latest_checkpoint",
    "get_machine",
    "get_resource_group",
    "get_snapshot_record",
    "get_thread",
    "list_channel_members",
    "list_channel_messages",
    "list_idle_machines_for_stop",
    "list_machines",
    "list_machines_due_for_gc",
    "list_pending_actions",
    "list_thread_events",
    "list_thread_machines",
    "list_tool_effects",
    "mark_machine_destroyed",
    "mount_machine",
    "purge_tombstoned_scope",
    "reap_expired_leases",
    "record_machine_gc_failure",
    "release_lease",
    "remove_channel_member",
    "renew_lease",
    "reset_auto_wake_credits",
    "resolve_pending_action",
    "retire_machine",
    "retire_resource_group",
    "save_checkpoint",
    "search_channel_messages",
    "unmount_machine",
    "update_channel",
    "update_machine_keep_awake",
    "update_resource_group_credits",
    "update_thread",
    "upsert_channel_member",
    "upsert_tool_effect",
    "withdraw_inbox_delivery",
]
