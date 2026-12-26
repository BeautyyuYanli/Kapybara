"""Frontend Kaly API v3 proxy routes (``/api/*``) and ``WS /api/stream``.

Control Plane HTTP routes forward JSON and raw binary payloads directly to
``KalyHTTPClient`` (including ``/api/switchboard/*`` and Thread ``/inbox`` /
``/poll`` endpoints), while ``POST /api/channels/{channel_id}/deliver``
delegates through ``kaly_member.MemberClient`` (Control Plane on-behalf-of
headers) to Kaly's Member Plane ``POST /v3/member/channels/{channel_id}/messages``
(supporting ``priority_hint`` and ``stream_id``).

Local bookmark synchronization side effects:
- ``POST /api/channels`` strips and validates optional ``title`` (``<= 255``
  chars) before forwarding to Kaly, then upserts ``kapy_channel_bookmarks``.
- ``POST /api/tombstones`` deletes local bookmarks for ``scope_id`` only when
  ``scope_type == "resource_group"``.
- ``POST /api/threads``, ``PATCH /api/channels/{channel_id}``, and
  ``POST /api/channels/{channel_id}/archive`` are pure pass-throughs; bookmark
  renaming and deletion use ``/api/bookmarks/{channel_id}``.

HTTP and WebSocket routers are kept separate so HTTP Bearer auth
(``require_web_auth``) does not block browser WebSocket handshakes, which
authenticate via first-frame JSON (``authenticate_websocket``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kaly_member import MemberClient, MemberCredentials, PriorityHint
from kapy.config import KapySettings
from kapy.kaly_client import (
    KalyHTTPClient,
    KalyRawResponse,
    KalyStreamRelay,
    MachineFileOp,
)
from kapy.storage import KapyRepository

from .auth import authenticate_websocket, require_web_auth
from .deps import get_kaly_client, get_member_http_client, get_repository, get_settings

_MAX_BOOKMARK_TITLE_LENGTH = 255

http_router = APIRouter(
    prefix="/api",
    tags=["kaly-proxy"],
    dependencies=[Depends(require_web_auth)],
)

ws_router = APIRouter(prefix="/api", tags=["kaly-stream"])


async def _parse_json_object(request: Request) -> dict[str, Any] | None:
    raw = await request.body()
    if not raw or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_json", "message": "Request body must be valid JSON"},
        ) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "validation_error", "message": "Request body must be a JSON object"},
        )
    return parsed


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Read a JSON object request body, defaulting empty bodies to ``{}``."""
    parsed = await _parse_json_object(request)
    return {} if parsed is None else parsed


async def _read_optional_json_object(request: Request) -> dict[str, Any] | None:
    """Read an optional JSON object request body, returning ``None`` when empty."""
    return await _parse_json_object(request)


JsonObjectBody = Annotated[dict[str, Any], Depends(_read_json_object)]
OptionalJsonObjectBody = Annotated[dict[str, Any] | None, Depends(_read_optional_json_object)]


def _raw_to_fastapi_response(raw: KalyRawResponse) -> Response:
    headers: dict[str, str] = {}
    if raw.content_type:
        headers["Content-Type"] = raw.content_type
    if raw.content_disposition:
        headers["Content-Disposition"] = raw.content_disposition
    return Response(content=raw.content, status_code=raw.status_code, headers=headers)


def _normalize_query_csv(raw_values: list[str] | None) -> list[str] | None:
    if not raw_values:
        return None
    normalized = [part.strip() for item in raw_values for part in item.split(",") if part.strip()]
    return normalized or None


