"""HTTP API v3 Control Plane routes for ``Switchboard v1`` endpoints, sources, inbox, and poll.

Endpoints (Design 05 §1.4):
- ``GET /v3/switchboard/endpoints/{endpoint_id}``
- ``PATCH /v3/switchboard/endpoints/{endpoint_id}``
- ``POST /v3/switchboard/endpoints/{endpoint_id}/sources``
- ``DELETE /v3/switchboard/endpoints/{endpoint_id}/sources?source_id=...``
- ``POST /v3/switchboard/endpoints/{endpoint_id}/inbox``
- ``POST /v3/switchboard/endpoints/{endpoint_id}/poll``
- ``POST /v3/switchboard/endpoints/{endpoint_id}/withdraw``
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from kaly.storage import repositories
from kaly.storage.errors import BadRequestError, NotFoundError
from kaly.storage.models import SwitchboardEndpoint
from kaly.switchboard.models import (
    SwitchboardEnqueueInput,
    serialize_switchboard_endpoint,
    serialize_switchboard_inbox_item,
    serialize_switchboard_source,
)

from .auth import require_gateway_auth
from .deps import DbSessionDep, GatewayDependencies, GatewayDepsDep
from .schemas import (
    PatchSwitchboardEndpointRequest,
    SwitchboardInboxEnqueueRequest,
    SwitchboardSourceInput,
    WithdrawInputRequest,
)

router = APIRouter(
    prefix="/v3/switchboard",
    tags=["switchboard"],
    dependencies=[Depends(require_gateway_auth)],
)


async def _get_readable_endpoint(
    session: AsyncSession,
    deps: GatewayDependencies,
    endpoint_id: str,
) -> SwitchboardEndpoint:
    """Read an existing non-tombstoned ``SwitchboardEndpoint`` for read-only routes."""
    ep = await deps.switchboard.get_endpoint(session, endpoint_id)
    if ep is None:
        raise NotFoundError(
            f"SwitchboardEndpoint '{endpoint_id}' not found",
            details={"endpoint_id": endpoint_id},
        )
    await repositories.assert_not_tombstoned(
        session, namespace=ep.namespace, resource_group_id=ep.resource_group_id
    )
    return ep


async def enqueue_endpoint_inbox_committed(
    session: AsyncSession,
    deps: GatewayDependencies,
    endpoint_id: str,
    body: SwitchboardInboxEnqueueRequest,
) -> dict[str, Any]:
    """Enqueue one Switchboard inbox item, commit PG, and publish post-commit nudges."""
    content = body.resolved_content()
    cleaned_source = body.source_id.strip()
    res = await deps.switchboard.enqueue(
        session,
        SwitchboardEnqueueInput(
            endpoint_id=endpoint_id,
            source_id=cleaned_source,
            priority=body.priority,
            body_text=content.text,
            attachments=content.attachments,
            sender_label=body.sender,
            idempotency_key=body.idempotency_key,
            external_message_id=body.external_message_id,
            metadata=body.metadata,
            auto_bind_direct=cleaned_source.startswith("direct:"),
        ),
    )
    await session.commit()
    if res.post_commit_events:
        await deps.switchboard.publish_notifications(res.post_commit_events)
    return {
        **serialize_switchboard_inbox_item(res.item),
        "created": res.created,
    }


async def poll_endpoint_committed(
    session: AsyncSession,
    deps: GatewayDependencies,
    endpoint_id: str,
) -> dict[str, Any]:
    """Wake an active Switchboard endpoint for pending ``low`` work and publish nudges."""
    res = await deps.switchboard.trigger_poll(session, endpoint_id)
    await session.commit()
    if res.post_commit_events:
        await deps.switchboard.publish_notifications(res.post_commit_events)
    return {
        "endpoint_id": res.endpoint_id,
        "woken": res.woken,
        "pending_low_count": res.pending_low_count,
    }


async def withdraw_endpoint_inbox_committed(
    session: AsyncSession,
    deps: GatewayDependencies,
    endpoint_id: str,
    body: WithdrawInputRequest,
) -> dict[str, Any]:
    """Withdraw pending Switchboard inbox items, commit PG, and publish wake sync nudges."""
    ext_id = body.resolved_external_message_id()
    res = await deps.switchboard.withdraw(
        session,
        endpoint_id,
        inbox_id=body.inbox_id,
        external_message_id=ext_id,
    )
    await session.commit()
    if res.post_commit_events:
        await deps.switchboard.publish_notifications(res.post_commit_events)
    return {
        "endpoint_id": res.endpoint_id,
        "inbox_id": body.inbox_id,
        "external_message_id": ext_id,
        "withdrawn_count": res.withdrawn_count,
    }


@router.get("/endpoints/{endpoint_id}")
async def get_switchboard_endpoint(
    endpoint_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read a ``SwitchboardEndpoint`` together with its bound ``sources``."""
    ep = await _get_readable_endpoint(session, deps, endpoint_id)
    sources = await deps.switchboard.list_sources(session, endpoint_id)
    return serialize_switchboard_endpoint(ep, sources)


