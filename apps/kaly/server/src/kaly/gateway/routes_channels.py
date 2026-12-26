"""HTTP API v3 Control Plane routes for homogeneous ``Channel`` management and audit reads.

Endpoints (Design 05 §1.5):
- ``POST /v3/channels``
- ``GET /v3/channels/{channel_id}``
- ``PATCH /v3/channels/{channel_id}``
- ``POST /v3/channels/{channel_id}/members``
- ``DELETE /v3/channels/{channel_id}/members``
- ``GET /v3/channels/{channel_id}/messages``
- ``POST /v3/channels/{channel_id}/archive``

All Channel message commits execute exclusively through the Member Plane
(``POST /v3/member/channels/{channel_id}/messages``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query
from sqlmodel import col, select

from kaly.egress.router import serialize_channel_message
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import Channel, ChannelMember

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    publish_membership_changed,
    publish_subscription_control,
)
from .schemas import (
    ChannelMemberInput,
    CreateChannelRequest,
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
        "wake_priority": member.wake_priority,
        "ambient_delivery": member.ambient_delivery,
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
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Create a homogeneous ``Channel`` inside an active ``ResourceGroup``."""
    initial_members = [
        repositories.MemberSpec(
            actor_kind=m.actor_kind,
            actor_id=m.actor_id,
            role=m.role,
            auto_wake=m.auto_wake,
            wake_priority=m.wake_priority or "normal",
            ambient_delivery=m.ambient_delivery or "context_on_wake",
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
    await publish_membership_changed(
        deps.redis,
        namespace=channel.namespace,
        channel_id=channel.channel_id,
        action="joined",
        members=[(m.actor_kind, m.actor_id) for m in members],
    )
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
    deps: GatewayDepsDep,
) -> dict[str, Any]:
    """Idempotently register or update a Channel membership and Switchboard wake settings.

    Accepts ``role``, ``auto_wake``, ``wake_priority``, and ``ambient_delivery``.
    When ``actor_kind == "thread"``, also synchronizes the corresponding
    ``channel:<channel_id>`` ``SwitchboardSource`` binding (including
    ``writable`` parity with ``role``); omitted ``wake_priority`` /
    ``ambient_delivery`` preserve existing values on update.
    """
    existed = (
        await session.execute(
            select(sa.literal(1)).where(
                col(ChannelMember.channel_id) == channel_id,
                col(ChannelMember.actor_kind) == body.actor_kind,
                col(ChannelMember.actor_id) == body.actor_id,
            )
        )
    ).scalar_one_or_none() is not None
    member = await repositories.upsert_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=body.actor_kind,
        actor_id=body.actor_id,
        role=body.role,
        auto_wake=body.auto_wake,
        wake_priority=(
            body.wake_priority if body.wake_priority is not None else repositories.UNSET
        ),
        ambient_delivery=(
            body.ambient_delivery if body.ambient_delivery is not None else repositories.UNSET
        ),
    )
    namespace = (
        await session.execute(
            select(col(Channel.namespace)).where(col(Channel.channel_id) == channel_id)
        )
    ).scalar_one_or_none() or "default"
    await session.commit()
    if not existed:
        await publish_membership_changed(
            deps.redis,
            namespace=namespace,
            channel_id=channel_id,
            action="joined",
            members=((member.actor_kind, member.actor_id),),
        )
    return serialize_channel_member(member)


@router.delete("/channels/{channel_id}/members")
async def delete_channel_member(
    channel_id: str,
    session: DbSessionDep,
    deps: GatewayDepsDep,
    actor_kind: Annotated[str, Query(min_length=1)],
    actor_id: Annotated[str, Query(min_length=1)],
) -> dict[str, Any]:
    """Detach an actor from a ``Channel`` without archiving either endpoint."""
    namespace = (
        await session.execute(
            select(col(Channel.namespace)).where(col(Channel.channel_id) == channel_id)
        )
    ).scalar_one_or_none() or "default"
    removed = await repositories.remove_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=actor_kind,
        actor_id=actor_id,
    )
    await session.commit()
    if removed:
        await publish_membership_changed(
            deps.redis,
            namespace=namespace,
            channel_id=channel_id,
            action="left",
            members=((actor_kind, actor_id),),
        )
    return {
        "removed": removed,
        "channel_id": channel_id,
        "actor_kind": actor_kind,
        "actor_id": actor_id,
    }


@router.get("/channels/{channel_id}/messages")
async def list_channel_messages(
    channel_id: str,
    session: DbSessionDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    target_member: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Read committed Channel messages after ``after_seq`` with optional ``target_member``."""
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
        target_member=target_member,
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
