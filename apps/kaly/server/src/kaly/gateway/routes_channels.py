"""HTTP API v3 routes for homogeneous ``Channel`` management, membership, and delivery.

Endpoints (Design 05 §1.4):
- ``POST /v3/channels``
- ``GET /v3/channels/{channel_id}``
- ``PATCH /v3/channels/{channel_id}``
- ``POST /v3/channels/{channel_id}/members``
- ``DELETE /v3/channels/{channel_id}/members``
- ``POST /v3/channels/{channel_id}/deliver``
- ``GET /v3/channels/{channel_id}/messages``
- ``POST /v3/channels/{channel_id}/archive``
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from kaly.egress.router import DeliverInput, serialize_channel_message
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import Channel, ChannelMember

from .auth import require_gateway_auth
from .deps import DbSessionDep, GatewayDepsDep, publish_subscription_control
from .schemas import (
    ChannelMemberInput,
    CreateChannelRequest,
    DeliverMessageRequest,
    PatchChannelRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["channels"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_channel_member(member: ChannelMember) -> dict[str, Any]:
    """Serialize a unified polymorphic ``ChannelMember`` ORM row."""
    return {
        "channel_id": member.channel_id,
        "actor_kind": member.actor_kind,
        "actor_id": member.actor_id,
        "role": member.role,
        "auto_wake": member.auto_wake,
        "last_consumed_seq": member.last_consumed_seq,
        "created_at": member.created_at.isoformat(),
        "updated_at": member.updated_at.isoformat(),
    }


def serialize_channel(
    channel: Channel,
    members: Sequence[ChannelMember] = (),
) -> dict[str, Any]:
    """Serialize a ``Channel`` together with its explicit ``members``."""
    return {
        "channel_id": channel.channel_id,
        "resource_group_id": channel.resource_group_id,
        "namespace": channel.namespace,
        "status": channel.status,
        "dispatch_policy": channel.dispatch_policy,
        "default_responder": channel.default_responder,
        "last_seq": channel.last_seq,
        "members": [serialize_channel_member(m) for m in members],
        "created_at": channel.created_at.isoformat(),
        "updated_at": channel.updated_at.isoformat(),
        "archived_at": channel.archived_at.isoformat() if channel.archived_at is not None else None,
    }


@router.post("/channels", status_code=201)
async def create_channel(
    body: CreateChannelRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Create a homogeneous ``Channel`` inside an active ``ResourceGroup``."""
    initial_members = [
        repositories.MemberSpec(
            actor_kind=m.actor_kind,
            actor_id=m.actor_id,
            role=m.role,
            auto_wake=m.auto_wake,
        )
        for m in body.members
    ]
    channel = await repositories.create_channel(
        session,
        resource_group_id=body.resource_group_id,
        channel_id=body.channel_id,
        dispatch_policy=body.dispatch_policy,
        initial_members=initial_members,
    )
    members = await repositories.list_channel_members(session, channel.channel_id)
    await session.commit()
    return serialize_channel(channel, members)