@router.patch("/endpoints/{endpoint_id}")
async def patch_switchboard_endpoint(
    endpoint_id: str,
    body: PatchSwitchboardEndpointRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Update ``low_max_defer_seconds`` on an active ``SwitchboardEndpoint``."""
    defer_arg = (
        body.low_max_defer_seconds
        if "low_max_defer_seconds" in body.model_fields_set
        else repositories.UNSET
    )
    ep = await deps.switchboard.update_endpoint(
        session,
        endpoint_id,
        low_max_defer_seconds=defer_arg,
    )
    await session.commit()
    sources = await deps.switchboard.list_sources(session, endpoint_id)
    return serialize_switchboard_endpoint(ep, sources)


@router.post("/endpoints/{endpoint_id}/sources")
async def bind_switchboard_source(
    endpoint_id: str,
    body: SwitchboardSourceInput,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Idempotently bind or update a ``source_id`` line on a ``SwitchboardEndpoint``."""
    source = await deps.switchboard.bind_source(
        session,
        endpoint_id=endpoint_id,
        source_id=body.source_id,
        display_name=body.display_name,
        writable=body.writable,
        coalesce_low=body.coalesce_low,
        sink_kind=body.sink_kind,
        sink_config=body.sink_config,
        allow_channel_prefix=False,
    )
    await session.commit()
    return serialize_switchboard_source(source)


@router.delete("/endpoints/{endpoint_id}/sources")
async def unbind_switchboard_source(
    endpoint_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    source_id: Annotated[str, Query(min_length=1)],
) -> dict[str, Any]:
    """Unbind a direct ``source_id`` from ``endpoint_id`` and drop its pending inbox items."""
    cleaned = source_id.strip()
    if cleaned.startswith("channel:"):
        raise BadRequestError(
            "Channel-backed sources ('channel:*') must be detached via Channel membership routes",
            code="invalid_source_id",
            details={"source_id": cleaned},
        )
    removed, notifications = await deps.switchboard.unbind_source(
        session,
        endpoint_id=endpoint_id,
        source_id=cleaned,
    )
    await session.commit()
    if notifications:
        await deps.switchboard.publish_notifications(notifications)
    return {
        "removed": removed,
        "endpoint_id": endpoint_id,
        "source_id": cleaned,
    }


@router.post("/endpoints/{endpoint_id}/inbox")
async def enqueue_switchboard_inbox(
    endpoint_id: str,
    body: SwitchboardInboxEnqueueRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Enqueue a prioritized message onto ``source_id`` on ``Switchboard v1``."""
    return await enqueue_endpoint_inbox_committed(session, deps, endpoint_id, body)


@router.post("/endpoints/{endpoint_id}/poll")
async def poll_switchboard_endpoint(
    endpoint_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Explicitly wake an ``idle`` endpoint to drain pending ``Tier B`` (``low``) items."""
    return await poll_endpoint_committed(session, deps, endpoint_id)


@router.post("/endpoints/{endpoint_id}/withdraw")
async def withdraw_switchboard_inbox(
    endpoint_id: str,
    body: WithdrawInputRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Withdraw pending inbox items matching ``inbox_id`` or ``external_message_id``."""
    return await withdraw_endpoint_inbox_committed(session, deps, endpoint_id, body)


__all__ = [
    "enqueue_endpoint_inbox_committed",
    "poll_endpoint_committed",
    "router",
    "withdraw_endpoint_inbox_committed",
]
