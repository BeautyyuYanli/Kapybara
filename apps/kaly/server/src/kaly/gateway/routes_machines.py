"""HTTP API v3 routes for logical ``Machine`` management and Worker-dispatched data-plane ops.

Endpoints (Design 05 §1.2, Overlay §9):
- ``GET /v3/machine-backends`` (open OpenSOL ``list_backends()`` discovery)
- ``POST /v3/resource-groups/{group_id}/machines`` (unified ``source``, ``ownership_mode``)
- ``GET /v3/resource-groups/{group_id}/machines``
- ``GET /v3/machines/{machine_id}`` (logical metadata + static capabilities; zero probe)
- ``POST /v3/machines/{machine_id}/fork`` (first-class live fork with honest ``ForkFidelity``)
- ``POST /v3/machines/{machine_id}/exec``
- ``POST /v3/machines/{machine_id}/keep-awake``
- ``POST /v3/machines/{machine_id}/files/{list,read,write,upload,download}``
- ``POST /v3/machines/{machine_id}/snapshots`` (pure logical immutable fork point)
- ``DELETE /v3/snapshots/{snapshot_id}``
- ``POST /v3/machines/{machine_id}/retire`` (``managed -> retired`` vs ``attached -> detached``)

Session-scoping invariant:
- RPC-dispatching endpoints NEVER hold a PostgreSQL ``AsyncSession`` open
  across ``deps.machine_dispatcher.*`` calls.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from sqlmodel import col, select

from kaly.machine.backend import MachineOwnershipMode
from kaly.machine.registry import (
    extract_static_machine_capabilities,
    list_opensol_backends_static,
)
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
from .machine_dispatch import UnconfiguredMachineCommandDispatcher
from .schemas import (
    CreateMachineRequest,
    CreateSnapshotRequest,
    ExecMachineRequest,
    ForkMachineRequest,
    KeepAwakeMachineRequest,
    MachineFilesListRequest,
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


@dataclass(frozen=True)
class _ActiveMachineRef:
    """Immutable snapshot of active Machine identifiers used across a Redis RPC call."""

    machine_id: str
    namespace: str
    resource_group_id: str
    machine_ref: str
    backend_type: str
    ownership_mode: MachineOwnershipMode
    access_mode: str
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
    capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize purely logical ``Machine`` metadata + immutable static ``capabilities``."""
    caps_dict = (
        dict(capabilities)
        if isinstance(capabilities, Mapping)
        else extract_static_machine_capabilities(machine)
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
        "allow_cross_group_mount": machine.allow_cross_group_mount,
        "status": machine.status,
        "last_used_at": machine.last_used_at.isoformat(),
        "awake_until": machine.awake_until.isoformat() if machine.awake_until is not None else None,
        "mounted_thread_ids": list(mounted_thread_ids),
        "capabilities": caps_dict,
        "created_at": machine.created_at.isoformat(),
        "updated_at": machine.updated_at.isoformat(),
        "retired_at": machine.retired_at.isoformat() if machine.retired_at is not None else None,
        "destroyed_at": (
            machine.destroyed_at.isoformat() if machine.destroyed_at is not None else None
        ),
        "detached_at": (
            machine.detached_at.isoformat() if machine.detached_at is not None else None
        ),
    }


