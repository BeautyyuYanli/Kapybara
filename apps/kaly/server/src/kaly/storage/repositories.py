"""PostgreSQL repository functions for all 13 Kaly v3 tables.

Invariants enforced across every write path:
- Write-Ahead Durable Log: all state mutations persist to PostgreSQL inside a
  transaction before callers publish best-effort Redis notifications.
- Single-writer fencing: Thread execution writes (events, checkpoints, tool
  effects, inbox claims, reply commits) assert ``Thread.fencing_token ==
  expected_token`` and raise ``FencingError`` on mismatch.
- Namespace isolation: ``namespace`` is the sole cross-entity isolation
  boundary (``403 cross_namespace_forbidden``); ``ResourceGroup`` is purely a
  flat lifecycle fate-sharing container.
- Tombstone fencing: mutating operations reject tombstoned ``namespace`` or
  ``resource_group`` scopes with ``TombstonedError``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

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
    VALID_CHECKPOINT_STATES,
    VALID_CONTROL_SIGNAL_KINDS,
    VALID_MACHINE_ACCESS_MODES,
    VALID_MACHINE_OWNERSHIP_MODES,
    VALID_MOUNT_PERMISSIONS,
    VALID_SNAPSHOT_FIDELITIES,
    VALID_TOMBSTONE_SCOPE_TYPES,
    VALID_TOOL_EFFECT_STATUSES,
    VALID_TOOL_IDEMPOTENCY_CLASSES,
    ControlSignal,
    ControlSignalKind,
    Machine,
    MachineAccessMode,
    MachineOwnershipMode,
    MachineSnapshot,
    MountPermissions,
    OutboundDelivery,
    ResourceGroup,
    SnapshotFidelity,
    SwitchboardInboxItem,
    SwitchboardSource,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    Tombstone,
    TombstoneScopeType,
    ToolEffect,
    ToolEffectStatus,
    ToolIdempotencyClass,
    serialize_thread_event,
)
from .redis import (
    OUTBOUND_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    PostCommitNotification,
    thread_control_key,
    thread_events_key,
)


def _utcnow(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _is_postgresql(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


# ---------------------------------------------------------------------------
# Tombstone fencing
# ---------------------------------------------------------------------------


async def is_tombstoned(
    session: AsyncSession,
    *,
    namespace: str,
    resource_group_id: str | None = None,
) -> Tombstone | None:
    """Return a matching ``Tombstone`` for ``namespace`` or ``resource_group_id``, if any."""
    clauses = [
        sa.and_(col(Tombstone.scope_type) == "namespace", col(Tombstone.scope_id) == namespace)
    ]
    if resource_group_id is not None:
        clauses.append(
            sa.and_(
                col(Tombstone.scope_type) == "resource_group",
                col(Tombstone.scope_id) == resource_group_id,
            )
        )
    stmt = select(Tombstone).where(sa.or_(*clauses)).limit(1)
    result = await session.execute(stmt)
    return result.scalars().first()


async def assert_not_tombstoned(
    session: AsyncSession,
    *,
    namespace: str,
    resource_group_id: str | None = None,
) -> None:
    """Raise ``TombstonedError`` if either ``namespace`` or ``resource_group_id`` is tombstoned."""
    tomb = await is_tombstoned(
        session,
        namespace=namespace,
        resource_group_id=resource_group_id,
    )
    if tomb is not None:
        raise TombstonedError(
            f"Scope {tomb.scope_type}:{tomb.scope_id} is tombstoned",
            details={"scope_type": tomb.scope_type, "scope_id": tomb.scope_id},
        )


async def create_tombstone(
    session: AsyncSession,
    *,
    scope_type: TombstoneScopeType,
    scope_id: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> tuple[Tombstone, bool, list[PostCommitNotification]]:
    """Idempotently record a Stage-3 Tombstone and synchronously fence active entities."""
    if scope_type not in VALID_TOMBSTONE_SCOPE_TYPES:
        raise BadRequestError(
            f"Invalid tombstone scope_type '{scope_type}'",
            details={"scope_type": scope_type},
        )
    ts = _utcnow(now)
    existing = await session.get(Tombstone, (scope_type, scope_id))
    created = existing is None
    if existing is None:
        tomb = Tombstone(scope_type=scope_type, scope_id=scope_id, reason=reason, created_at=ts)
        session.add(tomb)
        await session.flush()
    else:
        tomb = existing

    notifications: list[PostCommitNotification] = []
    if scope_type == "resource_group":
        rg = await session.get(ResourceGroup, scope_id)
        if rg is not None and rg.status != "retired":
            _, rg_notes = await retire_resource_group(
                session,
                scope_id,
                reason=reason or "tombstoned",
                enqueue_callbacks=False,
                now=ts,
            )
            notifications.extend(rg_notes)
    else:
        rgs = (
            await session.execute(
                select(ResourceGroup).where(
                    col(ResourceGroup.namespace) == scope_id,
                    col(ResourceGroup.status) == "active",
                )
            )
        ).scalars().all()
        for rg in rgs:
            _, rg_notes = await retire_resource_group(
                session,
                rg.resource_group_id,
                reason=reason or "tombstoned",
                enqueue_callbacks=False,
                now=ts,
            )
            notifications.extend(rg_notes)

    return tomb, created, notifications


async def list_tombstones(session: AsyncSession) -> list[Tombstone]:
    """Return all recorded Stage-3 tombstones ordered by creation time."""
    stmt = select(Tombstone).order_by(col(Tombstone.created_at).asc())
    return list((await session.execute(stmt)).scalars().all())


async def purge_tombstoned_scope(
    session: AsyncSession,
    *,
    scope_type: TombstoneScopeType,
    scope_id: str,
) -> int:
    """Physically delete all Kaly rows belonging to a tombstoned scope (cascading children)."""
    if scope_type == "resource_group":
        stmt = sa.delete(ResourceGroup).where(col(ResourceGroup.resource_group_id) == scope_id)
    else:
        stmt = sa.delete(ResourceGroup).where(col(ResourceGroup.namespace) == scope_id)
    res = await session.execute(stmt)
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# ResourceGroup (flat lifecycle container)
# ---------------------------------------------------------------------------


async def create_resource_group(
    session: AsyncSession,
    *,
    namespace: str = "default",
    resource_group_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> ResourceGroup:
    """Create a flat logical ``ResourceGroup`` within ``namespace``."""
    ns = namespace.strip() or "default"
    rg_id = resource_group_id.strip() if resource_group_id else new_id("rg")
    await assert_not_tombstoned(session, namespace=ns, resource_group_id=rg_id)

    ts = _utcnow(now)
    rg = ResourceGroup(
        resource_group_id=rg_id,
        namespace=ns,
        status="active",
        metadata_json=dict(metadata) if metadata else {},
        created_at=ts,
        updated_at=ts,
    )
    session.add(rg)
    await session.flush()
    return rg


async def get_resource_group(
    session: AsyncSession,
    resource_group_id: str,
) -> ResourceGroup | None:
    """Fetch a ``ResourceGroup`` by primary key."""
    return await session.get(ResourceGroup, resource_group_id)


async def require_active_resource_group(
    session: AsyncSession,
    resource_group_id: str,
) -> ResourceGroup:
    """Return an active, non-tombstoned ``ResourceGroup`` or raise domain errors."""
    rg = await session.get(ResourceGroup, resource_group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{resource_group_id}' not found",
            details={"resource_group_id": resource_group_id},
        )
    await assert_not_tombstoned(
        session, namespace=rg.namespace, resource_group_id=rg.resource_group_id
    )
    if rg.status != "active":
        raise ConflictError(
            f"ResourceGroup '{resource_group_id}' is retired",
            code="resource_group_retired",
            details={"resource_group_id": resource_group_id, "status": rg.status},
        )
    return rg


async def retire_resource_group(
    session: AsyncSession,
    resource_group_id: str,
    *,
    reason: str = "retired",
    enqueue_callbacks: bool = True,
    now: datetime | None = None,
) -> tuple[ResourceGroup, list[PostCommitNotification]]:
    """Stage-2 idempotent retirement: archive owned Threads, retire/detach owned Machines."""
    rg = await session.get(ResourceGroup, resource_group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{resource_group_id}' not found",
            details={"resource_group_id": resource_group_id},
        )
    ts = _utcnow(now)
    notifications: list[PostCommitNotification] = []

    if rg.status != "retired":
        rg.status = "retired"
        rg.retired_at = ts
        rg.updated_at = ts

    # Archive all owned Threads (detaching their borrowed machine mounts, dropping inbox)
    threads = (
        await session.execute(
            select(Thread).where(col(Thread.resource_group_id) == resource_group_id)
        )
    ).scalars().all()
    for thread in threads:
        if thread.status != "archived":
            _, t_notes = await archive_thread(
                session,
                thread.thread_id,
                reason=reason,
                retire_exclusive_machines=False,
                enqueue_callbacks=enqueue_callbacks,
                now=ts,
            )
            notifications.extend(t_notes)

    # Retire owned managed Machines & detach owned attached Machines (force-detaching all mounts)
    machines = (
        await session.execute(
            select(Machine).where(col(Machine.resource_group_id) == resource_group_id)
        )
    ).scalars().all()
    for machine in machines:
        if machine.status == "active":
            await retire_machine(session, machine.machine_id, now=ts)

    await session.flush()
    return rg, notifications


# ---------------------------------------------------------------------------
# Machine & MachineSnapshot
# ---------------------------------------------------------------------------


async def create_machine(
    session: AsyncSession,
    *,
    resource_group_id: str,
    backend_type: str,
    machine_ref: str,
    ownership_mode: MachineOwnershipMode = "managed",
    access_mode: MachineAccessMode = "concurrent",
    machine_id: str | None = None,
    parent_machine_id: str | None = None,
    base_snapshot_id: str | None = None,
    capabilities: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    awake_until: datetime | None = None,
    now: datetime | None = None,
) -> Machine:
    """Persist a new logical ``Machine`` owned by an active ``ResourceGroup``."""
    if ownership_mode not in VALID_MACHINE_OWNERSHIP_MODES:
        raise BadRequestError(
            f"Invalid ownership_mode '{ownership_mode}'",
            details={"ownership_mode": ownership_mode},
        )
    if access_mode not in VALID_MACHINE_ACCESS_MODES:
        raise BadRequestError(
            f"Invalid access_mode '{access_mode}'",
            details={"access_mode": access_mode},
        )
    rg = await require_active_resource_group(session, resource_group_id)
    ts = _utcnow(now)
    machine = Machine(
        machine_id=machine_id.strip() if machine_id else new_id("mch"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        backend_type=backend_type.strip(),
        ownership_mode=ownership_mode,
        machine_ref=machine_ref,
        parent_machine_id=parent_machine_id,
        base_snapshot_id=base_snapshot_id,
        access_mode=access_mode,
        status="active",
        capabilities_json=dict(capabilities) if capabilities else {},
        metadata_json=dict(metadata) if metadata else {},
        last_used_at=ts,
        awake_until=awake_until,
        created_at=ts,
        updated_at=ts,
    )
    session.add(machine)
    await session.flush()
    return machine


async def get_machine(session: AsyncSession, machine_id: str) -> Machine | None:
    """Fetch a ``Machine`` by primary key."""
    return await session.get(Machine, machine_id)


async def list_machines_for_group(
    session: AsyncSession,
    resource_group_id: str,
) -> list[Machine]:
    """List all ``Machine`` rows owned by ``resource_group_id`` ordered by creation time."""
    stmt = (
        select(Machine)
        .where(col(Machine.resource_group_id) == resource_group_id)
        .order_by(col(Machine.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_machine_mounted_thread_ids(
    session: AsyncSession,
    machine_id: str,
) -> list[str]:
    """Return all ``thread_id``s currently mounting ``machine_id``."""
    stmt = (
        select(ThreadMachine.thread_id)
        .where(col(ThreadMachine.machine_id) == machine_id)
        .order_by(col(ThreadMachine.mounted_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def retire_machine(
    session: AsyncSession,
    machine_id: str,
    *,
    now: datetime | None = None,
) -> Machine:
    """Idempotently retire (``managed``) or detach (``attached``) a ``Machine`` and drop mounts."""
    machine = await session.get(Machine, machine_id)
    if machine is None:
        raise NotFoundError(
            f"Machine '{machine_id}' not found",
            details={"machine_id": machine_id},
        )
    ts = _utcnow(now)
    if machine.status == "active":
        if machine.ownership_mode == "attached":
            machine.status = "detached"
            machine.retired_at = ts
        else:
            machine.status = "retired"
            machine.retired_at = ts
            machine.next_gc_at = ts
        machine.awake_until = None
        machine.updated_at = ts

    await session.execute(
        sa.delete(ThreadMachine).where(col(ThreadMachine.machine_id) == machine_id)
    )
    await session.flush()
    return machine


async def mark_machine_destroyed(
    session: AsyncSession,
    machine_id: str,
    *,
    now: datetime | None = None,
) -> Machine | None:
    """Transition a retired ``managed`` Machine to ``destroyed`` after physical cleanup."""
    machine = await session.get(Machine, machine_id)
    if machine is None:
        return None
    ts = _utcnow(now)
    machine.status = "destroyed"
    machine.destroyed_at = ts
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
    backoff_seconds: float = 30.0,
    now: datetime | None = None,
) -> Machine | None:
    """Increment GC retry count and schedule exponential backoff via ``next_gc_at``."""
    machine = await session.get(Machine, machine_id)
    if machine is None:
        return None
    ts = _utcnow(now)
    machine.gc_attempts += 1
    delay = min(backoff_seconds * (2 ** min(machine.gc_attempts - 1, 6)), 3600.0)
    machine.next_gc_at = ts + timedelta(seconds=delay)
    machine.gc_last_error = error[:1000]
    machine.updated_at = ts
    await session.flush()
    return machine


async def set_machine_awake_until(
    session: AsyncSession,
    machine_id: str,
    awake_until: datetime | None,
    *,
    now: datetime | None = None,
) -> Machine:
    """Update bounded Layer-1 ``awake_until`` on an active Machine."""
    machine = await session.get(Machine, machine_id)
    if machine is None:
        raise NotFoundError(f"Machine '{machine_id}' not found", details={"machine_id": machine_id})
    if machine.status != "active":
        raise ConflictError(
            f"Machine '{machine_id}' is not active",
            code="machine_not_active",
            details={"machine_id": machine_id, "status": machine.status},
        )
    ts = _utcnow(now)
    machine.awake_until = awake_until
    machine.last_used_at = ts
    machine.updated_at = ts
    await session.flush()
    return machine


async def touch_machine_last_used(
    session: AsyncSession,
    machine_id: str,
    *,
    now: datetime | None = None,
) -> None:
    """Refresh ``last_used_at`` for an active Machine."""
    machine = await session.get(Machine, machine_id)
    if machine is None or machine.status != "active":
        return
    ts = _utcnow(now)
    machine.last_used_at = ts
    machine.updated_at = ts
    await session.flush()


async def list_retired_managed_machines_for_gc(
    session: AsyncSession,
    *,
    limit: int = 20,
    now: datetime | None = None,
) -> list[Machine]:
    """Return retired ``managed`` Machines due for physical destruction."""
    ts = _utcnow(now)
    stmt = (
        select(Machine)
        .where(
            col(Machine.ownership_mode) == "managed",
            col(Machine.status) == "retired",
            sa.or_(col(Machine.next_gc_at).is_(None), col(Machine.next_gc_at) <= ts),
        )
        .order_by(col(Machine.retired_at).asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_machines_for_idle_stop(
    session: AsyncSession,
    *,
    idle_before: datetime,
    limit: int = 50,
    now: datetime | None = None,
) -> list[Machine]:
    """Return active ``managed`` Machines past ``idle_before`` with no active ``awake_until``."""
    ts = _utcnow(now)
    stmt = (
        select(Machine)
        .where(
            col(Machine.ownership_mode) == "managed",
            col(Machine.status) == "active",
            col(Machine.last_used_at) < idle_before,
            sa.or_(col(Machine.awake_until).is_(None), col(Machine.awake_until) < ts),
        )
        .order_by(col(Machine.last_used_at).asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def create_snapshot(
    session: AsyncSession,
    *,
    resource_group_id: str,
    backend_type: str,
    snapshot_ref: str,
    actual_fidelity: SnapshotFidelity,
    source_machine_id: str | None = None,
    snapshot_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> MachineSnapshot:
    """Persist a pure logical immutable ``MachineSnapshot``."""
    if actual_fidelity not in VALID_SNAPSHOT_FIDELITIES:
        raise BadRequestError(
            f"Invalid snapshot actual_fidelity '{actual_fidelity}'",
            details={"actual_fidelity": actual_fidelity},
        )
    rg = await require_active_resource_group(session, resource_group_id)
    ts = _utcnow(now)
    snap = MachineSnapshot(
        snapshot_id=snapshot_id.strip() if snapshot_id else new_id("snp"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        backend_type=backend_type.strip(),
        snapshot_ref=snapshot_ref,
        actual_fidelity=actual_fidelity,
        source_machine_id=source_machine_id,
        metadata_json=dict(metadata) if metadata else {},
        created_at=ts,
    )
    session.add(snap)
    await session.flush()
    return snap


async def get_snapshot(session: AsyncSession, snapshot_id: str) -> MachineSnapshot | None:
    """Fetch a ``MachineSnapshot`` by primary key."""
    return await session.get(MachineSnapshot, snapshot_id)


async def delete_snapshot(session: AsyncSession, snapshot_id: str) -> MachineSnapshot:
    """Delete a ``MachineSnapshot`` row and return the deleted snapshot metadata."""
    snap = await session.get(MachineSnapshot, snapshot_id)
    if snap is None:
        raise NotFoundError(
            f"Snapshot '{snapshot_id}' not found",
            details={"snapshot_id": snapshot_id},
        )
    await session.delete(snap)
    await session.flush()
    return snap


# ---------------------------------------------------------------------------
# Thread, Mounts, Leases & Fencing
# ---------------------------------------------------------------------------


async def create_thread(
    session: AsyncSession,
    *,
    resource_group_id: str,
    profile_id: str | None = None,
    inline_runtime_config: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    initial_sources: Sequence[Mapping[str, Any]] = (),
    initial_mounts: Sequence[Mapping[str, Any]] = (),
    thread_id: str | None = None,
    now: datetime | None = None,
) -> Thread:
    """Create a standalone ``Thread`` (with integrated Switchboard) inside an active RG."""
    rg = await require_active_resource_group(session, resource_group_id)
    ts = _utcnow(now)
    thread = Thread(
        thread_id=thread_id.strip() if thread_id else new_id("th"),
        namespace=rg.namespace,
        resource_group_id=rg.resource_group_id,
        profile_id=(
            profile_id.strip() if isinstance(profile_id, str) and profile_id.strip() else None
        ),
        status="idle",
        inline_runtime_config_json=(
            dict(inline_runtime_config) if inline_runtime_config is not None else None
        ),
        metadata_json=dict(metadata) if metadata else {},
        created_at=ts,
        updated_at=ts,
    )
    session.add(thread)
    await session.flush()

    for src in initial_sources:
        source_id = str(src["source_id"]).strip()
        if not source_id:
            raise BadRequestError("source_id must be a non-empty string")
        session.add(
            SwitchboardSource(
                thread_id=thread.thread_id,
                source_id=source_id,
                display_name=(
                    str(src["display_name"]).strip()
                    if src.get("display_name") is not None
                    else None
                ),
                writable=bool(src.get("writable", True)),
                metadata_json=dict(src.get("metadata") or {}),
                created_at=ts,
                updated_at=ts,
            )
        )

    for mount in initial_mounts:
        await mount_machine(
            session,
            thread_id=thread.thread_id,
            machine_id=str(mount["machine_id"]),
            alias=str(mount["alias"]),
            is_default=bool(mount.get("is_default", False)),
            permissions=mount.get("permissions", "rw"),
            now=ts,
        )

    await session.flush()
    return thread


async def get_thread(session: AsyncSession, thread_id: str) -> Thread | None:
    """Fetch a ``Thread`` by primary key."""
    return await session.get(Thread, thread_id)


async def list_threads_for_group(
    session: AsyncSession,
    resource_group_id: str,
) -> list[Thread]:
    """List all ``Thread`` rows owned by ``resource_group_id``."""
    stmt = (
        select(Thread)
        .where(col(Thread.resource_group_id) == resource_group_id)
        .order_by(col(Thread.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def mount_machine(
    session: AsyncSession,
    *,
    thread_id: str,
    machine_id: str,
    alias: str,
    is_default: bool = False,
    permissions: MountPermissions = "rw",
    now: datetime | None = None,
) -> ThreadMachine:
    """Mount an active same-``namespace`` ``Machine`` onto a non-archived ``Thread``."""
    if permissions not in VALID_MOUNT_PERMISSIONS:
        raise BadRequestError(
            f"Invalid mount permissions '{permissions}'",
            details={"permissions": permissions},
        )
    clean_alias = alias.strip()
    if not clean_alias:
        raise BadRequestError("Mount alias must be a non-empty string")

    thread = await session.get(Thread, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    machine = await session.get(Machine, machine_id)
    if machine is None:
        raise NotFoundError(f"Machine '{machine_id}' not found", details={"machine_id": machine_id})
    if machine.namespace != thread.namespace:
        raise ForbiddenError(
            "Cannot mount a Machine from another namespace",
            code="cross_namespace_forbidden",
            details={
                "thread_namespace": thread.namespace,
                "machine_namespace": machine.namespace,
            },
        )
    if machine.status != "active":
        raise ConflictError(
            f"Machine '{machine_id}' is not active (status={machine.status})",
            code="machine_not_active",
            details={"machine_id": machine_id, "status": machine.status},
        )

    ts = _utcnow(now)
    if is_default:
        existing_mounts = (
            await session.execute(
                select(ThreadMachine).where(col(ThreadMachine.thread_id) == thread_id)
            )
        ).scalars().all()
        for existing in existing_mounts:
            if existing.machine_id != machine_id and existing.is_default:
                existing.is_default = False

    current = await session.get(ThreadMachine, (thread_id, machine_id))
    if current is not None:
        current.alias = clean_alias
        current.is_default = is_default
        current.permissions = permissions
        mount = current
    else:
        mount = ThreadMachine(
            thread_id=thread_id,
            machine_id=machine_id,
            alias=clean_alias,
            is_default=is_default,
            permissions=permissions,
            mounted_at=ts,
        )
        session.add(mount)
    await session.flush()
    return mount


async def unmount_machine(
    session: AsyncSession,
    *,
    thread_id: str,
    machine_id: str,
) -> bool:
    """Detach a ``Machine`` mount from ``thread_id`` without affecting the ``Machine``."""
    mount = await session.get(ThreadMachine, (thread_id, machine_id))
    if mount is None:
        return False
    await session.delete(mount)
    await session.flush()
    return True


async def list_thread_mounts(
    session: AsyncSession,
    thread_id: str,
) -> list[tuple[ThreadMachine, Machine]]:
    """Return ``(ThreadMachine, Machine)`` pairs mounted on ``thread_id``."""
    stmt = (
        select(ThreadMachine, Machine)
        .join(Machine, col(ThreadMachine.machine_id) == col(Machine.machine_id))
        .where(col(ThreadMachine.thread_id) == thread_id)
        .order_by(col(ThreadMachine.mounted_at).asc())
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], row[1]) for row in rows]


async def archive_thread(
    session: AsyncSession,
    thread_id: str,
    *,
    reason: str = "archived",
    retire_exclusive_machines: bool = False,
    enqueue_callbacks: bool = True,
    now: datetime | None = None,
) -> tuple[Thread, list[PostCommitNotification]]:
    """Permanently archive a ``Thread``, drop pending inbox items, and detach mounts."""
    thread = await session.get(Thread, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    ts = _utcnow(now)
    notifications: list[PostCommitNotification] = []

    was_running = thread.status == "running"
    already_archived = thread.status == "archived"

    # Optionally identify machines exclusively owned by this RG and mounted only by this Thread
    exclusive_machine_ids: list[str] = []
    if retire_exclusive_machines:
        mounts = await list_thread_mounts(session, thread_id)
        for _tm, mch in mounts:
            if mch.resource_group_id == thread.resource_group_id and mch.status == "active":
                other_threads = (
                    await session.execute(
                        select(ThreadMachine.thread_id).where(
                            col(ThreadMachine.machine_id) == mch.machine_id,
                            col(ThreadMachine.thread_id) != thread_id,
                        )
                    )
                ).scalars().all()
                if not other_threads:
                    exclusive_machine_ids.append(mch.machine_id)

    if not already_archived:
        thread.status = "archived"
        thread.has_pending_work = False
        thread.next_wake_at = None
        thread.archived_at = ts
        thread.updated_at = ts

        if was_running:
            signal = ControlSignal(
                signal_id=new_id("sig"),
                thread_id=thread_id,
                kind="cancel",
                status="pending",
                payload_json={"mode": "force", "reason": reason},
                created_at=ts,
            )
            session.add(signal)
            notifications.append(
                PostCommitNotification(
                    topic=thread_control_key(thread_id),
                    payload={"type": "cancel", "mode": "force", "reason": reason},
                )
            )

        # Drop pending Switchboard inbox items
        await session.execute(
            sa.update(SwitchboardInboxItem)
            .where(
                col(SwitchboardInboxItem.thread_id) == thread_id,
                col(SwitchboardInboxItem.status) == "pending",
            )
            .values(status="dropped", drop_reason=reason, consumed_at=ts)
        )

        # Append archived event + optional Outbox delivery
        thread.last_seq += 1
        archived_ev = ThreadEvent(
            event_id=new_id("evt"),
            thread_id=thread_id,
            seq=thread.last_seq,
            turn_id=None,
            event_type="archived",
            payload_json={"reason": reason},
            created_at=ts,
        )
        session.add(archived_ev)
        notifications.append(
            PostCommitNotification(
                topic=thread_events_key(thread_id),
                payload={"type": "live_event", "event": serialize_thread_event(archived_ev)},
            )
        )
        notifications.append(
            PostCommitNotification(
                topic=thread_events_key(thread_id),
                payload={
                    "type": "error",
                    "code": "retired",
                    "message": f"Thread archived ({reason})",
                },
            )
        )
        if enqueue_callbacks:
            await enqueue_outbound_delivery(
                session,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                thread_id=thread_id,
                event=archived_ev,
                now=ts,
            )
            notifications.append(
                PostCommitNotification(
                    topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                    payload={"type": "wake"},
                )
            )

    # Detach all mounts from this Thread
    await session.execute(
        sa.delete(ThreadMachine).where(col(ThreadMachine.thread_id) == thread_id)
    )
    for mch_id in exclusive_machine_ids:
        await retire_machine(session, mch_id, now=ts)

    await session.flush()
    return thread, notifications


@dataclass(frozen=True)
class ClaimedThread:
    """Thread claimed atomically by a Worker with its freshly incremented fencing token."""

    thread: Thread
    fencing_token: int


async def claim_pending_threads(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_ttl_seconds: int = 30,
    batch_size: int = 8,
    now: datetime | None = None,
) -> list[ClaimedThread]:
    """Claim due pending Threads using ``FOR UPDATE SKIP LOCKED`` and increment fencing tokens."""
    ts = _utcnow(now)
    lease_until = ts + timedelta(seconds=lease_ttl_seconds)

    stmt = (
        select(Thread)
        .where(
            col(Thread.status).in_(("idle", "interrupted")),
            col(Thread.has_pending_work).is_(True),
            sa.or_(col(Thread.next_wake_at).is_(None), col(Thread.next_wake_at) <= ts),
            sa.or_(col(Thread.lease_expires_at).is_(None), col(Thread.lease_expires_at) < ts),
        )
        .order_by(col(Thread.wake_requested_at).asc(), col(Thread.created_at).asc())
        .limit(batch_size)
    )
    if _is_postgresql(session):
        stmt = stmt.with_for_update(skip_locked=True)

    rows = list((await session.execute(stmt)).scalars().all())
    claimed: list[ClaimedThread] = []
    for thread in rows:
        thread.status = "running"
        thread.lease_owner = worker_id
        thread.lease_expires_at = lease_until
        thread.fencing_token += 1
        thread.updated_at = ts
        claimed.append(ClaimedThread(thread=thread, fencing_token=thread.fencing_token))
    await session.flush()
    return claimed


async def _assert_fenced_thread(
    session: AsyncSession,
    thread_id: str,
    expected_token: int,
) -> Thread:
    stmt = select(Thread).where(col(Thread.thread_id) == thread_id)
    if _is_postgresql(session):
        stmt = stmt.with_for_update()
    thread = (await session.execute(stmt)).scalars().first()
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    if thread.fencing_token != expected_token:
        raise FencingError(
            f"Fencing token mismatch on thread '{thread_id}' "
            f"(expected={expected_token}, actual={thread.fencing_token})",
            details={
                "thread_id": thread_id,
                "expected_token": expected_token,
                "actual_token": thread.fencing_token,
            },
        )
    return thread


async def renew_thread_lease(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    lease_ttl_seconds: int = 30,
    now: datetime | None = None,
) -> datetime:
    """Extend ``lease_expires_at`` strictly under ``expected_token``."""
    thread = await _assert_fenced_thread(session, thread_id, expected_token)
    if thread.status != "running":
        raise FencingError(
            f"Thread '{thread_id}' is no longer running (status={thread.status})",
            details={"thread_id": thread_id, "status": thread.status},
        )
    ts = _utcnow(now)
    lease_until = ts + timedelta(seconds=lease_ttl_seconds)
    thread.lease_expires_at = lease_until
    thread.updated_at = ts
    await session.flush()
    return lease_until


async def release_thread_lease(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    target_status: str = "idle",
    has_pending_work: bool | None = None,
    next_wake_at: datetime | None = None,
    now: datetime | None = None,
) -> Thread:
    """Release a leased Thread cleanly back to ``idle`` or ``interrupted``."""
    thread = await _assert_fenced_thread(session, thread_id, expected_token)
    ts = _utcnow(now)
    if thread.status != "archived":
        thread.status = target_status
    thread.lease_owner = None
    thread.lease_expires_at = None
    if has_pending_work is not None:
        thread.has_pending_work = has_pending_work
    thread.next_wake_at = next_wake_at
    thread.updated_at = ts
    await session.flush()
    return thread


async def reap_expired_leases(
    session: AsyncSession,
    *,
    requeue: bool = True,
    limit: int = 50,
    now: datetime | None = None,
) -> tuple[list[str], list[PostCommitNotification]]:
    """Harvest expired ``running`` Thread leases, appending ``worker_lease_expired`` facts."""
    ts = _utcnow(now)
    stmt = (
        select(Thread)
        .where(
            col(Thread.status) == "running",
            col(Thread.lease_expires_at).is_not(None),
            col(Thread.lease_expires_at) < ts,
        )
        .limit(limit)
    )
    if _is_postgresql(session):
        stmt = stmt.with_for_update(skip_locked=True)

    rows = list((await session.execute(stmt)).scalars().all())
    reaped_ids: list[str] = []
    notifications: list[PostCommitNotification] = []
    for thread in rows:
        prev_owner = thread.lease_owner
        expired_at = thread.lease_expires_at
        thread.status = "interrupted"
        thread.lease_owner = None
        thread.lease_expires_at = None
        thread.fencing_token += 1
        thread.last_seq += 1
        if requeue:
            thread.has_pending_work = True
            thread.wake_requested_at = ts
            thread.next_wake_at = None
        thread.updated_at = ts

        ev = ThreadEvent(
            event_id=new_id("evt"),
            thread_id=thread.thread_id,
            seq=thread.last_seq,
            turn_id=None,
            event_type="worker_lease_expired",
            payload_json={
                "previous_owner": prev_owner,
                "expired_at": expired_at.isoformat() if expired_at else None,
            },
            created_at=ts,
        )
        session.add(ev)
        reaped_ids.append(thread.thread_id)
        notifications.append(
            PostCommitNotification(
                topic=thread_events_key(thread.thread_id),
                payload={"type": "live_event", "event": serialize_thread_event(ev)},
            )
        )
        if requeue:
            notifications.append(
                PostCommitNotification(
                    topic=WAKE_CHANNEL,
                    payload={"type": "wake", "thread_id": thread.thread_id},
                )
            )
    await session.flush()
    return reaped_ids, notifications


# ---------------------------------------------------------------------------
# Control signals, ThreadEvents, Checkpoints, ToolEffects
# ---------------------------------------------------------------------------


async def record_control_signal(
    session: AsyncSession,
    *,
    thread_id: str,
    kind: ControlSignalKind,
    payload: Mapping[str, Any] | None = None,
    wake_if_idle: bool = False,
    now: datetime | None = None,
) -> tuple[ControlSignal, list[PostCommitNotification]]:
    """Persist a cross-process ``ControlSignal`` and build post-commit Redis nudges."""
    if kind not in VALID_CONTROL_SIGNAL_KINDS:
        raise BadRequestError(f"Invalid control signal kind '{kind}'", details={"kind": kind})
    thread = await session.get(Thread, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    if thread.status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    ts = _utcnow(now)
    sig = ControlSignal(
        signal_id=new_id("sig"),
        thread_id=thread_id,
        kind=kind,
        status="pending",
        payload_json=dict(payload) if payload else {},
        created_at=ts,
    )
    session.add(sig)

    notifications: list[PostCommitNotification] = [
        PostCommitNotification(
            topic=thread_control_key(thread_id),
            payload={"type": kind, "signal_id": sig.signal_id, **sig.payload_json},
        )
    ]
    if wake_if_idle and thread.status in ("idle", "interrupted"):
        thread.has_pending_work = True
        thread.wake_requested_at = thread.wake_requested_at or ts
        thread.next_wake_at = None
        thread.updated_at = ts
        notifications.append(
            PostCommitNotification(
                topic=WAKE_CHANNEL,
                payload={"type": "wake", "thread_id": thread_id},
            )
        )

    await session.flush()
    return sig, notifications


async def consume_pending_control_signals(
    session: AsyncSession,
    *,
    thread_id: str,
    kinds: Sequence[ControlSignalKind] | None = None,
    now: datetime | None = None,
) -> list[ControlSignal]:
    """Claim and mark pending ``ControlSignal`` rows as ``consumed``."""
    ts = _utcnow(now)
    stmt = select(ControlSignal).where(
        col(ControlSignal.thread_id) == thread_id,
        col(ControlSignal.status) == "pending",
    )
    if kinds:
        stmt = stmt.where(col(ControlSignal.kind).in_(list(kinds)))
    stmt = stmt.order_by(col(ControlSignal.created_at).asc())
    rows = list((await session.execute(stmt)).scalars().all())
    for sig in rows:
        sig.status = "consumed"
        sig.consumed_at = ts
    await session.flush()
    return rows


async def append_thread_event(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int | None,
    event_type: str,
    turn_id: str | None = None,
    payload_json: Mapping[str, Any] | None = None,
    enqueue_callback: bool = False,
    now: datetime | None = None,
) -> tuple[ThreadEvent, OutboundDelivery | None]:
    """Append one monotonic ``ThreadEvent`` (fenced when ``expected_token`` is provided)."""
    if expected_token is not None:
        thread = await _assert_fenced_thread(session, thread_id, expected_token)
    else:
        stmt = select(Thread).where(col(Thread.thread_id) == thread_id)
        if _is_postgresql(session):
            stmt = stmt.with_for_update()
        thread = (await session.execute(stmt)).scalars().first()
        if thread is None:
            raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})

    ts = _utcnow(now)
    thread.last_seq += 1
    thread.updated_at = ts

    ev = ThreadEvent(
        event_id=new_id("evt"),
        thread_id=thread_id,
        seq=thread.last_seq,
        turn_id=turn_id,
        event_type=event_type,
        payload_json=dict(payload_json) if payload_json else {},
        created_at=ts,
    )
    session.add(ev)

    delivery: OutboundDelivery | None = None
    if enqueue_callback:
        delivery = await enqueue_outbound_delivery(
            session,
            namespace=thread.namespace,
            resource_group_id=thread.resource_group_id,
            thread_id=thread_id,
            event=ev,
            now=ts,
        )

    await session.flush()
    return ev, delivery


async def list_thread_events(
    session: AsyncSession,
    *,
    thread_id: str,
    after_seq: int = 0,
    limit: int = 200,
    event_types: Sequence[str] | None = None,
    turn_id: str | None = None,
) -> list[ThreadEvent]:
    """Query durable ``kaly_thread_events`` ordered strictly by ``seq ASC``."""
    stmt = select(ThreadEvent).where(
        col(ThreadEvent.thread_id) == thread_id,
        col(ThreadEvent.seq) > after_seq,
    )
    if event_types:
        stmt = stmt.where(col(ThreadEvent.event_type).in_(list(event_types)))
    if turn_id is not None:
        stmt = stmt.where(col(ThreadEvent.turn_id) == turn_id)
    stmt = stmt.order_by(col(ThreadEvent.seq).asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def get_thread_min_event_seq(session: AsyncSession, thread_id: str) -> int | None:
    """Return the lowest persisted ``seq`` in ``kaly_thread_events`` for ``thread_id``."""
    stmt = select(sa.func.min(col(ThreadEvent.seq))).where(col(ThreadEvent.thread_id) == thread_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def save_checkpoint(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    state: str = "complete",
    config_hash: str | None = None,
    last_folded_event_seq: int = 0,
    last_machine_state_digest: str | None = None,
    snapshot_payload: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> ThreadCheckpoint:
    """Persist a fenced ``control_plane`` ``ThreadCheckpoint`` snapshot."""
    if state not in VALID_CHECKPOINT_STATES:
        raise BadRequestError(f"Invalid checkpoint state '{state}'", details={"state": state})
    await _assert_fenced_thread(session, thread_id, expected_token)
    max_seq = (
        await session.execute(
            select(sa.func.max(col(ThreadCheckpoint.checkpoint_seq))).where(
                col(ThreadCheckpoint.thread_id) == thread_id
            )
        )
    ).scalar_one_or_none()
    next_seq = (max_seq or 0) + 1
    ts = _utcnow(now)
    chk = ThreadCheckpoint(
        checkpoint_id=new_id("chk"),
        thread_id=thread_id,
        checkpoint_seq=next_seq,
        state=state,
        config_hash=config_hash,
        last_folded_event_seq=last_folded_event_seq,
        last_machine_state_digest=last_machine_state_digest,
        snapshot_payload=dict(snapshot_payload) if snapshot_payload else {},
        created_at=ts,
    )
    session.add(chk)
    await session.flush()
    return chk


async def get_latest_checkpoint(
    session: AsyncSession,
    thread_id: str,
) -> ThreadCheckpoint | None:
    """Return the most recent non-invalidated ``ThreadCheckpoint`` for ``thread_id``."""
    stmt = (
        select(ThreadCheckpoint)
        .where(
            col(ThreadCheckpoint.thread_id) == thread_id,
            col(ThreadCheckpoint.state) != "invalidated",
        )
        .order_by(col(ThreadCheckpoint.checkpoint_seq).desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def invalidate_checkpoints(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
) -> int:
    """Mark all existing checkpoints on ``thread_id`` as ``invalidated``."""
    await _assert_fenced_thread(session, thread_id, expected_token)
    res = await session.execute(
        sa.update(ThreadCheckpoint)
        .where(
            col(ThreadCheckpoint.thread_id) == thread_id,
            col(ThreadCheckpoint.state) != "invalidated",
        )
        .values(state="invalidated")
    )
    await session.flush()
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


async def prune_cold_checkpoints(
    session: AsyncSession,
    *,
    older_than: datetime,
) -> int:
    """Prune aged ``kaly_thread_checkpoints`` for idle/archived Threads past retention."""
    idle_threads = select(Thread.thread_id).where(
        col(Thread.status).in_(("idle", "archived")),
        col(Thread.updated_at) < older_than,
    )
    res = await session.execute(
        sa.delete(ThreadCheckpoint).where(
            col(ThreadCheckpoint.thread_id).in_(idle_threads),
            col(ThreadCheckpoint.created_at) < older_than,
        )
    )
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


async def record_tool_effect_started(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_id: str,
    tool_name: str,
    idempotency_class: ToolIdempotencyClass = "non_idempotent",
    now: datetime | None = None,
) -> ToolEffect:
    """Phase-1 two-phase tool ledger insert strictly before side-effect execution."""
    if idempotency_class not in VALID_TOOL_IDEMPOTENCY_CLASSES:
        raise BadRequestError(f"Invalid idempotency_class '{idempotency_class}'")
    await _assert_fenced_thread(session, thread_id, expected_token)
    ts = _utcnow(now)
    effect = ToolEffect(
        effect_id=new_id("eff"),
        thread_id=thread_id,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        idempotency_class=idempotency_class,
        status="started",
        result_summary_json={},
        created_at=ts,
        updated_at=ts,
    )
    session.add(effect)
    await session.flush()
    return effect


async def complete_tool_effect(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_id: str,
    status: ToolEffectStatus,
    result_summary: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> ToolEffect | None:
    """Phase-2 tool ledger completion guarded by ``expected_token``."""
    if status not in VALID_TOOL_EFFECT_STATUSES:
        raise BadRequestError(f"Invalid tool effect status '{status}'")
    await _assert_fenced_thread(session, thread_id, expected_token)
    stmt = select(ToolEffect).where(
        col(ToolEffect.thread_id) == thread_id,
        col(ToolEffect.tool_call_id) == tool_call_id,
    )
    effect = (await session.execute(stmt)).scalars().first()
    if effect is None:
        return None
    ts = _utcnow(now)
    effect.status = status
    if result_summary is not None:
        effect.result_summary_json = dict(result_summary)
    effect.updated_at = ts
    await session.flush()
    return effect


async def list_started_tool_effects(
    session: AsyncSession,
    thread_id: str,
) -> list[ToolEffect]:
    """Return undecided ``ToolEffect(status='started')`` rows for crash recovery."""
    stmt = (
        select(ToolEffect)
        .where(
            col(ToolEffect.thread_id) == thread_id,
            col(ToolEffect.status) == "started",
        )
        .order_by(col(ToolEffect.created_at).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def mark_tool_effects_interrupted(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_ids: Sequence[str],
    now: datetime | None = None,
) -> int:
    """Mark previously started ``ToolEffect`` rows as ``interrupted`` after recovery repair."""
    if not tool_call_ids:
        return 0
    await _assert_fenced_thread(session, thread_id, expected_token)
    ts = _utcnow(now)
    res = await session.execute(
        sa.update(ToolEffect)
        .where(
            col(ToolEffect.thread_id) == thread_id,
            col(ToolEffect.tool_call_id).in_(list(tool_call_ids)),
            col(ToolEffect.status) == "started",
        )
        .values(status="interrupted", updated_at=ts)
    )
    await session.flush()
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Durable Outbox: kaly_outbound_deliveries (D3-B)
# ---------------------------------------------------------------------------


async def enqueue_outbound_delivery(
    session: AsyncSession,
    *,
    namespace: str,
    resource_group_id: str,
    thread_id: str,
    event: ThreadEvent,
    now: datetime | None = None,
) -> OutboundDelivery:
    """Idempotently enqueue an outbound callback delivery for ``event`` in the caller's TX."""
    ts = _utcnow(now)
    payload = {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "namespace": namespace,
        "resource_group_id": resource_group_id,
        "thread_id": thread_id,
        "seq": event.seq,
        "turn_id": event.turn_id,
        "payload": dict(event.payload_json or {}),
        "occurred_at": event.created_at.isoformat(),
    }

    existing = (
        await session.execute(
            select(OutboundDelivery).where(col(OutboundDelivery.event_id) == event.event_id)
        )
    ).scalars().first()
    if existing is not None:
        return existing

    delivery = OutboundDelivery(
        delivery_id=new_id("dlv"),
        namespace=namespace,
        resource_group_id=resource_group_id,
        thread_id=thread_id,
        event_id=event.event_id,
        event_type=event.event_type,
        payload_json=payload,
        status="pending",
        attempts=0,
        next_attempt_at=ts,
        created_at=ts,
        updated_at=ts,
    )
    if _is_postgresql(session):
        stmt = (
            pg_insert(OutboundDelivery)
            .values(
                delivery_id=delivery.delivery_id,
                namespace=delivery.namespace,
                resource_group_id=delivery.resource_group_id,
                thread_id=delivery.thread_id,
                event_id=delivery.event_id,
                event_type=delivery.event_type,
                payload_json=delivery.payload_json,
                status=delivery.status,
                attempts=delivery.attempts,
                next_attempt_at=delivery.next_attempt_at,
                created_at=delivery.created_at,
                updated_at=delivery.updated_at,
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
        )
        await session.execute(stmt)
        fetched = (
            await session.execute(
                select(OutboundDelivery).where(col(OutboundDelivery.event_id) == event.event_id)
            )
        ).scalars().one()
        return fetched

    session.add(delivery)
    await session.flush()
    return delivery


async def claim_due_outbound_deliveries(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: int = 60,
    batch_size: int = 8,
    now: datetime | None = None,
) -> list[OutboundDelivery]:
    """Claim due ``kaly_outbound_deliveries`` via ``FOR UPDATE SKIP LOCKED``."""
    ts = _utcnow(now)
    lease_until = ts + timedelta(seconds=lease_seconds)
    stmt = (
        select(OutboundDelivery)
        .where(
            col(OutboundDelivery.status).in_(("pending", "delivering")),
            col(OutboundDelivery.next_attempt_at) <= ts,
        )
        .order_by(col(OutboundDelivery.next_attempt_at).asc())
        .limit(batch_size)
    )
    if _is_postgresql(session):
        stmt = stmt.with_for_update(skip_locked=True)

    rows = list((await session.execute(stmt)).scalars().all())
    for row in rows:
        row.status = "delivering"
        row.lease_owner = worker_id
        row.attempts += 1
        row.next_attempt_at = lease_until
        row.updated_at = ts
    await session.flush()
    return rows


async def mark_outbound_delivery_delivered(
    session: AsyncSession,
    delivery_id: str,
    *,
    now: datetime | None = None,
) -> None:
    """Mark an outbound callback delivery as ``delivered``."""
    row = await session.get(OutboundDelivery, delivery_id)
    if row is None:
        return
    ts = _utcnow(now)
    row.status = "delivered"
    row.delivered_at = ts
    row.lease_owner = None
    row.last_error = None
    row.updated_at = ts
    await session.flush()


async def mark_outbound_delivery_retry(
    session: AsyncSession,
    delivery_id: str,
    *,
    error: str,
    delay_seconds: float,
    now: datetime | None = None,
) -> None:
    """Return an outbound callback delivery to ``pending`` with backoff ``next_attempt_at``."""
    row = await session.get(OutboundDelivery, delivery_id)
    if row is None:
        return
    ts = _utcnow(now)
    row.status = "pending"
    row.lease_owner = None
    row.last_error = error[:1000]
    row.next_attempt_at = ts + timedelta(seconds=max(0.5, delay_seconds))
    row.updated_at = ts
    await session.flush()


async def mark_outbound_delivery_terminal(
    session: AsyncSession,
    delivery_id: str,
    *,
    status: str,
    error: str | None = None,
    now: datetime | None = None,
) -> None:
    """Transition an outbound callback delivery to terminal ``failed`` or ``dropped``."""
    row = await session.get(OutboundDelivery, delivery_id)
    if row is None:
        return
    ts = _utcnow(now)
    row.status = status
    row.lease_owner = None
    row.last_error = error[:1000] if error else None
    row.updated_at = ts
    await session.flush()


__all__ = [
    "ClaimedThread",
    "append_thread_event",
    "archive_thread",
    "assert_not_tombstoned",
    "claim_due_outbound_deliveries",
    "claim_pending_threads",
    "complete_tool_effect",
    "consume_pending_control_signals",
    "create_machine",
    "create_resource_group",
    "create_snapshot",
    "create_thread",
    "create_tombstone",
    "delete_snapshot",
    "enqueue_outbound_delivery",
    "get_latest_checkpoint",
    "get_machine",
    "get_resource_group",
    "get_snapshot",
    "get_thread",
    "get_thread_min_event_seq",
    "invalidate_checkpoints",
    "is_tombstoned",
    "list_machine_mounted_thread_ids",
    "list_machines_for_group",
    "list_machines_for_idle_stop",
    "list_retired_managed_machines_for_gc",
    "list_started_tool_effects",
    "list_thread_events",
    "list_thread_mounts",
    "list_threads_for_group",
    "list_tombstones",
    "mark_machine_destroyed",
    "mark_outbound_delivery_delivered",
    "mark_outbound_delivery_retry",
    "mark_outbound_delivery_terminal",
    "mark_tool_effects_interrupted",
    "mount_machine",
    "prune_cold_checkpoints",
    "purge_tombstoned_scope",
    "reap_expired_leases",
    "record_control_signal",
    "record_machine_gc_failure",
    "record_tool_effect_started",
    "release_thread_lease",
    "renew_thread_lease",
    "require_active_resource_group",
    "retire_machine",
    "retire_resource_group",
    "save_checkpoint",
    "set_machine_awake_until",
    "touch_machine_last_used",
    "unmount_machine",
]
