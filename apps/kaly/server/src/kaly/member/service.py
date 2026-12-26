"""Unified Channel Member domain service and pure Channel-plane delta publisher.

Shared by both external Member Plane endpoints (``/v3/member/*``,
``WS /v3/member/stream``) and internal Kaly ``Thread`` runtime components
(``ChannelSwitchboardSink`` in ``kaly.channel_switchboard``, behind
``SwitchboardEgressGate``):

- ``publish_channel_delta`` publishes strictly to ``channel_stream_key(cid)``
  with a Turn- and Thread-free ``ephemeral_delta`` envelope (zero
  ``thread_events_key`` imports or dual-schema mirroring).
- ``ChannelMemberService`` enforces namespace tombstone checks, same-namespace
  isolation, and live ``kaly_channel_members`` read/write guards on every
  operation while exposing strictly Member-pure projections (omitting
  ``resource_group_id`` and ``namespace``).
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.egress.router import (
    ActorRef,
    DeliverInput,
    DeliveryResult,
    MessageContent,
    MessageRouter,
)
from kaly.storage import repositories
from kaly.storage.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from kaly.storage.models import (
    VALID_MEMBER_CALLBACK_MODES,
    WRITABLE_CHANNEL_ROLES,
    Channel,
    ChannelMember,
    ChannelMessage,
    MemberCallback,
    MemberCallbackMode,
    SwitchboardPriority,
)
from kaly.storage.redis import RedisClient, channel_stream_key

from .principal import MemberPrincipal

logger = logging.getLogger(__name__)

MemberDeltaKind = Literal["text_delta", "reset", "abort"]
VALID_MEMBER_DELTA_KINDS: frozenset[str] = frozenset({"text_delta", "reset", "abort"})


@dataclass(frozen=True)
class JoinedChannelView:
    """Member-pure projection of a Channel joined by a ``MemberPrincipal``."""

    channel_id: str
    status: str
    dispatch_policy: str
    default_responder: str | None
    role: str
    auto_wake: bool
    last_consumed_seq: int
    last_seq: int
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the canonical Member Plane JSON object (no RG/namespace fields)."""
        return {
            "channel_id": self.channel_id,
            "status": self.status,
            "dispatch_policy": self.dispatch_policy,
            "default_responder": self.default_responder,
            "role": self.role,
            "auto_wake": self.auto_wake,
            "last_consumed_seq": self.last_consumed_seq,
            "last_seq": self.last_seq,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "archived_at": self.archived_at.isoformat() if self.archived_at else None,
        }


def serialize_member_channel(channel: Channel, member: ChannelMember) -> dict[str, Any]:
    """Serialize a joined ``Channel`` + ``ChannelMember`` into a Member-pure dict."""
    return JoinedChannelView(
        channel_id=channel.channel_id,
        status=channel.status,
        dispatch_policy=channel.dispatch_policy,
        default_responder=channel.default_responder,
        role=member.role,
        auto_wake=member.auto_wake,
        last_consumed_seq=member.last_consumed_seq,
        last_seq=channel.last_seq,
        created_at=channel.created_at,
        updated_at=channel.updated_at,
        archived_at=channel.archived_at,
    ).to_dict()


def serialize_channel_member_summary(member: ChannelMember) -> dict[str, Any]:
    """Serialize a ``ChannelMember`` row for Member Plane roster responses."""
    return {
        "actor_kind": member.actor_kind,
        "actor_id": member.actor_id,
        "role": member.role,
        "auto_wake": member.auto_wake,
        "last_consumed_seq": member.last_consumed_seq,
    }


def serialize_member_callback(callback: MemberCallback) -> dict[str, Any]:
    """Serialize a ``MemberCallback`` row for Member Plane HTTP responses."""
    return {
        "actor_kind": callback.actor_kind,
        "actor_id": callback.actor_id,
        "target_url": callback.target_url,
        "mode": callback.mode,
        "channel_ids": list(callback.channel_ids) if callback.channel_ids is not None else None,
        "created_at": callback.created_at.isoformat(),
        "updated_at": callback.updated_at.isoformat(),
    }


