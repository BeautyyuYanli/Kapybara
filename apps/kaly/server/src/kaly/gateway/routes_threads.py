"""HTTP API v3 routes for unified ``Thread`` & integrated ``Switchboard`` (Design 05 §1.3).

All Switchboard routes live directly under ``/v3/threads/{thread_id}/*`` (D1):
- ``POST /v3/threads``
- ``GET /v3/threads/{thread_id}``
- ``GET /v3/threads/{thread_id}/events``
- ``GET /v3/threads/{thread_id}/sources``
- ``POST /v3/threads/{thread_id}/sources``
- ``DELETE /v3/threads/{thread_id}/sources?source_id=...``
- ``POST /v3/threads/{thread_id}/inbox``
- ``POST /v3/threads/{thread_id}/poll``
- ``POST /v3/threads/{thread_id}/withdraw``
- ``POST /v3/threads/{thread_id}/machines``
- ``DELETE /v3/threads/{thread_id}/machines/{machine_id}``
- ``POST /v3/threads/{thread_id}/cancel``
- ``POST /v3/threads/{thread_id}/compact``
- ``POST /v3/threads/{thread_id}/reset-context``
- ``POST /v3/threads/{thread_id}/archive``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.machine.registry import extract_static_machine_capabilities
from kaly.storage import repositories
from kaly.storage.errors import ConflictError, NotFoundError
from kaly.storage.models import (
    Machine,
    SwitchboardSource,
    Thread,
    ThreadMachine,
    serialize_thread_event,
)
from kaly.storage.redis import publish_notifications_best_effort
from kaly.switchboard.models import SwitchboardEnqueueInput

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_keep_awake_cancel,
    publish_stream_control,
)
from .schemas import (
    ArchiveThreadRequest,
    CancelThreadRequest,
    CreateThreadRequest,
    MountMachineRequest,
    SwitchboardInboxEnqueueRequest,
    SwitchboardSourceInput,
    ThreadSignalRequest,
    WithdrawInputRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["threads"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_switchboard_source(src: SwitchboardSource) -> dict[str, Any]:
    return {
        "source_id": src.source_id,
        "thread_id": src.thread_id,
        "display_name": src.display_name,
        "writable": src.writable,
        "metadata": dict(src.metadata_json),
        "created_at": src.created_at.isoformat(),
        "updated_at": src.updated_at.isoformat(),
    }


def serialize_thread_mount(mount: ThreadMachine, machine: Machine | None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "thread_id": mount.thread_id,
        "machine_id": mount.machine_id,
        "alias": mount.alias,
        "is_default": mount.is_default,
        "permissions": mount.permissions,
        "mounted_at": mount.mounted_at.isoformat(),
    }
    if machine is not None:
        data["backend_type"] = machine.backend_type
        data["ownership_mode"] = machine.ownership_mode
        data["parent_machine_id"] = machine.parent_machine_id
        data["base_snapshot_id"] = machine.base_snapshot_id
        data["status"] = machine.status
        data["access_mode"] = machine.access_mode
        data["last_used_at"] = machine.last_used_at.isoformat()
        data["awake_until"] = (
            machine.awake_until.isoformat() if machine.awake_until is not None else None
        )
        data["capabilities"] = (
            dict(machine.capabilities_json)
            if machine.capabilities_json
            else extract_static_machine_capabilities(machine)
        )
    return data


def serialize_thread_detail(
    thread: Thread,
    *,
    mounts: Sequence[ThreadMachine] = (),
    machines_by_id: Mapping[str, Machine] = {},
    sources: Sequence[SwitchboardSource] = (),
) -> dict[str, Any]:
    return {
        "thread_id": thread.thread_id,
        "namespace": thread.namespace,
        "resource_group_id": thread.resource_group_id,
        "profile_id": thread.profile_id,
        "status": thread.status,
        "has_pending_work": thread.has_pending_work,
        "last_seq": thread.last_seq,
        "last_inbox_seq": thread.last_inbox_seq,
        "last_config_hash": thread.last_config_hash,
        "metadata": dict(thread.metadata_json),
        "sources": [serialize_switchboard_source(s) for s in sources],
        "machines": [
            serialize_thread_mount(m, machines_by_id.get(m.machine_id)) for m in mounts
        ],
        "created_at": thread.created_at.isoformat(),
        "updated_at": thread.updated_at.isoformat(),
        "archived_at": thread.archived_at.isoformat() if thread.archived_at is not None else None,
    }


async def _require_thread_guard(
    session: AsyncSession,
    thread_id: str,
    *,
    reject_archived: bool = False,
) -> tuple[str, str, str]:
    row = (
        await session.execute(
            select(
                col(Thread.namespace),
                col(Thread.resource_group_id),
                col(Thread.status),
            ).where(col(Thread.thread_id) == thread_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    namespace, rg_id, status = row
    await repositories.assert_not_tombstoned(session, namespace=namespace, resource_group_id=rg_id)
    if reject_archived and status == "archived":
        raise ConflictError(
            f"Thread '{thread_id}' is archived",
            code="target_archived",
            details={"thread_id": thread_id},
        )
    return namespace, rg_id, status


async def _load_thread_detail(
    session: AsyncSession, deps: GatewayDepsDep, thread: Thread
) -> dict[str, Any]:
    mount_pairs = await repositories.list_thread_mounts(session, thread.thread_id)
    mounts = [m for m, _ in mount_pairs]
    machines_by_id = {mc.machine_id: mc for _, mc in mount_pairs}
    sources = await deps.switchboard.list_sources(session, thread.thread_id)
    return serialize_thread_detail(
        thread, mounts=mounts, machines_by_id=machines_by_id, sources=sources
    )


def _parse_event_types_query(raw_types: list[str] | None) -> list[str] | None:
    if not raw_types:
        return None
    parsed: list[str] = []
    for item in raw_types:
        for part in item.split(","):
            token = part.strip()
            if token and token not in parsed:
                parsed.append(token)
    return parsed or None


@router.post("/threads", status_code=201)
async def create_thread(
    body: CreateThreadRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Create a ``Thread`` with optional initial Switchboard sources and Machine mounts."""
    thread = await repositories.create_thread(
        session,
        resource_group_id=body.resource_group_id,
        thread_id=body.thread_id,
        profile_id=body.profile_id,
        inline_runtime_config=body.inline_runtime_config,
        metadata=body.metadata,
        initial_sources=[s.model_dump() for s in body.sources],
        initial_mounts=[m.model_dump() for m in body.machine_mounts],
    )
    detail = await _load_thread_detail(session, deps, thread)
    await session.commit()
    return detail


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read ``Thread`` status, bound Switchboard sources, and mounted Machines."""
    thread = await repositories.get_thread(session, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    return await _load_thread_detail(session, deps, thread)


@router.get("/threads/{thread_id}/events")
async def list_thread_events(
    thread_id: str,
    session: DbSessionDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    event_types: Annotated[list[str] | None, Query()] = None,
    turn_id: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Page through durable ``kaly_thread_events`` by monotonic ``seq``."""
    exists = (
        await session.execute(
            select(col(Thread.thread_id)).where(col(Thread.thread_id) == thread_id)
        )
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    events = await repositories.list_thread_events(
        session,
        thread_id=thread_id,
        after_seq=after_seq,
        limit=limit,
        event_types=_parse_event_types_query(event_types),
        turn_id=turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None,
    )
    return {
        "thread_id": thread_id,
        "events": [serialize_thread_event(e) for e in events],
        "last_seq": events[-1].seq if events else after_seq,
    }


# ---------------------------------------------------------------------------
# Unified Switchboard Sources, Inbox, Poll, Withdraw (D1 / D2)
# ---------------------------------------------------------------------------


@router.get("/threads/{thread_id}/sources")
async def list_thread_sources(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """List Switchboard ``source_id`` bindings on ``thread_id``."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    sources = await deps.switchboard.list_sources(session, thread_id)
    return {
        "thread_id": thread_id,
        "sources": [serialize_switchboard_source(s) for s in sources],
    }


@router.post("/threads/{thread_id}/sources", status_code=201)
async def bind_thread_source(
    thread_id: str,
    body: SwitchboardSourceInput,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Idempotently bind or update a Switchboard ``source_id`` line on ``thread_id``."""
    await _require_thread_guard(session, thread_id, reject_archived=True)
    src = await deps.switchboard.bind_source(
        session,
        thread_id=thread_id,
        source_id=body.source_id,
        display_name=body.display_name,
        writable=body.writable,
        metadata=body.metadata,
    )
    await session.commit()
    return serialize_switchboard_source(src)


@router.delete("/threads/{thread_id}/sources")
async def unbind_thread_source(
    thread_id: str,
    source_id: Annotated[str, Query(min_length=1)],
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Unbind a Switchboard ``source_id`` line from ``thread_id``."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    removed = await deps.switchboard.unbind_source(
        session, thread_id=thread_id, source_id=source_id
    )
    await session.commit()
    return {"thread_id": thread_id, "source_id": source_id, "removed": removed}


@router.post("/threads/{thread_id}/inbox", status_code=201)
async def enqueue_thread_inbox(
    thread_id: str,
    body: SwitchboardInboxEnqueueRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Enqueue an inbound item onto ``thread_id``'s Switchboard inbox (locked D2 wire contract)."""
    await _require_thread_guard(session, thread_id, reject_archived=True)
    text, attachments = body.resolved_text_and_attachments()
    res = await deps.switchboard.enqueue(
        session,
        SwitchboardEnqueueInput(
            thread_id=thread_id,
            source_id=body.source_id,
            body_text=text,
            priority=body.priority,
            sender_label=body.sender,
            attachments=attachments,
            metadata=body.metadata,
            idempotency_key=body.idempotency_key,
            external_message_id=body.external_message_id,
        ),
        auto_commit=True,
    )
    item = res.item
    return {
        "inbox_id": item.inbox_id,
        "thread_id": item.thread_id,
        "inbox_seq": item.inbox_seq,
        "source_id": item.source_id,
        "priority": item.priority,
        "arrived_at": item.arrived_at.isoformat(),
        "status": item.status,
        "created": res.created,
    }


@router.post("/threads/{thread_id}/poll")
async def poll_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Explicitly wake an ``idle`` Thread to drain pending ``low`` Switchboard items."""
    await _require_thread_guard(session, thread_id, reject_archived=True)
    res = await deps.switchboard.poll(session, thread_id, auto_commit=True)
    return {
        "thread_id": thread_id,
        "woken": res.woken,
        "pending_low_count": res.pending_low_count,
    }


@router.post("/threads/{thread_id}/withdraw")
async def withdraw_thread_input(
    thread_id: str,
    body: WithdrawInputRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Mark matching unconsumed ``pending`` inbox items as ``withdrawn``."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    ext_id = body.resolved_external_message_id()
    res = await deps.switchboard.withdraw(
        session,
        thread_id=thread_id,
        inbox_id=body.inbox_id,
        external_message_id=ext_id,
    )
    await session.commit()
    return {
        "thread_id": thread_id,
        "withdrawn_inbox_ids": list(res.withdrawn_inbox_ids),
        "withdrawn_count": res.withdrawn_count,
    }


# ---------------------------------------------------------------------------
# Machine Mounts & Control Signals
# ---------------------------------------------------------------------------


@router.post("/threads/{thread_id}/machines", status_code=201)
async def mount_thread_machine(
    thread_id: str,
    body: MountMachineRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Mount a same-namespace logical ``Machine`` onto a ``Thread``."""
    mount = await repositories.mount_machine(
        session,
        thread_id=thread_id,
        machine_id=body.machine_id,
        alias=body.alias,
        is_default=body.is_default,
        permissions=body.permissions,
    )
    machine = await repositories.get_machine(session, body.machine_id)
    await session.commit()
    return serialize_thread_mount(mount, machine)


@router.delete("/threads/{thread_id}/machines/{machine_id}")
async def unmount_thread_machine(
    thread_id: str,
    machine_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Detach a ``Machine`` mount from a ``Thread`` without destroying the Machine."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    removed = await repositories.unmount_machine(
        session, thread_id=thread_id, machine_id=machine_id
    )
    await session.commit()
    return {"removed": removed, "thread_id": thread_id, "machine_id": machine_id}


@router.post("/threads/{thread_id}/cancel")
async def cancel_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[CancelThreadRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Persist ``ControlSignal(kind='cancel')`` and publish a Redis control nudge."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    mode = body.mode if body is not None else "cooperative"
    reason = body.reason if body is not None else None
    payload: dict[str, Any] = {"mode": mode}
    if reason is not None:
        payload["reason"] = reason
    signal, notes = await repositories.record_control_signal(
        session,
        thread_id=thread_id,
        kind="cancel",
        payload=payload,
        wake_if_idle=False,
    )
    await session.commit()
    await publish_notifications_best_effort(deps.redis, notes)
    return {
        "signal_id": signal.signal_id,
        "thread_id": thread_id,
        "kind": signal.kind,
        "status": signal.status,
        "mode": mode,
        "reason": reason,
        "created_at": signal.created_at.isoformat(),
    }


async def _enqueue_wake_signal(
    *,
    thread_id: str,
    kind: Literal["compact", "reset_context"],
    body: ThreadSignalRequest | None,
    session: AsyncSession,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    await _require_thread_guard(session, thread_id, reject_archived=True)
    payload: dict[str, Any] = dict(body.payload) if body is not None and body.payload else {}
    if body is not None and body.reason is not None:
        payload["reason"] = body.reason
    signal, notes = await repositories.record_control_signal(
        session,
        thread_id=thread_id,
        kind=kind,
        payload=payload,
        wake_if_idle=True,
    )
    await session.commit()
    await publish_notifications_best_effort(deps.redis, notes)
    return {
        "signal_id": signal.signal_id,
        "thread_id": thread_id,
        "kind": signal.kind,
        "status": signal.status,
        "created_at": signal.created_at.isoformat(),
    }


@router.post("/threads/{thread_id}/compact")
async def compact_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ThreadSignalRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Manually trigger ``TieredCompaction`` on ``thread_id``'s Checkpoint."""
    return await _enqueue_wake_signal(
        thread_id=thread_id, kind="compact", body=body, session=session, deps=deps
    )


@router.post("/threads/{thread_id}/reset-context")
async def reset_thread_context(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ThreadSignalRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Discard working-memory Checkpoint and re-seed from conversation summary (D7)."""
    return await _enqueue_wake_signal(
        thread_id=thread_id, kind="reset_context", body=body, session=session, deps=deps
    )


@router.post("/threads/{thread_id}/archive")
async def archive_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ArchiveThreadRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Permanently archive ``thread_id``, drop pending inbox items, and unmount machines."""
    retire_exclusive = body.retire_exclusive_machines if body is not None else False
    reason = body.reason if body is not None and body.reason else "archived"

    mount_pairs = await repositories.list_thread_mounts(session, thread_id)
    mounts_before = [m.machine_id for m, _ in mount_pairs]
    thread, notes = await repositories.archive_thread(
        session,
        thread_id,
        reason=reason,
        retire_exclusive_machines=retire_exclusive,
        enqueue_callbacks=deps.enqueue_callbacks,
    )
    retired_machines: list[Machine] = []
    if retire_exclusive and mounts_before:
        m_rows = (
            await session.execute(
                select(Machine).where(
                    col(Machine.machine_id).in_(mounts_before),
                    col(Machine.status).in_(("retired", "detached")),
                )
            )
        ).scalars().all()
        retired_machines = list(m_rows)
    await session.commit()

    await publish_notifications_best_effort(deps.redis, notes)
    await publish_stream_control(
        deps.redis,
        action="retired",
        reason=reason,
        thread_ids=(thread_id,),
    )
    if retired_machines:
        await publish_keep_awake_cancel(deps.redis, [m.machine_id for m in retired_machines])
        await best_effort_retire_machines(deps.machine_service, retired_machines)

    return {
        "thread_id": thread.thread_id,
        "resource_group_id": thread.resource_group_id,
        "status": thread.status,
        "archived_at": thread.archived_at.isoformat() if thread.archived_at is not None else None,
        "detached_machine_ids": mounts_before,
        "retired_machine_ids": [m.machine_id for m in retired_machines],
    }


__all__ = [
    "router",
    "serialize_switchboard_source",
    "serialize_thread_detail",
    "serialize_thread_mount",
]
