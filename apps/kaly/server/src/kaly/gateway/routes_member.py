"""Pure Channel Member Plane HTTP endpoints (``/v3/member/*``).

Exposes zero Kaly-internal runtime concepts (``ResourceGroup``, ``Thread``,
``Turn``, ``execution_step``, or anti-loop credit/block internals). Every route
authenticates a ``MemberPrincipal(namespace, actor_kind, actor_id)`` via
``require_member_auth`` and delegates domain logic to ``ChannelMemberService``.

Endpoints (Proposal §4.2):
- ``GET /v3/member/channels``
- ``GET /v3/member/channels/{channel_id}``
- ``GET /v3/member/channels/{channel_id}/messages``
- ``POST /v3/member/messages/search``
- ``POST /v3/member/channels/{channel_id}/ack``
- ``POST /v3/member/channels/{channel_id}/deltas``
- ``POST /v3/member/channels/{channel_id}/messages``
- ``PUT|GET|DELETE /v3/member/callback``
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query

from kaly.egress.router import serialize_channel_message, serialize_send_message_response
from kaly.member.service import (
    serialize_channel_member_summary,
    serialize_member_callback,
    serialize_member_channel,
)
from kaly.storage.errors import NotFoundError

from .deps import DbSessionDep, GatewayDepsDep
from .member_auth import MemberPrincipalDep
from .schemas import (
    MemberAckRequest,
    MemberEmitDeltaRequest,
    MemberSearchMessagesRequest,
    MemberSendMessageRequest,
    MemberUpsertCallbackRequest,
)

router = APIRouter(prefix="/v3/member", tags=["member"])


@router.get("/channels")
async def list_member_channels(
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """List all Channels joined by the authenticated member."""
    views = await deps.member_service.list_joined_channels(session, principal)
    return {"channels": [view.to_dict() for view in views]}


@router.get("/channels/{channel_id}")
async def get_member_channel(
    channel_id: str,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read Member-pure Channel metadata and roster for a joined Channel."""
    channel, member, members = await deps.member_service.get_joined_channel_with_members(
        session, principal, channel_id
    )
    payload = serialize_member_channel(channel, member)
    payload["members"] = [serialize_channel_member_summary(m) for m in members]
    return payload


@router.get("/channels/{channel_id}/messages")
async def list_member_channel_messages(
    channel_id: str,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    unread_only: Annotated[bool, Query()] = False,
    woken_only: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Read-only pagination over a joined Channel's committed messages."""
    messages = await deps.member_service.read_messages(
        session,
        principal,
        channel_id,
        after_seq=after_seq,
        limit=limit,
        unread_only=unread_only,
        woken_only=woken_only,
    )
    return {
        "channel_id": channel_id,
        "messages": [serialize_channel_message(m) for m in messages],
        "last_seq": messages[-1].seq if messages else after_seq,
    }


@router.post("/messages/search")
async def search_member_messages(
    body: MemberSearchMessagesRequest,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Full-text search hard-scoped to Channels joined by the authenticated member."""
    messages = await deps.member_service.search_messages(
        session,
        principal,
        query=body.query,
        channel_id=body.channel_id,
        limit=body.limit,
        offset=body.offset,
        woken_only=body.woken_only,
    )
    return {
        "messages": [serialize_channel_message(m) for m in messages],
        "count": len(messages),
    }


@router.post("/channels/{channel_id}/ack")
async def ack_member_channel_messages(
    channel_id: str,
    body: MemberAckRequest,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Monotonically advance the authenticated member's ``last_consumed_seq`` watermark."""
    member = await deps.member_service.ack_messages(
        session,
        principal,
        channel_id,
        last_consumed_seq=body.last_consumed_seq,
    )
    await session.commit()
    return {
        "channel_id": channel_id,
        "last_consumed_seq": member.last_consumed_seq,
    }


@router.post("/channels/{channel_id}/deltas")
async def emit_member_channel_delta(
    channel_id: str,
    body: MemberEmitDeltaRequest,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Publish an outbound ``ephemeral_delta`` frame for an active writable member."""
    published = await deps.member_service.emit_stream_delta(
        session,
        principal,
        channel_id=channel_id,
        stream_id=body.stream_id,
        kind=body.kind,
        text=body.text,
        reason=body.reason,
        part_index=body.part_index,
    )
    return {
        "published": published,
        "channel_id": channel_id,
        "stream_id": body.stream_id,
        "kind": body.kind,
        "part_index": body.part_index,
    }


@router.post("/channels/{channel_id}/messages")
async def send_member_channel_message(
    channel_id: str,
    body: MemberSendMessageRequest,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Commit a structured Channel message authored by the authenticated member."""
    result = await deps.member_service.send_message(
        session,
        principal,
        channel_id=channel_id,
        content=body.resolved_content(),
        to=body.to,
        reply_to=body.reply_to,
        stream_id=body.stream_id,
        display_name=body.display_name,
        idempotency_key=body.idempotency_key,
        priority_hint=body.priority_hint,
        metadata=body.metadata,
    )
    await session.commit()
    await deps.message_router.publish_notifications(result)
    return serialize_send_message_response(result)


@router.put("/callback")
async def put_member_callback(
    body: MemberUpsertCallbackRequest,
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Register or update the authenticated member's webhook callback."""
    callback = await deps.member_service.upsert_callback(
        session,
        principal,
        target_url=body.target_url,
        mode=body.mode,
        channel_ids=body.channel_ids,
    )
    await session.commit()
    return serialize_member_callback(callback)


@router.get("/callback")
async def get_member_callback(
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Read the authenticated member's webhook callback registration."""
    callback = await deps.member_service.get_callback(session, principal)
    if callback is None:
        raise NotFoundError(
            f"No callback registered for member '{principal.compact()}'",
            details={"member": principal.compact()},
        )
    return serialize_member_callback(callback)


@router.delete("/callback")
async def delete_member_callback(
    principal: MemberPrincipalDep,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Delete the authenticated member's webhook callback registration."""
    deleted = await deps.member_service.delete_callback(session, principal)
    await session.commit()
    return {"deleted": deleted}


__all__ = ["router"]
