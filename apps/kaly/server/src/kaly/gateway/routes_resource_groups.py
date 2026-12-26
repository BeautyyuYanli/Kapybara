"""HTTP API v3 routes for flat ``ResourceGroup`` lifecycle and listings (Design 05 §1.1)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends
from sqlmodel import col, select

from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    Machine,
    ResourceGroup,
    SwitchboardSource,
    ThreadMachine,
)
from kaly.storage.redis import publish_notifications_best_effort

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_keep_awake_cancel,
    publish_stream_control,
)
from .routes_threads import serialize_thread_detail
from .schemas import CreateResourceGroupRequest, RetireResourceGroupRequest

router = APIRouter(
    prefix="/v3",
    tags=["resource-groups"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_resource_group(rg: ResourceGroup) -> dict[str, Any]:
    """Serialize a ``ResourceGroup`` ORM model to canonical API v3 JSON."""
    return {
        "resource_group_id": rg.resource_group_id,
        "namespace": rg.namespace,
        "status": rg.status,
        "metadata": dict(rg.metadata_json),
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
        metadata=body.metadata,
    )
    await session.commit()
    return serialize_resource_group(rg)


@router.get("/resource-groups/{group_id}")
async def get_resource_group(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read logical status and metadata for one ``ResourceGroup``."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    return serialize_resource_group(rg)


@router.get("/resource-groups/{group_id}/threads")
async def list_resource_group_threads(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """List all ``Thread``s owned by ``group_id`` with bound sources and mounted machines."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    threads = await repositories.list_threads_for_group(session, group_id)
    thread_ids = [t.thread_id for t in threads]
    mounts_by_thread: dict[str, list[ThreadMachine]] = {tid: [] for tid in thread_ids}
    sources_by_thread: dict[str, list[SwitchboardSource]] = {tid: [] for tid in thread_ids}
    machines_by_id: dict[str, Machine] = {}

    if thread_ids:
        mount_rows = (
            await session.execute(
                select(ThreadMachine)
                .where(col(ThreadMachine.thread_id).in_(thread_ids))
                .order_by(col(ThreadMachine.mounted_at).asc())
            )
        ).scalars().all()
        machine_ids: set[str] = set()
        for mount in mount_rows:
            mounts_by_thread[mount.thread_id].append(mount)
            machine_ids.add(mount.machine_id)
        if machine_ids:
            m_rows = (
                await session.execute(
                    select(Machine).where(col(Machine.machine_id).in_(list(machine_ids)))
                )
            ).scalars().all()
            machines_by_id = {m.machine_id: m for m in m_rows}

        src_rows = (
            await session.execute(
                select(SwitchboardSource)
                .where(col(SwitchboardSource.thread_id).in_(thread_ids))
                .order_by(
                    col(SwitchboardSource.created_at).asc(),
                    col(SwitchboardSource.source_id).asc(),
                )
            )
        ).scalars().all()
        for src in src_rows:
            sources_by_thread[src.thread_id].append(src)

    return {
        "resource_group_id": group_id,
        "threads": [
            serialize_thread_detail(
                t,
                mounts=mounts_by_thread[t.thread_id],
                machines_by_id=machines_by_id,
                sources=sources_by_thread[t.thread_id],
            )
            for t in threads
        ],
    }


@router.post("/resource-groups/{group_id}/retire")
async def retire_resource_group(
    group_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    body: Annotated[RetireResourceGroupRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently execute Stage-2 business retirement on a ``ResourceGroup``."""
    reason = body.reason if body is not None and body.reason else "resource_group_retired"
    rg, notifications = await repositories.retire_resource_group(
        session,
        group_id,
        reason=reason,
        enqueue_callbacks=deps.enqueue_callbacks,
    )
    owned_machines = await repositories.list_machines_for_group(session, group_id)
    owned_threads = await repositories.list_threads_for_group(session, group_id)
    owned_thread_ids = [t.thread_id for t in owned_threads]
    await session.commit()

    await publish_notifications_best_effort(deps.redis, notifications)
    await publish_stream_control(
        deps.redis,
        action="retired",
        reason=reason,
        resource_group_ids=(group_id,),
        thread_ids=owned_thread_ids,
    )
    affected_machines = [m for m in owned_machines if m.status in ("retired", "detached")]
    if affected_machines:
        await publish_keep_awake_cancel(deps.redis, [m.machine_id for m in affected_machines])
        await best_effort_retire_machines(deps.machine_service, affected_machines)

    return {
        **serialize_resource_group(rg),
        "archived_thread_ids": owned_thread_ids,
        "retired_machine_ids": [m.machine_id for m in owned_machines if m.status == "retired"],
        "detached_machine_ids": [m.machine_id for m in owned_machines if m.status == "detached"],
    }


__all__ = ["router", "serialize_resource_group"]
