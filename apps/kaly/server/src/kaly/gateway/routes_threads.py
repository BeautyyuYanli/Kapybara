"""HTTP API v3 routes for standalone ``Thread`` identity, mounts, controls, and archive.

Endpoints (Design 05 §1.3):
- ``POST /v3/threads``
- ``GET /v3/threads/{thread_id}``
- ``GET /v3/threads/{thread_id}/events``
- ``POST /v3/threads/{thread_id}/inbox``
- ``POST /v3/threads/{thread_id}/poll``
- ``POST /v3/threads/{thread_id}/machines``
- ``DELETE /v3/threads/{thread_id}/machines/{machine_id}``
- ``POST /v3/threads/{thread_id}/cancel``
- ``POST /v3/threads/{thread_id}/withdraw``
- ``POST /v3/threads/{thread_id}/compact``
- ``POST /v3/threads/{thread_id}/rebuild-context``
- ``POST /v3/threads/{thread_id}/archive``

Pre-lock validation on control routes uses scalar column selects rather than
loading unlocked ``Thread`` ORM objects so ``FOR UPDATE`` calls in
``kaly.storage.repositories`` never read stale identity-map state.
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
    ChannelMember,
    Machine,
    SwitchboardEndpoint,
    SwitchboardSource,
    Thread,
    ThreadMachine,
    serialize_thread_event,
)
from kaly.storage.redis import WAKE_CHANNEL, thread_control_key
from kaly.switchboard.models import serialize_switchboard_source

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_cancel_nudges,
    publish_keep_awake_cancel,
    publish_subscription_control,
    safe_publish_json,
)
from .routes_switchboard import (
    enqueue_endpoint_inbox_committed,
    poll_endpoint_committed,
    withdraw_endpoint_inbox_committed,
)
from .schemas import (
    ArchiveThreadRequest,
    CancelThreadRequest,
    CreateThreadRequest,
    MountMachineRequest,
    SwitchboardInboxEnqueueRequest,
    ThreadSignalRequest,
    WithdrawInputRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["threads"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_thread_mount(mount: ThreadMachine, machine: Machine | None) -> dict[str, Any]:
    """Serialize a ``ThreadMachine`` mount joined with logical ``Machine`` metadata."""
    data: dict[str, Any] = {
        "thread_id": mount.thread_id,
        "machine_id": mount.machine_id,
        "alias": mount.alias,
        "is_default": mount.is_default,
        "is_execution_host": mount.is_execution_host,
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
        data["capabilities"] = extract_static_machine_capabilities(machine)
    return data


def serialize_thread_channel_membership(member: ChannelMember) -> dict[str, Any]:
    """Serialize one Channel membership entry inside ``GET /v3/threads/{id}``."""
    return {
        "channel_id": member.channel_id,
        "role": member.role,
        "auto_wake": member.auto_wake,
        "wake_priority": member.wake_priority,
        "ambient_delivery": member.ambient_delivery,
        "last_consumed_seq": member.last_consumed_seq,
        "created_at": member.created_at.isoformat(),
        "updated_at": member.updated_at.isoformat(),
    }


def serialize_thread_detail(
    thread: Thread,
    *,
    mounts: Sequence[ThreadMachine] = (),
    machines_by_id: Mapping[str, Machine] = {},
    memberships: Sequence[ChannelMember] = (),
    endpoint: SwitchboardEndpoint | None = None,
    sources: Sequence[SwitchboardSource] = (),
) -> dict[str, Any]:
    """Serialize a ``Thread`` together with Switchboard sources, memberships, and mounts."""
    return {
        "thread_id": thread.thread_id,
        "namespace": thread.namespace,
        "resource_group_id": thread.resource_group_id,
        "profile_id": thread.profile_id,
        "status": thread.status,
        "has_pending_work": thread.has_pending_work,
        "last_seq": thread.last_seq,
        "last_config_hash": thread.last_config_hash,
        "low_max_defer_seconds": (
            endpoint.low_max_defer_seconds if endpoint is not None else None
        ),
        "harness_config": (
            dict(thread.harness_config) if thread.harness_config is not None else None
        ),
        "sources": [serialize_switchboard_source(s) for s in sources],
        "channel_memberships": [
            serialize_thread_channel_membership(m) for m in memberships
        ],
        "machines": [serialize_thread_mount(m, machines_by_id.get(m.machine_id)) for m in mounts],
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
    """Validate Thread existence, tombstone fence, and optional active status via scalar select."""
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


async def _load_thread_detail(session: AsyncSession, thread: Thread) -> dict[str, Any]:
    mounts = await repositories.list_thread_machines(session, thread.thread_id)
    machines_by_id: dict[str, Machine] = {}
    if mounts:
        machine_ids = [m.machine_id for m in mounts]
        rows = (
            (await session.execute(select(Machine).where(col(Machine.machine_id).in_(machine_ids))))
            .scalars()
            .all()
        )
        machines_by_id = {m.machine_id: m for m in rows}
    memberships = await repositories.list_thread_channels(session, thread.thread_id)
    endpoint_id = f"thread:{thread.thread_id}"
    endpoint = await session.get(SwitchboardEndpoint, endpoint_id)
    sources = list(
        (
            await session.execute(
                select(SwitchboardSource)
                .where(col(SwitchboardSource.endpoint_id) == endpoint_id)
                .order_by(
                    col(SwitchboardSource.created_at).asc(),
                    col(SwitchboardSource.source_id).asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return serialize_thread_detail(
        thread,
        mounts=mounts,
        machines_by_id=machines_by_id,
        memberships=memberships,
        endpoint=endpoint,
        sources=sources,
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
) -> dict[str, Any]:
    """Create a ``Thread`` and atomically apply initial sources, memberships, and mounts."""
    source_specs = [
        repositories.SwitchboardSourceSpec(
            source_id=s.source_id,
            display_name=s.display_name,
            writable=s.writable,
            coalesce_low=s.coalesce_low,
            sink_kind=s.sink_kind,
            sink_config_json=s.sink_config,
        )
        for s in body.sources
    ]
    membership_specs = [
        repositories.ChannelMembershipSpec(
            channel_id=m.channel_id,
            role=m.role,
            auto_wake=m.auto_wake,
            wake_priority=m.wake_priority or "normal",
            ambient_delivery=m.ambient_delivery or "context_on_wake",
        )
        for m in body.channel_memberships
    ]
    mount_specs = [
        repositories.MachineMountSpec(
            machine_id=m.machine_id,
            alias=m.alias,
            is_default=m.is_default,
            is_execution_host=m.is_execution_host,
            permissions=m.permissions,
        )
        for m in body.machine_mounts
    ]
    thread = await repositories.create_thread(
        session,
        resource_group_id=body.resource_group_id,
        thread_id=body.thread_id,
        profile_id=body.profile_id,
        harness_config=body.harness_config,
        inline_runtime_config=body.inline_runtime_config,
        low_max_defer_seconds=body.low_max_defer_seconds,
        sources=source_specs,
        channel_memberships=membership_specs,
        machine_mounts=mount_specs,
    )
    detail = await _load_thread_detail(session, thread)
    await session.commit()
    return detail


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read ``Thread`` status, ``sources``, ``channel_memberships``, and mounted ``machines``."""
    thread = await repositories.get_thread(session, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    return await _load_thread_detail(session, thread)


@router.get("/threads/{thread_id}/events")
async def list_thread_events(
    thread_id: str,
    session: DbSessionDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    event_types: Annotated[list[str] | None, Query()] = None,
    turn_id: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Paginate durable ``ThreadEvent`` rows for ``thread_id`` with optional filters."""
    exists = (
        await session.execute(
            select(col(Thread.thread_id)).where(col(Thread.thread_id) == thread_id)
        )
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    parsed_types = _parse_event_types_query(event_types)
    cleaned_turn_id = turn_id.strip() if isinstance(turn_id, str) and turn_id.strip() else None
    events = await repositories.list_thread_events(
        session,
        thread_id,
        after_seq=after_seq,
        limit=limit,
        event_types=parsed_types,
        turn_id=cleaned_turn_id,
    )
    return {
        "thread_id": thread_id,
        "events": [serialize_thread_event(e) for e in events],
        "last_seq": events[-1].seq if events else after_seq,
    }


@router.post("/threads/{thread_id}/inbox")
async def enqueue_thread_inbox(
    thread_id: str,
    body: SwitchboardInboxEnqueueRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Convenience alias delegating to Switchboard ``/endpoints/thread:{id}/inbox``."""
    await _require_thread_guard(session, thread_id, reject_archived=True)
    payload = await enqueue_endpoint_inbox_committed(
        session, deps, f"thread:{thread_id}", body
    )
    return {"thread_id": thread_id, **payload}


@router.post("/threads/{thread_id}/poll")
async def poll_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Convenience alias delegating to Switchboard ``/endpoints/thread:{id}/poll``."""
    await _require_thread_guard(session, thread_id, reject_archived=True)
    payload = await poll_endpoint_committed(session, deps, f"thread:{thread_id}")
    return {"thread_id": thread_id, **payload}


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
        is_execution_host=body.is_execution_host,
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
    """Persist ``ControlSignal(kind="cancel")`` and publish a Redis control nudge."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    mode = body.mode if body is not None else "cooperative"
    reason = body.reason if body is not None else None
    payload: dict[str, Any] = {"mode": mode}
    if reason is not None:
        payload["reason"] = reason
    signal = await repositories.create_control_signal(
        session,
        thread_id=thread_id,
        kind="cancel",
        payload_json=payload,
    )
    await session.commit()
    await safe_publish_json(
        deps.redis,
        thread_control_key(thread_id),
        {
            "type": "cancel",
            "signal_id": signal.signal_id,
            "thread_id": thread_id,
            "mode": mode,
            "reason": reason,
        },
    )
    return {
        "signal_id": signal.signal_id,
        "thread_id": thread_id,
        "kind": signal.kind,
        "status": signal.status,
        "mode": mode,
        "reason": reason,
        "created_at": signal.created_at.isoformat(),
    }


@router.post("/threads/{thread_id}/withdraw")
async def withdraw_thread_input(
    thread_id: str,
    body: WithdrawInputRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Withdraw pending unconsumed Switchboard inbox items for ``thread_id``."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    payload = await withdraw_endpoint_inbox_committed(
        session, deps, f"thread:{thread_id}", body
    )
    return {
        "thread_id": thread_id,
        **payload,
        "message_id": body.message_id or payload["external_message_id"],
    }


async def _enqueue_wake_signal(
    *,
    thread_id: str,
    kind: Literal["compact", "rebuild_context"],
    body: ThreadSignalRequest | None,
    session: AsyncSession,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    await _require_thread_guard(session, thread_id, reject_archived=True)
    payload: dict[str, Any] = dict(body.payload) if body is not None and body.payload else {}
    if body is not None and body.reason is not None:
        payload["reason"] = body.reason
    signal = await repositories.create_control_signal(
        session,
        thread_id=thread_id,
        kind=kind,
        payload_json=payload,
        wake_thread=True,
    )
    await session.commit()
    await safe_publish_json(
        deps.redis,
        thread_control_key(thread_id),
        {
            "type": kind,
            "signal_id": signal.signal_id,
            "thread_id": thread_id,
            "payload": payload,
        },
    )
    await safe_publish_json(
        deps.redis,
        WAKE_CHANNEL,
        {"type": "wake", "thread_id": thread_id, "reason": kind},
    )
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
    """Persist ``ControlSignal(kind="compact", wake_thread=True)`` and nudge Workers."""
    return await _enqueue_wake_signal(
        thread_id=thread_id, kind="compact", body=body, session=session, deps=deps
    )


@router.post("/threads/{thread_id}/rebuild-context")
async def rebuild_thread_context(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ThreadSignalRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Persist ``ControlSignal(kind="rebuild_context", wake_thread=True)`` and nudge Workers."""
    return await _enqueue_wake_signal(
        thread_id=thread_id, kind="rebuild_context", body=body, session=session, deps=deps
    )


@router.post("/threads/{thread_id}/archive")
async def archive_thread(
    thread_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ArchiveThreadRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently archive only this ``Thread`` and optionally retire exclusive owned Machines."""
    res = await repositories.archive_thread(session, thread_id)
    thread = res.thread

    retired_machines: list[Machine] = []
    if body is not None and body.retire_exclusive_machines and res.detached_machine_ids:
        detached_ids = list(res.detached_machine_ids)
        still_mounted = set(
            (
                await session.execute(
                    select(col(ThreadMachine.machine_id))
                    .join(Thread, col(Thread.thread_id) == col(ThreadMachine.thread_id))
                    .where(
                        col(ThreadMachine.machine_id).in_(detached_ids),
                        col(Thread.status) != "archived",
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        exclusive_ids = sorted(mid for mid in detached_ids if mid not in still_mounted)
        if exclusive_ids:
            # Select scalar IDs so Machine ORM rows are not cached before FOR UPDATE locks.
            candidate_ids = sorted(
                (
                    await session.execute(
                        select(col(Machine.machine_id)).where(
                            col(Machine.machine_id).in_(exclusive_ids),
                            col(Machine.resource_group_id) == thread.resource_group_id,
                            col(Machine.status) == "active",
                        )
                    )
                )
                .scalars()
                .all()
            )
            for machine_id in candidate_ids:
                retire_res = await repositories.retire_machine(session, machine_id)
                retired_machines.append(retire_res.machine)

    await session.commit()

    if res.cancelled:
        await publish_cancel_nudges(deps.redis, (thread_id,), mode="force", reason="archived")
    await publish_subscription_control(
        deps.redis,
        action="retired",
        reason="thread_archived",
        thread_ids=(thread_id,),
    )
    await best_effort_retire_machines(deps.machine_dispatcher, retired_machines)
    if retired_machines:
        await publish_keep_awake_cancel(
            deps.redis, [m.machine_id for m in retired_machines]
        )

    return {
        "thread_id": thread.thread_id,
        "resource_group_id": thread.resource_group_id,
        "status": thread.status,
        "archived_at": thread.archived_at.isoformat() if thread.archived_at is not None else None,
        "detached_machine_ids": list(res.detached_machine_ids),
        "retired_machine_ids": [m.machine_id for m in retired_machines],
    }


__all__ = [
    "router",
    "serialize_thread_channel_membership",
    "serialize_thread_detail",
    "serialize_thread_mount",
]
