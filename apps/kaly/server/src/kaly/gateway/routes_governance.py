"""HTTP API v3 governance, OpenSOL backend discovery, artifact blobs, and ops routes.

Protected endpoints (Design 05 §1.4):
- ``POST /v3/revocations``
- ``POST /v3/tombstones``
- ``GET /v3/backends``

Unauthenticated endpoints:
- ``PUT|GET /v3/artifacts/blob/{token}`` (HMAC-signed pre-signed local blob endpoint)
- ``GET /healthz`` / ``GET /readyz`` / ``GET /metrics``
"""

from __future__ import annotations

import functools
import inspect
import logging
import re
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlmodel import col, select

from kaly.machine.registry import list_opensol_backends_static
from kaly.spi.plumbing import render_prometheus_metrics
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.models import Machine, ResourceGroup, Thread, ThreadMachine
from kaly.storage.redis import publish_notifications_best_effort

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_stream_control,
)
from .errors import GatewayHTTPError
from .schemas import CreateRevocationsRequest, CreateTombstoneRequest

logger = logging.getLogger(__name__)

protected_router = APIRouter(
    prefix="/v3",
    tags=["governance"],
    dependencies=[Depends(require_gateway_auth)],
)

public_router = APIRouter(tags=["ops-and-artifacts"])

_SAFE_HEADER_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\- ]+")


def _sanitize_disposition_filename(filename: str) -> str:
    cleaned = _SAFE_HEADER_FILENAME_RE.sub("_", filename).strip()
    return cleaned or "blob"


@protected_router.get("/backends")
async def list_backends(deps: GatewayDepsDep) -> dict[str, Any]:
    """List statically discovered OpenSOL & registered Machine backends."""
    if deps.machine_service is not None:
        return {"backends": deps.machine_service.list_backends()}
    return {"backends": list_opensol_backends_static()}