def serialize_snapshot(record: MachineSnapshot) -> dict[str, Any]:
    """Serialize a logical ``MachineSnapshot`` record."""
    return {
        "snapshot_id": record.snapshot_id,
        "machine_id": record.source_machine_id,
        "source_machine_id": record.source_machine_id,
        "namespace": record.namespace,
        "resource_group_id": record.resource_group_id,
        "backend_type": record.backend_type,
        "actual_fidelity": record.actual_fidelity,
        "label": record.label,
        "metadata": dict(record.metadata_json),
        "created_at": record.created_at.isoformat(),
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
        ownership: MachineOwnershipMode = (
            "attached" if machine.ownership_mode == "attached" else "managed"
        )
        return _ActiveMachineRef(
            machine_id=machine.machine_id,
            namespace=machine.namespace,
            resource_group_id=machine.resource_group_id,
            machine_ref=machine.machine_ref,
            backend_type=machine.backend_type,
            ownership_mode=ownership,
            access_mode=machine.access_mode,
            awake_until=machine.awake_until,
        )


async def _validate_active_rg_namespace(
    deps: GatewayDependencies,
    group_id: str,
) -> str:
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
        return rg_namespace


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


@router.get("/machine-backends")
async def list_machine_backends(deps: GatewayDepsDep) -> dict[str, Any]:
    """List open OpenSOL + custom Machine backend descriptors (zero I/O)."""
    if isinstance(deps.machine_dispatcher, UnconfiguredMachineCommandDispatcher):
        return {"backends": list_opensol_backends_static()}
    try:
        dispatched = await deps.machine_dispatcher.list_backends()
        if isinstance(dispatched, Mapping) and isinstance(dispatched.get("backends"), list):
            return {"backends": list(dispatched["backends"])}
    except GatewayHTTPError:
        pass
    return {"backends": list_opensol_backends_static()}


async def _execute_fork_and_persist(
    deps: GatewayDependencies,
    *,
    src_ref: _ActiveMachineRef,
    target_rg_id: str,
    target_namespace: str,
    fidelity: str,
    keep_awake_seconds: int | None,
    target_machine_id: str | None,
    access_mode: str,
    allow_cross_group_mount: bool,
) -> dict[str, Any]:
    """Shared live-fork dispatch, DB persistence, orphan rollback, and freshness touch."""
    if src_ref.ownership_mode == "attached":
        raise GatewayHTTPError(
            400,
            "unsupported",
            f"Attached machine '{src_ref.machine_id}' cannot be forked",
        )
    dispatched = await deps.machine_dispatcher.fork_machine(
        source_machine_id=src_ref.machine_id,
        source_machine_ref=src_ref.machine_ref,
        source_backend_type=src_ref.backend_type,
        source_ownership_mode=src_ref.ownership_mode,
        target_resource_group_id=target_rg_id,
        target_namespace=target_namespace,
        fidelity=fidelity,
        keep_awake_seconds=keep_awake_seconds,
        target_machine_id=target_machine_id,
    )
    machine_ref = dispatched.get("machine_ref")
    if not isinstance(machine_ref, str) or not machine_ref:
        raise GatewayHTTPError(
            502,
            "machine_rpc_invalid_response",
            "Machine fork reply is missing 'machine_ref'",
        )

    now = datetime.now(UTC)
    awake_until = _parse_iso_datetime(dispatched.get("awake_until"))
    resolved_mid = target_machine_id or (
        str(dispatched["machine_id"]) if dispatched.get("machine_id") else None
    )

    try:
        async with deps.database.session() as session:
            child = await repositories.create_machine(
                session,
                resource_group_id=target_rg_id,
                backend_type=src_ref.backend_type,
                ownership_mode="managed",
                machine_ref=machine_ref,
                machine_id=resolved_mid,
                parent_machine_id=src_ref.machine_id,
                access_mode=access_mode,  # type: ignore[arg-type]
                allow_cross_group_mount=allow_cross_group_mount,
                awake_until=awake_until,
                now=now,
            )
            await session.commit()
    except BaseException:
        await best_effort_retire_machines(
            deps.machine_dispatcher,
            [(resolved_mid or "orphan", machine_ref, src_ref.backend_type)],
        )
        raise

    await _touch_machine_fresh(deps, src_ref.machine_id)
    payload = serialize_machine(
        child,
        mounted_thread_ids=(),
        capabilities=dispatched.get("capabilities"),
    )
    payload["actual_fidelity"] = dispatched.get("actual_fidelity") or "filesystem_only"
    return payload


@router.post("/resource-groups/{group_id}/machines", status_code=201)
async def create_machine(
    group_id: str,
    body: CreateMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Validate active RG, resolve unified ``source``, dispatch backend op, and persist."""
    rg_namespace = await _validate_active_rg_namespace(deps, group_id)

    clamped_keep_awake: int | None = None
    if body.keep_awake_seconds is not None and body.ownership_mode != "attached":
        clamped_keep_awake = min(body.keep_awake_seconds, deps.max_keep_awake_seconds)

    # Branch 1: Unified source.kind == "machine" -> live fork into group_id
    if isinstance(body.source, MachineSourceFromMachineInput):
        if body.ownership_mode == "attached":
            raise GatewayHTTPError(
                400,
                "unsupported",
                "Attached machines cannot be created by live-forking another machine",
            )
        src_ref = await _validate_active_machine(deps, body.source.machine_id)
        if src_ref.namespace != rg_namespace:
            raise ForbiddenError(
                f"Cannot derive Machine across namespaces "
                f"('{src_ref.namespace}' -> '{rg_namespace}')",
                code="cross_namespace_forbidden",
            )
        if src_ref.ownership_mode == "attached":
            raise GatewayHTTPError(
                400,
                "unsupported",
                f"Attached machine '{src_ref.machine_id}' cannot be forked",
            )
        if body.backend_type != src_ref.backend_type:
            raise GatewayHTTPError(
                400,
                "unsupported",
                f"Cannot live-fork backend '{src_ref.backend_type}' into '{body.backend_type}'",
            )
        return await _execute_fork_and_persist(
            deps,
            src_ref=src_ref,
            target_rg_id=group_id,
            target_namespace=rg_namespace,
            fidelity=body.source.fidelity,
            keep_awake_seconds=clamped_keep_awake,
            target_machine_id=body.machine_id,
            access_mode=body.access_mode,
            allow_cross_group_mount=body.allow_cross_group_mount,
        )

    # Branch 2: Unified source.kind == "snapshot" -> look up immutable logical Snapshot
    resolved_source: dict[str, Any] | None = None
    base_snapshot_id: str | None = None
    if isinstance(body.source, MachineSourceFromSnapshotInput):
        if body.ownership_mode == "attached":
            raise GatewayHTTPError(
                400,
                "unsupported",
                "Attached machines cannot be created from a snapshot",
            )
        async with deps.database.session() as session:
            snap = await repositories.get_snapshot_record(session, body.source.snapshot_id)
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

    opts = dict(body.options) if body.options is not None else {}
    if body.machine_id is not None:
        opts.setdefault("machine_id", body.machine_id)

    dispatched = await deps.machine_dispatcher.create_machine(
        resource_group_id=group_id,
        namespace=rg_namespace,
        backend_type=body.backend_type,
        ownership_mode=body.ownership_mode,
        source=body.source.model_dump(mode="json") if body.source is not None else None,
        resolved_source=resolved_source,
        access_mode=body.access_mode,
        keep_awake_seconds=clamped_keep_awake,
        options=opts,
    )
    machine_ref = dispatched.get("machine_ref")
    if not isinstance(machine_ref, str) or not machine_ref:
        raise GatewayHTTPError(
            502,
            "machine_rpc_invalid_response",
            "Machine creation reply is missing 'machine_ref'",
        )

    now = datetime.now(UTC)
    awake_until: datetime | None = None
    if body.ownership_mode != "attached":
        awake_until = _parse_iso_datetime(dispatched.get("awake_until"))
        if (
            awake_until is None
            and body.ownership_mode == "managed"
            and clamped_keep_awake
            and clamped_keep_awake > 0
        ):
            caps_obj = dispatched.get("capabilities")
            if not isinstance(caps_obj, Mapping) or caps_obj.get("supports_keep_awake", True):
                awake_until = now + timedelta(seconds=clamped_keep_awake)

    resolved_mid = body.machine_id or (
        str(dispatched["machine_id"]) if dispatched.get("machine_id") else None
    )

    try:
        async with deps.database.session() as session:
            machine = await repositories.create_machine(
                session,
                resource_group_id=group_id,
                backend_type=body.backend_type,
                ownership_mode=body.ownership_mode,
                machine_ref=machine_ref,
                machine_id=resolved_mid,
                base_snapshot_id=base_snapshot_id or dispatched.get("base_snapshot_id"),
                access_mode=body.access_mode,
                allow_cross_group_mount=body.allow_cross_group_mount,
                awake_until=awake_until,
                now=now,
            )
            await session.commit()
    except BaseException:
        if body.ownership_mode == "managed":
            await best_effort_retire_machines(
                deps.machine_dispatcher,
                [(resolved_mid or "orphan", machine_ref, body.backend_type)],
            )
        raise

    return serialize_machine(
        machine,
        mounted_thread_ids=(),
        capabilities=dispatched.get("capabilities"),
    )


@router.post("/machines/{machine_id}/fork", status_code=201)
async def fork_machine(
    machine_id: str,
    deps: GatewayDepsDep,
    body: Annotated[ForkMachineRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Live-fork an active Machine into a new mutable child Machine."""
    req = body if body is not None else ForkMachineRequest()
    src_ref = await _validate_active_machine(deps, machine_id)

    target_rg_id = req.target_resource_group_id or src_ref.resource_group_id
    if target_rg_id != src_ref.resource_group_id:
        target_ns = await _validate_active_rg_namespace(deps, target_rg_id)
        if target_ns != src_ref.namespace:
            raise ForbiddenError(
                f"Cannot fork Machine across namespaces ('{src_ref.namespace}' -> '{target_ns}')",
                code="cross_namespace_forbidden",
            )
    else:
        target_ns = src_ref.namespace

    if src_ref.ownership_mode == "attached":
        raise GatewayHTTPError(
            400,
            "unsupported",
            f"Attached machine '{src_ref.machine_id}' cannot be forked",
        )

    clamped_keep_awake: int | None = None
    if req.keep_awake_seconds is not None:
        clamped_keep_awake = min(req.keep_awake_seconds, deps.max_keep_awake_seconds)

    return await _execute_fork_and_persist(
        deps,
        src_ref=src_ref,
        target_rg_id=target_rg_id,
        target_namespace=target_ns,
        fidelity=req.fidelity,
        keep_awake_seconds=clamped_keep_awake,
        target_machine_id=req.machine_id,
        access_mode=src_ref.access_mode,
        allow_cross_group_mount=req.allow_cross_group_mount,
    )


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
    """Read purely logical metadata and static ``capabilities`` for a single ``Machine``."""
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
    if body.keep_awake_seconds is not None and ref.ownership_mode == "managed":
        clamped_keep_awake = min(body.keep_awake_seconds, deps.max_keep_awake_seconds)

    before_dispatch_ts = (
        datetime.now(UTC)
        if clamped_keep_awake is not None and ref.ownership_mode == "managed"
        else None
    )
    result = await deps.machine_dispatcher.exec_machine(
        machine_id=ref.machine_id,
        machine_ref=ref.machine_ref,
        backend_type=ref.backend_type,
        ownership_mode=ref.ownership_mode,
        cmd=body.cmd,
        cwd=body.cwd,
        env=body.env,
        timeout_seconds=body.timeout_seconds,
        keep_awake_seconds=clamped_keep_awake,
    )

    keep_awake_supported = result.get("keep_awake_supported")
    update_awake = False
    new_awake_until: datetime | None = None
    if ref.ownership_mode == "managed" and clamped_keep_awake is not None:
        if keep_awake_supported is False:
            update_awake = False
        elif "awake_until" in result:
            update_awake = True
            new_awake_until = _parse_iso_datetime(result.get("awake_until"))
        else:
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
    if (
        clamped_keep_awake is not None
        and ref.ownership_mode == "managed"
        and keep_awake_supported is not False
    ):
        if clamped_keep_awake == 0:
            await publish_keep_awake_cancel(deps.redis, (machine_id,))
        elif clamped_keep_awake > 0 and update_awake:
            await publish_keep_awake_cancel(
                deps.redis, (machine_id,), replace_before=before_dispatch_ts
            )
    out_result = dict(result)
    if ref.ownership_mode != "managed":
        out_result.pop("awake_until", None)
    return out_result


@router.post("/machines/{machine_id}/keep-awake")
async def keep_awake_machine(
    machine_id: str,
    body: KeepAwakeMachineRequest,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Clamp and dispatch Layer-1 keep-awake onto an active ``Machine``."""
    ref = await _validate_active_machine(deps, machine_id)
    if ref.ownership_mode == "attached":
        await _touch_machine_fresh(deps, machine_id)
        return {
            "machine_id": machine_id,
            "supported": False,
            "duration_seconds": 0,
            "awake_until": None,
            "reason": "attached_machine",
        }

    clamped = min(body.duration_seconds, deps.max_keep_awake_seconds)
    before_dispatch_ts = datetime.now(UTC)
    result = await deps.machine_dispatcher.keep_awake(
        machine_id=ref.machine_id,
        machine_ref=ref.machine_ref,
        backend_type=ref.backend_type,
        ownership_mode=ref.ownership_mode,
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
        if clamped == 0:
            await publish_keep_awake_cancel(deps.redis, (machine_id,))
        else:
            await publish_keep_awake_cancel(
                deps.redis, (machine_id,), replace_before=before_dispatch_ts
            )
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
            ownership_mode=ref.ownership_mode,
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
            ownership_mode=ref.ownership_mode,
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
            ownership_mode=ref.ownership_mode,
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
    """Upload raw binary bytes to ``?path=...`` on an active ``Machine``."""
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
            ownership_mode=ref.ownership_mode,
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
    """Download raw binary bytes from an active ``Machine``."""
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
            ownership_mode=ref.ownership_mode,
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
    """Capture an immutable logical Snapshot fork point from an active ``Machine``."""
    req = body if body is not None else CreateSnapshotRequest()
    ref = await _validate_active_machine(deps, machine_id)
    if ref.ownership_mode == "attached":
        raise GatewayHTTPError(
            400,
            "unsupported",
            f"Attached machine '{ref.machine_id}' does not support snapshots",
        )
    dispatched = await deps.machine_dispatcher.create_snapshot(
        machine_id=ref.machine_id,
        machine_ref=ref.machine_ref,
        backend_type=ref.backend_type,
        ownership_mode=ref.ownership_mode,
        fidelity=req.fidelity,
        label=req.label,
        metadata=req.metadata,
    )
    snapshot_ref = str(dispatched.get("snapshot_ref") or dispatched.get("snapshot_id") or "")
    if not snapshot_ref:
        raise GatewayHTTPError(
            502,
            "machine_rpc_invalid_response",
            "Machine snapshot reply is missing 'snapshot_ref'",
        )
    actual_fidelity = str(dispatched.get("actual_fidelity") or "filesystem_only")
    meta_dict: dict[str, Any] = dict(req.metadata or {})
    if isinstance(dispatched.get("metadata"), Mapping):
        meta_dict.update(dict(dispatched["metadata"]))
    for extra_key in ("size_bytes", "sha256", "file_count", "excluded_count"):
        if extra_key in dispatched and dispatched[extra_key] is not None:
            meta_dict.setdefault(extra_key, dispatched[extra_key])

    try:
        async with deps.database.session() as session:
            record = await repositories.create_snapshot_record(
                session,
                namespace=ref.namespace,
                resource_group_id=ref.resource_group_id,
                source_machine_id=ref.machine_id,
                backend_type=ref.backend_type,
                snapshot_ref=snapshot_ref,
                actual_fidelity=actual_fidelity,  # type: ignore[arg-type]
                label=req.label,
                metadata=meta_dict,
            )
            await session.commit()
    except BaseException:
        try:
            await deps.machine_dispatcher.delete_snapshot(
                snapshot_id=snapshot_ref,
                snapshot_ref=snapshot_ref,
                backend_type=ref.backend_type,
                namespace=ref.namespace,
                resource_group_id=ref.resource_group_id,
            )
        except Exception:
            pass
        raise

    await _touch_machine_fresh(deps, machine_id)
    out = serialize_snapshot(record)
    for extra_key in ("size_bytes", "sha256"):
        if extra_key in meta_dict:
            out[extra_key] = meta_dict[extra_key]
    return out


@router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    deps: GatewayDepsDep,
    backend_type: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Delete an immutable logical Snapshot record after confirming backing storage cleanup."""
    async with deps.database.session() as session:
        record = await repositories.get_snapshot_record(session, snapshot_id)
    if record is None:
        raise NotFoundError(
            f"Snapshot '{snapshot_id}' not found",
            details={"snapshot_id": snapshot_id},
        )

    try:
        del_res = await deps.machine_dispatcher.delete_snapshot(
            snapshot_id=record.snapshot_id,
            snapshot_ref=record.snapshot_ref,
            backend_type=backend_type or record.backend_type,
            namespace=record.namespace,
            resource_group_id=record.resource_group_id,
        )
    except GatewayHTTPError as exc:
        if exc.status_code != 404:
            raise
        del_res = {"deleted": False, "supported": True, "already_missing": True}

    if isinstance(del_res, Mapping) and (
        del_res.get("supported") is False
        or (del_res.get("deleted") is False and not del_res.get("already_missing"))
    ):
        raise GatewayHTTPError(
            501,
            "snapshot_delete_unsupported",
            f"Backing storage for snapshot '{snapshot_id}' does not support deletion",
            details={"snapshot_id": snapshot_id, "backend_type": record.backend_type},
        )

    async with deps.database.session() as session:
        await repositories.delete_snapshot_record(session, snapshot_id)
        await session.commit()

    return {
        "snapshot_id": snapshot_id,
        "deleted": True,
    }


@router.post("/machines/{machine_id}/retire")
async def retire_machine(
    machine_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    _body: Annotated[RetireMachineRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently retire (``managed``) or detach (``attached``) a single ``Machine``."""
    res = await repositories.retire_machine(session, machine_id)
    await session.commit()
    await publish_keep_awake_cancel(deps.redis, (res.machine.machine_id,))
    await best_effort_retire_machines(deps.machine_dispatcher, (res.machine,))

    return {
        "machine_id": res.machine.machine_id,
        "resource_group_id": res.machine.resource_group_id,
        "ownership_mode": res.machine.ownership_mode,
        "status": res.machine.status,
        "retired_at": (
            res.machine.retired_at.isoformat() if res.machine.retired_at is not None else None
        ),
        "detached_at": (
            res.machine.detached_at.isoformat() if res.machine.detached_at is not None else None
        ),
        "detached_thread_ids": list(res.detached_thread_ids),
        "invalidated_checkpoint_count": res.invalidated_checkpoint_count,
    }


__all__ = [
    "extract_static_machine_capabilities",
    "router",
    "serialize_machine",
    "serialize_snapshot",
]
