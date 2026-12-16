"""HTTP API v3 routes for logical ``Machine`` management and Worker-dispatched data-plane ops.

Endpoints (Design 05 §1.2):
- ``POST /v3/resource-groups/{group_id}/machines``
- ``GET /v3/resource-groups/{group_id}/machines``
- ``GET /v3/machines/{machine_id}`` (purely logical metadata; no physical power/sleep state)
- ``POST /v3/machines/{machine_id}/exec``
- ``POST /v3/machines/{machine_id}/keep-awake``
- ``POST /v3/machines/{machine_id}/files/{list,read,write,upload,download}``
- ``POST /v3/machines/{machine_id}/snapshots``
- ``DELETE /v3/snapshots/{snapshot_id}``
- ``POST /v3/machines/{machine_id}/retire``

Session-scoping invariant:
- RPC-dispatching endpoints NEVER hold a PostgreSQL ``AsyncSession`` open
  across ``deps.machine_dispatcher.*`` calls. Instead, each endpoint runs a
  short pre-RPC validation session, releases it before dispatching the Redis
  RPC, and opens a fresh post-RPC session to persist or refresh timestamps.
- In ``create_machine``, if post-RPC DB persistence fails (e.g. the RG retired
  or tombstoned mid-RPC), a best-effort ``retire_machine`` RPC is dispatched
  so the newly provisioned backend VM is not leaked.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from sqlmodel import col, select

from voltagent.storage import repositories
from voltagent.storage.errors import ConflictError, NotFoundError
from voltagent.storage.models import Machine, ResourceGroup, ThreadMachine

from .auth import require_gateway_auth
from .deps import DbSessionDep, GatewayDependencies, GatewayDepsDep, best_effort_retire_machines
from .errors import GatewayHTTPError
from .schemas import (
    CreateMachineRequest,
    CreateSnapshotRequest,
    ExecMachineRequest,
    KeepAwakeMachineRequest,
    MachineFilesListRequest,
    MachineFilesReadRequest,
    MachineFilesWriteRequest,
    RetireMachineRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["machines"],
    dependencies=[Depends(require_gateway_auth)],
)


@dataclass(frozen=True)
class _ActiveMachineRef:
    """Immutable snapshot of active Machine identifiers used across a Redis RPC call."""

    machine_id: str
    machine_ref: str
    backend_type: str
    awake_until: datetime | None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip())
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def serialize_machine(
    machine: Machine,
    *,
    mounted_thread_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Serialize purely logical ``Machine`` metadata (omitting physical power/sleep state)."""
    return {
        "machine_id": machine.machine_id,
        "resource_group_id": machine.resource_group_id,
        "namespace": machine.namespace,
        "backend_type": machine.backend_type,
        "base_snapshot_id": machine.base_snapshot_id,
        "access_mode": machine.access_mode,
        "allow_cross_group_mount": machine.allow_cross_group_mount,
        "status": machine.status,
        "last_used_at": machine.last_used_at.isoformat(),
        "awake_until": machine.awake_until.isoformat() if machine.awake_until is not None else None,
        "mounted_thread_ids": list(mounted_thread_ids),
        "created_at": machine.created_at.isoformat(),
        "updated_at": machine.updated_at.isoformat(),
        "retired_at": machine.retired_at.isoformat() if machine.retired_at is not None else None,
        "destroyed_at": (
            machine.destroyed_at.isoformat() if machine.destroyed_at is not None else None
        ),
    }


async def _validate_active_machine(
    deps: GatewayDependencies,
    machine_id: str,
) -> _ActiveMachineRef:
    """Validate an active non-tombstoned Machine in a short session released before RPC."""
    async with deps.database.session() as session:
        machine = await repositories.get_machine(session, machine_id)
        if machine is None:
            raise NotFoundError(
                f"Machine '{machine_id}' not found",
                details={"machine_id": machine_id},
            )
        await repositories.assert_not_tombstoned(
            session,
            namespace=machine.namespace,
            resource_group_id=machine.resource_group_id,
        )
        if machine.status != "active":
            raise ConflictError(
                f"Machine '{machine_id}' is '{machine.status}'",
                code="invalid_state",
                details={"machine_id": machine_id, "status": machine.status},
            )
        return _ActiveMachineRef(
            machine_id=machine.machine_id,
            machine_ref=machine.machine_ref,
            backend_type=machine.backend_type,
            awake_until=machine.awake_until,
        )