@protected_router.post("/revocations")
async def create_revocations(
    body: CreateRevocationsRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Persist ``revocation_check`` signals, evict pooled handles, and terminate SSE streams."""
    rg_ids = list(dict.fromkeys(body.resource_group_ids))
    thread_ids: set[str] = set(body.thread_ids)

    if rg_ids:
        rg_threads = (
            await session.execute(
                select(col(Thread.thread_id)).where(col(Thread.resource_group_id).in_(rg_ids))
            )
        ).scalars().all()
        thread_ids.update(rg_threads)

    existing_tids: list[str] = []
    notifications = []
    if thread_ids:
        existing_tids = sorted(
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(
                        col(Thread.thread_id).in_(sorted(thread_ids))
                    )
                )
            )
            .scalars()
            .all()
        )
        for tid in existing_tids:
            _, sig_notes = await repositories.record_control_signal(
                session,
                thread_id=tid,
                kind="revocation_check",
                payload={"reason": body.reason},
                wake_if_idle=False,
            )
            notifications.extend(sig_notes)

    affected_machine_ids: set[str] = set()
    if rg_ids:
        rg_machines = (
            await session.execute(
                select(col(Machine.machine_id)).where(col(Machine.resource_group_id).in_(rg_ids))
            )
        ).scalars().all()
        affected_machine_ids.update(rg_machines)
    if existing_tids:
        mounted = (
            await session.execute(
                select(col(ThreadMachine.machine_id)).where(
                    col(ThreadMachine.thread_id).in_(existing_tids)
                )
            )
        ).scalars().all()
        affected_machine_ids.update(mounted)

    await session.commit()

    sorted_rgs = sorted(rg_ids)
    sorted_tids = sorted(thread_ids)
    sorted_mids = sorted(affected_machine_ids)

    await publish_notifications_best_effort(deps.redis, notifications)
    await publish_stream_control(
        deps.redis,
        action="revoked",
        reason=body.reason,
        resource_group_ids=sorted_rgs,
        thread_ids=sorted_tids,
    )
    revocation_payload: dict[str, Any] = {
        "type": "revocation",
        "resource_group_ids": sorted_rgs,
        "machine_ids": sorted_mids,
        "thread_ids": sorted_tids,
        "reason": body.reason,
    }
    try:
        await deps.redis.publish_machine_revocation(revocation_payload)
    except Exception:
        logger.warning("Failed to publish machine revocation notice", exc_info=True)
    if deps.machine_service is not None:
        try:
            await deps.machine_service.apply_revocation(revocation_payload)
        except Exception:
            logger.warning("Local machine_service revocation raised", exc_info=True)
    if deps.on_revocation is not None:
        try:
            cb_res = deps.on_revocation(revocation_payload)
            if inspect.isawaitable(cb_res):
                await cb_res
        except Exception:
            logger.warning("on_revocation callback raised", exc_info=True)

    return {
        "revoked_resource_group_ids": sorted_rgs,
        "revoked_thread_ids": sorted_tids,
        "signalled_thread_ids": existing_tids,
        "reason": body.reason,
    }


@protected_router.post("/tombstones")
async def create_tombstones(
    body: CreateTombstoneRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Record a Stage-3 deletion fence, synchronously retire in-scope RGs, and revoke streams."""
    tombstone, created, tomb_notes = await repositories.create_tombstone(
        session,
        scope_type=body.scope_type,
        scope_id=body.scope_id,
        reason=body.reason,
    )

    if body.scope_type == "resource_group":
        rg_row = await repositories.get_resource_group(session, body.scope_id)
        rg_ids = [body.scope_id] if rg_row is not None else []
    else:
        rg_ids = list(
            (
                await session.execute(
                    select(col(ResourceGroup.resource_group_id)).where(
                        col(ResourceGroup.namespace) == body.scope_id
                    )
                )
            )
            .scalars()
            .all()
        )

    all_thread_ids: list[str] = []
    affected_machines: list[Machine] = []
    if rg_ids:
        all_thread_ids = list(
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(col(Thread.resource_group_id).in_(rg_ids))
                )
            )
            .scalars()
            .all()
        )
        affected_machines = list(
            (
                await session.execute(
                    select(Machine).where(col(Machine.resource_group_id).in_(rg_ids))
                )
            )
            .scalars()
            .all()
        )
    await session.commit()

    artifacts_purged = False
    if deps.artifact_store is not None:
        try:
            await deps.artifact_store.purge_scope(
                scope_type=body.scope_type, scope_id=body.scope_id
            )
            artifacts_purged = True
        except Exception:
            logger.warning(
                "ArtifactStore.purge_scope failed for %s:%s after tombstone commit",
                body.scope_type,
                body.scope_id,
                exc_info=True,
            )

    revoke_reason = body.reason or "tombstoned"
    await publish_notifications_best_effort(deps.redis, tomb_notes)
    notify_rgs = list(rg_ids)
    if body.scope_type == "resource_group" and body.scope_id not in notify_rgs:
        notify_rgs.append(body.scope_id)
    await publish_stream_control(
        deps.redis,
        action="revoked",
        reason=revoke_reason,
        resource_group_ids=notify_rgs,
        thread_ids=all_thread_ids,
    )
    detached_machines = [m for m in affected_machines if m.ownership_mode == "attached"]
    if detached_machines:
        await best_effort_retire_machines(deps.machine_service, detached_machines)

    tombstone_payload: dict[str, Any] = {
        "type": "tombstone",
        "scope_type": body.scope_type,
        "scope_id": body.scope_id,
        "resource_group_ids": notify_rgs,
        "machine_ids": [m.machine_id for m in affected_machines],
        "preserve_gc_profiles": True,
        "reason": revoke_reason,
    }
    if body.scope_type == "namespace":
        tombstone_payload["namespace"] = body.scope_id
    try:
        await deps.redis.publish_machine_revocation(tombstone_payload)
    except Exception:
        logger.warning("Failed to publish machine revocation notice on tombstone", exc_info=True)
    if deps.machine_service is not None:
        try:
            await deps.machine_service.apply_revocation(tombstone_payload)
        except Exception:
            logger.warning("Local machine_service tombstone eviction raised", exc_info=True)
    if deps.on_revocation is not None:
        try:
            cb_res = deps.on_revocation(tombstone_payload)
            if inspect.isawaitable(cb_res):
                await cb_res
        except Exception:
            logger.warning("on_revocation callback raised on tombstone", exc_info=True)

    return {
        "scope_type": tombstone.scope_type,
        "scope_id": tombstone.scope_id,
        "reason": tombstone.reason,
        "created": created,
        "created_at": tombstone.created_at.isoformat(),
        "retired_resource_group_ids": rg_ids,
        "artifacts_purged": artifacts_purged,
    }


# ---------------------------------------------------------------------------
# Unauthenticated HMAC Artifact Blob & Ops Routes
# ---------------------------------------------------------------------------


def _require_local_artifact_store(deps: GatewayDepsDep) -> LocalFsArtifactStore:
    store = deps.artifact_store
    if not isinstance(store, LocalFsArtifactStore):
        raise GatewayHTTPError(
            404,
            "not_found",
            "Local filesystem artifact blob endpoint is not configured",
        )
    return store


