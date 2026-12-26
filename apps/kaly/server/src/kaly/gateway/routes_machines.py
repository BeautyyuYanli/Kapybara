"""HTTP API v3 routes for direct Tier-1 OpenSOL ``Machine`` & ``Snapshot`` ops (Design 05 §1.2).

Zero Redis RPC (D5):
- Gateway executes direct Machine APIs through ``deps.machine_service`` directly
  over Tier-1 OpenSOL backends while releasing PostgreSQL sessions before I/O.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from sqlmodel import col, select

from kaly.machine.registry import extract_static_machine_capabilities
from kaly.machine.service import MachineService
from kaly.storage import repositories
from kaly.storage.errors import ConflictError, ForbiddenError, NotFoundError
from kaly.storage.models import Machine, MachineSnapshot, ResourceGroup, ThreadMachine

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDependencies,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_keep_awake_cancel,
)
from .errors import GatewayHTTPError
from .schemas import (
    CreateMachineRequest,
    CreateSnapshotRequest,
    ExecMachineRequest,
    ForkMachineRequest,
    KeepAwakeMachineRequest,
    MachineFilesReadRequest,
    MachineFilesWriteRequest,
    MachineSourceFromMachineInput,
    MachineSourceFromSnapshotInput,
    RetireMachineRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["machines"],
    dependencies=[Depends(require_gateway_auth)],
)


def _require_machine_service(deps: GatewayDependencies) -> MachineService:
    if deps.machine_service is None:
        raise GatewayHTTPError(
            503,
            "machine_service_unavailable",
            "Machine runtime is not configured on this Gateway instance",
        )
    return deps.machine_service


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
    capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize logical ``Machine`` metadata + immutable static ``capabilities``."""
    caps_dict = (
        dict(capabilities)
        if isinstance(capabilities, Mapping)
        else (
            dict(machine.capabilities_json)
            if machine.capabilities_json
            else extract_static_machine_capabilities(machine)
        )
    )
    return {
        "machine_id": machine.machine_id,
        "resource_group_id": machine.resource_group_id,
        "namespace": machine.namespace,
        "backend_type": machine.backend_type,
        "ownership_mode": machine.ownership_mode,
        "parent_machine_id": machine.parent_machine_id,
        "base_snapshot_id": machine.base_snapshot_id,
        "access_mode": machine.access_mode,
        "status": machine.status,
        "last_used_at": machine.last_used_at.isoformat(),
        "awake_until": machine.awake_until.isoformat() if machine.awake_until is not None else None,
        "mounted_thread_ids": list(mounted_thread_ids),
        "capabilities": caps_dict,
        "metadata": dict(machine.metadata_json),
        "created_at": machine.created_at.isoformat(),
        "updated_at": machine.updated_at.isoformat(),
        "retired_at": machine.retired_at.isoformat() if machine.retired_at is not None else None,
        "destroyed_at": (
            machine.destroyed_at.isoformat() if machine.destroyed_at is not None else None
        ),
        "detached_at": (
            machine.retired_at.isoformat()
            if machine.status == "detached" and machine.retired_at is not None
            else None
        ),
    }


def serialize_snapshot(record: MachineSnapshot) -> dict[str, Any]:
    """Serialize a logical ``MachineSnapshot`` record."""
    return {
        "snapshot_id": record.snapshot_id,
        "source_machine_id": record.source_machine_id,
        "namespace": record.namespace,
        "resource_group_id": record.resource_group_id,
        "backend_type": record.backend_type,
        "actual_fidelity": record.actual_fidelity,
        "metadata": dict(record.metadata_json),
        "created_at": record.created_at.isoformat(),
    }