def validate_callback_url(
    target_url: str,
    *,
    allowed_hosts: Sequence[str] | None = None,
) -> str:
    """Validate an outbound webhook callback URL against scheme, link-local, and allowlist rules.

    Raises:
        BadRequestError: With ``code="invalid_callback_url"`` on unsupported schemes,
            missing host, link-local / unspecified IP literals (e.g. ``169.254.0.0/16``
            or ``fe80::/10``), or disallowed host when ``allowed_hosts`` is configured.
    """
    cleaned = target_url.strip()
    if not cleaned:
        raise BadRequestError(
            "Callback target_url must be non-empty",
            code="invalid_callback_url",
        )
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
        httpx.URL(cleaned)
    except (ValueError, httpx.InvalidURL) as exc:
        raise BadRequestError(
            f"Malformed callback URL '{cleaned}': {exc}",
            code="invalid_callback_url",
            details={"target_url": cleaned},
        ) from exc
    if parsed.scheme not in ("http", "https"):
        raise BadRequestError(
            f"Unsupported callback URL scheme '{parsed.scheme}'; expected http or https",
            code="invalid_callback_url",
            details={"target_url": cleaned},
        )
    hostname = parsed.hostname
    if not hostname:
        raise BadRequestError(
            "Callback target_url must include a valid host",
            code="invalid_callback_url",
            details={"target_url": cleaned},
        )

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None and (ip.is_link_local or ip.is_unspecified):
        raise BadRequestError(
            f"Callback host '{hostname}' is not permitted",
            code="invalid_callback_url",
            details={"host": hostname},
        )

    if allowed_hosts is not None:
        normalized_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
        host_lower = hostname.lower()
        netloc_lower = parsed.netloc.lower()
        if host_lower not in normalized_allowed and netloc_lower not in normalized_allowed:
            raise BadRequestError(
                f"Callback host '{hostname}' is not in the configured allowed hosts",
                code="invalid_callback_url",
                details={"host": hostname},
            )

    return cleaned


async def publish_channel_delta(
    redis: RedisClient | None,
    *,
    channel_id: str,
    from_actor: ActorRef,
    stream_id: str,
    kind: MemberDeltaKind,
    text: str | None = None,
    reason: str | None = None,
    part_index: int = 0,
) -> bool:
    """Publish a Member-pure ``ephemeral_delta`` frame strictly to ``channel_stream_key(cid)``.

    Performs zero PostgreSQL writes and never touches ``thread_events_key``.
    Returns ``True`` when published to Redis, ``False`` if Redis is unavailable
    or publishing fails (logged best-effort).
    """
    if kind not in VALID_MEMBER_DELTA_KINDS:
        raise BadRequestError(
            f"Invalid ephemeral delta kind '{kind}'",
            code="invalid_delta_kind",
            details={"kind": kind},
        )
    if not stream_id or not stream_id.strip():
        raise BadRequestError("stream_id must be non-empty", code="invalid_stream_id")
    if part_index < 0:
        raise BadRequestError("part_index must be >= 0", code="invalid_part_index")
    if redis is None:
        return False

    from_obj: dict[str, Any] = {"kind": from_actor.kind, "id": from_actor.id}
    if from_actor.display_name is not None:
        from_obj["display_name"] = from_actor.display_name

    delta_obj: dict[str, Any] = {"kind": kind}
    if text is not None:
        delta_obj["text"] = text
    if reason is not None:
        delta_obj["reason"] = reason

    frame = {
        "type": "ephemeral_delta",
        "channel_id": channel_id,
        "from": from_obj,
        "stream_id": stream_id,
        "part_index": part_index,
        "delta": delta_obj,
    }
    try:
        await redis.publish_json(channel_stream_key(channel_id), frame)
        return True
    except Exception:
        logger.warning(
            "Failed to publish ephemeral channel delta for stream %s on channel %s",
            stream_id,
            channel_id,
            exc_info=True,
        )
        return False


