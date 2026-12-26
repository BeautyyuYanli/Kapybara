"""HTTP API v3 routes for ``ResourceGroup`` lifecycle, listings, and anti-loop credit control.

Endpoints (Design 05 §1.1):
- ``POST /v3/resource-groups``
- ``GET /v3/resource-groups/{group_id}``
- ``GET /v3/resource-groups/{group_id}/channels``
- ``GET /v3/resource-groups/{group_id}/threads``
- ``POST /v3/resource-groups/{group_id}/credits``
- ``POST /v3/resource-groups/{group_id}/retire`` (Stage 2 business retirement)
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    ChannelMember,
    Machine,
    ResourceGroup,
    SwitchboardEndpoint,
    SwitchboardSource,
    Thread,
    ThreadMachine,
)

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_cancel_nudges,
    publish_keep_awake_cancel,
    publish_subscription_control,
)
from .routes_channels import serialize_channel
from .routes_threads import serialize_thread_detail
from .schemas import (
    CreateResourceGroupRequest,
    RetireResourceGroupRequest,
    UpdateResourceGroupCreditsRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["resource-groups"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_resource_group(rg: ResourceGroup) -> dict[str, Any]:
    """Serialize a ``ResourceGroup`` ORM model to the canonical API v3 dictionary."""
    return {
        "resource_group_id": rg.resource_group_id,
        "namespace": rg.namespace,
        "status": rg.status,
        "auto_wake_credit_limit": rg.auto_wake_credit_limit,
        "auto_wake_credits": rg.auto_wake_credits,
        "credit_pool_group_id": rg.credit_pool_group_id,
        "auto_wake_paused": rg.auto_wake_paused,
        "created_at": rg.created_at.isoformat(),
        "updated_at": rg.updated_at.isoformat(),
        "retired_at": rg.retired_at.isoformat() if rg.retired_at is not None else None,
    }


@router.post("/resource-groups", status_code=201)
async def create_resource_group(
    body: CreateResourceGroupRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Create a flat logical ``ResourceGroup``."""
    rg = await repositories.create_resource_group(
        session,
        namespace=body.namespace,
        resource_group_id=body.resource_group_id,
        auto_wake_credit_limit=body.auto_wake_credit_limit,
        credit_pool_group_id=body.credit_pool_group_id,
        auto_wake_paused=body.auto_wake_paused,
    )
    await session.commit()
    return serialize_resource_group(rg)