async def _sync_bookmark(
    repo: KapyRepository,
    result: Any,
    *,
    fallback_group_id: Any = None,
    title: str | None = None,
) -> None:
    """Upsert a thin sidebar bookmark for a newly created Channel."""
    if not isinstance(result, Mapping):
        return
    channel_id = result.get("channel_id") or result.get("id")
    resource_group_id = result.get("resource_group_id") or fallback_group_id
    if (
        isinstance(channel_id, str)
        and channel_id
        and isinstance(resource_group_id, str)
        and resource_group_id
    ):
        await repo.upsert_bookmark(
            channel_id=channel_id,
            resource_group_id=resource_group_id,
            title=title if title is not None else "",
            preserve_existing_title=title is None,
        )


# ------------------------------------------------------------------
# ResourceGroups
# ------------------------------------------------------------------


@http_router.post("/resource-groups")
async def create_resource_group(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.create_resource_group(payload)


@http_router.get("/resource-groups/{group_id}")
async def get_resource_group(
    group_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.get_resource_group(group_id)


@http_router.get("/resource-groups/{group_id}/channels")
async def list_resource_group_channels(
    group_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.list_resource_group_channels(group_id)


@http_router.get("/resource-groups/{group_id}/threads")
async def list_resource_group_threads(
    group_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.list_resource_group_threads(group_id)


@http_router.post("/resource-groups/{group_id}/credits")
async def update_resource_group_credits(
    group_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.update_resource_group_credits(group_id, payload)


@http_router.post("/resource-groups/{group_id}/retire")
async def retire_resource_group(
    group_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.retire_resource_group(group_id, payload)


# ------------------------------------------------------------------
# Channels
# ------------------------------------------------------------------


@http_router.post("/channels")
async def create_channel(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Any:
    """Create a Kaly Channel and record a thin bookmark in Kapy's DB.

    Extracts and validates optional Kapy-only ``title`` (``<= 255`` chars)
    before calling Kaly so invalid titles fail with ``422`` without
    creating orphaned upstream channels.
    """
    upstream_payload = dict(payload)
    raw_title = upstream_payload.pop("title", None)
    if raw_title is not None:
        if not isinstance(raw_title, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "validation_error", "message": "Channel title must be a string"},
            )
        if len(raw_title) > _MAX_BOOKMARK_TITLE_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "validation_error",
                    "message": (
                        f"Channel title must be at most {_MAX_BOOKMARK_TITLE_LENGTH} characters"
                    ),
                },
            )

    result = await client.create_channel(upstream_payload)
    await _sync_bookmark(
        repo,
        result,
        fallback_group_id=upstream_payload.get("resource_group_id"),
        title=raw_title,
    )
    return result


@http_router.get("/channels/{channel_id}")
async def get_channel(
    channel_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.get_channel(channel_id)


@http_router.patch("/channels/{channel_id}")
async def patch_channel(
    channel_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    """Pure pass-through to Kaly; rename bookmarks via ``PATCH /api/bookmarks/{id}``."""
    return await client.patch_channel(channel_id, payload)


@http_router.post("/channels/{channel_id}/members")
async def upsert_channel_member(
    channel_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.upsert_channel_member(channel_id, payload)


@http_router.delete("/channels/{channel_id}/members")
async def delete_channel_member(
    channel_id: str,
    actor_kind: Annotated[str, Query(min_length=1)],
    actor_id: Annotated[str, Query(min_length=1)],
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.delete_channel_member(
        channel_id, actor_kind=actor_kind, actor_id=actor_id
    )


class _DeliverFromObject(BaseModel):
    """Structured ``from`` sender object accepted by ``POST /api/channels/{id}/deliver``."""

    kind: str
    id: str
    display_name: str | None = None

    @field_validator("kind")
    @classmethod
    def _validate_kind(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or ":" in cleaned:
            raise ValueError("'from.kind' must be a non-empty string without ':'")
        return cleaned

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("'from.id' must be a non-empty string")
        return cleaned

    @field_validator("display_name")
    @classmethod
    def _normalize_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class _DeliverChannelMessageBody(BaseModel):
    """Pydantic v2 validator for ``POST /api/channels/{channel_id}/deliver``."""

    model_config = ConfigDict(populate_by_name=True)

    from_actor: _DeliverFromObject | str | None = Field(default=None, alias="from")
    display_name: str | None = None
    namespace: str = "default"
    content: str | dict[str, Any] = ""
    to: list[str] = Field(default_factory=list)
    reply_to: str | None = None
    stream_id: str | None = None
    idempotency_key: str | None = None
    priority_hint: PriorityHint | None = None
    metadata: dict[str, Any] | None = None

    @field_validator("from_actor")
    @classmethod
    def _validate_from_string(
        cls, value: _DeliverFromObject | str | None
    ) -> _DeliverFromObject | None:
        if value is None or isinstance(value, _DeliverFromObject):
            return value
        kind, sep, aid = value.strip().partition(":")
        if not sep or not kind.strip() or not aid.strip():
            raise ValueError("'from' string must use '<actor_kind>:<actor_id>' format")
        return _DeliverFromObject(kind=kind.strip(), id=aid.strip())

    @field_validator("to", mode="before")
    @classmethod
    def _coerce_none_to(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("namespace")
    @classmethod
    def _normalize_namespace(cls, value: str) -> str:
        cleaned = value.strip()
        return cleaned or "default"

    @field_validator("display_name", "reply_to", "stream_id", "idempotency_key")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def resolved_identity(self) -> tuple[str, str, str | None, str]:
        """Return ``(actor_kind, actor_id, display_name, namespace)``."""
        if isinstance(self.from_actor, _DeliverFromObject):
            kind = self.from_actor.kind
            aid = self.from_actor.id
            dn = self.display_name or self.from_actor.display_name
        else:
            kind = "user"
            aid = "chat_user"
            dn = self.display_name
        return kind, aid, dn, self.namespace


@http_router.post("/channels/{channel_id}/deliver")
async def deliver_channel_message(
    channel_id: str,
    payload: JsonObjectBody,
    settings: Annotated[KapySettings, Depends(get_settings)],
    member_http_client: Annotated[httpx.AsyncClient, Depends(get_member_http_client)],
) -> Any:
    """Commit a structured Channel message through Kaly's Member Plane via ``kaly_member``."""
    try:
        parsed = _DeliverChannelMessageBody.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "validation_error",
                "message": "Invalid channel deliver payload",
                "errors": exc.errors(include_context=False),
            },
        ) from exc

    actor_kind, actor_id, display_name, namespace = parsed.resolved_identity()
    api_token = (
        settings.kaly_api_token.get_secret_value()
        if settings.kaly_api_token is not None
        else None
    )
    creds = MemberCredentials.on_behalf_of(
        api_token=api_token,
        actor_kind=actor_kind,
        actor_id=actor_id,
        namespace=namespace,
        display_name=display_name,
    )
    member_client = MemberClient(
        base_url=settings.kaly_base_url,
        credentials=creds,
        timeout=settings.kaly_timeout_seconds,
        http_client=member_http_client,
    )
    response = await member_client.send_message(
        channel_id,
        parsed.content,
        to=parsed.to,
        reply_to=parsed.reply_to,
        stream_id=parsed.stream_id,
        display_name=display_name,
        idempotency_key=parsed.idempotency_key,
        priority_hint=parsed.priority_hint,
        metadata=parsed.metadata,
    )
    return response.model_dump(by_alias=True)


@http_router.get("/channels/{channel_id}/messages")
async def list_channel_messages(
    channel_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    after_seq: Annotated[int | None, Query()] = None,
    limit: Annotated[int | None, Query()] = None,
    target_member: Annotated[str | None, Query()] = None,
) -> Any:
    return await client.list_channel_messages(
        channel_id,
        after_seq=after_seq,
        limit=limit,
        target_member=target_member,
    )


@http_router.post("/channels/{channel_id}/archive")
async def archive_channel(
    channel_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    """Pure pass-through to Kaly; remove bookmarks via ``DELETE /api/bookmarks/{id}``."""
    return await client.archive_channel(channel_id)


# ------------------------------------------------------------------
# Switchboard v1
# ------------------------------------------------------------------


@http_router.get("/switchboard/endpoints/{endpoint_id}")
async def get_switchboard_endpoint(
    endpoint_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.get_switchboard_endpoint(endpoint_id)


@http_router.patch("/switchboard/endpoints/{endpoint_id}")
async def patch_switchboard_endpoint(
    endpoint_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.patch_switchboard_endpoint(endpoint_id, payload)


@http_router.post("/switchboard/endpoints/{endpoint_id}/sources")
async def bind_switchboard_source(
    endpoint_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.bind_switchboard_source(endpoint_id, payload)


@http_router.delete("/switchboard/endpoints/{endpoint_id}/sources")
async def unbind_switchboard_source(
    endpoint_id: str,
    source_id: Annotated[str, Query(min_length=1)],
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.unbind_switchboard_source(endpoint_id, source_id=source_id)


@http_router.post("/switchboard/endpoints/{endpoint_id}/inbox")
async def enqueue_switchboard_inbox(
    endpoint_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.enqueue_switchboard_inbox(endpoint_id, payload)


@http_router.post("/switchboard/endpoints/{endpoint_id}/poll")
async def poll_switchboard_endpoint(
    endpoint_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.poll_switchboard_endpoint(endpoint_id)


@http_router.post("/switchboard/endpoints/{endpoint_id}/withdraw")
async def withdraw_switchboard_inbox(
    endpoint_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.withdraw_switchboard_inbox(endpoint_id, payload)


# ------------------------------------------------------------------
# Threads
# ------------------------------------------------------------------


@http_router.post("/threads")
async def create_thread(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    """Create an orthogonal Kaly Thread (pure pass-through; bookmarks sync via POST /channels)."""
    return await client.create_thread(payload)


@http_router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.get_thread(thread_id)


@http_router.get("/threads/{thread_id}/events")
async def list_thread_events(
    thread_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    after_seq: Annotated[int | None, Query()] = None,
    limit: Annotated[int | None, Query()] = None,
    event_types: Annotated[list[str] | None, Query()] = None,
    turn_id: Annotated[str | None, Query()] = None,
) -> Any:
    return await client.list_thread_events(
        thread_id,
        after_seq=after_seq,
        limit=limit,
        event_types=_normalize_query_csv(event_types),
        turn_id=turn_id,
    )


@http_router.post("/threads/{thread_id}/inbox")
async def enqueue_thread_inbox(
    thread_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.enqueue_thread_inbox(thread_id, payload)


@http_router.post("/threads/{thread_id}/poll")
async def poll_thread(
    thread_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.poll_thread(thread_id)


@http_router.post("/threads/{thread_id}/machines")
async def mount_thread_machine(
    thread_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.mount_thread_machine(thread_id, payload)


@http_router.delete("/threads/{thread_id}/machines/{machine_id}")
async def unmount_thread_machine(
    thread_id: str,
    machine_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.unmount_thread_machine(thread_id, machine_id)


@http_router.post("/threads/{thread_id}/cancel")
async def cancel_thread(
    thread_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.cancel_thread(thread_id, payload)


@http_router.post("/threads/{thread_id}/withdraw")
async def withdraw_thread_input(
    thread_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.withdraw_thread_input(thread_id, payload)


@http_router.post("/threads/{thread_id}/compact")
async def compact_thread(
    thread_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.compact_thread(thread_id, payload)


@http_router.post("/threads/{thread_id}/rebuild-context")
async def rebuild_thread_context(
    thread_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.rebuild_thread_context(thread_id, payload)


@http_router.post("/threads/{thread_id}/archive")
async def archive_thread(
    thread_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.archive_thread(thread_id, payload)


# ------------------------------------------------------------------
# Machines, Backends & Snapshots
# ------------------------------------------------------------------


@http_router.get("/machine-backends")
async def list_machine_backends(
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.list_machine_backends()


@http_router.post("/resource-groups/{group_id}/machines")
async def create_machine(
    group_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.create_machine(group_id, payload)


@http_router.get("/resource-groups/{group_id}/machines")
async def list_machines(
    group_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.list_machines(group_id)


@http_router.get("/machines/{machine_id}")
async def get_machine(
    machine_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.get_machine(machine_id)


@http_router.post("/machines/{machine_id}/fork")
async def fork_machine(
    machine_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.fork_machine(machine_id, payload)


@http_router.post("/machines/{machine_id}/exec")
async def exec_machine(
    machine_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.exec_machine(machine_id, payload)


@http_router.post("/machines/{machine_id}/keep-awake")
async def keep_awake_machine(
    machine_id: str,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.keep_awake_machine(machine_id, payload)


# Register literal /upload and /download routes before /{op} so FastAPI matches them first.
@http_router.post("/machines/{machine_id}/files/upload")
async def upload_machine_file(
    machine_id: str,
    request: Request,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Response:
    body = await request.body()
    params = list(request.query_params.multi_items()) or None
    raw = await client.upload_machine_file(
        machine_id,
        content=body,
        content_type=request.headers.get("content-type"),
        content_disposition=request.headers.get("content-disposition"),
        params=params,
    )
    return _raw_to_fastapi_response(raw)


@http_router.post("/machines/{machine_id}/files/download")
async def download_machine_file(
    machine_id: str,
    request: Request,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Response:
    body = await request.body()
    params = list(request.query_params.multi_items()) or None
    raw = await client.download_machine_file(
        machine_id,
        content=body if body else None,
        content_type=request.headers.get("content-type"),
        params=params,
    )
    return _raw_to_fastapi_response(raw)


@http_router.post("/machines/{machine_id}/files/{op}")
async def machine_file_op(
    machine_id: str,
    op: MachineFileOp,
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.machine_file_op(machine_id, op, payload)


@http_router.post("/machines/{machine_id}/snapshots")
async def create_machine_snapshot(
    machine_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.create_machine_snapshot(machine_id, payload)


@http_router.delete("/snapshots/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    backend_type: Annotated[str | None, Query()] = None,
) -> Any:
    return await client.delete_snapshot(snapshot_id, backend_type=backend_type)


@http_router.post("/machines/{machine_id}/retire")
async def retire_machine(
    machine_id: str,
    payload: OptionalJsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.retire_machine(machine_id, payload)


# ------------------------------------------------------------------
# Search & Governance
# ------------------------------------------------------------------


@http_router.post("/messages/search")
async def search_messages(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.search_messages(payload)


@http_router.post("/revocations")
async def create_revocations(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> Any:
    return await client.create_revocations(payload)


@http_router.post("/tombstones")
async def create_tombstones(
    payload: JsonObjectBody,
    client: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Any:
    """Forward a Stage-3 tombstone fence and purge local bookmarks for resource-group scopes."""
    result = await client.create_tombstones(payload)
    if (
        payload.get("scope_type") == "resource_group"
        and isinstance(payload.get("scope_id"), str)
        and payload["scope_id"]
    ):
        await repo.delete_bookmarks_by_resource_group(payload["scope_id"])
    return result


# ------------------------------------------------------------------
# WebSocket Stream Relay (WS /api/stream -> WS /v3/stream)
# ------------------------------------------------------------------


@ws_router.websocket("/stream")
async def stream_relay(websocket: WebSocket) -> None:
    """Authenticate frontend WS and relay frames opaquely to Kaly ``WS /v3/stream``."""
    settings: KapySettings = websocket.app.state.settings
    relay: KalyStreamRelay = websocket.app.state.stream_relay

    authenticated, initial_frames = await authenticate_websocket(websocket, settings)
    if not authenticated:
        return

    await relay.relay(websocket, initial_frames=initial_frames)
