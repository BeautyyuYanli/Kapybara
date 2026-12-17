"""HTTP API v3 routes for ``Thread`` identity, mounts, controls, and ``PendingAction`` resolution.

Endpoints (Design 05 §1.3):
- ``POST /v3/threads``
- ``GET /v3/threads/{thread_id}``
- ``GET /v3/threads/{thread_id}/events``
- ``POST /v3/threads/{thread_id}/machines``
- ``DELETE /v3/threads/{thread_id}/machines/{machine_id}``
- ``POST /v3/threads/{thread_id}/cancel``
- ``POST /v3/threads/{thread_id}/withdraw``
- ``POST /v3/threads/{thread_id}/compact``
- ``POST /v3/threads/{thread_id}/rebuild-context``
- ``POST /v3/threads/{thread_id}/archive``
- ``POST /v3/threads/{thread_id}/actions/{action_id}/{approve,deny,cancel}``

Pre-lock validation on control/archive routes uses scalar column selects rather
than loading unlocked ``Thread`` / ``Channel`` ORM objects so ``FOR UPDATE``
calls in ``kaly.storage.repositories`` never read stale identity-map state.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.egress.router import serialize_thread_event
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.storage import repositories
from kaly.storage.errors import ConflictError, NotFoundError
from kaly.storage.models import (
    Channel,
    DeliveryKind,
    Machine,
    PendingAction,
    Thread,
    ThreadMachine,
)
from kaly.storage.redis import WAKE_CHANNEL, thread_control_key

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
from .routes_channels import retire_exclusive_machines_for_threads
from .schemas import (
    ArchiveThreadRequest,
    CancelThreadRequest,
    CreateThreadRequest,
    MountMachineRequest,
    ResolvePendingActionRequest,
    ThreadSignalRequest,
    WithdrawInputRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["threads"],
    dependencies=[Depends(require_gateway_auth)],
)

_ACTION_DELIVERY_MAP: dict[
    Literal["approve", "deny"],
    tuple[Literal["approved", "denied"], DeliveryKind],
] = {
    "approve": ("approved", "execute_approved_action"),
    "deny": ("denied", "action_denied"),
}


def serialize_pending_action(action: PendingAction) -> dict[str, Any]:
    """Serialize a ``PendingAction`` ORM row."""
    return {
        "action_id": action.action_id,
        "thread_id": action.thread_id,
        "turn_id": action.turn_id,
        "tool_call_id": action.tool_call_id,
        "tool_name": action.tool_name,
        "args_hash": action.args_hash,
        "validated_args": dict(action.validated_args),
        "override_args": dict(action.override_args) if action.override_args is not None else None,
        "answered_by": action.answered_by,
        "status": action.status,
        "channel_message_id": action.channel_message_id,
        "created_at": action.created_at.isoformat(),
        "updated_at": action.updated_at.isoformat(),
        "resolved_at": action.resolved_at.isoformat() if action.resolved_at is not None else None,
    }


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
        data["allow_cross_group_mount"] = machine.allow_cross_group_mount
        data["last_used_at"] = machine.last_used_at.isoformat()
        data["awake_until"] = (
            machine.awake_until.isoformat() if machine.awake_until is not None else None
        )
        data["capabilities"] = extract_static_machine_capabilities(machine)
    return data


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
    pending_actions = await repositories.list_pending_actions(
        session, thread.thread_id, status="pending"
    )
    return {
        "thread_id": thread.thread_id,
        "namespace": thread.namespace,
        "resource_group_id": thread.resource_group_id,
        "channel_id": thread.channel_id,
        "profile_id": thread.profile_id,
        "status": thread.status,
        "addressing_mode": thread.addressing_mode,
        "has_pending_work": thread.has_pending_work,
        "last_seq": thread.last_seq,
        "last_consumed_channel_seq": thread.last_consumed_channel_seq,
        "last_config_hash": thread.last_config_hash,
        "harness_config": (
            dict(thread.harness_config) if thread.harness_config is not None else None
        ),
        "machines": [serialize_thread_mount(m, machines_by_id.get(m.machine_id)) for m in mounts],
        "pending_actions": [serialize_pending_action(a) for a in pending_actions],
        "created_at": thread.created_at.isoformat(),
        "updated_at": thread.updated_at.isoformat(),
        "archived_at": thread.archived_at.isoformat() if thread.archived_at is not None else None,
    }


@router.post("/threads", status_code=201)
async def create_thread(
    body: CreateThreadRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Create a ``Thread``, auto-creating RG/Channel when omitted and mounting Machines."""
    auto_created_channel = body.channel_id is None
    thread = await repositories.create_thread(
        session,
        resource_group_id=body.resource_group_id,
        channel_id=body.channel_id,
        channel_role=body.channel_role,
        thread_id=body.thread_id,
        namespace=body.namespace,
        profile_id=body.profile_id,
        addressing_mode=body.addressing_mode,
        harness_config=body.harness_config,
        inline_runtime_config=body.inline_runtime_config,
        auto_wake_credit_limit=body.auto_wake_credit_limit,
        credit_pool_group_id=body.credit_pool_group_id,
    )
    if auto_created_channel and body.channel_role == "member":
        await repositories.update_channel(
            session,
            thread.channel_id,
            default_responder=thread.thread_id,
        )
    for mount in body.machine_mounts:
        await repositories.mount_machine(
            session,
            thread_id=thread.thread_id,
            machine_id=mount.machine_id,
            alias=mount.alias,
            is_default=mount.is_default,
            is_execution_host=mount.is_execution_host,
            permissions=mount.permissions,
        )
    detail = await _load_thread_detail(session, thread)
    await session.commit()
    return detail


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read logical ``Thread`` status, watermarks, mounted Machines, and pending actions."""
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
) -> dict[str, Any]:
    """Paginate durable execution observation events for ``thread_id`` by monotonic ``seq``."""
    exists = (
        await session.execute(
            select(col(Thread.thread_id)).where(col(Thread.thread_id) == thread_id)
        )
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    events = await repositories.list_thread_events(
        session, thread_id, after_seq=after_seq, limit=limit
    )
    return {
        "thread_id": thread_id,
        "events": [serialize_thread_event(e) for e in events],
        "last_seq": events[-1].seq if events else after_seq,
    }


@router.post("/threads/{thread_id}/machines", status_code=201)
async def mount_thread_machine(
    thread_id: str,
    body: MountMachineRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Mount a logical ``Machine`` onto a ``Thread`` enforcing group/namespace isolation."""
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
) -> dict[str, Any]:
    """Withdraw pending unconsumed inbox deliveries matching ``input_id``."""
    await _require_thread_guard(session, thread_id, reject_archived=False)
    count = await repositories.withdraw_inbox_delivery(
        session, thread_id=thread_id, input_id=body.input_id
    )
    await session.commit()
    return {
        "thread_id": thread_id,
        "input_id": body.input_id,
        "withdrawn_count": count,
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
    """Idempotently archive a ``Thread`` with optional channel cascade and Machine retirement."""
    # Use scalar selects before repositories.archive_thread acquires FOR UPDATE locks.
    pre_row = (
        await session.execute(
            select(col(Thread.status), col(Thread.channel_id)).where(
                col(Thread.thread_id) == thread_id
            )
        )
    ).one_or_none()
    if pre_row is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    status_before, channel_id_before = pre_row
    was_running = status_before == "running"
    ch_status_before = (
        await session.execute(
            select(col(Channel.status)).where(col(Channel.channel_id) == channel_id_before)
        )
    ).scalar_one_or_none()
    ch_was_active = ch_status_before == "active"

    archive_channel_if_last = body.should_archive_channel_if_last() if body is not None else False
    thread = await repositories.archive_thread(
        session,
        thread_id,
        archive_channel_if_last=archive_channel_if_last,
    )

    ch_status_after = (
        await session.execute(
            select(col(Channel.status)).where(col(Channel.channel_id) == thread.channel_id)
        )
    ).scalar_one_or_none()
    channel_archived = ch_was_active and ch_status_after == "archived"

    retired_machines: list[Machine] = []
    if body is not None and body.retire_exclusive_machines:
        retired_machines = await retire_exclusive_machines_for_threads(
            session,
            owner_rg_id=thread.resource_group_id,
            archived_thread_ids=[thread.thread_id],
        )

    await session.commit()

    if was_running:
        await publish_cancel_nudges(deps.redis, (thread_id,), mode="force", reason="archived")
    await publish_subscription_control(
        deps.redis,
        action="retired",
        reason="thread_archived",
        thread_ids=(thread_id,),
    )
    if channel_archived:
        await publish_subscription_control(
            deps.redis,
            action="retired",
            reason="channel_archived",
            channel_ids=(thread.channel_id,),
        )
    await best_effort_retire_machines(deps.machine_dispatcher, retired_machines)
    if retired_machines:
        await publish_keep_awake_cancel(
            deps.redis, [m.machine_id for m in retired_machines]
        )

    return {
        "thread_id": thread.thread_id,
        "channel_id": thread.channel_id,
        "status": thread.status,
        "archived_at": thread.archived_at.isoformat() if thread.archived_at is not None else None,
        "channel_archived": channel_archived,
        "retired_machine_ids": [m.machine_id for m in retired_machines],
    }


async def _resolve_thread_action(
    *,
    thread_id: str,
    action_id: str,
    decision: Literal["approve", "deny", "cancel"],
    body: ResolvePendingActionRequest | None,
    session: AsyncSession,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    await _require_thread_guard(session, thread_id, reject_archived=True)

    action = await session.get(PendingAction, action_id, with_for_update=True)
    if action is None or action.thread_id != thread_id:
        raise NotFoundError(
            f"PendingAction '{action_id}' not found on Thread '{thread_id}'",
            details={"thread_id": thread_id, "action_id": action_id},
        )
    if action.status != "pending":
        raise ConflictError(
            f"PendingAction '{action_id}' is already '{action.status}'",
            code="invalid_state",
            details={"action_id": action_id, "status": action.status},
        )

    answered_by = body.answered_by if body is not None else None
    override_args = body.override_args if body is not None else None
    reason = body.reason if body is not None else None

    if decision != "cancel":
        target_status, delivery_kind = _ACTION_DELIVERY_MAP[decision]
        resolved = await repositories.resolve_pending_action(
            session,
            action_id=action_id,
            status=target_status,
            override_args=override_args if decision == "approve" else None,
            answered_by=answered_by,
        )
        delivery = await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=thread_id,
            action_id=action_id,
            delivery_kind=delivery_kind,
            when="now",
            priority=100,
        )
        await session.commit()
        await safe_publish_json(
            deps.redis,
            WAKE_CHANNEL,
            {
                "type": "wake",
                "thread_id": thread_id,
                "action_id": action_id,
                "delivery_id": delivery.delivery_id,
            },
        )
        await safe_publish_json(
            deps.redis,
            thread_control_key(thread_id),
            {
                "type": "action_resolved",
                "decision": target_status,
                "thread_id": thread_id,
                "action_id": action_id,
                "delivery_id": delivery.delivery_id,
            },
        )
        out = serialize_pending_action(resolved)
        out["delivery_id"] = delivery.delivery_id
        return out

    # decision == "cancel"
    resolved = await repositories.resolve_pending_action(
        session,
        action_id=action_id,
        status="cancelled",
        answered_by=answered_by,
    )
    cancel_reason = reason or "action_cancelled"
    signal = await repositories.create_control_signal(
        session,
        thread_id=thread_id,
        kind="cancel",
        payload_json={
            "mode": "cooperative",
            "reason": cancel_reason,
            "action_id": action_id,
        },
    )
    await session.commit()
    await safe_publish_json(
        deps.redis,
        thread_control_key(thread_id),
        {
            "type": "cancel",
            "signal_id": signal.signal_id,
            "thread_id": thread_id,
            "mode": "cooperative",
            "reason": cancel_reason,
            "action_id": action_id,
        },
    )
    out = serialize_pending_action(resolved)
    out["signal_id"] = signal.signal_id
    return out


@router.post("/threads/{thread_id}/actions/{action_id}/approve")
async def approve_thread_action(
    thread_id: str,
    action_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ResolvePendingActionRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Approve a pending high-risk tool action and enqueue high-priority execution."""
    return await _resolve_thread_action(
        thread_id=thread_id,
        action_id=action_id,
        decision="approve",
        body=body,
        session=session,
        deps=deps,
    )


@router.post("/threads/{thread_id}/actions/{action_id}/deny")
async def deny_thread_action(
    thread_id: str,
    action_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ResolvePendingActionRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Deny a pending high-risk tool action and notify the Thread via high-priority inbox."""
    return await _resolve_thread_action(
        thread_id=thread_id,
        action_id=action_id,
        decision="deny",
        body=body,
        session=session,
        deps=deps,
    )


@router.post("/threads/{thread_id}/actions/{action_id}/cancel")
async def cancel_thread_action(
    thread_id: str,
    action_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[ResolvePendingActionRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Cancel a pending high-risk tool action and issue a cooperative cancel signal."""
    return await _resolve_thread_action(
        thread_id=thread_id,
        action_id=action_id,
        decision="cancel",
        body=body,
        session=session,
        deps=deps,
    )


__all__ = ["router", "serialize_pending_action", "serialize_thread_mount"]
