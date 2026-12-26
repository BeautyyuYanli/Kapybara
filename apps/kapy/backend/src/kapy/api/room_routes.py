"""Host-owned Rooms, Thread observation/control, Machine passthrough, and SSE routes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from kaly_client import KalyHTTPClient, KalySseClient

from kapy.rooms import (
    RoomEventHub,
    RoomService,
    serialize_room,
    serialize_room_message,
)
from kapy.storage import KapyRepository, NotFoundError

from .auth import require_web_auth
from .deps import (
    get_kaly_client,
    get_kaly_sse_client,
    get_repository,
    get_room_hub,
    get_room_service,
)
from .schemas import (
    RoomAddMemberRequest,
    RoomArchiveRequest,
    RoomCreateRequest,
    RoomPostMessageRequest,
    RoomUpdateRequest,
    ThreadArchiveRequest,
    ThreadCancelRequest,
    ThreadMountMachineRequest,
    ThreadSignalRequest,
)

logger = logging.getLogger("kapy.api.rooms")

router = APIRouter(
    prefix="/api",
    tags=["rooms-threads-machines"],
    dependencies=[Depends(require_web_auth)],
)


def _format_sse(
    event: str,
    data: Mapping[str, Any],
    *,
    event_id: str | int | None = None,
) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(dict(data), separators=(',', ':'), ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


# ---------------------------------------------------------------------------
# Rooms, Members & Authoritative Room Messages
# ---------------------------------------------------------------------------


@router.get("/rooms")
async def list_rooms(
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> dict[str, Any]:
    rooms = await repo.list_rooms()
    out: list[dict[str, Any]] = []
    for room in rooms:
        members = await repo.list_room_members(room.room_id)
        out.append(serialize_room(room, members=members))
    return {"rooms": out}


@router.post("/rooms", status_code=status.HTTP_201_CREATED)
async def create_room(
    body: RoomCreateRequest,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.create_room(
        title=body.title,
        dispatch_policy=body.dispatch_policy,
        max_hops=body.max_hops,
        agent_ids=body.agent_ids,
    )


@router.get("/rooms/{room_id}")
async def get_room(
    room_id: str,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.get_room_detail(room_id)


@router.patch("/rooms/{room_id}")
async def update_room(
    room_id: str,
    body: RoomUpdateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    updated = await repo.update_room(room_id, **patch)
    members = await repo.list_room_members(room_id)
    return serialize_room(updated, members=members)


@router.post("/rooms/{room_id}/archive")
async def archive_room(
    room_id: str,
    svc: Annotated[RoomService, Depends(get_room_service)],
    body: Annotated[RoomArchiveRequest | None, Body()] = None,
) -> dict[str, Any]:
    return await svc.archive_room(room_id, reason=body.reason if body else None)


@router.delete("/rooms/{room_id}")
async def delete_room(
    room_id: str,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.delete_room(room_id)


@router.post("/rooms/{room_id}/members", status_code=status.HTTP_201_CREATED)
async def add_room_member(
    room_id: str,
    body: RoomAddMemberRequest,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.add_agent_member(
        room_id,
        agent_id=body.agent_id,
        display_name=body.display_name,
        auto_wake=body.auto_wake,
        machine_mounts=body.machine_mounts,
    )


@router.delete("/rooms/{room_id}/members/{member_id}")
async def remove_room_member(
    room_id: str,
    member_id: str,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.remove_member(room_id, member_id)


@router.get("/rooms/{room_id}/messages")
async def list_room_messages(
    room_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    search: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    room = await repo.get_room(room_id)
    if room is None:
        raise NotFoundError(f"Room '{room_id}' not found")
    msgs = await repo.list_room_messages(room_id, after_seq=after_seq, limit=limit, search=search)
    return {
        "room_id": room_id,
        "messages": [serialize_room_message(m) for m in msgs],
        "last_seq": msgs[-1].seq if msgs else after_seq,
    }


@router.post("/rooms/{room_id}/messages", status_code=status.HTTP_201_CREATED)
async def post_room_message(
    room_id: str,
    body: RoomPostMessageRequest,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.post_user_message(
        room_id,
        body_text=body.body_text,
        target_member_ids=body.target_member_ids,
        reply_to_message_id=body.reply_to_message_id,
        priority=body.priority,
        attachments=body.attachments,
        sender_name=body.sender_name,
    )


@router.post("/rooms/{room_id}/messages/{message_id}/withdraw")
async def withdraw_room_message(
    room_id: str,
    message_id: str,
    svc: Annotated[RoomService, Depends(get_room_service)],
) -> dict[str, Any]:
    return await svc.withdraw_message(room_id, message_id)


@router.get("/rooms/{room_id}/stream")
async def stream_room(
    room_id: str,
    request: Request,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    hub: Annotated[RoomEventHub, Depends(get_room_hub)],
    kaly_sse: Annotated[KalySseClient, Depends(get_kaly_sse_client)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    include_deltas: Annotated[bool, Query()] = True,
) -> StreamingResponse:
    """SSE stream merging persisted ``room_message`` replay/live events and Thread deltas."""
    room = await repo.get_room(room_id)
    if room is None:
        raise NotFoundError(f"Room '{room_id}' not found")

    last_event_id = request.headers.get("last-event-id")
    cursor = after_seq
    if last_event_id and last_event_id.strip().isdigit():
        cursor = max(0, int(last_event_id.strip()))

    members = await repo.list_room_members(room_id)
    thread_ids = [m.thread_id for m in members if m.member_kind == "agent" and m.thread_id]

    async def _gen() -> AsyncGenerator[str]:
        out_q: asyncio.Queue[str] = asyncio.Queue(maxsize=512)
        tasks: list[asyncio.Task[None]] = []

        async def _hub_pump() -> None:
            async for ev in hub.subscribe(room_id):
                with contextlib.suppress(asyncio.QueueFull):
                    out_q.put_nowait(_format_sse(ev.event, ev.data, event_id=ev.event_id))

        async def _thread_delta_pump(tid: str) -> None:
            if not include_deltas:
                return
            try:
                async for sse_ev in kaly_sse.stream_thread(
                    tid, after_seq=0, include_deltas=True
                ):
                    if sse_ev.event == "delta":
                        with contextlib.suppress(asyncio.QueueFull):
                            out_q.put_nowait(_format_sse("delta", sse_ev.data))
                    elif sse_ev.event == "live_event":
                        ev_type = sse_ev.data.get("event_type")
                        if ev_type in ("tool_call", "tool_result", "assistant_step", "turn_ended"):
                            with contextlib.suppress(asyncio.QueueFull):
                                out_q.put_nowait(_format_sse("thread_event", sse_ev.data))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Kaly SSE delta relay ended for thread %s", tid, exc_info=True)

        tasks.append(asyncio.create_task(_hub_pump(), name=f"kapy-room-hub-{room_id}"))
        if include_deltas:
            for tid in thread_ids:
                tasks.append(
                    asyncio.create_task(
                        _thread_delta_pump(tid), name=f"kapy-room-kaly-sse-{tid}"
                    )
                )

        try:
            # Replay missed room messages first
            replay = await repo.list_room_messages(room_id, after_seq=cursor, limit=500)
            last_seq = cursor
            for msg in replay:
                last_seq = msg.seq
                yield _format_sse(
                    "room_message", serialize_room_message(msg), event_id=str(msg.seq)
                )
            yield _format_sse("replay_end", {"room_id": room_id, "last_seq": last_seq})

            while True:
                if await request.is_disconnected():
                    return
                try:
                    frame = await asyncio.wait_for(out_q.get(), timeout=15.0)
                    yield frame
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Thread Observation, SSE Passthrough & Controls
# ---------------------------------------------------------------------------


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.get_thread(thread_id)


@router.get("/threads/{thread_id}/events")
async def list_thread_events(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    event_types: Annotated[list[str] | None, Query()] = None,
    turn_id: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    return await kaly.list_thread_events(
        thread_id,
        after_seq=after_seq,
        limit=limit,
        event_types=event_types,
        turn_id=turn_id,
    )


@router.get("/threads/{thread_id}/stream")
async def stream_thread(
    thread_id: str,
    request: Request,
    kaly_sse: Annotated[KalySseClient, Depends(get_kaly_sse_client)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    include_deltas: Annotated[bool, Query()] = True,
) -> StreamingResponse:
    """Direct SSE passthrough of Kaly ``GET /v3/threads/{thread_id}/stream``."""
    last_event_id = request.headers.get("last-event-id")

    async def _gen() -> AsyncGenerator[str]:
        async for ev in kaly_sse.stream_thread(
            thread_id,
            after_seq=after_seq,
            include_deltas=include_deltas,
            last_event_id=last_event_id,
        ):
            if await request.is_disconnected():
                return
            yield _format_sse(ev.event, ev.data, event_id=ev.event_id)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/threads/{thread_id}/cancel")
async def cancel_thread(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    body: Annotated[ThreadCancelRequest | None, Body()] = None,
) -> dict[str, Any]:
    mode = body.mode if body else "cooperative"
    reason = body.reason if body else None
    return await kaly.cancel_thread(thread_id, mode=mode, reason=reason)


@router.post("/threads/{thread_id}/compact")
async def compact_thread(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    body: Annotated[ThreadSignalRequest | None, Body()] = None,
) -> dict[str, Any]:
    return await kaly.compact_thread(thread_id, reason=body.reason if body else None)


@router.post("/threads/{thread_id}/reset-context")
async def reset_thread_context(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    body: Annotated[ThreadSignalRequest | None, Body()] = None,
) -> dict[str, Any]:
    return await kaly.reset_thread_context(thread_id, reason=body.reason if body else None)


@router.post("/threads/{thread_id}/poll")
async def poll_thread(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.poll_thread(thread_id)


@router.post("/threads/{thread_id}/archive")
async def archive_thread(
    thread_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    body: Annotated[ThreadArchiveRequest | None, Body()] = None,
) -> dict[str, Any]:
    return await kaly.archive_thread(
        thread_id, retire_exclusive_machines=body.retire_exclusive_machines if body else False
    )


@router.post("/threads/{thread_id}/machines", status_code=status.HTTP_201_CREATED)
async def mount_thread_machine(
    thread_id: str,
    body: ThreadMountMachineRequest,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.mount_machine(
        thread_id,
        machine_id=body.machine_id,
        alias=body.alias,
        is_default=body.is_default,
        permissions=body.permissions,
    )


@router.delete("/threads/{thread_id}/machines/{machine_id}")
async def unmount_thread_machine(
    thread_id: str,
    machine_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.unmount_machine(thread_id, machine_id)


# ---------------------------------------------------------------------------
# Direct Machine & Snapshot Passthrough
# ---------------------------------------------------------------------------


@router.get("/rooms/{room_id}/machines")
async def list_room_machines(
    room_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    room = await repo.get_room(room_id)
    if room is None:
        raise NotFoundError(f"Room '{room_id}' not found")
    return await kaly.list_resource_group_machines(room.resource_group_id)


@router.post("/rooms/{room_id}/machines", status_code=status.HTTP_201_CREATED)
async def create_room_machine(
    room_id: str,
    payload: dict[str, Any],
    repo: Annotated[KapyRepository, Depends(get_repository)],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    room = await repo.get_room(room_id)
    if room is None:
        raise NotFoundError(f"Room '{room_id}' not found")
    # If caller passed a Kapy machine_profile_id, expand into Tier-1 OpenSOL options.
    body = dict(payload)
    profile_id = body.pop("machine_profile_id", None)
    if isinstance(profile_id, str) and profile_id.strip():
        profile = await repo.get_machine_profile(profile_id.strip())
        if profile is None:
            raise NotFoundError(f"Machine profile '{profile_id}' not found")
        body.setdefault("backend_type", profile.backend)
        body.setdefault("ownership_mode", profile.ownership_mode)
        opts = dict(body.get("options") or {})
        opts["profile"] = {
            "profile_id": profile.id,
            "backend": profile.backend,
            "ownership_mode": profile.ownership_mode,
            "opensol_config": dict(profile.opensol_config_json),
            "default_sandbox_spec": dict(profile.default_sandbox_spec_json),
            "opensol_connection_config": profile.opensol_connection_config_json,
            "opensol_process_manager_config": profile.opensol_process_manager_config_json,
            "idle_stop_ttl_seconds": profile.idle_stop_ttl_seconds,
            "max_keep_awake_seconds": profile.max_keep_awake_seconds,
        }
        body["options"] = opts
    return await kaly.create_machine(room.resource_group_id, body)


@router.get("/machines/{machine_id}")
async def get_machine(
    machine_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.get_machine(machine_id)


@router.post("/machines/{machine_id}/exec")
async def exec_machine(
    machine_id: str,
    payload: dict[str, Any],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.exec_machine(machine_id, payload)


@router.post("/machines/{machine_id}/keep-awake")
async def keep_awake_machine(
    machine_id: str,
    payload: dict[str, Any],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.keep_awake_machine(
        machine_id, duration_seconds=int(payload.get("duration_seconds", 0))
    )


@router.post("/machines/{machine_id}/fork", status_code=status.HTTP_201_CREATED)
async def fork_machine(
    machine_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    return await kaly.fork_machine(machine_id, payload)


@router.post("/machines/{machine_id}/snapshots", status_code=status.HTTP_201_CREATED)
async def create_machine_snapshot(
    machine_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    return await kaly.create_snapshot(machine_id, payload)


@router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.delete_snapshot(snapshot_id)


@router.post("/machines/{machine_id}/files/read")
async def read_machine_file(
    machine_id: str,
    payload: dict[str, Any],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.read_machine_file(
        machine_id,
        path=str(payload["path"]),
        offset=payload.get("offset"),
        limit=payload.get("limit"),
    )


@router.post("/machines/{machine_id}/files/write")
async def write_machine_file(
    machine_id: str,
    payload: dict[str, Any],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.write_machine_file(
        machine_id,
        path=str(payload["path"]),
        content=str(payload.get("content", "")),
        create_dirs=bool(payload.get("create_dirs", True)),
    )


@router.post("/machines/{machine_id}/files/upload")
async def upload_machine_file(
    machine_id: str,
    request: Request,
    path: Annotated[str, Query(min_length=1)],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    raw = await request.body()
    content_type = request.headers.get("content-type", "application/octet-stream")
    return await kaly.upload_machine_file(
        machine_id, path=path, content=raw, content_type=content_type
    )


@router.post("/machines/{machine_id}/files/download")
async def download_machine_file(
    machine_id: str,
    payload: dict[str, Any],
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Response:
    dl = await kaly.download_machine_file(machine_id, path=str(payload["path"]))
    headers: dict[str, str] = {}
    if dl.content_disposition:
        headers["Content-Disposition"] = dl.content_disposition
    return Response(content=dl.content, media_type=dl.content_type, headers=headers)


@router.post("/machines/{machine_id}/retire")
async def retire_machine(
    machine_id: str,
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    reason = str(payload["reason"]) if payload and payload.get("reason") else None
    return await kaly.retire_machine(machine_id, reason=reason)
