"""Host-owned Room orchestration, routing, anti-loop guardrails, and Kaly callback loop.

Per D3-A & D10 (Design 01 §3–4):
- Kapy owns Rooms (``kapy_rooms``), Members (``kapy_room_members``), and
  authoritative chat messages (``kapy_room_messages``).
- Each Kapy Room owns 1 Kaly ``ResourceGroup``; each Agent Member owns 1 Kaly
  ``Thread`` bound to ``source_id = "room:<room_id>"``.
- Host performs ``@mention`` / target resolution, ``dispatch_policy``
  (``targeted | broadcast``), and anti-loop enforcement (``max_hops``,
  ``auto_wake_paused``) — keeping Kaly's core kernel completely free of
  Channel and multi-agent credit state.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from kaly_client import KalyHTTPClient

from kapy.storage import (
    ConflictError,
    KapyRepository,
    KapyRoom,
    KapyRoomMember,
    KapyRoomMessage,
    NotFoundError,
)

from .hub import RoomEventHub

logger = logging.getLogger("kapy.rooms.service")

_MENTION_RE = re.compile(r"@([A-Za-z0-9_.\-]+)")
ROOM_SOURCE_PREFIX = "room:"


def room_source_id(room_id: str) -> str:
    return f"{ROOM_SOURCE_PREFIX}{room_id}"


def parse_room_id_from_source(source_id: str | None) -> str | None:
    if not source_id or not source_id.startswith(ROOM_SOURCE_PREFIX):
        return None
    rid = source_id.removeprefix(ROOM_SOURCE_PREFIX).strip()
    return rid or None


def serialize_room_member(member: KapyRoomMember) -> dict[str, Any]:
    return {
        "room_id": member.room_id,
        "member_id": member.member_id,
        "member_kind": member.member_kind,
        "agent_id": member.agent_id,
        "thread_id": member.thread_id,
        "display_name": member.display_name,
        "auto_wake": member.auto_wake,
        "created_at": member.created_at.isoformat(),
    }


def serialize_room_message(msg: KapyRoomMessage) -> dict[str, Any]:
    return {
        "message_id": msg.message_id,
        "room_id": msg.room_id,
        "seq": msg.seq,
        "kaly_event_id": msg.kaly_event_id,
        "sender_kind": msg.sender_kind,
        "sender_id": msg.sender_id,
        "sender_name": msg.sender_name,
        "target_member_ids": list(msg.target_member_ids_json),
        "reply_to_message_id": msg.reply_to_message_id,
        "hop_count": msg.hop_count,
        "body_text": msg.body_text,
        "attachments": list(msg.attachments_json),
        "created_at": msg.created_at.isoformat(),
    }


def serialize_room(
    room: KapyRoom, *, members: Sequence[KapyRoomMember] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "room_id": room.room_id,
        "title": room.title,
        "resource_group_id": room.resource_group_id,
        "status": room.status,
        "dispatch_policy": room.dispatch_policy,
        "default_member_id": room.default_member_id,
        "max_hops": room.max_hops,
        "auto_wake_paused": room.auto_wake_paused,
        "last_seq": room.last_seq,
        "created_at": room.created_at.isoformat(),
        "updated_at": room.updated_at.isoformat(),
    }
    if members is not None:
        payload["members"] = [serialize_room_member(m) for m in members]
    return payload


def _resolve_target_agent_members(
    *,
    room: KapyRoom,
    members: Sequence[KapyRoomMember],
    body_text: str,
    explicit_targets: Sequence[str],
    exclude_member_id: str | None = None,
    is_agent_origin: bool = False,
) -> list[KapyRoomMember]:
    """Host-side routing policy resolving which agent Threads receive an inbound message."""
    agents = [
        m
        for m in members
        if m.member_kind == "agent" and m.thread_id and m.member_id != exclude_member_id
    ]
    if not agents:
        return []

    by_id = {m.member_id: m for m in agents}
    by_name = {m.display_name.lower(): m for m in agents}

    # 1. Explicit target_member_ids (from UI composer)
    if explicit_targets:
        picked = [by_id[mid] for mid in explicit_targets if mid in by_id]
        if picked:
            return picked

    # 2. @mentions in body text (match member_id or display_name)
    mentioned: list[KapyRoomMember] = []
    seen: set[str] = set()
    for token in _MENTION_RE.findall(body_text or ""):
        cand = by_id.get(token) or by_name.get(token.lower())
        if cand is not None and cand.member_id not in seen:
            if not is_agent_origin or cand.auto_wake:
                mentioned.append(cand)
                seen.add(cand.member_id)
    if mentioned:
        return mentioned

    # 3. Broadcast policy -> all eligible agents
    if room.dispatch_policy == "broadcast":
        return [m for m in agents if not is_agent_origin or m.auto_wake]

    # 4. Targeted policy: for human messages, fall back to default_member_id or sole agent.
    # For agent-to-agent follow-ups under targeted policy, require explicit @mention!
    if is_agent_origin:
        return []
    if room.default_member_id and room.default_member_id in by_id:
        return [by_id[room.default_member_id]]
    if len(agents) == 1:
        return [agents[0]]
    return [m for m in agents if m.auto_wake][:1]


class RoomService:
    """Coordinates Kapy's local Room database, SSE hub, and external Kaly HTTP API."""

    def __init__(
        self,
        *,
        repo: KapyRepository,
        kaly: KalyHTTPClient,
        hub: RoomEventHub,
    ) -> None:
        self._repo = repo
        self._kaly = kaly
        self._hub = hub

    async def create_room(
        self,
        *,
        title: str = "Untitled Room",
        dispatch_policy: str = "targeted",
        max_hops: int = 4,
        agent_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        rg = await self._kaly.create_resource_group(
            namespace="default", metadata={"app": "kapy", "title": title}
        )
        rg_id = str(rg["resource_group_id"])
        room = await self._repo.create_room(
            resource_group_id=rg_id,
            title=title,
            dispatch_policy=dispatch_policy,
            max_hops=max_hops,
        )
        await self._repo.upsert_room_member(
            room_id=room.room_id,
            member_id="user:owner",
            member_kind="user",
            display_name="You",
            auto_wake=False,
        )
        for aid in agent_ids:
            await self.add_agent_member(room.room_id, agent_id=aid)

        members = await self._repo.list_room_members(room.room_id)
        return serialize_room(room, members=members)

    async def get_room_detail(self, room_id: str) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        members = await self._repo.list_room_members(room_id)
        return serialize_room(room, members=members)

    async def add_agent_member(
        self,
        room_id: str,
        *,
        agent_id: str,
        display_name: str | None = None,
        auto_wake: bool = True,
        machine_mounts: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        if room.status != "active":
            raise ConflictError(f"Room '{room_id}' is archived")

        agent = await self._repo.get_agent(agent_id)
        if agent is None:
            raise NotFoundError(f"Agent '{agent_id}' not found")
        if agent.status != "active":
            raise ConflictError(f"Agent '{agent_id}' is archived")

        label = (display_name or agent.name).strip() or agent.name
        thread = await self._kaly.create_thread(
            resource_group_id=room.resource_group_id,
            profile_id=agent.id,
            sources=[
                {
                    "source_id": room_source_id(room.room_id),
                    "display_name": room.title,
                    "writable": True,
                }
            ],
            machine_mounts=machine_mounts,
            metadata={"room_id": room.room_id, "agent_id": agent.id},
        )
        thread_id = str(thread["thread_id"])
        member_id = f"agent:{agent.id}:{thread_id[-6:]}"
        member = await self._repo.upsert_room_member(
            room_id=room.room_id,
            member_id=member_id,
            member_kind="agent",
            agent_id=agent.id,
            thread_id=thread_id,
            display_name=label,
            auto_wake=auto_wake,
        )
        if room.default_member_id is None:
            await self._repo.update_room(room.room_id, default_member_id=member.member_id)
        data = serialize_room_member(member)
        self._hub.publish(room.room_id, event="member_joined", data=data)
        return data

    async def remove_member(self, room_id: str, member_id: str) -> dict[str, Any]:
        member = await self._repo.get_room_member(room_id, member_id)
        if member is None:
            raise NotFoundError(f"Member '{member_id}' not found in room '{room_id}'")
        if member.thread_id:
            try:
                await self._kaly.archive_thread(member.thread_id)
            except Exception:
                logger.warning(
                    "Best-effort archive_thread(%s) failed while removing member",
                    member.thread_id,
                    exc_info=True,
                )
        await self._repo.remove_room_member(room_id, member_id)
        payload = {"room_id": room_id, "member_id": member_id, "removed": True}
        self._hub.publish(room_id, event="member_left", data=payload)
        return payload

    async def post_user_message(
        self,
        room_id: str,
        *,
        body_text: str,
        target_member_ids: Sequence[str] = (),
        reply_to_message_id: str | None = None,
        priority: str = "normal",
        attachments: Sequence[Mapping[str, Any]] = (),
        sender_id: str = "user:owner",
        sender_name: str = "You",
    ) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        if room.status != "active":
            raise ConflictError(f"Room '{room_id}' is archived")

        members = await self._repo.list_room_members(room_id)
        targets = _resolve_target_agent_members(
            room=room,
            members=members,
            body_text=body_text,
            explicit_targets=target_member_ids,
            exclude_member_id=sender_id,
            is_agent_origin=False,
        )
        msg, _ = await self._repo.create_room_message(
            room_id=room_id,
            sender_kind="user",
            sender_id=sender_id,
            sender_name=sender_name,
            body_text=body_text,
            target_member_ids=[t.member_id for t in targets],
            reply_to_message_id=reply_to_message_id,
            hop_count=0,
            attachments=attachments,
        )
        serialized = serialize_room_message(msg)
        self._hub.publish(
            room_id, event="room_message", data=serialized, event_id=str(msg.seq)
        )

        dispatched_threads: list[str] = []
        for target in targets:
            if not target.thread_id:
                continue
            await self._kaly.enqueue_thread_inbox(
                target.thread_id,
                source_id=room_source_id(room_id),
                text=body_text,
                priority=priority,
                sender=sender_name,
                attachments=attachments,
                idempotency_key=f"room:{room_id}:msg:{msg.message_id}:th:{target.thread_id}",
                external_message_id=msg.message_id,
                metadata={"room_id": room_id, "hop_count": 0},
            )
            dispatched_threads.append(target.thread_id)

        return {**serialized, "dispatched_thread_ids": dispatched_threads}

    async def withdraw_message(self, room_id: str, message_id: str) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        members = await self._repo.list_room_members(room_id)
        withdrawn_total = 0
        for member in members:
            if member.thread_id:
                res = await self._kaly.withdraw_thread_input(
                    member.thread_id, external_message_id=message_id
                )
                withdrawn_total += int(res.get("withdrawn_count") or 0)
        return {
            "room_id": room_id,
            "message_id": message_id,
            "withdrawn_count": withdrawn_total,
        }

    async def handle_kaly_callback(
        self,
        *,
        event_id: str,
        event_type: str,
        thread_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Process signed ``OutboundCallbackWorker`` delivery idempotently."""
        if event_type == "reply_committed":
            source_id = str(payload.get("source_id") or "")
            room_id = parse_room_id_from_source(source_id)
            if room_id is None:
                return {"accepted": True, "ignored": "non_room_source"}
            room = await self._repo.get_room(room_id)
            if room is None:
                return {"accepted": True, "ignored": "room_not_found"}

            member = await self._repo.find_member_by_thread(room_id, thread_id)
            sender_id = member.member_id if member is not None else f"thread:{thread_id}"
            sender_name = member.display_name if member is not None else thread_id
            latest = await self._repo.get_latest_room_message(room_id)
            next_hop = (latest.hop_count + 1) if (latest and latest.sender_kind == "agent") else 1

            body_text = str(payload.get("text") or "")
            raw_atts = payload.get("attachments")
            attachments = (
                [dict(a) for a in raw_atts if isinstance(a, Mapping)]
                if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
                else []
            )
            msg, created = await self._repo.create_room_message(
                room_id=room_id,
                sender_kind="agent",
                sender_id=sender_id,
                sender_name=sender_name,
                body_text=body_text,
                hop_count=next_hop,
                attachments=attachments,
                kaly_event_id=event_id,
            )
            if not created:
                return {
                    "accepted": True,
                    "duplicate": True,
                    "message_id": msg.message_id,
                }

            serialized = serialize_room_message(msg)
            self._hub.publish(
                room_id, event="room_message", data=serialized, event_id=str(msg.seq)
            )

            # Host-owned anti-loop follow-up routing (max_hops + auto_wake_paused)
            followups: list[str] = []
            if (
                room.status == "active"
                and not room.auto_wake_paused
                and msg.hop_count < room.max_hops
            ):
                members = await self._repo.list_room_members(room_id)
                targets = _resolve_target_agent_members(
                    room=room,
                    members=members,
                    body_text=body_text,
                    explicit_targets=(),
                    exclude_member_id=sender_id,
                    is_agent_origin=True,
                )
                for target in targets:
                    if not target.thread_id:
                        continue
                    await self._kaly.enqueue_thread_inbox(
                        target.thread_id,
                        source_id=room_source_id(room_id),
                        text=body_text,
                        priority="normal",
                        sender=sender_name,
                        attachments=attachments,
                        idempotency_key=f"room:{room_id}:msg:{msg.message_id}:th:{target.thread_id}",
                        external_message_id=msg.message_id,
                        metadata={"room_id": room_id, "hop_count": msg.hop_count},
                    )
                    followups.append(target.thread_id)

            return {
                "accepted": True,
                "duplicate": False,
                "message_id": msg.message_id,
                "followup_thread_ids": followups,
            }

        # Non-reply lifecycle callbacks notify connected Room SSE observers if mapped.
        rooms = await self._repo.list_rooms()
        for room in rooms:
            member = await self._repo.find_member_by_thread(room.room_id, thread_id)
            if member is not None:
                self._hub.publish(
                    room.room_id,
                    event="thread_status",
                    data={
                        "room_id": room.room_id,
                        "thread_id": thread_id,
                        "member_id": member.member_id,
                        "event_type": event_type,
                        "payload": dict(payload),
                    },
                )
                break
        return {"accepted": True, "event_type": event_type}

    async def archive_room(self, room_id: str, *, reason: str | None = None) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        await self._kaly.retire_resource_group(room.resource_group_id, reason=reason)
        updated = await self._repo.update_room(room_id, status="archived")
        members = await self._repo.list_room_members(room_id)
        data = serialize_room(updated, members=members)
        self._hub.publish(room_id, event="room_archived", data=data)
        return data

    async def delete_room(self, room_id: str, *, reason: str | None = None) -> dict[str, Any]:
        room = await self._repo.get_room(room_id)
        if room is None:
            raise NotFoundError(f"Room '{room_id}' not found")
        await self._kaly.create_tombstone(
            scope_type="resource_group",
            scope_id=room.resource_group_id,
            reason=reason or "room_deleted",
        )
        await self._repo.delete_room(room_id)
        return {"room_id": room_id, "deleted": True}
