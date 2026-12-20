"""HTTP API v3 routes for FTS search, member tokens, revocations, tombstones, blobs, and ops.

Protected endpoints (require Bearer auth when configured):
- ``POST /v3/member-tokens`` (mint stateless ``kmt_v1.*`` member tokens)
- ``POST /v3/messages/search`` (fail-closed scoped FTS)
- ``POST /v3/revocations``
- ``POST /v3/tombstones`` (Stage 3 deletion fence + RG retirement + artifact purge + WS revoke)

Unauthenticated endpoints:
- ``PUT /v3/artifacts/blob/{token}`` & ``GET /v3/artifacts/blob/{token}`` (HMAC-signed token auth)
- ``GET /healthz``
- ``GET /readyz`` (PG + Redis health probe -> ``503`` when degraded)
- ``GET /metrics`` (Prometheus exposition via ``render_prometheus_metrics``)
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

from kaly.egress.router import serialize_channel_message
from kaly.member.tokens import mint_member_token
from kaly.spi.plumbing import render_prometheus_metrics
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.models import (
    Channel,
    ChannelMember,
    Machine,
    ResourceGroup,
    Thread,
    ThreadMachine,
)
from kaly.storage.redis import thread_control_key

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_cancel_nudges,
    publish_subscription_control,
    safe_publish_json,
)
from .errors import GatewayHTTPError
from .schemas import (
    CreateRevocationsRequest,
    CreateTombstoneRequest,
    MintMemberTokenRequest,
    SearchMessagesRequest,
)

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


# ---------------------------------------------------------------------------
# Protected Search & Governance Routes (/v3/*)
# ---------------------------------------------------------------------------


@protected_router.post("/member-tokens", status_code=201)
async def create_member_token(
    body: MintMemberTokenRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Mint a stateless HMAC-SHA256 ``kmt_v1.*`` token for an external Channel member."""
    await repositories.assert_not_tombstoned(session, namespace=body.namespace)
    token, expires_at = mint_member_token(
        signing_key=deps.member_signing_key,
        namespace=body.namespace,
        actor_kind=body.actor_kind,
        actor_id=body.actor_id,
        display_name=body.display_name,
        ttl_seconds=body.ttl_seconds,
        max_ttl_seconds=deps.member_token_max_ttl_seconds,
    )
    return {
        "token": token,
        "namespace": body.namespace.strip(),
        "actor_kind": body.actor_kind.strip(),
        "actor_id": body.actor_id.strip(),
        "display_name": body.display_name.strip() if body.display_name else None,
        "expires_at": expires_at.isoformat(),
    }


