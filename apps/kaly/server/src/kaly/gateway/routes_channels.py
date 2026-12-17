"""HTTP API v3 routes for homogeneous ``Channel`` management, membership, and delivery.

Endpoints (Design 05 §1.4):
- ``POST /v3/channels``
- ``GET /v3/channels/{channel_id}``
- ``PATCH /v3/channels/{channel_id}``
- ``POST /v3/channels/{channel_id}/members``
- ``PATCH /v3/channels/{channel_id}/members``
- ``DELETE /v3/channels/{channel_id}/members``
- ``POST /v3/channels/{channel_id}/deliver``
- ``GET /v3/channels/{channel_id}/messages``
- ``POST /v3/channels/{channel_id}/archive``
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.egress.router import DeliverInput, serialize_channel_message
from kaly.storage import repositories
from kaly.storage.errors import ConflictError, NotFoundError
from kaly.storage.models import (
    VALID_MESSAGE_KINDS,
    Channel,
    ChannelMember,
    Machine,
    MessageKind,
    Thread,
    ThreadMachine,
)

from .auth import require_gateway_auth
from .deps import (
    DbSessionDep,
    GatewayDepsDep,
    best_effort_retire_machines,
    publish_cancel_nudges,
    publish_keep_awake_cancel,
    publish_subscription_control,
)
from .errors import GatewayHTTPError
from .schemas import (
    ArchiveChannelRequest,
    ChannelMemberInput,
    CreateChannelRequest,
    DeleteChannelMemberRequest,
    DeliverMessageRequest,
    PatchChannelRequest,
)

router = APIRouter(
    prefix="/v3",
    tags=["channels"],
    dependencies=[Depends(require_gateway_auth)],
)


def serialize_channel_member(member: ChannelMember) -> dict[str, Any]:
    """Serialize a ``ChannelMember`` ORM row."""
    return {
        "channel_id": member.channel_id,
        "actor_kind": member.actor_kind,
        "actor_id": member.actor_id,
        "role": member.role,
        "created_at": member.created_at.isoformat(),
        "updated_at": member.updated_at.isoformat(),
    }


def serialize_channel(
    channel: Channel,
    members: Sequence[ChannelMember] = (),
) -> dict[str, Any]:
    """Serialize a ``Channel`` with explicit ``members`` and bookmark keys."""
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


async def retire_exclusive_machines_for_threads(
    session: AsyncSession,
    *,
    owner_rg_id: str,
    archived_thread_ids: Sequence[str],
) -> list[Machine]:
    """Retire active Machines owned by ``owner_rg_id`` mounted ONLY on ``archived_thread_ids``.

    Precondition: callers MUST already have transitioned all
    ``archived_thread_ids`` to ``status="archived"`` and flushed those changes
    within ``session`` (e.g. via ``repositories.archive_channel`` or
    ``repositories.archive_thread``) BEFORE calling this helper. That ensures
    the ``Thread.status != "archived"`` subquery excludes the just-archived
    Threads while their ``kaly_thread_machines`` mounts remain queryable.
    Cross-group borrowed Machines (``resource_group_id != owner_rg_id``) are
    never retired (LD-7 / LD-12).
    """
    if not archived_thread_ids:
        return []
    mounted_on_archived = list(
        (
            await session.execute(
                select(col(ThreadMachine.machine_id))
                .where(col(ThreadMachine.thread_id).in_(list(archived_thread_ids)))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not mounted_on_archived:
        return []

    mounted_on_active = set(
        (
            await session.execute(
                select(col(ThreadMachine.machine_id))
                .join(Thread, col(Thread.thread_id) == col(ThreadMachine.thread_id))
                .where(
                    col(ThreadMachine.machine_id).in_(mounted_on_archived),
                    col(Thread.status) != "archived",
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    exclusive_ids = [mid for mid in mounted_on_archived if mid not in mounted_on_active]
    if not exclusive_ids:
        return []

    # Select scalar machine_ids so Machine ORM rows are not cached before
    # repositories.retire_machine acquires FOR UPDATE locks.
    candidate_ids = list(
        (
            await session.execute(
                select(col(Machine.machine_id)).where(
                    col(Machine.machine_id).in_(exclusive_ids),
                    col(Machine.resource_group_id) == owner_rg_id,
                    col(Machine.status) == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    retired: list[Machine] = []
    for machine_id in candidate_ids:
        res = await repositories.retire_machine(session, machine_id)
        retired.append(res.machine)
    return retired


def _parse_message_kinds_query(raw_kinds: list[str] | None) -> list[MessageKind] | None:
    if raw_kinds is None:
        return None
    normalized: list[MessageKind] = []
    for item in raw_kinds:
        for part in item.split(","):
            token = part.strip()
            if not token:
                continue
            if token not in VALID_MESSAGE_KINDS:
                raise GatewayHTTPError(
                    422,
                    "validation_error",
                    f"Invalid message_kind '{token}'; expected one of "
                    f"{sorted(VALID_MESSAGE_KINDS)}",
                    details={"message_kind": token},
                )
            normalized.append(token)  # type: ignore[arg-type]
    return normalized


async def _upsert_channel_member_route(
    channel_id: str,
    body: ChannelMemberInput,
    session: AsyncSession,
) -> dict[str, Any]:
    member = await repositories.upsert_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=body.actor_kind or "external",
        actor_id=body.actor_id or "",
        role=body.role,
    )
    await session.commit()
    return serialize_channel_member(member)


@router.post("/channels", status_code=201)
async def create_channel(
    body: CreateChannelRequest,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Create a homogeneous scoped ``Channel`` inside an active ``ResourceGroup``."""
    initial_members = [(m.actor_kind or "external", m.actor_id or "", m.role) for m in body.members]
    channel = await repositories.create_channel(
        session,
        resource_group_id=body.resource_group_id,
        channel_id=body.channel_id,
        dispatch_policy=body.dispatch_policy,
        default_responder=body.default_responder,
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
async def add_channel_member(
    channel_id: str,
    body: ChannelMemberInput,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Register or update an explicit member role on a ``Channel``."""
    return await _upsert_channel_member_route(channel_id, body, session)


@router.patch("/channels/{channel_id}/members")
async def patch_channel_member(
    channel_id: str,
    body: ChannelMemberInput,
    session: DbSessionDep,
) -> dict[str, Any]:
    """Update an existing member's role on a ``Channel`` (e.g. ``direct -> member``)."""
    return await _upsert_channel_member_route(channel_id, body, session)


@router.delete("/channels/{channel_id}/members")
async def delete_channel_member(
    channel_id: str,
    session: DbSessionDep,
    actor_kind: Annotated[str | None, Query()] = None,
    actor_id: Annotated[str | None, Query()] = None,
    member_id: Annotated[str | None, Query()] = None,
    body: Annotated[DeleteChannelMemberRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Remove a member row via either JSON body or query params (Kapy proxy compatible)."""
    ch_status = (
        await session.execute(
            select(col(Channel.status)).where(col(Channel.channel_id) == channel_id)
        )
    ).scalar_one_or_none()
    if ch_status is None:
        raise NotFoundError(
            f"Channel '{channel_id}' not found",
            details={"channel_id": channel_id},
        )
    if ch_status != "active":
        raise ConflictError(
            f"Channel '{channel_id}' is archived",
            code="channel_retired",
            details={"channel_id": channel_id},
        )

    resolved_kind = actor_kind or (body.actor_kind if body is not None else None)
    resolved_id = (
        actor_id
        or member_id
        or (body.actor_id if body is not None else None)
        or (body.member_id if body is not None else None)
    )
    if not resolved_id:
        raise GatewayHTTPError(
            422,
            "validation_error",
            "DELETE /v3/channels/{channel_id}/members requires actor_id (or member_id)",
        )

    if resolved_kind is None:
        # Look up matching actor_kind on this channel when caller supplied only member_id.
        matches = [
            m
            for m in await repositories.list_channel_members(session, channel_id)
            if m.actor_id == resolved_id
        ]
        if len(matches) == 1:
            resolved_kind = matches[0].actor_kind
        elif len(matches) > 1:
            raise GatewayHTTPError(
                422,
                "validation_error",
                "actor_kind is required when multiple actors share the same actor_id",
            )
        else:
            return {
                "removed": False,
                "channel_id": channel_id,
                "actor_kind": None,
                "actor_id": resolved_id,
            }

    removed = await repositories.remove_channel_member(
        session,
        channel_id=channel_id,
        actor_kind=resolved_kind,
        actor_id=resolved_id,
    )
    await session.commit()
    return {
        "removed": removed,
        "channel_id": channel_id,
        "actor_kind": resolved_kind,
        "actor_id": resolved_id,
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
        to_actor=body.resolved_to(),
        content=body.resolved_content(),
        message_kind=body.message_kind,
        origin=body.origin,
        when=body.when,
        idempotency_key=body.idempotency_key,
        input_id=body.input_id,
        causation_id=body.causation_id,
        correlation_id=body.correlation_id,
        target_message_id=body.target_message_id,
        metadata=body.metadata,
        mentions=body.mentions,
        target_thread_id=body.target_thread_id,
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
        "system_notices": [serialize_channel_message(n) for n in result.system_notices],
        "budget_hints": dict(result.budget_hints),
    }


@router.get("/channels/{channel_id}/messages")
async def list_channel_messages(
    channel_id: str,
    session: DbSessionDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    message_kinds: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    """Read committed Channel messages after ``after_seq`` with optional ``message_kinds``."""
    channel = await repositories.get_channel(session, channel_id)
    if channel is None:
        raise NotFoundError(
            f"Channel '{channel_id}' not found",
            details={"channel_id": channel_id},
        )
    parsed_kinds = _parse_message_kinds_query(message_kinds)
    messages = await repositories.list_channel_messages(
        session,
        channel_id,
        after_seq=after_seq,
        limit=limit,
        message_kinds=parsed_kinds,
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
    body: Annotated[ArchiveChannelRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Idempotently archive a ``Channel``, cascade-archive attached Threads, and notify streams."""
    res = await repositories.archive_channel(session, channel_id)
    retired_machines: list[Machine] = []
    if body is not None and body.retire_exclusive_machines:
        retired_machines = await retire_exclusive_machines_for_threads(
            session,
            owner_rg_id=res.channel.resource_group_id,
            archived_thread_ids=res.archived_thread_ids,
        )
    await session.commit()

    await publish_cancel_nudges(
        deps.redis, res.cancelled_thread_ids, mode="force", reason="channel_archived"
    )
    await publish_subscription_control(
        deps.redis,
        action="retired",
        reason="channel_archived",
        channel_ids=(channel_id,),
        thread_ids=res.archived_thread_ids,
    )
    await best_effort_retire_machines(deps.machine_dispatcher, retired_machines)
    if retired_machines:
        await publish_keep_awake_cancel(
            deps.redis, [m.machine_id for m in retired_machines]
        )

    return {
        "channel_id": res.channel.channel_id,
        "resource_group_id": res.channel.resource_group_id,
        "status": res.channel.status,
        "archived_at": (
            res.channel.archived_at.isoformat() if res.channel.archived_at is not None else None
        ),
        "archived_thread_ids": list(res.archived_thread_ids),
        "cancelled_thread_ids": list(res.cancelled_thread_ids),
        "retired_machine_ids": [m.machine_id for m in retired_machines],
    }


__all__ = [
    "retire_exclusive_machines_for_threads",
    "router",
    "serialize_channel",
    "serialize_channel_member",
]