@router.get("/channels/{channel_id}")
async def get_channel(
    channel_id: str,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Read a ``Channel`` together with its explicit ``kaly_channel_members``."""
    channel = await repositories.get_channel(session, channel_id)
    if channel is None:
        raise NotFoundError(
            f"Channel '{channel_id}' not found",
            details={"channel_id": channel_id},
        )
    members = await repositories.list_channel_members(session, channel_id)
    return serialize_channel(channel, members)


@router.patch("/channels/{channel_id}")
async def patch_channel(
    channel_id: str,
    body: PatchChannelRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Update ``dispatch_policy`` and/or ``default_responder`` preserving unset fields."""
    fields = body.model_fields_set
    if "dispatch_policy" in fields and body.dispatch_policy is None:
        raise ValueError("dispatch_policy cannot be null")
    policy_arg: Any = body.dispatch_policy if "dispatch_policy" in fields else repositories.UNSET
    responder_arg: Any = (
        body.default_responder if "default_responder" in fields else repositories.UNSET
    )
    channel = await repositories.update_channel(
        session,
        channel_id,
        dispatch_policy=policy_arg,
        default_responder=responder_arg,
    )
    members = await repositories.list_channel_members(session, channel_id)
    await session.commit()
    return serialize_channel(channel, members)


@router.post("/channels/{channel_id}/members")
async def upsert_channel_member(
    channel_id: str,
    body: ChannelMemberInput,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Idempotently register or update an actor's membership, role, and ``auto_wake``."""
    member = await repositories.upsert_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=body.actor_kind,
        actor_id=body.actor_id,
        role=body.role,
        auto_wake=body.auto_wake,
    )
    await session.commit()
    return serialize_channel_member(member)


@router.delete("/channels/{channel_id}/members")
async def delete_channel_member(
    channel_id: str,
    session: DbSessionDep,
    actor_kind: Annotated[str, Query(min_length=1)],
    actor_id: Annotated[str, Query(min_length=1)],
) -> dict[str, Any]:
    """Detach an actor from a ``Channel`` without archiving either endpoint."""
    removed = await repositories.remove_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=actor_kind,
        actor_id=actor_id,
    )
    await session.commit()
    return {
        "removed": removed,
        "channel_id": channel_id,
        "actor_kind": actor_kind,
        "actor_id": actor_id,
    }


@router.post("/channels/{channel_id}/deliver")
async def deliver_channel_message(
    channel_id: str,
    body: DeliverMessageRequest,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Persist, route, commit, and publish a canonical ``MessageEnvelope``."""
    deliver_input = DeliverInput(
        channel_id=channel_id,
        from_actor=body.resolved_from(),
        content=body.resolved_content(),
        origin=body.origin,
        when=body.when,
        idempotency_key=body.idempotency_key,
        input_id=body.input_id,
        causation_id=body.causation_id,
        correlation_id=body.correlation_id,
        metadata=body.metadata,
        mentions=body.mentions,
    )
    result = await deps.message_router.deliver(session, deliver_input)
    await session.commit()
    await deps.message_router.publish_notifications(result)

    return {
        "message": serialize_channel_message(result.message),
        "message_id": result.message.message_id,
        "channel_id": result.message.channel_id,
        "seq": result.message.seq,
        "created": result.created,
        "woken_thread_ids": list(result.woken_thread_ids),
        "delivery_ids": [d.delivery_id for d in result.deliveries],
        "blocked_threads": [b.to_dict() for b in result.blocked_threads],
        "budget_hints": dict(result.budget_hints),
    }


@router.get("/channels/{channel_id}/messages")
async def list_channel_messages(
    channel_id: str,
    session: DbSessionDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    mentioned_actor: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Read committed Channel messages after ``after_seq`` with optional ``mentioned_actor``."""
    channel = await repositories.get_channel(session, channel_id)
    if channel is None:
        raise NotFoundError(
            f"Channel '{channel_id}' not found",
            details={"channel_id": channel_id},
        )
    messages = await repositories.list_channel_messages(
        session,
        channel_id,
        after_seq=after_seq,
        limit=limit,
        mentioned_actor=mentioned_actor,
    )
    return {
        "channel_id": channel_id,
        "messages": [serialize_channel_message(m) for m in messages],
        "last_seq": messages[-1].seq if messages else after_seq,
    }


@router.post("/channels/{channel_id}/archive")
async def archive_channel(
    channel_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Idempotently archive a ``Channel`` and detach its ``Thread`` memberships."""
    res = await repositories.archive_channel(session, channel_id)
    await session.commit()

    await publish_subscription_control(
        deps.redis,
        action="retired",
        reason="channel_archived",
        channel_ids=(channel_id,),
    )

    return {
        "channel_id": res.channel.channel_id,
        "resource_group_id": res.channel.resource_group_id,
        "status": res.channel.status,
        "archived_at": (
            res.channel.archived_at.isoformat() if res.channel.archived_at is not None else None
        ),
        "detached_thread_ids": list(res.detached_thread_ids),
    }


__all__ = [
    "router",
    "serialize_channel",
    "serialize_channel_member",
]