async def _load_active_machine(deps: GatewayDependencies, machine_id: str) -> Machine:
    """Validate an active non-tombstoned Machine in a short session closed before I/O."""
    async with deps.database.session() as session:
        machine = await repositories.get_machine(session, machine_id)
        if machine is None:
            raise NotFoundError(
                f"Machine '{machine_id}' not found", details={"machine_id": machine_id}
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
        session.expunge(machine)
        return machine


async def _validate_active_rg_namespace(deps: GatewayDependencies, group_id: str) -> str:
    async with deps.database.session() as session:
        row = (
            await session.execute(
                select(col(ResourceGroup.namespace), col(ResourceGroup.status)).where(
                    col(ResourceGroup.resource_group_id) == group_id
                )
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError(
                f"ResourceGroup '{group_id}' not found",
                details={"resource_group_id": group_id},
            )
        rg_ns, rg_status = row
        await repositories.assert_not_tombstoned(
            session, namespace=rg_ns, resource_group_id=group_id
        )
        if rg_status != "active":
            raise ConflictError(
                f"ResourceGroup '{group_id}' is '{rg_status}'",
                code="invalid_state",
                details={"resource_group_id": group_id, "status": rg_status},
            )
        return rg_ns


async def _touch_machine(
    deps: GatewayDependencies,
    machine_id: str,
    *,
    awake_until: datetime | None = None,
    update_awake_until: bool = False,
) -> None:
    async with deps.database.session() as session:
        now = datetime.now(UTC)
        if update_awake_until:
            await repositories.set_machine_awake_until(session, machine_id, awake_until, now=now)
        else:
            await repositories.touch_machine_last_used(session, machine_id, now=now)
        await session.commit()


async def _run_and_touch(
    deps: GatewayDependencies,
    machine_id: str,
    fn: Callable[[MachineService, Machine], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    service = _require_machine_service(deps)
    machine = await _load_active_machine(deps, machine_id)
    result = await fn(service, machine)
    await _touch_machine(deps, machine_id)
    return dict(result)


async def _execute_fork_and_persist(
    deps: GatewayDependencies,
    *,
    source_machine: Machine,
    target_rg_id: str,
    target_namespace: str,
    fidelity: str,
    keep_awake_seconds: int | None,
    target_machine_id: str | None,
    access_mode: str,
) -> dict[str, Any]:
    service = _require_machine_service(deps)
    forked = await service.fork_machine(
        source_machine=source_machine,
        target_resource_group_id=target_rg_id,
        target_namespace=target_namespace,
        fidelity=fidelity,  # type: ignore[arg-type]
        keep_awake_seconds=keep_awake_seconds,
        target_machine_id=target_machine_id,
    )
    now = datetime.now(UTC)
    awake_until = _parse_iso_datetime(forked.get("awake_until"))
    resolved_mid = target_machine_id or str(forked["machine_id"])
    try:
        async with deps.database.session() as session:
            child = await repositories.create_machine(
                session,
                resource_group_id=target_rg_id,
                backend_type=source_machine.backend_type,
                ownership_mode="managed",
                machine_ref=forked["machine_ref"],
                machine_id=resolved_mid,
                parent_machine_id=source_machine.machine_id,
                access_mode=access_mode,  # type: ignore[arg-type]
                capabilities=forked.get("capabilities"),
                awake_until=awake_until,
                now=now,
            )
            await session.commit()
    except BaseException:
        await service.retire_handle_best_effort(
            machine_id=resolved_mid,
            machine_ref=forked["machine_ref"],
            backend_type=source_machine.backend_type,
            ownership_mode="managed",
            namespace=target_namespace,
            resource_group_id=target_rg_id,
        )
        raise

    await _touch_machine(deps, source_machine.machine_id)
    payload = serialize_machine(child, capabilities=forked.get("capabilities"))
    payload["actual_fidelity"] = forked.get("actual_fidelity") or "filesystem_only"
    return payload


@router.post("/resource-groups/{group_id}/machines", status_code=201)
async def create_machine(
    group_id: str,
    body: CreateMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Create a logical Machine directly over Tier-1 OpenSOL and persist it."""
    service = _require_machine_service(deps)
    rg_namespace = await _validate_active_rg_namespace(deps, group_id)

    clamped_keep_awake: int | None = None
    if body.keep_awake_seconds is not None and body.ownership_mode != "attached":
        clamped_keep_awake = min(body.keep_awake_seconds, deps.max_keep_awake_seconds)

    if isinstance(body.source, MachineSourceFromMachineInput):
        if body.ownership_mode == "attached":
            raise GatewayHTTPError(
                400, "unsupported", "Attached machines cannot be created by live-forking"
            )
        src_machine = await _load_active_machine(deps, body.source.machine_id)
        if src_machine.namespace != rg_namespace:
            raise ForbiddenError(
                f"Cannot derive Machine across namespaces "
                f"('{src_machine.namespace}' -> '{rg_namespace}')",
                code="cross_namespace_forbidden",
            )
        if body.backend_type != src_machine.backend_type:
            raise GatewayHTTPError(
                400,
                "unsupported",
                f"Cannot live-fork backend '{src_machine.backend_type}' into '{body.backend_type}'",
            )
        return await _execute_fork_and_persist(
            deps,
            source_machine=src_machine,
            target_rg_id=group_id,
            target_namespace=rg_namespace,
            fidelity=body.source.fidelity,
            keep_awake_seconds=clamped_keep_awake,
            target_machine_id=body.machine_id,
            access_mode=body.access_mode,
        )

    resolved_source: dict[str, Any] | None = None
    base_snapshot_id: str | None = None
    if isinstance(body.source, MachineSourceFromSnapshotInput):
        if body.ownership_mode == "attached":
            raise GatewayHTTPError(
                400, "unsupported", "Attached machines cannot be created from a snapshot"
            )
        async with deps.database.session() as session:
            snap = await repositories.get_snapshot(session, body.source.snapshot_id)
            if snap is None:
                raise NotFoundError(
                    f"Snapshot '{body.source.snapshot_id}' not found",
                    details={"snapshot_id": body.source.snapshot_id},
                )
            if snap.namespace != rg_namespace:
                raise ForbiddenError(
                    f"Snapshot '{snap.snapshot_id}' belongs to another namespace",
                    code="cross_namespace_forbidden",
                )
            base_snapshot_id = snap.snapshot_id
            resolved_source = {
                "kind": "snapshot",
                "snapshot_id": snap.snapshot_id,
                "snapshot_ref": snap.snapshot_ref,
                "actual_fidelity": snap.actual_fidelity,
                "backend_type": snap.backend_type,
            }

    created = await service.create_machine(
        resource_group_id=group_id,
        namespace=rg_namespace,
        backend_type=body.backend_type,
        ownership_mode=body.ownership_mode,
        source=body.source.model_dump(mode="json") if body.source is not None else None,
        resolved_source=resolved_source,
        access_mode=body.access_mode,
        keep_awake_seconds=clamped_keep_awake,
        machine_id=body.machine_id,
        options=body.options,
    )

    now = datetime.now(UTC)
    awake_until = (
        _parse_iso_datetime(created.get("awake_until"))
        if body.ownership_mode != "attached"
        else None
    )
    resolved_mid = body.machine_id or str(created["machine_id"])

    try:
        async with deps.database.session() as session:
            machine = await repositories.create_machine(
                session,
                resource_group_id=group_id,
                backend_type=body.backend_type,
                ownership_mode=body.ownership_mode,
                machine_ref=created["machine_ref"],
                machine_id=resolved_mid,
                base_snapshot_id=base_snapshot_id or created.get("base_snapshot_id"),
                access_mode=body.access_mode,
                capabilities=created.get("capabilities"),
                metadata=body.metadata,
                awake_until=awake_until,
                now=now,
            )
            await session.commit()
    except BaseException:
        if body.ownership_mode == "managed":
            await service.retire_handle_best_effort(
                machine_id=resolved_mid,
                machine_ref=created["machine_ref"],
                backend_type=body.backend_type,
                ownership_mode="managed",
                namespace=rg_namespace,
                resource_group_id=group_id,
            )
        raise

    return serialize_machine(machine, capabilities=created.get("capabilities"))


@router.get("/resource-groups/{group_id}/machines")
async def list_machines(
    group_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """List logical ``Machine`` rows and mounted ``thread_id`` lists for ``group_id``."""
    rg = await repositories.get_resource_group(session, group_id)
    if rg is None:
        raise NotFoundError(
            f"ResourceGroup '{group_id}' not found", details={"resource_group_id": group_id}
        )
    machines = await repositories.list_machines_for_group(session, group_id)
    mounts_by_machine: dict[str, list[str]] = {m.machine_id: [] for m in machines}
    if machines:
        mount_rows = (
            await session.execute(
                select(ThreadMachine)
                .where(col(ThreadMachine.machine_id).in_(list(mounts_by_machine.keys())))
                .order_by(col(ThreadMachine.mounted_at).asc())
            )
        ).scalars().all()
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
    """Read logical metadata and static ``capabilities`` for a single ``Machine``."""
    machine = await repositories.get_machine(session, machine_id)
    if machine is None:
        raise NotFoundError(
            f"Machine '{machine_id}' not found", details={"machine_id": machine_id}
        )
    mounted = await repositories.list_machine_mounted_thread_ids(session, machine_id)
    return serialize_machine(machine, mounted_thread_ids=mounted)


@router.post("/machines/{machine_id}/fork", status_code=201)
async def fork_machine(
    machine_id: str,
    deps: GatewayDepsDep,
    body: Annotated[ForkMachineRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Live-fork an active managed Machine into a new child Machine."""
    req = body if body is not None else ForkMachineRequest()
    src_machine = await _load_active_machine(deps, machine_id)
    target_rg_id = req.target_resource_group_id or src_machine.resource_group_id
    if target_rg_id != src_machine.resource_group_id:
        target_ns = await _validate_active_rg_namespace(deps, target_rg_id)
        if target_ns != src_machine.namespace:
            raise ForbiddenError(
                f"Cannot fork Machine across namespaces "
                f"('{src_machine.namespace}' -> '{target_ns}')",
                code="cross_namespace_forbidden",
            )
    else:
        target_ns = src_machine.namespace

    clamped_ka = (
        min(req.keep_awake_seconds, deps.max_keep_awake_seconds)
        if req.keep_awake_seconds is not None
        else None
    )
    return await _execute_fork_and_persist(
        deps,
        source_machine=src_machine,
        target_rg_id=target_rg_id,
        target_namespace=target_ns,
        fidelity=req.fidelity,
        keep_awake_seconds=clamped_ka,
        target_machine_id=req.machine_id,
        access_mode=src_machine.access_mode,
    )


@router.post("/machines/{machine_id}/snapshots", status_code=201)
async def create_machine_snapshot(
    machine_id: str,
    deps: GatewayDepsDep,
    body: Annotated[CreateSnapshotRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Capture an immutable logical Snapshot fork point from an active managed Machine."""
    req = body if body is not None else CreateSnapshotRequest()
    service = _require_machine_service(deps)
    machine = await _load_active_machine(deps, machine_id)

    snapped = await service.create_snapshot(
        machine=machine,
        fidelity=req.fidelity,
        label=req.label,
        metadata=req.metadata,
    )
    meta_dict: dict[str, Any] = dict(req.metadata or {})
    if req.label:
        meta_dict["label"] = req.label
    if isinstance(snapped.get("metadata"), Mapping):
        meta_dict.update(dict(snapped["metadata"]))
    for extra in ("size_bytes", "sha256"):
        if snapped.get(extra) is not None:
            meta_dict.setdefault(extra, snapped[extra])

    async with deps.database.session() as session:
        record = await repositories.create_snapshot(
            session,
            resource_group_id=machine.resource_group_id,
            source_machine_id=machine.machine_id,
            backend_type=machine.backend_type,
            snapshot_ref=str(snapped["snapshot_ref"]),
            actual_fidelity=snapped["actual_fidelity"],
            metadata=meta_dict,
        )
        await session.commit()

    await _touch_machine(deps, machine_id)
    return serialize_snapshot(record)


@router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Delete an immutable logical Snapshot record and clean up backing storage."""
    service = _require_machine_service(deps)
    async with deps.database.session() as session:
        record = await repositories.get_snapshot(session, snapshot_id)
    if record is None:
        raise NotFoundError(
            f"Snapshot '{snapshot_id}' not found", details={"snapshot_id": snapshot_id}
        )

    await service.delete_snapshot(
        snapshot_id=record.snapshot_id,
        snapshot_ref=record.snapshot_ref,
        backend_type=record.backend_type,
        namespace=record.namespace,
        resource_group_id=record.resource_group_id,
    )
    async with deps.database.session() as session:
        await repositories.delete_snapshot(session, snapshot_id)
        await session.commit()
    return {"snapshot_id": snapshot_id, "deleted": True}


@router.post("/machines/{machine_id}/exec")
async def exec_machine(
    machine_id: str,
    body: ExecMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Execute a command directly via OpenSOL Layer-2 ``Connection``."""
    service = _require_machine_service(deps)
    machine = await _load_active_machine(deps, machine_id)

    clamped_ka = (
        min(body.keep_awake_seconds, deps.max_keep_awake_seconds)
        if body.keep_awake_seconds is not None and machine.ownership_mode == "managed"
        else None
    )
    before_ts = datetime.now(UTC) if clamped_ka is not None else None
    res = await service.exec_machine(
        machine=machine,
        cmd=body.cmd,
        cwd=body.cwd,
        env=body.env,
        timeout_seconds=body.timeout_seconds,
        keep_awake_seconds=clamped_ka,
        max_output_bytes=body.max_output_bytes,
    )

    update_awake = (
        machine.ownership_mode == "managed"
        and clamped_ka is not None
        and res.get("keep_awake_supported") is not False
    )
    new_awake = _parse_iso_datetime(res.get("awake_until")) if update_awake else None
    await _touch_machine(
        deps, machine_id, awake_until=new_awake, update_awake_until=update_awake
    )
    if update_awake:
        if clamped_ka == 0:
            await publish_keep_awake_cancel(deps.redis, (machine_id,))
        else:
            await publish_keep_awake_cancel(deps.redis, (machine_id,), replace_before=before_ts)
    return res


@router.post("/machines/{machine_id}/keep-awake")
async def keep_awake_machine(
    machine_id: str,
    body: KeepAwakeMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Extend or cancel bounded Layer-1 keep-awake directly on ``Machine``."""
    service = _require_machine_service(deps)
    machine = await _load_active_machine(deps, machine_id)
    clamped = min(body.duration_seconds, deps.max_keep_awake_seconds)
    before_ts = datetime.now(UTC)

    res = await service.keep_awake(machine=machine, duration_seconds=clamped)
    supported = bool(res.get("supported"))
    if supported:
        awake_dt = res.get("awake_until_dt")
        await _touch_machine(deps, machine_id, awake_until=awake_dt, update_awake_until=True)
        if clamped == 0:
            await publish_keep_awake_cancel(deps.redis, (machine_id,))
        else:
            await publish_keep_awake_cancel(deps.redis, (machine_id,), replace_before=before_ts)
    else:
        await _touch_machine(deps, machine_id)

    return {
        "machine_id": machine_id,
        "supported": supported,
        "duration_seconds": res.get("duration_seconds", 0),
        "awake_until": res.get("awake_until"),
    }


@router.post("/machines/{machine_id}/files/read")
async def read_machine_file(
    machine_id: str,
    body: MachineFilesReadRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read UTF-8 text file via OpenSOL Layer-2 ``Connection.transfer``."""
    return await _run_and_touch(
        deps,
        machine_id,
        lambda svc, m: svc.read_file(
            machine=m, path=body.path, offset=body.offset, limit=body.limit
        ),
    )


@router.post("/machines/{machine_id}/files/write")
async def write_machine_file(
    machine_id: str,
    body: MachineFilesWriteRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Write UTF-8 text file via OpenSOL Layer-2 ``Connection.transfer``."""
    return await _run_and_touch(
        deps,
        machine_id,
        lambda svc, m: svc.write_file(
            machine=m, path=body.path, content=body.content, create_dirs=body.create_dirs
        ),
    )


@router.post("/machines/{machine_id}/files/upload")
async def upload_machine_file(
    machine_id: str,
    request: Request,
    path: Annotated[str, Query(min_length=1)],
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Upload raw binary bytes via OpenSOL Layer-2 ``Connection.transfer``."""
    raw_bytes = await request.body()
    return await _run_and_touch(
        deps,
        machine_id,
        lambda svc, m: svc.upload_file(machine=m, path=path, content=raw_bytes),
    )


@router.post("/machines/{machine_id}/files/download")
async def download_machine_file(
    machine_id: str,
    request: Request,
    deps: GatewayDepsDep,
    path: Annotated[str | None, Query()] = None,
) -> Response:
    """Download raw binary bytes via OpenSOL Layer-2 ``Connection.transfer``."""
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
            "POST /v3/machines/{machine_id}/files/download requires 'path'",
        )

    downloaded = await _run_and_touch(
        deps,
        machine_id,
        lambda svc, m: svc.download_file(machine=m, path=resolved_path),
    )
    raw_content = downloaded.get("content")
    if isinstance(raw_content, (bytes, bytearray)):
        content_bytes = bytes(raw_content)
    elif isinstance(downloaded.get("content_b64"), str):
        content_bytes = base64.b64decode(downloaded["content_b64"])
    else:
        raise GatewayHTTPError(
            502, "machine_invalid_response", "Download response missing binary content"
        )
    content_type = str(downloaded.get("content_type") or "application/octet-stream")
    headers: dict[str, str] = {}
    disposition = downloaded.get("content_disposition")
    if isinstance(disposition, str) and disposition:
        headers["Content-Disposition"] = disposition
    return Response(content=content_bytes, media_type=content_type, headers=headers)


@router.post("/machines/{machine_id}/retire")
async def retire_machine(
    machine_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    _body: Annotated[RetireMachineRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently retire (``managed``) or detach (``attached``) a single Machine."""
    mounted_before = await repositories.list_machine_mounted_thread_ids(session, machine_id)
    machine = await repositories.retire_machine(session, machine_id)
    await session.commit()

    await publish_keep_awake_cancel(deps.redis, (machine.machine_id,))
    await best_effort_retire_machines(deps.machine_service, (machine,))

    return {
        "machine_id": machine.machine_id,
        "resource_group_id": machine.resource_group_id,
        "ownership_mode": machine.ownership_mode,
        "status": machine.status,
        "retired_at": machine.retired_at.isoformat() if machine.retired_at is not None else None,
        "detached_at": (
            machine.retired_at.isoformat()
            if machine.status == "detached" and machine.retired_at is not None
            else None
        ),
        "detached_thread_ids": mounted_before,
    }


__all__ = ["router", "serialize_machine", "serialize_snapshot"]