@protected_router.post("/messages/search")
async def search_messages(
    body: SearchMessagesRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Execute fail-closed scoped PostgreSQL full-text search across Channel messages."""
    messages = await repositories.search_channel_messages(
        session,
        query=body.query,
        resource_group_ids=body.resource_group_ids,
        channel_ids=body.channel_ids,
        target_member=body.target_member,
        limit=body.limit,
        offset=body.offset,
    )
    return {
        "messages": [serialize_channel_message(m) for m in messages],
        "count": len(messages),
    }


@protected_router.post("/revocations")
async def create_revocations(
    body: CreateRevocationsRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Persist ``revocation_check`` signals, nudge Workers, and revoke affected WS streams."""
    rg_ids = list(dict.fromkeys(body.resource_group_ids))
    channel_ids: set[str] = set(body.channel_ids)
    thread_ids: set[str] = set(body.thread_ids)

    if rg_ids:
        rg_channels = (
            (
                await session.execute(
                    select(col(Channel.channel_id)).where(
                        col(Channel.resource_group_id).in_(rg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        channel_ids.update(rg_channels)
        rg_threads = (
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(col(Thread.resource_group_id).in_(rg_ids))
                )
            )
            .scalars()
            .all()
        )
        thread_ids.update(rg_threads)

    if channel_ids:
        ch_threads = (
            (
                await session.execute(
                    select(col(ChannelMember.thread_id)).where(
                        col(ChannelMember.channel_id).in_(list(channel_ids)),
                        col(ChannelMember.thread_id).is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        thread_ids.update(tid for tid in ch_threads if tid is not None)

    # Insert durable revocation_check control signals for every existing affected Thread.
    existing_tids: list[str] = []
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
            await repositories.create_control_signal(
                session,
                thread_id=tid,
                kind="revocation_check",
                payload_json={"reason": body.reason},
            )

    # Resolve affected machines in revoked RGs or mounted on revoked Threads.
    affected_machine_ids: set[str] = set()
    if rg_ids:
        rg_machines = (
            (
                await session.execute(
                    select(col(Machine.machine_id)).where(
                        col(Machine.resource_group_id).in_(rg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        affected_machine_ids.update(rg_machines)
    if existing_tids:
        mounted_machines = (
            (
                await session.execute(
                    select(col(ThreadMachine.machine_id)).where(
                        col(ThreadMachine.thread_id).in_(existing_tids)
                    )
                )
            )
            .scalars()
            .all()
        )
        affected_machine_ids.update(mounted_machines)

    await session.commit()

    sorted_rgs = sorted(rg_ids)
    sorted_channels = sorted(channel_ids)
    sorted_all_tids = sorted(thread_ids)
    sorted_machine_ids = sorted(affected_machine_ids)

    for tid in existing_tids:
        await safe_publish_json(
            deps.redis,
            thread_control_key(tid),
            {"type": "revocation_check", "thread_id": tid, "reason": body.reason},
        )
    await publish_subscription_control(
        deps.redis,
        action="revoked",
        reason=body.reason,
        resource_group_ids=sorted_rgs,
        channel_ids=sorted_channels,
        thread_ids=sorted_all_tids,
    )
    revocation_payload: dict[str, Any] = {
        "type": "revocation",
        "resource_group_ids": sorted_rgs,
        "machine_ids": sorted_machine_ids,
        "channel_ids": sorted_channels,
        "thread_ids": sorted_all_tids,
        "reason": body.reason,
    }
    try:
        await deps.redis.publish_machine_revocation(revocation_payload)
    except Exception:
        logger.warning("Failed to publish machine revocation notice", exc_info=True)
    if deps.on_revocation is not None:
        try:
            cb_res = deps.on_revocation(revocation_payload)
            if inspect.isawaitable(cb_res):
                await cb_res
        except Exception:
            logger.warning("In-process on_revocation callback raised", exc_info=True)

    return {
        "revoked_resource_group_ids": sorted_rgs,
        "revoked_channel_ids": sorted_channels,
        "revoked_thread_ids": sorted_all_tids,
        "signalled_thread_ids": existing_tids,
        "reason": body.reason,
    }


@protected_router.post("/tombstones")
async def create_tombstones(
    body: CreateTombstoneRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Idempotently record a Stage 3 tombstone fence and synchronously retire in-scope RGs.

    Order of side effects (Design 01 §4.1 / LD-12):
    1. Write ``Tombstone`` via ``repositories.create_tombstone``.
    2. Retire all in-scope ``ResourceGroup``s via ``repositories.retire_resource_group``
       so owned Channels/Threads seal immediately and owned Machines stay in
       ``status="retired"`` with ``machine_ref`` intact for Worker GC physical
       destruction (never deleting DB rows synchronously before physical destroy).
    3. Commit PostgreSQL FIRST.
    4. Purge artifacts via ``deps.artifact_store.purge_scope(...)`` when wired.
    5. Nudge cancelled Workers and emit per-subscription ``revoked`` WS control frames.
    """
    tombstone = await repositories.create_tombstone(
        session,
        scope_type=body.scope_type,
        scope_id=body.scope_id,
        reason=body.reason,
    )

    # Use scalar ID selects so ResourceGroup ORM rows are not cached before
    # repositories.retire_resource_group locks them FOR UPDATE.
    if body.scope_type == "resource_group":
        rg_exists = (
            await session.execute(
                select(col(ResourceGroup.resource_group_id)).where(
                    col(ResourceGroup.resource_group_id) == body.scope_id
                )
            )
        ).scalar_one_or_none()
        scope_rg_ids = [rg_exists] if rg_exists is not None else []
    else:
        scope_rg_ids = list(
            (
                await session.execute(
                    select(col(ResourceGroup.resource_group_id))
                    .where(col(ResourceGroup.namespace) == body.scope_id)
                    .order_by(col(ResourceGroup.resource_group_id).asc())
                )
            )
            .scalars()
            .all()
        )

    retired_rg_ids: list[str] = []
    retired_machine_ids: list[str] = []
    detached_machine_ids: list[str] = []
    cancelled_thread_ids: list[str] = []

    for rg_id in scope_rg_ids:
        retire_res = await repositories.retire_resource_group(session, rg_id)
        retired_rg_ids.append(rg_id)
        retired_machine_ids.extend(retire_res.retired_machine_ids)
        detached_machine_ids.extend(retire_res.detached_machine_ids)
        cancelled_thread_ids.extend(retire_res.cancelled_thread_ids)

    detached_machines: list[Machine] = []
    if detached_machine_ids:
        detached_machines = list(
            (
                await session.execute(
                    select(Machine).where(col(Machine.machine_id).in_(detached_machine_ids))
                )
            )
            .scalars()
            .all()
        )

    # Collect ALL Channels and Threads in scope (including previously archived
    # read-only ones) so active WS observers receive `revoked` promptly.
    all_channel_ids: list[str] = []
    all_thread_ids: list[str] = []
    if scope_rg_ids:
        all_channel_ids = list(
            (
                await session.execute(
                    select(col(Channel.channel_id)).where(
                        col(Channel.resource_group_id).in_(scope_rg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        all_thread_ids = list(
            (
                await session.execute(
                    select(col(Thread.thread_id)).where(
                        col(Thread.resource_group_id).in_(scope_rg_ids)
                    )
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
                scope_type=body.scope_type,
                scope_id=body.scope_id,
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
    await publish_cancel_nudges(deps.redis, cancelled_thread_ids, mode="force", reason="tombstoned")
    notify_rg_ids = list(scope_rg_ids)
    if body.scope_type == "resource_group" and body.scope_id not in scope_rg_ids:
        notify_rg_ids.append(body.scope_id)
    await publish_subscription_control(
        deps.redis,
        action="revoked",
        reason=revoke_reason,
        resource_group_ids=notify_rg_ids,
        channel_ids=all_channel_ids,
        thread_ids=all_thread_ids,
    )
    if detached_machines:
        await best_effort_retire_machines(deps.machine_dispatcher, detached_machines)
    tombstone_machine_ids = sorted(set(retired_machine_ids) | set(detached_machine_ids))
    tombstone_payload: dict[str, Any] = {
        "type": "tombstone",
        "scope_type": body.scope_type,
        "scope_id": body.scope_id,
        "resource_group_ids": notify_rg_ids,
        "machine_ids": tombstone_machine_ids,
        "preserve_gc_profiles": True,
        "reason": revoke_reason,
    }
    if body.scope_type == "namespace":
        tombstone_payload["namespace"] = body.scope_id
    try:
        await deps.redis.publish_machine_revocation(tombstone_payload)
    except Exception:
        logger.warning("Failed to publish machine revocation notice on tombstone", exc_info=True)
    if deps.on_revocation is not None:
        try:
            cb_res = deps.on_revocation(tombstone_payload)
            if inspect.isawaitable(cb_res):
                await cb_res
        except Exception:
            logger.warning("In-process on_revocation callback raised on tombstone", exc_info=True)

    return {
        "scope_type": tombstone.scope_type,
        "scope_id": tombstone.scope_id,
        "reason": tombstone.reason,
        "created_at": tombstone.created_at.isoformat(),
        "purged_at": tombstone.purged_at.isoformat() if tombstone.purged_at is not None else None,
        "retired_resource_group_ids": retired_rg_ids,
        "retired_machine_ids": retired_machine_ids,
        "detached_machine_ids": detached_machine_ids,
        "cancelled_thread_ids": cancelled_thread_ids,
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
                details={"size": declared, "max_artifact_bytes": deps.max_artifact_bytes},
            )

    data = await request.body()
    if len(data) > deps.max_artifact_bytes:
        raise GatewayHTTPError(
            413,
            "payload_too_large",
            f"Artifact exceeds max_artifact_bytes ({deps.max_artifact_bytes} bytes)",
            details={"size": len(data), "max_artifact_bytes": deps.max_artifact_bytes},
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
    headers: dict[str, str] = {
        "Content-Disposition": f'inline; filename="{safe_name}"',
    }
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
            "checks": {
                "database": db_detail,
                "redis": redis_detail,
            },
        },
    )


@public_router.get("/metrics")
async def metrics(deps: GatewayDepsDep) -> Response:
    """Expose Prometheus runtime metrics."""
    payload, content_type = render_prometheus_metrics(deps.metrics)
    return Response(content=payload, media_type=content_type)


__all__ = ["protected_router", "public_router"]