@public_router.put("/v3/artifacts/blob/{token}", status_code=201)
async def upload_artifact_blob(
    token: str,
    request: Request,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Upload an immutable artifact blob authorized strictly by its HMAC-signed token."""
    store = _require_local_artifact_store(deps)
    try:
        claims = store.verify_blob_token(token, expected_action="upload")
    except ValueError as exc:
        raise GatewayHTTPError(403, "invalid_artifact_token", str(exc)) from exc

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError:
            declared = 0
        if declared > deps.max_artifact_bytes:
            raise GatewayHTTPError(
                413,
                "payload_too_large",
                f"Artifact exceeds max_artifact_bytes ({deps.max_artifact_bytes} bytes)",
            )

    data = await request.body()
    if len(data) > deps.max_artifact_bytes:
        raise GatewayHTTPError(
            413,
            "payload_too_large",
            f"Artifact exceeds max_artifact_bytes ({deps.max_artifact_bytes} bytes)",
        )

    filename = str(claims.get("fn") or "blob")
    mime = str(
        claims.get("mime") or request.headers.get("content-type") or "application/octet-stream"
    )
    try:
        meta = await anyio.to_thread.run_sync(
            functools.partial(
                store.write_blob,
                namespace=str(claims["ns"]),
                resource_group_id=str(claims["rg"]),
                artifact_id=str(claims["id"]),
                data=data,
                filename=filename,
                mime=mime,
            )
        )
    except FileExistsError as exc:
        raise GatewayHTTPError(409, "duplicate_artifact", str(exc)) from exc
    return meta


@public_router.get("/v3/artifacts/blob/{token}")
async def download_artifact_blob(
    token: str,
    deps: GatewayDepsDep,
) -> Response:
    """Download an artifact blob authorized strictly by its HMAC-signed token."""
    store = _require_local_artifact_store(deps)
    try:
        claims = store.verify_blob_token(token, expected_action="download")
    except ValueError as exc:
        raise GatewayHTTPError(403, "invalid_artifact_token", str(exc)) from exc

    artifact_uri = f"artifact://{claims['id']}"
    try:
        data, meta = await anyio.to_thread.run_sync(
            functools.partial(
                store.read_blob,
                namespace=str(claims["ns"]),
                artifact_uri=artifact_uri,
            )
        )
    except FileNotFoundError as exc:
        raise GatewayHTTPError(404, "not_found", str(exc)) from exc

    if meta.get("resource_group_id") != claims["rg"]:
        raise GatewayHTTPError(
            404, "not_found", f"Artifact '{claims['id']}' not found in expected scope"
        )

    mime = str(meta.get("mime") or claims.get("mime") or "application/octet-stream")
    safe_name = _sanitize_disposition_filename(str(meta.get("filename") or claims.get("fn") or ""))
    headers: dict[str, str] = {"Content-Disposition": f'inline; filename="{safe_name}"'}
    sha256 = meta.get("sha256")
    if isinstance(sha256, str) and sha256:
        headers["ETag"] = f'"{sha256}"'
    return Response(content=data, media_type=mime, headers=headers)


@public_router.get("/healthz")
async def healthz(deps: GatewayDepsDep) -> dict[str, str]:
    """Stateless liveness probe."""
    return {
        "status": "ok",
        "api_version": "v3",
        "mode": deps.mode,
        "integration": deps.integration,
    }


@public_router.get("/readyz")
async def readyz(deps: GatewayDepsDep) -> JSONResponse:
    """Dependency readiness probe checking PostgreSQL and Redis connectivity."""
    db_ok = False
    redis_ok = False
    db_detail = "ok"
    redis_detail = "ok"

    try:
        db_ok = await deps.database.ping()
        if not db_ok:
            db_detail = "ping_failed"
    except Exception as exc:
        db_detail = str(exc) or type(exc).__name__

    try:
        redis_ok = await deps.redis.ping()
        if not redis_ok:
            redis_detail = "ping_failed"
    except Exception as exc:
        redis_detail = str(exc) or type(exc).__name__

    healthy = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ready" if healthy else "not_ready",
            "checks": {"database": db_detail, "redis": redis_detail},
        },
    )


@public_router.get("/metrics")
async def metrics(deps: GatewayDepsDep) -> Response:
    """Expose Prometheus runtime metrics."""
    payload, content_type = render_prometheus_metrics(deps.metrics)
    return Response(content=payload, media_type=content_type)


__all__ = ["protected_router", "public_router"]