async def _touch_machine_fresh(
    deps: GatewayDependencies,
    machine_id: str,
    *,
    awake_until: datetime | None = None,
    update_awake_until: bool = False,
) -> None:
    """Open a fresh short DB session post-RPC to refresh ``last_used_at`` (and ``awake_until``)."""
    async with deps.database.session() as session:
        machine = await repositories.get_machine(session, machine_id)
        if machine is None or machine.status != "active":
            return
        now = datetime.now(UTC)
        machine.last_used_at = now
        machine.updated_at = now
        if update_awake_until:
            machine.awake_until = awake_until
        await session.commit()


async def _dispatch_and_touch(
    deps: GatewayDependencies,
    machine_id: str,
    rpc_fn: Callable[[_ActiveMachineRef], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    ref = await _validate_active_machine(deps, machine_id)
    result = await rpc_fn(ref)
    await _touch_machine_fresh(deps, machine_id)
    return dict(result)


@router.post("/resource-groups/{group_id}/machines", status_code=201)
async def create_machine(
    group_id: str,
    body: CreateMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Validate active RG, dispatch backend creation, and persist a logical ``Machine``."""
    async with deps.database.session() as session:
        rg_row = (
            await session.execute(
                select(col(ResourceGroup.namespace), col(ResourceGroup.status)).where(
                    col(ResourceGroup.resource_group_id) == group_id
                )
            )
        ).one_or_none()
        if rg_row is None:
            raise NotFoundError(
                f"ResourceGroup '{group_id}' not found",
                details={"resource_group_id": group_id},
            )
        rg_namespace, rg_status = rg_row
        await repositories.assert_not_tombstoned(
            session, namespace=rg_namespace, resource_group_id=group_id
        )
        if rg_status != "active":
            raise ConflictError(
                f"ResourceGroup '{group_id}' is '{rg_status}'",
                code="invalid_state",
                details={"resource_group_id": group_id, "status": rg_status},
            )

    clamped_keep_awake: int | None = None
    if body.keep_awake_seconds is not None:
        clamped_keep_awake = min(body.keep_awake_seconds, deps.max_keep_awake_seconds)

    dispatched = await deps.machine_dispatcher.create_machine(
        resource_group_id=group_id,
        namespace=rg_namespace,
        backend_type=body.backend_type,
        snapshot_ref=body.snapshot_ref,
        access_mode=body.access_mode,
        keep_awake_seconds=clamped_keep_awake,
        options=body.options,
    )
    machine_ref = dispatched.get("machine_ref")
    if not isinstance(machine_ref, str) or not machine_ref:
        raise GatewayHTTPError(
            502,
            "machine_rpc_invalid_response",
            "Machine creation reply is missing 'machine_ref'",
        )

    now = datetime.now(UTC)
    awake_until = _parse_iso_datetime(dispatched.get("awake_until"))
    if awake_until is None and clamped_keep_awake and clamped_keep_awake > 0:
        awake_until = now + timedelta(seconds=clamped_keep_awake)

    try:
        async with deps.database.session() as session:
            machine = await repositories.create_machine(
                session,
                resource_group_id=group_id,
                backend_type=body.backend_type,
                machine_ref=machine_ref,
                machine_id=body.machine_id,
                base_snapshot_id=dispatched.get("base_snapshot_id") or body.snapshot_ref,
                access_mode=body.access_mode,
                allow_cross_group_mount=body.allow_cross_group_mount,
                awake_until=awake_until,
                now=now,
            )
            await session.commit()
    except BaseException:
        # Prevent leaking the newly provisioned backend VM if RG retired/tombstoned mid-RPC.
        await best_effort_retire_machines(
            deps.machine_dispatcher,
            [(body.machine_id or "orphan", machine_ref, body.backend_type)],
        )
        raise

    return serialize_machine(machine, mounted_thread_ids=())


@router.get("/resource-groups/{group_id}/machines")
async def list_machines(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """List logical ``Machine`` rows and mounted ``thread_id`` lists for ``group_id``."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found",
            details={"resource_group_id": group_id},
        )
    machines = await repositories.list_machines(session, group_id)
    mounts_by_machine: dict[str, list[str]] = {m.machine_id: [] for m in machines}
    if machines:
        mount_rows = (
            (
                await session.execute(
                    select(ThreadMachine)
                    .where(col(ThreadMachine.machine_id).in_(list(mounts_by_machine.keys())))
                    .order_by(col(ThreadMachine.mounted_at).asc())
                )
            )
            .scalars()
            .all()
        )
        for row in mount_rows:
            mounts_by_machine[row.machine_id].append(row.thread_id)
    return {
        "resource_group_id": group_id,
        "machines": [
            serialize_machine(m, mounted_thread_ids=mounts_by_machine[m.machine_id])
            for m in machines
        ],
    }


@router.get("/machines/{machine_id}")
async def get_machine(
    machine_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read purely logical metadata for a single ``Machine``."""
    machine = await repositories.get_machine(session, machine_id)
    if machine is None:
        raise NotFoundError(
            f"Machine '{machine_id}' not found",
            details={"machine_id": machine_id},
        )
    mounted = list(
        (
            await session.execute(
                select(col(ThreadMachine.thread_id))
                .where(col(ThreadMachine.machine_id) == machine_id)
                .order_by(col(ThreadMachine.mounted_at).asc())
            )
        )
        .scalars()
        .all()
    )
    return serialize_machine(machine, mounted_thread_ids=mounted)


@router.post("/machines/{machine_id}/exec")
async def exec_machine(
    machine_id: str,
    body: ExecMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Dispatch command execution onto an active ``Machine`` and refresh ``last_used_at``."""
    ref = await _validate_active_machine(deps, machine_id)
    clamped_keep_awake: int | None = None
    if body.keep_awake_seconds is not None:
        clamped_keep_awake = min(body.keep_awake_seconds, deps.max_keep_awake_seconds)

    result = await deps.machine_dispatcher.exec_machine(
        machine_id=ref.machine_id,
        machine_ref=ref.machine_ref,
        backend_type=ref.backend_type,
        cmd=body.cmd,
        cwd=body.cwd,
        env=body.env,
        timeout_seconds=body.timeout_seconds,
        keep_awake_seconds=clamped_keep_awake,
    )

    update_awake = False
    new_awake_until: datetime | None = None
    if "awake_until" in result:
        update_awake = True
        new_awake_until = _parse_iso_datetime(result.get("awake_until"))
    elif clamped_keep_awake is not None:
        update_awake = True
        new_awake_until = (
            datetime.now(UTC) + timedelta(seconds=clamped_keep_awake)
            if clamped_keep_awake > 0
            else None
        )

    await _touch_machine_fresh(
        deps,
        machine_id,
        awake_until=new_awake_until,
        update_awake_until=update_awake,
    )
    return dict(result)


@router.post("/machines/{machine_id}/keep-awake")
async def keep_awake_machine(
    machine_id: str,
    body: KeepAwakeMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Clamp and dispatch bounded keep-awake onto an active ``Machine``."""
    ref = await _validate_active_machine(deps, machine_id)
    clamped = min(body.duration_seconds, deps.max_keep_awake_seconds)
    result = await deps.machine_dispatcher.keep_awake(
        machine_id=ref.machine_id,
        machine_ref=ref.machine_ref,
        backend_type=ref.backend_type,
        duration_seconds=clamped,
    )
    supported = bool(result.get("supported", True))
    now = datetime.now(UTC)
    if supported:
        if clamped == 0:
            new_awake_until: datetime | None = None
        else:
            new_awake_until = _parse_iso_datetime(result.get("awake_until")) or (
                now + timedelta(seconds=clamped)
            )
        async with deps.database.session() as session:
            updated = await repositories.update_machine_keep_awake(
                session,
                machine_id,
                awake_until=new_awake_until,
                now=now,
            )
            await session.commit()
        return {
            "machine_id": machine_id,
            "supported": True,
            "duration_seconds": clamped,
            "awake_until": (
                updated.awake_until.isoformat() if updated.awake_until is not None else None
            ),
        }

    await _touch_machine_fresh(deps, machine_id)
    return {
        "machine_id": machine_id,
        "supported": False,
        "duration_seconds": 0,
        "awake_until": ref.awake_until.isoformat() if ref.awake_until is not None else None,
    }


@router.post("/machines/{machine_id}/files/list")
async def list_machine_files(
    machine_id: str,
    body: MachineFilesListRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """List directory entries inside an active ``Machine``."""
    return await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.list_files(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            path=body.path,
        ),
    )


@router.post("/machines/{machine_id}/files/read")
async def read_machine_file(
    machine_id: str,
    body: MachineFilesReadRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read file contents from an active ``Machine``."""
    return await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.read_file(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            path=body.path,
            offset=body.offset,
            limit=body.limit,
        ),
    )


@router.post("/machines/{machine_id}/files/write")
async def write_machine_file(
    machine_id: str,
    body: MachineFilesWriteRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Write text content to a path inside an active ``Machine``."""
    return await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.write_file(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            path=body.path,
            content=body.content,
            create_dirs=body.create_dirs,
        ),
    )


@router.post("/machines/{machine_id}/files/upload")
async def upload_machine_file(
    machine_id: str,
    request: Request,
    path: Annotated[str, Query(min_length=1)],
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Upload raw binary bytes to ``?path=...`` on an active ``Machine`` (Kapy compatible)."""
    raw_bytes = await request.body()
    content_type = request.headers.get("content-type")
    content_disposition = request.headers.get("content-disposition")
    return await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.upload_file(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            path=path,
            content=raw_bytes,
            content_type=content_type,
            content_disposition=content_disposition,
        ),
    )


@router.post("/machines/{machine_id}/files/download")
async def download_machine_file(
    machine_id: str,
    request: Request,
    deps: GatewayDepsDep,
    path: Annotated[str | None, Query()] = None,
) -> Response:
    """Download raw binary bytes from an active ``Machine`` preserving Content-Type/Disposition."""
    resolved_path = path
    raw_body = await request.body()
    if resolved_path is None and raw_body and raw_body.strip():
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise GatewayHTTPError(
                400, "invalid_json", "Download request body must be valid JSON"
            ) from exc
        if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
            resolved_path = parsed["path"]
    if not resolved_path or not resolved_path.strip():
        raise GatewayHTTPError(
            422,
            "validation_error",
            "POST /v3/machines/{machine_id}/files/download requires 'path' in JSON body or query",
        )

    downloaded = await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.download_file(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            path=resolved_path,
        ),
    )

    raw_content = downloaded.get("content")
    if isinstance(raw_content, (bytes, bytearray)):
        content_bytes = bytes(raw_content)
    elif isinstance(downloaded.get("content_b64"), str):
        content_bytes = base64.b64decode(downloaded["content_b64"])
    else:
        raise GatewayHTTPError(
            502,
            "machine_rpc_invalid_response",
            "Machine download_file response is missing binary content",
        )

    content_type = downloaded.get("content_type") or "application/octet-stream"
    headers: dict[str, str] = {}
    disposition = downloaded.get("content_disposition")
    if isinstance(disposition, str) and disposition:
        headers["Content-Disposition"] = disposition
    return Response(content=content_bytes, media_type=content_type, headers=headers)


@router.post("/machines/{machine_id}/snapshots", status_code=201)
async def create_machine_snapshot(
    machine_id: str,
    deps: GatewayDepsDep,
    body: Annotated[CreateSnapshotRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Capture an immutable snapshot from an active ``Machine``."""
    result = await _dispatch_and_touch(
        deps,
        machine_id,
        lambda ref: deps.machine_dispatcher.create_snapshot(
            machine_id=ref.machine_id,
            machine_ref=ref.machine_ref,
            backend_type=ref.backend_type,
            label=body.label if body is not None else None,
            metadata=body.metadata if body is not None else None,
        ),
    )
    result.setdefault("machine_id", machine_id)
    return result


@router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    deps: GatewayDepsDep,
    backend_type: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Delete an existing snapshot via the configured ``MachineCommandDispatcher``."""
    result = await deps.machine_dispatcher.delete_snapshot(
        snapshot_id=snapshot_id,
        backend_type=backend_type,
    )
    payload = dict(result)
    payload.setdefault("snapshot_id", snapshot_id)
    payload.setdefault("deleted", True)
    return payload


@router.post("/machines/{machine_id}/retire")
async def retire_machine(
    machine_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    _body: Annotated[RetireMachineRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently retire a single ``Machine``, detach mounts, and best-effort dispatch destroy."""
    res = await repositories.retire_machine(session, machine_id)
    await session.commit()
    await best_effort_retire_machines(deps.machine_dispatcher, (res.machine,))

    return {
        "machine_id": res.machine.machine_id,
        "resource_group_id": res.machine.resource_group_id,
        "status": res.machine.status,
        "retired_at": (
            res.machine.retired_at.isoformat() if res.machine.retired_at is not None else None
        ),
        "detached_thread_ids": list(res.detached_thread_ids),
        "invalidated_checkpoint_count": res.invalidated_checkpoint_count,
    }


__all__ = ["router", "serialize_machine"]