@router.get("/resource-groups/{group_id}")
async def get_resource_group(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read logical status and anti-loop credit settings for a ``ResourceGroup``."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    return serialize_resource_group(rg)


@router.get("/resource-groups/{group_id}/channels")
async def list_resource_group_channels(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """List all ``Channel``s owned by ``group_id`` together with their members."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    channels = await repositories.list_channels(session, group_id)
    members_by_channel: dict[str, list[ChannelMember]] = {c.channel_id: [] for c in channels}
    if channels:
        member_rows = (
            (
                await session.execute(
                    select(ChannelMember)
                    .where(col(ChannelMember.channel_id).in_(list(members_by_channel.keys())))
                    .order_by(col(ChannelMember.created_at).asc())
                )
            )
            .scalars()
            .all()
        )
        for member in member_rows:
            members_by_channel[member.channel_id].append(member)
    return {
        "resource_group_id": group_id,
        "channels": [
            serialize_channel(ch, members_by_channel[ch.channel_id]) for ch in channels
        ],
    }


@router.get("/resource-groups/{group_id}/threads")
async def list_resource_group_threads(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """List all ``Thread``s owned by ``group_id`` with status, mounts, and memberships."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    threads = await repositories.list_threads(session, group_id)
    thread_ids = [t.thread_id for t in threads]
    mounts_by_thread: dict[str, list[ThreadMachine]] = {tid: [] for tid in thread_ids}
    memberships_by_thread: dict[str, list[ChannelMember]] = {tid: [] for tid in thread_ids}
    endpoints_by_thread: dict[str, SwitchboardEndpoint] = {}
    sources_by_thread: dict[str, list[SwitchboardSource]] = {tid: [] for tid in thread_ids}
    machines_by_id: dict[str, Machine] = {}

    if thread_ids:
        mount_rows = (
            (
                await session.execute(
                    select(ThreadMachine)
                    .where(col(ThreadMachine.thread_id).in_(thread_ids))
                    .order_by(col(ThreadMachine.mounted_at).asc())
                )
            )
            .scalars()
            .all()
        )
        machine_ids: set[str] = set()
        for mount in mount_rows:
            mounts_by_thread[mount.thread_id].append(mount)
            machine_ids.add(mount.machine_id)
        if machine_ids:
            machine_rows = (
                (
                    await session.execute(
                        select(Machine).where(col(Machine.machine_id).in_(list(machine_ids)))
                    )
                )
                .scalars()
                .all()
            )
            machines_by_id = {m.machine_id: m for m in machine_rows}

        member_rows = (
            (
                await session.execute(
                    select(ChannelMember)
                    .where(col(ChannelMember.thread_id).in_(thread_ids))
                    .order_by(col(ChannelMember.created_at).asc())
                )
            )
            .scalars()
            .all()
        )
        for member in member_rows:
            if member.thread_id is not None:
                memberships_by_thread[member.thread_id].append(member)

        endpoint_ids = [f"thread:{tid}" for tid in thread_ids]
        ep_rows = (
            (
                await session.execute(
                    select(SwitchboardEndpoint).where(
                        col(SwitchboardEndpoint.endpoint_id).in_(endpoint_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for ep in ep_rows:
            endpoints_by_thread[ep.consumer_id] = ep

        src_rows = (
            (
                await session.execute(
                    select(SwitchboardSource)
                    .where(col(SwitchboardSource.endpoint_id).in_(endpoint_ids))
                    .order_by(
                        col(SwitchboardSource.created_at).asc(),
                        col(SwitchboardSource.source_id).asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        for src in src_rows:
            if src.endpoint_id.startswith("thread:"):
                tid = src.endpoint_id.removeprefix("thread:")
                if tid in sources_by_thread:
                    sources_by_thread[tid].append(src)

    return {
        "resource_group_id": group_id,
        "threads": [
            serialize_thread_detail(
                t,
                mounts=mounts_by_thread[t.thread_id],
                machines_by_id=machines_by_id,
                memberships=memberships_by_thread[t.thread_id],
                endpoint=endpoints_by_thread.get(t.thread_id),
                sources=sources_by_thread[t.thread_id],
            )
            for t in threads
        ],
    }


@router.post("/resource-groups/{group_id}/credits")
async def update_resource_group_credits(
    group_id: str,
    body: UpdateResourceGroupCreditsRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Adjust credit bucket limits/credits or toggle the ``auto_wake_paused`` circuit breaker."""
    fields = body.model_fields_set
    limit_arg: Any = (
        body.auto_wake_credit_limit if "auto_wake_credit_limit" in fields else repositories.UNSET
    )
    credits_arg: Any = (
        body.auto_wake_credits if "auto_wake_credits" in fields else repositories.UNSET
    )
    if "auto_wake_paused" in fields and body.auto_wake_paused is None:
        raise ValueError("auto_wake_paused cannot be null")
    paused_arg: Any = body.auto_wake_paused if "auto_wake_paused" in fields else repositories.UNSET

    running_before: list[str] = []
    if body.cascade_cancel_running:
        running_before = list(
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(
                        col(Thread.resource_group_id) == group_id,
                        col(Thread.status) == "running",
                    )
                )
            )
            .scalars()
            .all()
        )

    rg = await repositories.update_resource_group_credits(
        session,
        group_id,
        auto_wake_credit_limit=limit_arg,
        auto_wake_credits=credits_arg,
        auto_wake_paused=paused_arg,
        cascade_cancel_running=body.cascade_cancel_running,
    )
    await session.commit()

    cancelled_ids: list[str] = []
    if rg.auto_wake_paused and body.cascade_cancel_running and running_before:
        cancelled_ids = list(running_before)
        await publish_cancel_nudges(
            deps.redis, cancelled_ids, mode="force", reason="auto_wake_paused"
        )

    payload = serialize_resource_group(rg)
    payload["cancelled_thread_ids"] = cancelled_ids
    return payload


@router.post("/resource-groups/{group_id}/retire")
async def retire_resource_group(
    group_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[RetireResourceGroupRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently execute Stage 2 business retirement on a ``ResourceGroup``.

    Commits PostgreSQL retirement fences first (sealing Channels/Threads to
    ``archived`` and marking owned Machines ``retired`` for Worker GC), then
    nudges cancelled Workers, notifies active WS subscriptions with ``retired``
    control frames, and issues best-effort ``retire_machine`` dispatches without
    failing on 503/504 since Worker GC guarantees physical destruction.
    """
    reason = body.reason if body is not None and body.reason else "resource_group_retired"
    res = await repositories.retire_resource_group(session, group_id)

    machines_to_release: list[Machine] = []
    affected_machine_ids = list(res.retired_machine_ids) + list(res.detached_machine_ids)
    if affected_machine_ids:
        machines_to_release = list(
            (
                await session.execute(
                    select(Machine).where(col(Machine.machine_id).in_(affected_machine_ids))
                )
            )
            .scalars()
            .all()
        )

    await session.commit()

    await publish_cancel_nudges(
        deps.redis, res.cancelled_thread_ids, mode="force", reason="retired"
    )
    await publish_subscription_control(
        deps.redis,
        action="retired",
        reason=reason,
        resource_group_ids=(group_id,),
        channel_ids=res.archived_channel_ids,
        thread_ids=res.archived_thread_ids,
    )
    if affected_machine_ids:
        await publish_keep_awake_cancel(deps.redis, affected_machine_ids)
    await best_effort_retire_machines(deps.machine_dispatcher, machines_to_release)

    return {
        **serialize_resource_group(res.resource_group),
        "archived_channel_ids": list(res.archived_channel_ids),
        "archived_thread_ids": list(res.archived_thread_ids),
        "retired_machine_ids": list(res.retired_machine_ids),
        "detached_machine_ids": list(res.detached_machine_ids),
        "cancelled_thread_ids": list(res.cancelled_thread_ids),
        "detached_mount_count": res.detached_mount_count,
        "invalidated_checkpoint_count": res.invalidated_checkpoint_count,
    }


__all__ = ["router", "serialize_resource_group"]
