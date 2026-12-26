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
- Canonical lock ordering: multi-entity operations acquire row locks strictly
  in ``ResourceGroup (asc) -> Channel (asc) -> SwitchboardEndpoint (asc) ->
  Thread (asc) -> Machine (asc)`` order to eliminate AB-BA deadlocks.
- Sole isolation boundary: ``namespace`` is Kaly's sole isolation boundary;
  ``ResourceGroup`` is strictly a flat lifecycle (fate-sharing reclamation) and
  anti-loop credit identifier (never a permission boundary). Any Thread may join
  any same-namespace Channel (``kaly_channel_members``) and mount any
  same-namespace Machine (``kaly_thread_machines``). Retiring a ResourceGroup
  or archiving a Channel/Thread detaches cross-group edges without mutating
  peer entities owned by other ResourceGroups.
- Anti-loop credit deduction executes atomically against ``credit_pool_group_id``.
- Full-text search requires an explicit authorized ``resource_group_ids`` /
  ``channel_ids`` scope (fail-closed) and supports optional ``woken_member``
  and ``target_member`` GIN filtering.
- Member webhook registrations (``kaly_member_callbacks``) and zero-delay PG
  outbox deliveries (``kaly_member_callback_deliveries``) are claimed via
  ``FOR UPDATE SKIP LOCKED`` without ever persisting signing secrets in PG.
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
    BadRequestError,
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
    TombstonedError,
)
from .ids import new_id
from .models import (
    VALID_CHANNEL_AMBIENT_DELIVERIES,
    VALID_CHANNEL_DISPATCH_POLICIES,
    VALID_CHANNEL_MEMBER_ROLES,
    VALID_CHANNEL_WAKE_PRIORITIES,
    VALID_CHECKPOINT_LOCALITIES,
    VALID_CHECKPOINT_STATES,
    VALID_CONTROL_SIGNAL_KINDS,
    VALID_HARNESS_TYPES,
    VALID_MACHINE_ACCESS_MODES,
    VALID_MACHINE_OWNERSHIP_MODES,
    VALID_MEMBER_CALLBACK_DELIVERY_STATUSES,
    VALID_MEMBER_CALLBACK_MODES,
    VALID_MEMBER_CALLBACK_TRIGGERS,
    VALID_MOUNT_PERMISSIONS,
    VALID_SNAPSHOT_FIDELITIES,
    VALID_SWITCHBOARD_SINK_KINDS,
    VALID_TOMBSTONE_SCOPE_TYPES,
    VALID_TOOL_EFFECT_STATUSES,
    VALID_TOOL_IDEMPOTENCY_CLASSES,
    WRITABLE_CHANNEL_ROLES,
    Channel,
    ChannelAmbientDelivery,
    ChannelDispatchPolicy,
    ChannelMember,
    ChannelMemberRole,
    ChannelMessage,
    ChannelWakePriority,
    CheckpointLocality,
    CheckpointState,
    ControlSignal,
    ControlSignalKind,
    HarnessType,
    Machine,
    MachineAccessMode,
    MachineOwnershipMode,
    MachineSnapshot,
    MemberCallback,
    MemberCallbackDelivery,
    MemberCallbackDeliveryStatus,
    MemberCallbackMode,
    MemberCallbackTrigger,
    MountPermissions,
    ResourceGroup,
    SnapshotFidelity,
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardSinkKind,
    SwitchboardSource,
    Thread,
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


_WAKE_CONTROL_SIGNAL_KINDS: tuple[str, ...] = ("rebuild_context", "compact")


def validate_switchboard_defer_seconds(low_max_defer_seconds: int | None) -> None:
    """Validate ``low_max_defer_seconds`` (must be ``None`` or strictly positive)."""
    if low_max_defer_seconds is not None and low_max_defer_seconds <= 0:
        raise BadRequestError(
            "low_max_defer_seconds must be > 0 or null",
            code="invalid_defer_seconds",
            details={"low_max_defer_seconds": low_max_defer_seconds},
        )


def validate_switchboard_source_id(
    source_id: str,
    *,
    allow_channel_prefix: bool = False,
) -> str:
    """Normalize and validate a ``Switchboard v1`` ``source_id`` identifier."""
    cleaned = source_id.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise BadRequestError(
            "source_id must be a non-empty string without whitespace",
            code="invalid_source_id",
            details={"source_id": source_id},
        )
    if not allow_channel_prefix and cleaned.startswith("channel:"):
        raise BadRequestError(
            "Channel-backed sources ('channel:*') must be bound via Channel membership",
            code="invalid_source_id",
            details={"source_id": cleaned},
        )
    return cleaned


def validate_switchboard_sink_kind(
    sink_kind: str,
    *,
    allow_channel_sink: bool = False,
) -> SwitchboardSinkKind:
    """Validate a ``Switchboard v1`` ``sink_kind``, blocking ``channel`` on direct bindings."""
    if sink_kind not in VALID_SWITCHBOARD_SINK_KINDS:
        raise BadRequestError(
            f"Invalid sink_kind '{sink_kind}'",
            code="invalid_sink_kind",
            details={"sink_kind": sink_kind},
        )
    if not allow_channel_sink and sink_kind == "channel":
        raise BadRequestError(
            "Direct source bindings cannot use sink_kind='channel'",
            code="invalid_sink_kind",
            details={"sink_kind": sink_kind},
        )
    return sink_kind  # type: ignore[return-value]


def _clamp_wake_requested_at(existing: datetime | None, target: datetime) -> datetime:
    target_utc = _utcnow(target)
    if existing is None:
        return target_utc
    return min(_utcnow(existing), target_utc)


async def compute_switchboard_schedule(
    session: AsyncSession,
    endpoint_id: str,
    *,
    now: datetime | None = None,
) -> tuple[bool, datetime | None, int, int]:
    """Compute ``(has_immediate, next_due_at, pending_total, pending_low_count)`` in SQL."""
    ts = _utcnow(now)
    row = (
        await session.execute(
            sa.select(
                sa.func.count().label("pending_total"),
                sa.func.count()
                .filter(col(SwitchboardInboxItem.priority) == "low")
                .label("pending_low_count"),
                sa.func.bool_or(
                    sa.or_(
                        col(SwitchboardInboxItem.priority).in_(["high", "normal"]),
                        sa.and_(
                            col(SwitchboardInboxItem.due_at).is_not(None),
                            col(SwitchboardInboxItem.due_at) <= ts,
                        ),
                    )
                ).label("has_immediate"),
                sa.func.min(col(SwitchboardInboxItem.due_at))
                .filter(
                    sa.and_(
                        col(SwitchboardInboxItem.due_at).is_not(None),
                        col(SwitchboardInboxItem.due_at) > ts,
                    )
                )
                .label("next_due_at"),
            ).where(
                col(SwitchboardInboxItem.endpoint_id) == endpoint_id,
                col(SwitchboardInboxItem.status) == "pending",
            )
        )
    ).one()

    pending_total = int(row.pending_total or 0)
    pending_low_count = int(row.pending_low_count or 0)
    has_immediate = bool(row.has_immediate)
    raw_next_due: datetime | None = row.next_due_at
    next_due = (
        None
        if has_immediate or raw_next_due is None
        else _utcnow(raw_next_due)
    )
    return has_immediate, next_due, pending_total, pending_low_count


async def _retire_endpoints_and_drop_pending(
    session: AsyncSession,
    endpoints: Sequence[SwitchboardEndpoint],
    *,
    ts: datetime,
) -> None:
    """Retire already-locked ``SwitchboardEndpoint`` rows and drop their pending inbox items."""
    endpoint_ids: list[str] = []
    for ep in endpoints:
        endpoint_ids.append(ep.endpoint_id)
        if ep.status != "retired":
            ep.status = "retired"
            ep.retired_at = ep.retired_at or ts
            ep.updated_at = ts
    if endpoint_ids:
        await session.execute(
            sa.update(SwitchboardInboxItem)
            .where(
                col(SwitchboardInboxItem.endpoint_id).in_(endpoint_ids),
                col(SwitchboardInboxItem.status) == "pending",
            )
            .values(status="dropped", drop_reason="endpoint_retired")
            .execution_options(synchronize_session="fetch")
        )


async def unbind_switchboard_sources_and_drop_pending(
    session: AsyncSession,
    *,
    source_ids: Sequence[str],
    endpoint_ids: Sequence[str] | None = None,
    drop_reason: str,
) -> tuple[int, tuple[str, ...]]:
    """Unbind matching ``SwitchboardSource`` rows and drop pending inbox items.

    Returns ``(removed_source_count, affected_endpoint_ids_with_dropped_items)``.
    """
    if not source_ids:
        return 0, ()
    src_list = list(source_ids)
    del_preds: list[Any] = [col(SwitchboardSource.source_id).in_(src_list)]
    upd_preds: list[Any] = [
        col(SwitchboardInboxItem.source_id).in_(src_list),
        col(SwitchboardInboxItem.status) == "pending",
    ]
    if endpoint_ids is not None:
        ep_list = list(endpoint_ids)
        if not ep_list:
            return 0, ()
        del_preds.append(col(SwitchboardSource.endpoint_id).in_(ep_list))
        upd_preds.append(col(SwitchboardInboxItem.endpoint_id).in_(ep_list))

    del_res = await session.execute(
        sa.delete(SwitchboardSource)
        .where(*del_preds)
        .execution_options(synchronize_session="fetch")
    )
    dropped_eps = (
        (
            await session.execute(
                sa.update(SwitchboardInboxItem)
                .where(*upd_preds)
                .values(status="dropped", drop_reason=drop_reason)
                .returning(col(SwitchboardInboxItem.endpoint_id))
                .execution_options(synchronize_session="fetch")
            )
        )
        .scalars()
        .all()
    )
    return _rowcount(del_res), tuple(sorted(set(dropped_eps)))


async def _sync_locked_threads_wake_from_switchboard(
    session: AsyncSession,
    threads: Sequence[Thread],
    *,
    ts: datetime,
) -> None:
    """Recompute wake columns for already-locked ``idle``/``interrupted`` Threads after drop."""
    candidates = [t for t in threads if t.status in ("idle", "interrupted")]
    if not candidates:
        return

    candidate_ids = [t.thread_id for t in candidates]
    signal_tids = set(
        (
            await session.execute(
                select(col(ControlSignal.thread_id))
                .where(
                    col(ControlSignal.thread_id).in_(candidate_ids),
                    col(ControlSignal.status) == "pending",
                    col(ControlSignal.kind).in_(list(_WAKE_CONTROL_SIGNAL_KINDS)),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )

    for thread in candidates:
        has_immediate, next_due_at, _, _ = await compute_switchboard_schedule(
            session, f"thread:{thread.thread_id}", now=ts
        )
        has_wake_signal = thread.thread_id in signal_tids
        if has_immediate or has_wake_signal:
            thread.has_pending_work = True
            thread.next_wake_at = None
            thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, ts)
        elif next_due_at is not None:
            thread.has_pending_work = True
            thread.next_wake_at = next_due_at
            thread.wake_requested_at = _clamp_wake_requested_at(
                thread.wake_requested_at, next_due_at
            )
        else:
            thread.has_pending_work = False
            thread.next_wake_at = None
            thread.wake_requested_at = None
        thread.updated_at = ts


@dataclass(frozen=True)
class SwitchboardSourceSpec:
    """Initial ``Switchboard v1`` source line bound during ``create_thread``."""

    source_id: str
    display_name: str | None = None
    writable: bool = True
    coalesce_low: bool = True
    sink_kind: SwitchboardSinkKind = "direct"
    sink_config_json: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class MemberSpec:
    """Initial or upserted Channel membership specification."""

    actor_kind: str
    actor_id: str
    role: ChannelMemberRole = "member"
    auto_wake: bool | None = None
    wake_priority: ChannelWakePriority = "normal"
    ambient_delivery: ChannelAmbientDelivery = "context_on_wake"


@dataclass(frozen=True)
class ChannelMembershipSpec:
    """Initial Channel membership applied transactionally during ``create_thread``."""

    channel_id: str
    role: ChannelMemberRole = "member"
    auto_wake: bool | None = None
    wake_priority: ChannelWakePriority = "normal"
    ambient_delivery: ChannelAmbientDelivery = "context_on_wake"


@dataclass(frozen=True)
class MachineMountSpec:
    """Initial Machine mount applied transactionally during ``create_thread``."""

    machine_id: str
    alias: str
    is_default: bool = False
    is_execution_host: bool = False
    permissions: MountPermissions = "rw"


@dataclass(frozen=True)
class ArchiveChannelResult:
    """Summary of archiving a Channel (detaching Thread memberships without archiving Threads)."""

    channel: Channel
    detached_thread_ids: tuple[str, ...]


@dataclass(frozen=True)
class ArchiveThreadResult:
    """Summary of archiving a single Thread and detaching its Channel and Machine edges."""

    thread: Thread
    detached_machine_ids: tuple[str, ...]
    cancelled: bool = False


@dataclass(frozen=True)
class AppendChannelMessageResult:
    """Result of appending a homogeneous message to a Channel."""

    message: ChannelMessage
    created: bool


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
    entity = await session.get(
        model,
        ident,
        with_for_update=for_update,
        populate_existing=for_update,
    )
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
    all owned records (including owned ``kaly_switchboard_endpoints`` cascading
    ``sources`` and ``inbox``, scoped ``kaly_member_callback_deliveries`` and,
    for ``namespace`` tombstones, ``kaly_member_callbacks``), cross-channel
    ``kaly_channel_members`` entries referencing purged Threads, and invalidates
    any external ``machine_local`` Checkpoints referencing purged Machines.
    Stamps ``tombstone.purged_at`` and returns per-table deletion counts.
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
        "tool_effects": 0,
        "thread_checkpoints": 0,
        "thread_events": 0,
        "control_signals": 0,
        "switchboard_inbox": 0,
        "switchboard_sources": 0,
        "switchboard_endpoints": 0,
        "member_callback_deliveries": 0,
        "member_callbacks": 0,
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
        endpoint_ids = list(
            (
                await session.execute(
                    select(col(SwitchboardEndpoint.endpoint_id)).where(
                        col(SwitchboardEndpoint.resource_group_id).in_(rg_ids)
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
                ("tool_effects", ToolEffect, col(ToolEffect.thread_id)),
                ("thread_checkpoints", ThreadCheckpoint, col(ThreadCheckpoint.thread_id)),
                ("thread_events", ThreadEvent, col(ThreadEvent.thread_id)),
                ("control_signals", ControlSignal, col(ControlSignal.thread_id)),
            ):
                res = await session.execute(
                    sa.delete(model)
                    .where(col_ref.in_(thread_ids))
                    .execution_options(synchronize_session="fetch")
                )
                counts[key] += _rowcount(res)

        # Purge Switchboard inbox/sources/endpoints owned by purged RGs AND detach
        # any cross-group Switchboard sources/inbox items bound to purged Channels,
        # resyncing wake state on surviving external Threads whose pending items were purged.
        purged_channel_source_ids = [f"channel:{cid}" for cid in channel_ids]
        owned_ep_set = set(endpoint_ids)
        surviving_ext_ep_ids: list[str] = []
        if purged_channel_source_ids:
            ext_pending_eps = (
                (
                    await session.execute(
                        select(col(SwitchboardInboxItem.endpoint_id))
                        .distinct()
                        .where(
                            col(SwitchboardInboxItem.source_id).in_(purged_channel_source_ids),
                            col(SwitchboardInboxItem.status) == "pending",
                        )
                    )
                )
                .scalars()
                .all()
            )
            surviving_ext_ep_ids = sorted(
                ep_id for ep_id in ext_pending_eps if ep_id not in owned_ep_set
            )
        if surviving_ext_ep_ids:
            await session.execute(
                select(SwitchboardEndpoint)
                .where(col(SwitchboardEndpoint.endpoint_id).in_(surviving_ext_ep_ids))
                .order_by(col(SwitchboardEndpoint.endpoint_id).asc())
                .with_for_update()
            )
        surviving_ext_thread_ids = sorted(
            ep_id.removeprefix("thread:")
            for ep_id in surviving_ext_ep_ids
            if ep_id.startswith("thread:")
        )
        surviving_ext_threads: list[Thread] = []
        if surviving_ext_thread_ids:
            surviving_ext_threads = list(
                (
                    await session.execute(
                        select(Thread)
                        .where(col(Thread.thread_id).in_(surviving_ext_thread_ids))
                        .order_by(col(Thread.thread_id).asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )

        sw_inbox_predicates: list[Any] = []
        sw_source_predicates: list[Any] = []
        if endpoint_ids:
            sw_inbox_predicates.append(col(SwitchboardInboxItem.endpoint_id).in_(endpoint_ids))
            sw_source_predicates.append(col(SwitchboardSource.endpoint_id).in_(endpoint_ids))
        if purged_channel_source_ids:
            sw_inbox_predicates.append(
                col(SwitchboardInboxItem.source_id).in_(purged_channel_source_ids)
            )
            sw_source_predicates.append(
                col(SwitchboardSource.source_id).in_(purged_channel_source_ids)
            )
        if sw_inbox_predicates:
            res_swinb = await session.execute(
                sa.delete(SwitchboardInboxItem)
                .where(sa.or_(*sw_inbox_predicates))
                .execution_options(synchronize_session="fetch")
            )
            counts["switchboard_inbox"] += _rowcount(res_swinb)
        if sw_source_predicates:
            res_swsrc = await session.execute(
                sa.delete(SwitchboardSource)
                .where(sa.or_(*sw_source_predicates))
                .execution_options(synchronize_session="fetch")
            )
            counts["switchboard_sources"] += _rowcount(res_swsrc)
        if endpoint_ids:
            res_swep = await session.execute(
                sa.delete(SwitchboardEndpoint)
                .where(col(SwitchboardEndpoint.endpoint_id).in_(endpoint_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["switchboard_endpoints"] += _rowcount(res_swep)
        if surviving_ext_threads:
            await _sync_locked_threads_wake_from_switchboard(
                session, surviving_ext_threads, ts=ts
            )

        if channel_ids:
            res_mcbd_ch = await session.execute(
                sa.delete(MemberCallbackDelivery)
                .where(col(MemberCallbackDelivery.channel_id).in_(channel_ids))
                .execution_options(synchronize_session="fetch")
            )
            counts["member_callback_deliveries"] += _rowcount(res_mcbd_ch)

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

        # Remove members of purged Channels AND cross-group edges pointing at purged Threads.
        member_predicates: list[Any] = []
        if channel_ids:
            member_predicates.append(col(ChannelMember.channel_id).in_(channel_ids))
        if thread_ids:
            member_predicates.append(col(ChannelMember.thread_id).in_(thread_ids))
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

    # Always purge namespace-scoped callbacks and residual callback deliveries even if rg_ids=[].
    if scope_type == "namespace":
        res_mcbd_ns = await session.execute(
            sa.delete(MemberCallbackDelivery)
            .where(col(MemberCallbackDelivery.namespace) == scope_id)
            .execution_options(synchronize_session="fetch")
        )
        counts["member_callback_deliveries"] += _rowcount(res_mcbd_ns)

        res_mcb = await session.execute(
            sa.delete(MemberCallback)
            .where(col(MemberCallback.namespace) == scope_id)
            .execution_options(synchronize_session="fetch")
        )
        counts["member_callbacks"] += _rowcount(res_mcb)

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
    respect_paused: bool = False,
    now: datetime | None = None,
) -> ResourceGroup:
    """Restore ``auto_wake_credits`` to ``auto_wake_credit_limit`` on the group's credit pool.

    When ``respect_paused=True`` (used for quiet-channel automated root recharge),
    paused groups or credit pools are left untouched.
    """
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
    if respect_paused and (rg.auto_wake_paused or pool_rg.auto_wake_paused):
        return pool_rg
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
      owned active ``ownership_mode="managed"`` Machines to ``retired`` (queued
      for Worker GC destruction), and owned active ``ownership_mode="attached"``
      Machines synchronously to ``detached``.
    - For currently ``running`` owned Threads, inserts
      ``cancel(mode="force", reason="retired")`` control signals, bumps
      ``fencing_token``, and clears lease fields so stale Workers cannot
      resurrect archived Threads.
    - Detaches ``Thread`` memberships on owned Channels (preserving historical
      non-``Thread`` member rows) and all memberships held by owned Threads
      (preserving unrelated Threads/Channels in other ResourceGroups), without
      scanning or mutating ``kaly_channels.default_responder`` on external
      Channels (archived defaults are filtered at routing time).
    - Retires owned ``SwitchboardEndpoint`` rows (dropping their pending inbox
      items with ``drop_reason="endpoint_retired"``), unbinds retired
      ``channel:<id>`` ``SwitchboardSource`` lines from surviving external
      endpoints (dropping pending items with ``drop_reason="source_retired"``),
      and resyncs ``has_pending_work``/``next_wake_at``/``wake_requested_at`` on
      surviving external ``idle``/``interrupted`` Threads in canonical
      ``ResourceGroup -> Channel -> SwitchboardEndpoint -> Thread -> Machine``
      lock order.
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
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    owned_channel_ids = [ch.channel_id for ch in channels]
    archived_channel_ids: list[str] = []
    for ch in channels:
        if ch.status != "archived":
            ch.status = "archived"
            ch.archived_at = ch.archived_at or ts
            ch.updated_at = ts
            archived_channel_ids.append(ch.channel_id)

    owned_channel_sources = [f"channel:{cid}" for cid in owned_channel_ids]
    external_ep_ids: set[str] = set()
    if owned_channel_sources:
        src_eps = (
            (
                await session.execute(
                    select(col(SwitchboardSource.endpoint_id))
                    .where(col(SwitchboardSource.source_id).in_(owned_channel_sources))
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        inb_eps = (
            (
                await session.execute(
                    select(col(SwitchboardInboxItem.endpoint_id))
                    .where(
                        col(SwitchboardInboxItem.source_id).in_(owned_channel_sources),
                        col(SwitchboardInboxItem.status) == "pending",
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        external_ep_ids.update(src_eps)
        external_ep_ids.update(inb_eps)

    ep_predicate: Any = col(SwitchboardEndpoint.resource_group_id) == resource_group_id
    if external_ep_ids:
        ep_predicate = sa.or_(
            ep_predicate,
            col(SwitchboardEndpoint.endpoint_id).in_(sorted(external_ep_ids)),
        )
    locked_endpoints = list(
        (
            await session.execute(
                select(SwitchboardEndpoint)
                .where(ep_predicate)
                .order_by(col(SwitchboardEndpoint.endpoint_id).asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    owned_endpoints = [
        ep for ep in locked_endpoints if ep.resource_group_id == resource_group_id
    ]
    active_surviving_eps = {
        ep.endpoint_id: ep
        for ep in locked_endpoints
        if ep.resource_group_id != resource_group_id and ep.status == "active"
    }

    await _retire_endpoints_and_drop_pending(session, owned_endpoints, ts=ts)
    _, dropped_channel_eps = await unbind_switchboard_sources_and_drop_pending(
        session,
        source_ids=owned_channel_sources,
        drop_reason="source_retired",
    )
    surviving_resync_tids = sorted(
        active_surviving_eps[ep_id].consumer_id
        for ep_id in dropped_channel_eps
        if ep_id in active_surviving_eps and active_surviving_eps[ep_id].consumer_kind == "thread"
    )

    thread_predicate: Any = col(Thread.resource_group_id) == resource_group_id
    if surviving_resync_tids:
        thread_predicate = sa.or_(
            thread_predicate,
            col(Thread.thread_id).in_(surviving_resync_tids),
        )
    locked_threads = list(
        (
            await session.execute(
                select(Thread)
                .where(thread_predicate)
                .order_by(col(Thread.thread_id).asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    threads = [t for t in locked_threads if t.resource_group_id == resource_group_id]
    surviving_threads = [
        t for t in locked_threads if t.resource_group_id != resource_group_id
    ]
    owned_thread_ids = [t.thread_id for t in threads]
    archived_thread_ids, cancelled_thread_ids = _archive_threads(
        session, threads, cancel_reason="retired", ts=ts
    )
    await _sync_locked_threads_wake_from_switchboard(session, surviving_threads, ts=ts)

    machines = list(
        (
            await session.execute(
                select(Machine)
                .where(col(Machine.resource_group_id) == resource_group_id)
                .order_by(col(Machine.machine_id).asc())
                .with_for_update()
                .execution_options(populate_existing=True)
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

    # Detach Thread memberships on owned Channels (preserving historical non-Thread
    # member rows) and detach all memberships held by owned Threads without mutating
    # external Channels or Threads in other ResourceGroups.
    member_predicates: list[Any] = []
    if owned_channel_ids:
        member_predicates.append(
            sa.and_(
                col(ChannelMember.channel_id).in_(owned_channel_ids),
                col(ChannelMember.thread_id).is_not(None),
            )
        )
    if owned_thread_ids:
        member_predicates.append(col(ChannelMember.thread_id).in_(owned_thread_ids))
    if member_predicates:
        await session.execute(
            sa.delete(ChannelMember)
            .where(sa.or_(*member_predicates))
            .execution_options(synchronize_session="fetch")
        )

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
    expected_namespace: str | None = None,
    now: datetime | None = None,
) -> RetireMachineResult:
    """Idempotently retire (``managed``) or detach (``attached``) a single Machine.

    - When ``expected_namespace`` is supplied, validates ``machine.namespace ==
      expected_namespace`` inside the ``FOR UPDATE`` lock (raising
      ``ForbiddenError(code="cross_namespace_forbidden")`` on mismatch).
    - ``ownership_mode == "managed"``: transitions ``active -> retired`` and
      queues Worker GC physical destruction (``next_gc_at = now``), without
      regressing an already ``destroyed`` Machine.
    - ``ownership_mode == "attached"``: synchronously transitions
      ``active -> detached`` (``detached_at = now``, ``next_gc_at = None``),
      never queuing physical destruction of the external host.
    - In both modes, force-detaches all mounts (including same-namespace
      cross-group mounts) and invalidates any ``locality="machine_local"``
      Checkpoints referencing ``machine_id`` while preserving ``Thread`` and
      ``Channel`` liveness.
    """
    machine = await _get_or_404(
        session, Machine, machine_id, label="Machine", id_field="machine_id", for_update=True
    )
    if expected_namespace is not None and machine.namespace != expected_namespace:
        raise ForbiddenError(
            f"Machine '{machine_id}' belongs to namespace '{machine.namespace}', "
            f"not '{expected_namespace}'",
            code="cross_namespace_forbidden",
            details={
                "machine_id": machine_id,
                "machine_namespace": machine.namespace,
                "expected_namespace": expected_namespace,
            },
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
    record = await session.get(
        MachineSnapshot, snapshot_id, with_for_update=True, populate_existing=True
    )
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
    """Mount a Machine onto a Thread enforcing namespace isolation and execution-host invariants.

    - Locks ``Thread -> Machine`` and enforces strictly
      ``thread.namespace == machine.namespace`` (raising
      ``ForbiddenError(code="cross_namespace_forbidden")`` on mismatch).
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

    if thread.namespace != machine.namespace:
        raise ForbiddenError(
            f"Machine '{machine_id}' cannot be mounted across namespaces onto "
            f"Thread '{thread_id}'",
            code="cross_namespace_forbidden",
            details={
                "thread_id": thread_id,
                "thread_namespace": thread.namespace,
                "machine_id": machine_id,
                "machine_namespace": machine.namespace,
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
    dispatch_policy: ChannelDispatchPolicy = "targeted",
    initial_members: Sequence[MemberSpec] = (),
    now: datetime | None = None,
) -> Channel:
    """Create a pure homogeneous Channel inside an active ResourceGroup.

    Seeds zero built-in members; ``default_responder`` is configured via
    ``update_channel`` after writable members join. Initial members are applied via
    ``upsert_channel_member`` under canonical lock ordering
    (``ResourceGroup -> Channel -> referenced SwitchboardEndpoints asc ->
    referenced Threads asc``).
    """
    _require_valid_choice(dispatch_policy, VALID_CHANNEL_DISPATCH_POLICIES, "dispatch_policy")
    rg = await _require_active_rg(session, resource_group_id, action="create Channel in")

    ts = _utcnow(now)
    channel = Channel(
        channel_id=channel_id or new_id("ch"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        status="active",
        dispatch_policy=dispatch_policy,
        default_responder=None,
        last_seq=0,
        created_at=ts,
        updated_at=ts,
    )
    session.add(channel)
    await session.flush()

    # Apply non-thread members first and thread members in ascending actor_id
    # order so Thread row locks follow canonical lock ordering.
    non_thread_specs = [m for m in initial_members if m.actor_kind != "thread"]
    thread_specs = sorted(
        (m for m in initial_members if m.actor_kind == "thread"),
        key=lambda m: m.actor_id,
    )
    for spec in (*non_thread_specs, *thread_specs):
        await upsert_channel_member(
            session,
            channel_id=channel.channel_id,
            actor_kind=spec.actor_kind,
            actor_id=spec.actor_id,
            role=spec.role,
            auto_wake=spec.auto_wake,
            wake_priority=spec.wake_priority,
            ambient_delivery=spec.ambient_delivery,
            now=ts,
        )
    return channel


async def get_channel(session: AsyncSession, channel_id: str) -> Channel | None:
    """Fetch a Channel by primary key, or ``None`` if absent."""
    return await session.get(Channel, channel_id)


async def list_channels(session: AsyncSession, resource_group_id: str) -> list[Channel]:
    """List all Channels owned by ``resource_group_id`` ordered by creation time."""
    stmt = (
        select(Channel)
        .where(col(Channel.resource_group_id) == resource_group_id)
        .order_by(col(Channel.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def update_channel(
    session: AsyncSession,
    channel_id: str,
    *,
    dispatch_policy: ChannelDispatchPolicy | _UnsetType = UNSET,
    default_responder: str | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> Channel:
    """Update dispatch policy or default responder on an active Channel.

    When setting a non-null ``default_responder``, requires canonical
    ``"<actor_kind>:<actor_id>"`` matching an active ``member | moderator`` row
    on ``channel_id`` with ``auto_wake=True`` (and non-``archived`` Thread in
    ``Channel -> Thread`` lock order when ``actor_kind == "thread"``; else
    raises ``ConflictError(code="invalid_state")``).
    """
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    await assert_not_tombstoned(
        session, namespace=channel.namespace, resource_group_id=channel.resource_group_id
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
        if default_responder is not None:
            if ":" not in default_responder:
                raise ConflictError(
                    f"default_responder '{default_responder}' must use canonical 'kind:id' format",
                    code="invalid_state",
                    details={"channel_id": channel_id, "default_responder": default_responder},
                )
            resp_kind, resp_id = default_responder.split(":", 1)
            if (
                not resp_kind
                or not resp_id
                or resp_kind != resp_kind.strip()
                or resp_id != resp_id.strip()
            ):
                raise ConflictError(
                    f"default_responder '{default_responder}' must use canonical 'kind:id' format",
                    code="invalid_state",
                    details={"channel_id": channel_id, "default_responder": default_responder},
                )
            if resp_kind == "thread":
                thread = await session.get(
                    Thread, resp_id, with_for_update=True, populate_existing=True
                )
                if thread is None or thread.status == "archived":
                    raise ConflictError(
                        f"default_responder '{default_responder}' must reference an active Thread",
                        code="invalid_state",
                        details={"channel_id": channel_id, "default_responder": default_responder},
                    )
            membership = await session.get(ChannelMember, (channel_id, resp_kind, resp_id))
            if (
                membership is None
                or membership.role not in ("member", "moderator")
                or not membership.auto_wake
            ):
                raise ConflictError(
                    f"default_responder '{default_responder}' must hold a writable "
                    f"(member|moderator) auto_wake=true membership on Channel '{channel_id}'",
                    code="invalid_state",
                    details={"channel_id": channel_id, "default_responder": default_responder},
                )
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
    """Idempotently archive a Channel and detach its Thread memberships.

    Transitions only the ``Channel`` to ``archived`` (write-locked,
    read-retained), deletes ``kaly_channel_members`` rows with
    ``thread_id IS NOT NULL`` (preserving historical non-Thread member roster),
    unbinds ``channel:<channel_id>`` from ``kaly_switchboard_sources``, marks
    its pending ``SwitchboardInboxItem`` rows ``dropped(drop_reason="source_retired")``,
    and resyncs ``has_pending_work``/``next_wake_at``/``wake_requested_at`` on
    affected ``idle``/``interrupted`` Threads in canonical
    ``Channel -> SwitchboardEndpoint -> Thread`` lock order. Never archives
    attached ``Thread``s.
    """
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    ts = _utcnow(now)
    if channel.status != "archived":
        channel.status = "archived"
        channel.archived_at = channel.archived_at or ts
        channel.updated_at = ts

    detached_rows = (
        (
            await session.execute(
                sa.delete(ChannelMember)
                .where(
                    col(ChannelMember.channel_id) == channel_id,
                    col(ChannelMember.thread_id).is_not(None),
                )
                .returning(col(ChannelMember.thread_id))
                .execution_options(synchronize_session="fetch")
            )
        )
        .scalars()
        .all()
    )
    detached_thread_ids = tuple(sorted(tid for tid in detached_rows if tid is not None))

    # Unbind `channel:<id>` from Switchboard v1 sources, drop pending inbox items,
    # and resync affected idle/interrupted Threads in SwitchboardEndpoint -> Thread order.
    channel_source_id = f"channel:{channel_id}"
    candidate_ep_ids = sorted(
        set(
            (
                await session.execute(
                    select(col(SwitchboardSource.endpoint_id))
                    .where(col(SwitchboardSource.source_id) == channel_source_id)
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        | set(
            (
                await session.execute(
                    select(col(SwitchboardInboxItem.endpoint_id))
                    .where(
                        col(SwitchboardInboxItem.source_id) == channel_source_id,
                        col(SwitchboardInboxItem.status) == "pending",
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    )
    locked_eps = (
        {
            ep.endpoint_id: ep
            for ep in (
                await session.execute(
                    select(SwitchboardEndpoint)
                    .where(col(SwitchboardEndpoint.endpoint_id).in_(candidate_ep_ids))
                    .order_by(col(SwitchboardEndpoint.endpoint_id).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        }
        if candidate_ep_ids
        else {}
    )
    _, dropped_ep_ids = await unbind_switchboard_sources_and_drop_pending(
        session,
        source_ids=(channel_source_id,),
        drop_reason="source_retired",
    )
    resync_tids = sorted(
        locked_eps[ep_id].consumer_id
        for ep_id in dropped_ep_ids
        if ep_id in locked_eps
        and locked_eps[ep_id].status == "active"
        and locked_eps[ep_id].consumer_kind == "thread"
    )
    if resync_tids:
        resync_threads = list(
            (
                await session.execute(
                    select(Thread)
                    .where(col(Thread.thread_id).in_(resync_tids))
                    .order_by(col(Thread.thread_id).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        await _sync_locked_threads_wake_from_switchboard(session, resync_threads, ts=ts)

    await session.flush()
    return ArchiveChannelResult(
        channel=channel,
        detached_thread_ids=detached_thread_ids,
    )


async def upsert_channel_member(
    session: AsyncSession,
    *,
    channel_id: str,
    actor_kind: str,
    actor_id: str,
    role: ChannelMemberRole = "member",
    auto_wake: bool | None = None,
    wake_priority: ChannelWakePriority | _UnsetType = UNSET,
    ambient_delivery: ChannelAmbientDelivery | _UnsetType = UNSET,
    now: datetime | None = None,
) -> ChannelMember:
    """Idempotently register or update an actor's membership in ``kaly_channel_members``.

    Contract details:
    - Locks ``Channel -> SwitchboardEndpoint -> Thread`` (when
      ``actor_kind == "thread"``) in canonical order.
    - For ``actor_kind == "thread"``: enforces active non-tombstoned Thread and
      strictly same ``namespace`` (``ForbiddenError(code="cross_namespace_forbidden")``),
      and synchronizes ``SwitchboardSource(endpoint_id="thread:<id>",
      source_id="channel:<cid>", sink_kind="channel", writable=role in WRITABLE)``.
    - For ``actor_kind != "thread"``: trusts host-supplied opaque identifiers
      without external auth (``thread_id = None``).
    - Validates explicit ``auto_wake=True`` against ``ck_kaly_cm_auto_wake``
      (``role IN ('member', 'moderator')``), raising ``ValueError`` (mapped to
      HTTP 422) otherwise.
    - On insert: initializes ``last_consumed_seq = channel.last_seq`` (join-from-now),
      defaults ``wake_priority="normal"`` and ``ambient_delivery="context_on_wake"``,
      and defaults ``auto_wake`` to ``False`` for ``actor_kind == "user"`` or
      ``role == "observer"``, and ``True`` for non-``user`` writable members.
    - On conflict: preserves ``last_consumed_seq``, updates ``role``, ``auto_wake``,
      ``wake_priority``, and ``ambient_delivery`` (preserving existing values for
      omitted ``UNSET`` fields).
    - Clears ``channel.default_responder = None`` if the matching ``kind:id`` member
      transitions to ``observer`` or ``auto_wake=False``.
    """
    _require_valid_choice(role, VALID_CHANNEL_MEMBER_ROLES, "role")
    if not isinstance(wake_priority, _UnsetType):
        _require_valid_choice(wake_priority, VALID_CHANNEL_WAKE_PRIORITIES, "wake_priority")
    if not isinstance(ambient_delivery, _UnsetType):
        _require_valid_choice(
            ambient_delivery, VALID_CHANNEL_AMBIENT_DELIVERIES, "ambient_delivery"
        )
    is_thread = actor_kind == "thread"
    if auto_wake is True and role not in ("member", "moderator"):
        raise ValueError("auto_wake=True is only permitted when role is 'member' or 'moderator'")

    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    await assert_not_tombstoned(
        session, namespace=channel.namespace, resource_group_id=channel.resource_group_id
    )
    if channel.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )

    ts = _utcnow(now)
    thread_id_col: str | None = None
    thread_endpoint_id: str | None = None
    if is_thread:
        thread_endpoint_id = f"thread:{actor_id}"
        ep = await session.get(
            SwitchboardEndpoint,
            thread_endpoint_id,
            with_for_update=True,
            populate_existing=True,
        )
        thread = await _get_or_404(
            session, Thread, actor_id, label="Thread", id_field="thread_id", for_update=True
        )
        await assert_not_tombstoned(
            session, namespace=thread.namespace, resource_group_id=thread.resource_group_id
        )
        if thread.status == "archived":
            raise ConflictError(
                f"Thread '{actor_id}' is archived",
                code="target_archived",
                details={"thread_id": actor_id},
            )
        if thread.namespace != channel.namespace:
            raise ForbiddenError(
                f"Thread '{actor_id}' cannot cross namespace boundaries into '{channel_id}'",
                code="cross_namespace_forbidden",
                details={
                    "thread_id": actor_id,
                    "thread_namespace": thread.namespace,
                    "channel_id": channel_id,
                    "channel_namespace": channel.namespace,
                },
            )
        if ep is None:
            ep = SwitchboardEndpoint(
                endpoint_id=thread_endpoint_id,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                consumer_kind="thread",
                consumer_id=thread.thread_id,
                status="active",
                protocol_version="v1",
                created_at=ts,
                updated_at=ts,
            )
            session.add(ep)
            await session.flush()
        thread_id_col = actor_id

    existing = await session.get(ChannelMember, (channel_id, actor_kind, actor_id))
    if existing is None:
        resolved_auto_wake = (
            auto_wake
            if auto_wake is not None
            else (actor_kind != "user" and role in ("member", "moderator"))
        )
        resolved_wake_priority: str = (
            "normal" if isinstance(wake_priority, _UnsetType) else wake_priority
        )
        resolved_ambient: str = (
            "context_on_wake" if isinstance(ambient_delivery, _UnsetType) else ambient_delivery
        )
        member = ChannelMember(
            channel_id=channel_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
            thread_id=thread_id_col,
            role=role,
            auto_wake=resolved_auto_wake,
            wake_priority=resolved_wake_priority,
            ambient_delivery=resolved_ambient,
            last_consumed_seq=channel.last_seq,
            created_at=ts,
            updated_at=ts,
        )
        session.add(member)
    else:
        if auto_wake is not None:
            resolved_auto_wake = auto_wake
        elif role == "observer":
            resolved_auto_wake = False
        elif existing.role == "observer" and role in ("member", "moderator"):
            resolved_auto_wake = actor_kind != "user"
        else:
            resolved_auto_wake = existing.auto_wake
        existing.role = role
        existing.auto_wake = resolved_auto_wake
        if not isinstance(wake_priority, _UnsetType):
            existing.wake_priority = wake_priority
        if not isinstance(ambient_delivery, _UnsetType):
            existing.ambient_delivery = ambient_delivery
        existing.updated_at = ts
        member = existing

    if is_thread and thread_endpoint_id is not None:
        source_id = f"channel:{channel_id}"
        writable = role in WRITABLE_CHANNEL_ROLES
        existing_src = await session.get(SwitchboardSource, (thread_endpoint_id, source_id))
        if existing_src is None:
            session.add(
                SwitchboardSource(
                    endpoint_id=thread_endpoint_id,
                    source_id=source_id,
                    display_name=None,
                    writable=writable,
                    coalesce_low=True,
                    sink_kind="channel",
                    sink_config_json={"channel_id": channel_id},
                    created_at=ts,
                    updated_at=ts,
                )
            )
        else:
            existing_src.writable = writable
            existing_src.sink_kind = "channel"
            existing_src.sink_config_json = {"channel_id": channel_id}
            existing_src.updated_at = ts

    member_compact = f"{actor_kind}:{actor_id}"
    if channel.default_responder == member_compact and (
        role == "observer" or not resolved_auto_wake
    ):
        channel.default_responder = None
        channel.updated_at = ts

    await session.flush()
    return member


async def remove_channel_member(
    session: AsyncSession,
    *,
    channel_id: str,
    actor_kind: str,
    actor_id: str,
    now: datetime | None = None,
) -> bool:
    """Lock ``Channel``, remove a membership row, unbind Switchboard source, clear default."""
    channel = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    await assert_not_tombstoned(
        session, namespace=channel.namespace, resource_group_id=channel.resource_group_id
    )
    if channel.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )
    ts = _utcnow(now)
    res = await session.execute(
        sa.delete(ChannelMember)
        .where(
            col(ChannelMember.channel_id) == channel_id,
            col(ChannelMember.actor_kind) == actor_kind,
            col(ChannelMember.actor_id) == actor_id,
        )
        .execution_options(synchronize_session="fetch")
    )
    removed = _rowcount(res) > 0
    if actor_kind == "thread":
        endpoint_id = f"thread:{actor_id}"
        source_id = f"channel:{channel_id}"
        endpoint = await session.get(
            SwitchboardEndpoint,
            endpoint_id,
            with_for_update=True,
            populate_existing=True,
        )
        _, dropped_eps = await unbind_switchboard_sources_and_drop_pending(
            session,
            source_ids=(source_id,),
            endpoint_ids=(endpoint_id,),
            drop_reason="source_unbound",
        )
        if dropped_eps and endpoint is not None and endpoint.status == "active":
            thread = await session.get(
                Thread,
                actor_id,
                with_for_update=True,
                populate_existing=True,
            )
            if thread is not None:
                await _sync_locked_threads_wake_from_switchboard(session, (thread,), ts=ts)
    if channel.default_responder == f"{actor_kind}:{actor_id}":
        channel.default_responder = None
        channel.updated_at = ts
    await session.flush()
    return removed


async def list_channel_members(session: AsyncSession, channel_id: str) -> list[ChannelMember]:
    """List all explicit members registered on ``channel_id``."""
    stmt = (
        select(ChannelMember)
        .where(col(ChannelMember.channel_id) == channel_id)
        .order_by(col(ChannelMember.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_thread_channels(session: AsyncSession, thread_id: str) -> list[ChannelMember]:
    """List all Channel memberships currently held by ``thread_id``."""
    stmt = (
        select(ChannelMember)
        .where(col(ChannelMember.thread_id) == thread_id)
        .order_by(col(ChannelMember.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def advance_member_watermark(
    session: AsyncSession,
    *,
    channel_id: str,
    actor_kind: str,
    actor_id: str,
    last_consumed_seq: int,
    expected_token: int | None = None,
    now: datetime | None = None,
) -> ChannelMember | None:
    """Advance ``kaly_channel_members.last_consumed_seq`` monotonically up to ``channel.last_seq``.

    Verifies ``expected_token`` on ``kaly_threads`` when ``actor_kind == "thread"``
    and ``expected_token is not None``. Returns the updated ``ChannelMember`` row,
    or ``None`` if the membership row is absent.
    """
    if last_consumed_seq < 0:
        raise ConflictError(
            "last_consumed_seq must be >= 0",
            code="invalid_state",
            details={"last_consumed_seq": last_consumed_seq},
        )
    if actor_kind == "thread" and expected_token is not None:
        await _lock_and_verify_fencing(session, actor_id, expected_token)
    ts = _utcnow(now)
    channel_last_seq_subq = (
        select(col(Channel.last_seq))
        .where(col(Channel.channel_id) == channel_id)
        .scalar_subquery()
    )
    update_stmt = (
        sa.update(ChannelMember)
        .where(
            col(ChannelMember.channel_id) == channel_id,
            col(ChannelMember.actor_kind) == actor_kind,
            col(ChannelMember.actor_id) == actor_id,
        )
        .values(
            last_consumed_seq=sa.func.greatest(
                col(ChannelMember.last_consumed_seq),
                sa.func.least(last_consumed_seq, sa.func.coalesce(channel_last_seq_subq, 0)),
            ),
            updated_at=ts,
        )
        .returning(ChannelMember)
    )
    return (
        await session.execute(
            select(ChannelMember)
            .from_statement(update_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


async def create_thread(
    session: AsyncSession,
    *,
    resource_group_id: str,
    thread_id: str | None = None,
    profile_id: str | None = None,
    harness_config: Mapping[str, Any] | None = None,
    inline_runtime_config: Mapping[str, Any] | None = None,
    low_max_defer_seconds: int | None = None,
    sources: Sequence[SwitchboardSourceSpec] = (),
    channel_memberships: Sequence[ChannelMembershipSpec] = (),
    machine_mounts: Sequence[MachineMountSpec] = (),
    now: datetime | None = None,
) -> Thread:
    """Create a standalone Thread + SwitchboardEndpoint with optional sources and edges.

    Applies initial ``sources``, ``channel_memberships``, and ``machine_mounts``
    atomically within the same transaction under canonical lock ordering:
    ``ResourceGroup -> Channels (asc) -> SwitchboardEndpoint -> Thread -> Machines (asc)``.
    """
    validate_switchboard_defer_seconds(low_max_defer_seconds)
    validated_sources: list[tuple[str, SwitchboardSourceSpec]] = []
    for src in sources:
        cleaned_sid = validate_switchboard_source_id(
            src.source_id, allow_channel_prefix=False
        )
        validate_switchboard_sink_kind(src.sink_kind, allow_channel_sink=False)
        validated_sources.append((cleaned_sid, src))

    rg = await _require_active_rg(session, resource_group_id, action="create Thread in")
    ts = _utcnow(now)

    # Pre-lock referenced Channels in ascending channel_id order before creating
    # the Thread row to maintain canonical lock ordering.
    if channel_memberships:
        unique_channel_ids = sorted({spec.channel_id for spec in channel_memberships})
        locked_channels = {
            ch.channel_id: ch
            for ch in (
                await session.execute(
                    select(Channel)
                    .where(col(Channel.channel_id).in_(unique_channel_ids))
                    .order_by(col(Channel.channel_id).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        }
        for cid in unique_channel_ids:
            if cid not in locked_channels:
                raise NotFoundError(f"Channel '{cid}' not found", details={"channel_id": cid})

    tid = thread_id or new_id("th")
    thread = Thread(
        thread_id=tid,
        namespace=rg.namespace,
        profile_id=profile_id,
        resource_group_id=rg.resource_group_id,
        status="idle",
        has_pending_work=False,
        harness_config=dict(harness_config) if harness_config is not None else None,
        inline_runtime_config=(
            dict(inline_runtime_config) if inline_runtime_config is not None else None
        ),
        fencing_token=0,
        last_seq=0,
        created_at=ts,
        updated_at=ts,
    )
    endpoint_id = f"thread:{tid}"
    endpoint = SwitchboardEndpoint(
        endpoint_id=endpoint_id,
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        consumer_kind="thread",
        consumer_id=tid,
        status="active",
        protocol_version="v1",
        last_inbox_seq=0,
        max_consumed_inbox_seq=0,
        low_max_defer_seconds=low_max_defer_seconds,
        created_at=ts,
        updated_at=ts,
    )
    session.add(thread)
    session.add(endpoint)
    await session.flush()

    seen_sources: set[str] = set()
    for sid, src_spec in validated_sources:
        if sid in seen_sources:
            continue
        seen_sources.add(sid)
        session.add(
            SwitchboardSource(
                endpoint_id=endpoint_id,
                source_id=sid,
                display_name=src_spec.display_name,
                writable=src_spec.writable,
                coalesce_low=src_spec.coalesce_low,
                sink_kind=src_spec.sink_kind,
                sink_config_json=(
                    dict(src_spec.sink_config_json)
                    if src_spec.sink_config_json is not None
                    else {}
                ),
                created_at=ts,
                updated_at=ts,
            )
        )
    if seen_sources:
        await session.flush()

    for mem_spec in channel_memberships:
        await upsert_channel_member(
            session,
            channel_id=mem_spec.channel_id,
            actor_kind="thread",
            actor_id=thread.thread_id,
            role=mem_spec.role,
            auto_wake=mem_spec.auto_wake,
            wake_priority=mem_spec.wake_priority,
            ambient_delivery=mem_spec.ambient_delivery,
            now=ts,
        )

    if machine_mounts:
        unique_machine_ids = sorted({spec.machine_id for spec in machine_mounts})
        locked_machines = {
            m.machine_id: m
            for m in (
                await session.execute(
                    select(Machine)
                    .where(col(Machine.machine_id).in_(unique_machine_ids))
                    .order_by(col(Machine.machine_id).asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        }
        for mid in unique_machine_ids:
            if mid not in locked_machines:
                raise NotFoundError(f"Machine '{mid}' not found", details={"machine_id": mid})
        for mount_spec in machine_mounts:
            await mount_machine(
                session,
                thread_id=thread.thread_id,
                machine_id=mount_spec.machine_id,
                alias=mount_spec.alias,
                is_default=mount_spec.is_default,
                is_execution_host=mount_spec.is_execution_host,
                permissions=mount_spec.permissions,
                now=ts,
            )

    return thread


async def get_thread(session: AsyncSession, thread_id: str) -> Thread | None:
    """Fetch a Thread by primary key, or ``None`` if absent."""
    return await session.get(Thread, thread_id)


async def list_threads(session: AsyncSession, resource_group_id: str) -> list[Thread]:
    """List all Threads owned by ``resource_group_id`` ordered by creation time."""
    stmt = (
        select(Thread)
        .where(col(Thread.resource_group_id) == resource_group_id)
        .order_by(col(Thread.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def update_thread(
    session: AsyncSession,
    thread_id: str,
    *,
    profile_id: str | None | _UnsetType = UNSET,
    harness_config: Mapping[str, Any] | None | _UnsetType = UNSET,
    inline_runtime_config: Mapping[str, Any] | None | _UnsetType = UNSET,
    now: datetime | None = None,
) -> Thread:
    """Update mutable configuration fields on an active Thread."""
    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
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
    now: datetime | None = None,
) -> ArchiveThreadResult:
    """Idempotently archive a single Thread, retire its SwitchboardEndpoint, and detach edges.

    - Acquires locks in canonical ``SwitchboardEndpoint -> Thread`` order.
    - If running, emits ``cancel(mode="force", reason="archived")``, increments
      ``fencing_token``, and clears lease fields.
    - Retires ``SwitchboardEndpoint("thread:<tid>")`` and marks pending inbox
      items ``dropped(drop_reason="endpoint_retired")``.
    - Deletes ``kaly_channel_members`` rows with ``thread_id == tid``.
    - Deletes ``kaly_thread_machines`` rows with ``thread_id == tid`` returning
      detached ``machine_id``s.
    - Never scans, locks, or mutates ``kaly_channels``.
    """
    endpoint_id = f"thread:{thread_id}"
    endpoint = await session.get(
        SwitchboardEndpoint,
        endpoint_id,
        with_for_update=True,
        populate_existing=True,
    )
    thread = await _get_or_404(
        session, Thread, thread_id, label="Thread", id_field="thread_id", for_update=True
    )
    ts = _utcnow(now)
    _, cancelled_ids = _archive_threads(session, [thread], cancel_reason="archived", ts=ts)

    if endpoint is not None:
        await _retire_endpoints_and_drop_pending(session, (endpoint,), ts=ts)

    await session.execute(
        sa.delete(ChannelMember)
        .where(col(ChannelMember.thread_id) == thread_id)
        .execution_options(synchronize_session="fetch")
    )
    detached_mids = (
        (
            await session.execute(
                sa.delete(ThreadMachine)
                .where(col(ThreadMachine.thread_id) == thread_id)
                .returning(col(ThreadMachine.machine_id))
                .execution_options(synchronize_session="fetch")
            )
        )
        .scalars()
        .all()
    )
    await session.flush()
    return ArchiveThreadResult(
        thread=thread,
        detached_machine_ids=tuple(sorted(detached_mids)),
        cancelled=bool(cancelled_ids),
    )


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
        thread.next_wake_at = None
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
            thread.next_wake_at = None
            thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, ts)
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
# Fenced Worker State Persistence (Events, Checkpoints, ToolEffects)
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
    event_types: Sequence[str] | None = None,
    turn_id: str | None = None,
) -> list[ThreadEvent]:
    """Read durable Thread events after ``after_seq`` with optional type and ``turn_id`` filters."""
    stmt = select(ThreadEvent).where(
        col(ThreadEvent.thread_id) == thread_id,
        col(ThreadEvent.seq) > after_seq,
    )
    if event_types is not None:
        if len(event_types) == 0:
            return []
        stmt = stmt.where(col(ThreadEvent.event_type).in_(list(event_types)))
    if turn_id is not None:
        stmt = stmt.where(col(ThreadEvent.turn_id) == turn_id)
    stmt = stmt.order_by(col(ThreadEvent.seq).asc()).limit(limit)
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
    last_folded_event_seq: int | None = None,
    snapshot_payload: Mapping[str, Any] | None = None,
    oar_runtime: str | None = None,
    harness_session_id: str | None = None,
    host_machine_id: str | None = None,
    session_dir: str | None = None,
    invalidated_reason: str | None = None,
    last_machine_state_digest: str | None = None,
    now: datetime | None = None,
) -> ThreadCheckpoint:
    """Persist a fenced Thread Checkpoint recording ``last_folded_event_seq``."""
    _require_valid_choice(locality, VALID_CHECKPOINT_LOCALITIES, "locality")
    _require_valid_choice(harness_type, VALID_HARNESS_TYPES, "harness_type")
    _require_valid_choice(state, VALID_CHECKPOINT_STATES, "state")
    if locality == "control_plane" and host_machine_id is not None:
        raise ConflictError(
            "control_plane checkpoints must have host_machine_id = NULL",
            code="invalid_state",
            details={"locality": locality, "host_machine_id": host_machine_id},
        )
    if last_folded_event_seq is not None and last_folded_event_seq < 0:
        raise ConflictError(
            "last_folded_event_seq must be >= 0",
            code="invalid_state",
            details={"last_folded_event_seq": last_folded_event_seq},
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
        last_folded_event_seq if last_folded_event_seq is not None else thread.last_seq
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
        last_folded_event_seq=watermark,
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


# ---------------------------------------------------------------------------
# Messaging, Inbox Deliveries, Control Signals & Scoped FTS
# ---------------------------------------------------------------------------


async def find_channel_message_by_idempotency_key(
    session: AsyncSession,
    *,
    channel_id: str,
    idempotency_key: str,
) -> ChannelMessage | None:
    """Resolve an existing message by ``idempotency_key`` on ``channel_id``.

    Returns the existing ``ChannelMessage`` when it belongs to ``channel_id``,
    ``None`` when unused, or raises ``ConflictError(code="duplicate")`` without
    disclosing foreign channel identifiers when the key belongs to another
    Channel.
    """
    existing = (
        await session.execute(
            select(ChannelMessage).where(col(ChannelMessage.idempotency_key) == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing is not None and existing.channel_id != channel_id:
        raise ConflictError(
            f"idempotency_key '{idempotency_key}' already exists on another Channel",
            code="duplicate",
            details={"idempotency_key": idempotency_key},
        )
    return existing


async def prepare_channel_for_message_append(
    session: AsyncSession,
    *,
    channel_id: str,
    idempotency_key: str | None = None,
    expected_namespace: str | None = None,
    require_active: bool = True,
) -> tuple[Channel, ChannelMessage | None]:
    """Lock ``channel_id`` for write, verify namespace/tombstones, and optionally check idempotency.

    Returns ``(channel, existing_message)``. When ``existing_message`` is non-None,
    the caller should return it immediately with ``created=False`` without writing.
    """
    if expected_namespace is not None:
        await assert_not_tombstoned(session, namespace=expected_namespace)

    target_ch = await _get_or_404(
        session, Channel, channel_id, label="Channel", id_field="channel_id", for_update=True
    )
    if expected_namespace is not None and target_ch.namespace != expected_namespace:
        raise ForbiddenError(
            f"Channel '{channel_id}' does not belong to namespace '{expected_namespace}'",
            code="cross_namespace_forbidden",
            details={"channel_id": channel_id},
        )
    await assert_not_tombstoned(
        session, namespace=target_ch.namespace, resource_group_id=target_ch.resource_group_id
    )

    if idempotency_key is not None:
        existing = await find_channel_message_by_idempotency_key(
            session,
            channel_id=channel_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return target_ch, existing

    if require_active and target_ch.status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )
    return target_ch, None


async def insert_channel_message_locked(
    session: AsyncSession,
    *,
    channel: Channel,
    from_kind: str,
    from_id: str,
    body_text: str = "",
    from_display_name: str | None = None,
    idempotency_key: str | None = None,
    to_members: Sequence[str] = (),
    reply_to: str | None = None,
    stream_id: str | None = None,
    hop_count: int = 0,
    woken_members: Sequence[str] = (),
    attachments_json: Sequence[Mapping[str, Any]] | None = None,
    metadata_json: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> AppendChannelMessageResult:
    """Allocate monotonic ``seq`` and insert a ``ChannelMessage`` on an already-locked Channel."""
    if hop_count < 0:
        raise ConflictError(
            "hop_count must be >= 0",
            code="invalid_state",
            details={"hop_count": hop_count},
        )

    ts = _utcnow(now)
    attachments = [dict(a) for a in attachments_json] if attachments_json is not None else []
    metadata = dict(metadata_json) if metadata_json is not None else {}
    deduped_to = list(dict.fromkeys(m for m in to_members if m))
    deduped_woken = list(dict.fromkeys(m for m in woken_members if m))

    channel.last_seq += 1
    channel.updated_at = ts
    primary = ChannelMessage(
        message_id=new_id("msg"),
        channel_id=channel.channel_id,
        seq=channel.last_seq,
        idempotency_key=idempotency_key,
        from_kind=from_kind,
        from_id=from_id,
        from_display_name=from_display_name,
        to_members=deduped_to,
        reply_to=reply_to,
        stream_id=stream_id,
        hop_count=hop_count,
        woken_members=deduped_woken,
        body_text=body_text,
        attachments_json=attachments,
        metadata_json=metadata,
        created_at=ts,
    )
    session.add(primary)
    await session.flush()

    return AppendChannelMessageResult(message=primary, created=True)


async def append_channel_message(
    session: AsyncSession,
    *,
    channel_id: str,
    from_kind: str,
    from_id: str,
    body_text: str = "",
    from_display_name: str | None = None,
    idempotency_key: str | None = None,
    to_members: Sequence[str] = (),
    reply_to: str | None = None,
    stream_id: str | None = None,
    hop_count: int = 0,
    woken_members: Sequence[str] = (),
    attachments_json: Sequence[Mapping[str, Any]] | None = None,
    metadata_json: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> AppendChannelMessageResult:
    """Lock the target Channel, allocate monotonic ``seq``, and persist a ChannelMessage.

    Contract details:
    - ``idempotency_key``: retries targeting the same ``channel_id`` return the
      existing message with ``created=False``; reusing a key across different
      Channels raises ``ConflictError(..., code="duplicate")``.
    - Rejects writes to archived Channels (``ConflictError(..., code="channel_retired")``)
      or tombstoned scopes (``TombstonedError``).
    - Persists canonical deduplicated ``to_members`` and ``woken_members`` arrays
      backed by GIN indexes ``ix_kaly_cmsg_to`` and ``ix_kaly_cmsg_woken_members``.
    - Thread fencing validation is performed by ``MessageRouter.deliver`` in
      canonical ascending ``thread_id`` order alongside woken Thread locks.
    """
    target_ch, existing = await prepare_channel_for_message_append(
        session,
        channel_id=channel_id,
        idempotency_key=idempotency_key,
    )
    if existing is not None:
        return AppendChannelMessageResult(message=existing, created=False)

    return await insert_channel_message_locked(
        session,
        channel=target_ch,
        from_kind=from_kind,
        from_id=from_id,
        body_text=body_text,
        from_display_name=from_display_name,
        idempotency_key=idempotency_key,
        to_members=to_members,
        reply_to=reply_to,
        stream_id=stream_id,
        hop_count=hop_count,
        woken_members=woken_members,
        attachments_json=attachments_json,
        metadata_json=metadata_json,
        now=now,
    )


async def get_channel_message(
    session: AsyncSession,
    message_id: str,
) -> ChannelMessage | None:
    """Return the ``ChannelMessage`` matching ``message_id``, or ``None``."""
    return await session.get(ChannelMessage, message_id)


async def list_channel_messages(
    session: AsyncSession,
    channel_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
    woken_member: str | None = None,
    target_member: str | None = None,
) -> list[ChannelMessage]:
    """Read durable ChannelMessages after ``after_seq`` with optional woken/target filters."""
    stmt = select(ChannelMessage).where(
        col(ChannelMessage.channel_id) == channel_id,
        col(ChannelMessage.seq) > after_seq,
    )
    if woken_member:
        stmt = stmt.where(col(ChannelMessage.woken_members).contains([woken_member]))
    if target_member:
        stmt = stmt.where(
            sa.or_(
                col(ChannelMessage.to_members).contains([target_member]),
                col(ChannelMessage.woken_members).contains([target_member]),
            )
        )
    stmt = stmt.order_by(col(ChannelMessage.seq).asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def search_channel_messages(
    session: AsyncSession,
    *,
    query: str,
    resource_group_ids: Sequence[str] | None = None,
    channel_ids: Sequence[str] | None = None,
    woken_member: str | None = None,
    target_member: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[ChannelMessage]:
    """Execute permission-scoped PostgreSQL full-text search across ``kaly_channel_messages``.

    Fail-closed requirement: at least one non-empty authorization scope
    (``resource_group_ids`` or ``channel_ids``) MUST be supplied. Supports
    optional ``woken_member`` and ``target_member`` GIN filters.
    """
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
        .where(col(ChannelMessage.search_vector).op("@@")(ts_query))
    )
    if resource_group_ids:
        stmt = stmt.where(col(Channel.resource_group_id).in_(list(resource_group_ids)))
    if channel_ids:
        stmt = stmt.where(col(ChannelMessage.channel_id).in_(list(channel_ids)))
    if woken_member:
        stmt = stmt.where(col(ChannelMessage.woken_members).contains([woken_member]))
    if target_member:
        stmt = stmt.where(
            sa.or_(
                col(ChannelMessage.to_members).contains([target_member]),
                col(ChannelMessage.woken_members).contains([target_member]),
            )
        )
    stmt = (
        stmt.order_by(rank.desc(), col(ChannelMessage.created_at).desc())
        .offset(offset)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Member Callbacks & Zero-Delay Callback Deliveries
# ---------------------------------------------------------------------------


async def upsert_member_callback(
    session: AsyncSession,
    *,
    namespace: str,
    actor_kind: str,
    actor_id: str,
    target_url: str,
    mode: MemberCallbackMode = "wake",
    channel_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> MemberCallback:
    """Idempotently register or update a webhook callback for a non-``thread`` member."""
    if actor_kind == "thread":
        raise ForbiddenError(
            "Internal 'thread' actors cannot register Member webhook callbacks",
            code="thread_impersonation_forbidden",
            details={"actor_kind": actor_kind, "actor_id": actor_id},
        )
    _require_valid_choice(mode, VALID_MEMBER_CALLBACK_MODES, "mode")
    await assert_not_tombstoned(session, namespace=namespace)

    ts = _utcnow(now)
    normalized_channels: list[str] | None = (
        list(dict.fromkeys(cid.strip() for cid in channel_ids if cid.strip()))
        if channel_ids is not None
        else None
    )
    insert_stmt = (
        pg_insert(MemberCallback)
        .values(
            namespace=namespace,
            actor_kind=actor_kind,
            actor_id=actor_id,
            target_url=target_url,
            mode=mode,
            channel_ids=normalized_channels,
            created_at=ts,
            updated_at=ts,
        )
        .on_conflict_do_update(
            index_elements=["namespace", "actor_kind", "actor_id"],
            set_={
                "target_url": target_url,
                "mode": mode,
                "channel_ids": normalized_channels,
                "updated_at": ts,
            },
        )
        .returning(MemberCallback)
    )
    return (
        await session.execute(
            select(MemberCallback)
            .from_statement(insert_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def get_member_callback(
    session: AsyncSession,
    *,
    namespace: str,
    actor_kind: str,
    actor_id: str,
) -> MemberCallback | None:
    """Fetch a registered ``MemberCallback`` by composite key, or ``None``."""
    return await session.get(MemberCallback, (namespace, actor_kind, actor_id))


async def delete_member_callback(
    session: AsyncSession,
    *,
    namespace: str,
    actor_kind: str,
    actor_id: str,
) -> bool:
    """Delete a registered ``MemberCallback``; returns ``True`` if a row was removed."""
    res = await session.execute(
        sa.delete(MemberCallback)
        .where(
            col(MemberCallback.namespace) == namespace,
            col(MemberCallback.actor_kind) == actor_kind,
            col(MemberCallback.actor_id) == actor_id,
        )
        .execution_options(synchronize_session="fetch")
    )
    await session.flush()
    return _rowcount(res) > 0


async def enqueue_member_callback_delivery(
    session: AsyncSession,
    *,
    namespace: str,
    actor_kind: str,
    actor_id: str,
    channel_id: str,
    channel_message_id: str,
    trigger: MemberCallbackTrigger,
    next_attempt_at: datetime | None = None,
    now: datetime | None = None,
) -> MemberCallbackDelivery | None:
    """Idempotently enqueue a zero-delay ``MemberCallbackDelivery`` row.

    Enforces ``uq_kaly_mcbd_msg_actor`` via ``ON CONFLICT DO NOTHING`` and
    returns the inserted row (or ``None`` if a delivery for the same
    ``(channel_message_id, actor_kind, actor_id)`` already existed).
    """
    _require_valid_choice(trigger, VALID_MEMBER_CALLBACK_TRIGGERS, "trigger")
    ts = _utcnow(now)
    due_at = _utcnow(next_attempt_at) if next_attempt_at is not None else ts
    insert_stmt = (
        pg_insert(MemberCallbackDelivery)
        .values(
            delivery_id=new_id("cbk"),
            namespace=namespace,
            actor_kind=actor_kind,
            actor_id=actor_id,
            channel_id=channel_id,
            channel_message_id=channel_message_id,
            trigger=trigger,
            status="pending",
            attempts=0,
            next_attempt_at=due_at,
            lease_owner=None,
            last_error=None,
            created_at=ts,
            updated_at=ts,
        )
        .on_conflict_do_nothing(
            index_elements=["channel_message_id", "actor_kind", "actor_id"]
        )
        .returning(MemberCallbackDelivery)
    )
    return (
        await session.execute(
            select(MemberCallbackDelivery)
            .from_statement(insert_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def claim_pending_member_callback_deliveries(
    session: AsyncSession,
    *,
    worker_id: str,
    batch_size: int = 10,
    lease_ttl_seconds: int = 30,
    now: datetime | None = None,
) -> list[MemberCallbackDelivery]:
    """Claim due pending or lease-expired callback deliveries via ``SKIP LOCKED``."""
    if batch_size <= 0:
        return []
    ts = _utcnow(now)
    lease_until = ts + timedelta(seconds=lease_ttl_seconds)
    stmt = (
        select(MemberCallbackDelivery)
        .where(
            col(MemberCallbackDelivery.status).in_(["pending", "delivering"]),
            col(MemberCallbackDelivery.next_attempt_at) <= ts,
        )
        .order_by(col(MemberCallbackDelivery.next_attempt_at).asc())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
        .limit(batch_size)
    )
    claimed = list((await session.execute(stmt)).scalars().all())
    for row in claimed:
        row.status = "delivering"
        row.lease_owner = worker_id
        row.next_attempt_at = lease_until
        row.attempts += 1
        row.updated_at = ts
    await session.flush()
    return claimed


async def complete_member_callback_delivery(
    session: AsyncSession,
    *,
    delivery_id: str,
    lease_owner: str,
    status: MemberCallbackDeliveryStatus,
    next_attempt_at: datetime | None = None,
    last_error: str | None = None,
    now: datetime | None = None,
) -> MemberCallbackDelivery | None:
    """Finalize or reschedule a leased ``MemberCallbackDelivery`` row."""
    _require_valid_choice(status, VALID_MEMBER_CALLBACK_DELIVERY_STATUSES, "status")
    ts = _utcnow(now)
    values: dict[str, Any] = {
        "status": status,
        "lease_owner": None,
        "last_error": last_error,
        "updated_at": ts,
    }
    if next_attempt_at is not None:
        values["next_attempt_at"] = _utcnow(next_attempt_at)
    update_stmt = (
        sa.update(MemberCallbackDelivery)
        .where(
            col(MemberCallbackDelivery.delivery_id) == delivery_id,
            col(MemberCallbackDelivery.lease_owner) == lease_owner,
            col(MemberCallbackDelivery.status) == "delivering",
        )
        .values(**values)
        .returning(MemberCallbackDelivery)
    )
    return (
        await session.execute(
            select(MemberCallbackDelivery)
            .from_statement(update_stmt)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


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
        thread.next_wake_at = None
        thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, ts)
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
    stmt = (
        stmt.order_by(col(ControlSignal.created_at).asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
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
    "ArchiveThreadResult",
    "ChannelMembershipSpec",
    "CreditDecrementResult",
    "MachineMountSpec",
    "MemberSpec",
    "RetireMachineResult",
    "RetireResourceGroupResult",
    "SwitchboardSourceSpec",
    "advance_member_watermark",
    "append_channel_message",
    "append_thread_event",
    "archive_channel",
    "archive_thread",
    "assert_not_tombstoned",
    "claim_pending_member_callback_deliveries",
    "claim_pending_threads",
    "complete_member_callback_delivery",
    "compute_switchboard_schedule",
    "consume_control_signals",
    "create_channel",
    "create_control_signal",
    "create_machine",
    "create_resource_group",
    "create_snapshot_record",
    "create_thread",
    "create_tombstone",
    "decrement_auto_wake_credit",
    "delete_member_callback",
    "delete_snapshot_record",
    "enqueue_member_callback_delivery",
    "find_channel_message_by_idempotency_key",
    "find_tombstone",
    "get_channel",
    "get_channel_message",
    "get_latest_checkpoint",
    "get_machine",
    "get_member_callback",
    "get_resource_group",
    "get_snapshot_record",
    "get_thread",
    "insert_channel_message_locked",
    "list_channel_members",
    "list_channel_messages",
    "list_channels",
    "list_idle_machines_for_stop",
    "list_machines",
    "list_machines_due_for_gc",
    "list_thread_channels",
    "list_thread_events",
    "list_thread_machines",
    "list_threads",
    "list_tool_effects",
    "mark_machine_destroyed",
    "mount_machine",
    "prepare_channel_for_message_append",
    "purge_tombstoned_scope",
    "reap_expired_leases",
    "record_machine_gc_failure",
    "release_lease",
    "remove_channel_member",
    "renew_lease",
    "reset_auto_wake_credits",
    "retire_machine",
    "retire_resource_group",
    "save_checkpoint",
    "search_channel_messages",
    "unbind_switchboard_sources_and_drop_pending",
    "unmount_machine",
    "update_channel",
    "update_machine_keep_awake",
    "update_resource_group_credits",
    "update_thread",
    "upsert_channel_member",
    "upsert_member_callback",
    "upsert_tool_effect",
    "validate_switchboard_defer_seconds",
    "validate_switchboard_sink_kind",
    "validate_switchboard_source_id",
]