class ChannelMemberService:
    """Unified Member-perspective domain service backed by PostgreSQL, Redis, and ``MessageRouter``.

    All methods operate flush-only inside the caller's ``AsyncSession`` (never
    calling ``session.commit()``), leaving transaction commit and post-commit
    Redis publication to the calling boundary (Gateway route or
    ``ChannelSwitchboardSink`` behind ``SwitchboardEgressGate``).
    """

    def __init__(
        self,
        *,
        router: MessageRouter,
        redis: RedisClient | None = None,
        callback_allowed_hosts: Sequence[str] | None = None,
    ) -> None:
        self._router = router
        self._redis = redis if redis is not None else router.redis
        self._callback_allowed_hosts = (
            tuple(callback_allowed_hosts) if callback_allowed_hosts is not None else None
        )

    @property
    def router(self) -> MessageRouter:
        """Underlying three-stage ``MessageRouter``."""
        return self._router

    @property
    def redis(self) -> RedisClient | None:
        """Optional ``RedisClient`` used for ephemeral delta publication."""
        return self._redis

    async def _require_joined_member(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
        *,
        require_writable: bool = False,
        require_active: bool = False,
    ) -> tuple[Channel, ChannelMember]:
        """Verify namespace tombstone, same-namespace ownership, and live membership."""
        await repositories.assert_not_tombstoned(session, namespace=principal.namespace)
        channel = await repositories.get_channel(session, channel_id)
        if channel is None:
            raise NotFoundError(
                f"Channel '{channel_id}' not found",
                details={"channel_id": channel_id},
            )
        if channel.namespace != principal.namespace:
            raise ForbiddenError(
                f"Channel '{channel_id}' does not belong to namespace '{principal.namespace}'",
                code="cross_namespace_forbidden",
                details={"channel_id": channel_id},
            )
        await repositories.assert_not_tombstoned(
            session,
            namespace=channel.namespace,
            resource_group_id=channel.resource_group_id,
        )
        member = await session.get(
            ChannelMember, (channel_id, principal.actor_kind, principal.actor_id)
        )
        if member is None:
            raise ForbiddenError(
                f"Member '{principal.compact()}' is not a member of Channel '{channel_id}'",
                code="channel_access_forbidden",
                details={"channel_id": channel_id},
            )
        if require_writable and member.role not in WRITABLE_CHANNEL_ROLES:
            raise ForbiddenError(
                f"Member '{principal.compact()}' does not have write access to "
                f"Channel '{channel_id}'",
                code="channel_write_forbidden",
                details={"channel_id": channel_id, "role": member.role},
            )
        if require_active and channel.status != "active":
            raise ConflictError(
                f"Channel '{channel_id}' is '{channel.status}'",
                code="channel_retired",
                details={"channel_id": channel_id, "status": channel.status},
            )
        return channel, member

    async def list_joined_channels(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
    ) -> list[JoinedChannelView]:
        """List all Channels joined by ``principal`` inside ``principal.namespace``."""
        await repositories.assert_not_tombstoned(session, namespace=principal.namespace)
        rows = (
            await session.execute(
                select(Channel, ChannelMember)
                .join(ChannelMember, col(ChannelMember.channel_id) == col(Channel.channel_id))
                .where(
                    col(ChannelMember.actor_kind) == principal.actor_kind,
                    col(ChannelMember.actor_id) == principal.actor_id,
                    col(Channel.namespace) == principal.namespace,
                )
                .order_by(col(ChannelMember.created_at).asc(), col(Channel.channel_id).asc())
            )
        ).all()
        return [
            JoinedChannelView(
                channel_id=channel.channel_id,
                status=channel.status,
                dispatch_policy=channel.dispatch_policy,
                default_responder=channel.default_responder,
                role=member.role,
                auto_wake=member.auto_wake,
                last_consumed_seq=member.last_consumed_seq,
                last_seq=channel.last_seq,
                created_at=channel.created_at,
                updated_at=channel.updated_at,
                archived_at=channel.archived_at,
            )
            for channel, member in rows
        ]

    async def get_joined_channel(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
    ) -> tuple[Channel, ChannelMember]:
        """Load one joined ``Channel`` and ``principal``'s ``ChannelMember`` row."""
        return await self._require_joined_member(session, principal, channel_id)

    async def get_joined_channel_with_members(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
    ) -> tuple[Channel, ChannelMember, list[ChannelMember]]:
        """Load a joined ``Channel``, ``principal``'s membership, and full roster in one check."""
        channel, member = await self._require_joined_member(session, principal, channel_id)
        roster = await repositories.list_channel_members(session, channel_id)
        return channel, member, roster

    async def list_channel_members(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
    ) -> list[ChannelMember]:
        """List the member roster of a Channel joined by ``principal``."""
        await self._require_joined_member(session, principal, channel_id)
        return await repositories.list_channel_members(session, channel_id)

    async def read_messages(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
        *,
        after_seq: int = 0,
        limit: int = 50,
        unread_only: bool = False,
        woken_only: bool = False,
    ) -> list[ChannelMessage]:
        """Read-only message pagination on a joined Channel (never advances watermarks)."""
        _, member = await self._require_joined_member(session, principal, channel_id)
        effective_after_seq = (
            max(after_seq, member.last_consumed_seq) if unread_only else after_seq
        )
        return await repositories.list_channel_messages(
            session,
            channel_id,
            after_seq=effective_after_seq,
            limit=limit,
            woken_member=principal.compact() if woken_only else None,
        )

    async def search_messages(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        *,
        query: str,
        channel_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        woken_only: bool = False,
    ) -> list[ChannelMessage]:
        """Full-text search strictly scoped to Channels joined by ``principal``."""
        if channel_id is not None:
            await self._require_joined_member(session, principal, channel_id)
            scope_channel_ids = [channel_id]
        else:
            joined = await self.list_joined_channels(session, principal)
            scope_channel_ids = [view.channel_id for view in joined]
            if not scope_channel_ids:
                return []
        return await repositories.search_channel_messages(
            session,
            query=query,
            channel_ids=scope_channel_ids,
            woken_member=principal.compact() if woken_only else None,
            limit=limit,
            offset=offset,
        )

    async def ack_messages(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        channel_id: str,
        *,
        last_consumed_seq: int,
        expected_thread_fencing: int | None = None,
        now: datetime | None = None,
    ) -> ChannelMember:
        """Monotonically advance ``principal``'s ``last_consumed_seq`` watermark."""
        await self._require_joined_member(session, principal, channel_id)
        updated = await repositories.advance_member_watermark(
            session,
            channel_id=channel_id,
            actor_kind=principal.actor_kind,
            actor_id=principal.actor_id,
            last_consumed_seq=last_consumed_seq,
            expected_token=expected_thread_fencing,
            now=now,
        )
        if updated is None:
            raise ForbiddenError(
                f"Member '{principal.compact()}' is not a member of Channel '{channel_id}'",
                code="channel_access_forbidden",
                details={"channel_id": channel_id},
            )
        return updated

    async def emit_stream_delta(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        *,
        channel_id: str,
        stream_id: str,
        kind: MemberDeltaKind,
        text: str | None = None,
        reason: str | None = None,
        part_index: int = 0,
    ) -> bool:
        """Verify active writable membership and emit a pure Channel ``ephemeral_delta``."""
        await self._require_joined_member(
            session,
            principal,
            channel_id,
            require_writable=True,
            require_active=True,
        )
        return await publish_channel_delta(
            self._redis,
            channel_id=channel_id,
            from_actor=principal.to_actor_ref(),
            stream_id=stream_id,
            kind=kind,
            text=text,
            reason=reason,
            part_index=part_index,
        )

    async def send_message(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        *,
        channel_id: str,
        content: MessageContent,
        to: Sequence[str] = (),
        reply_to: str | None = None,
        stream_id: str | None = None,
        priority_hint: SwitchboardPriority | None = None,
        display_name: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        min_hop_count: int = 0,
        expected_thread_fencing: tuple[str, int] | None = None,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Commit a Channel message authored by ``principal`` through ``MessageRouter``."""
        return await self._router.deliver(
            session,
            DeliverInput(
                channel_id=channel_id,
                from_actor=principal.to_actor_ref(display_name_override=display_name),
                content=content,
                to=to,
                reply_to=reply_to,
                stream_id=stream_id,
                priority_hint=priority_hint,
                idempotency_key=idempotency_key,
                metadata=metadata or {},
                min_hop_count=min_hop_count,
                expected_thread_fencing=expected_thread_fencing,
                expected_namespace=principal.namespace,
            ),
            now=now,
        )

    async def upsert_callback(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
        *,
        target_url: str,
        mode: MemberCallbackMode = "wake",
        channel_ids: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> MemberCallback:
        """Validate and upsert ``principal``'s HTTP webhook callback registration."""
        if principal.actor_kind == "thread":
            raise ForbiddenError(
                "Internal 'thread' actors cannot register HTTP member callbacks",
                code="thread_impersonation_forbidden",
            )
        await repositories.assert_not_tombstoned(session, namespace=principal.namespace)
        validated_url = validate_callback_url(
            target_url,
            allowed_hosts=self._callback_allowed_hosts,
        )
        if mode not in VALID_MEMBER_CALLBACK_MODES:
            allowed = sorted(VALID_MEMBER_CALLBACK_MODES)
            raise BadRequestError(
                f"Invalid callback mode '{mode}'; expected one of {allowed}",
                code="invalid_callback_mode",
            )
        return await repositories.upsert_member_callback(
            session,
            namespace=principal.namespace,
            actor_kind=principal.actor_kind,
            actor_id=principal.actor_id,
            target_url=validated_url,
            mode=mode,
            channel_ids=channel_ids,
            now=now,
        )

    async def get_callback(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
    ) -> MemberCallback | None:
        """Read ``principal``'s registered webhook callback, or ``None``."""
        await repositories.assert_not_tombstoned(session, namespace=principal.namespace)
        return await repositories.get_member_callback(
            session,
            namespace=principal.namespace,
            actor_kind=principal.actor_kind,
            actor_id=principal.actor_id,
        )

    async def delete_callback(
        self,
        session: AsyncSession,
        principal: MemberPrincipal,
    ) -> bool:
        """Delete ``principal``'s webhook callback registration; returns ``True`` if deleted."""
        await repositories.assert_not_tombstoned(session, namespace=principal.namespace)
        return await repositories.delete_member_callback(
            session,
            namespace=principal.namespace,
            actor_kind=principal.actor_kind,
            actor_id=principal.actor_id,
        )


__all__ = [
    "VALID_MEMBER_DELTA_KINDS",
    "ChannelMemberService",
    "JoinedChannelView",
    "MemberDeltaKind",
    "publish_channel_delta",
    "serialize_channel_member_summary",
    "serialize_member_callback",
    "serialize_member_channel",
    "validate_callback_url",
]
