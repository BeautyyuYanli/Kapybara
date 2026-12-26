"""Typed async HTTP client for Kaly's external API v3 control plane.

Communicates with ``apps/kaly/server`` strictly over HTTP (``/v3/*``,
``/healthz``, ``/readyz``) using ``Authorization: Bearer <token>``. Never
imports ``kaly.*`` or connects to Kaly's PostgreSQL/Redis.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx

MachineFileOp = Literal["list", "read", "write"]


class KalyError(Exception):
    """Base exception for external Kaly API v3 client failures."""


class KalyHTTPStatusError(KalyError):
    """Raised when Kaly returns an HTTP error status (>= 400).

    Preserves the upstream HTTP status code and parsed JSON payload (when
    present) so Kapy proxy routes can propagate Kaly errors faithfully.
    """

    def __init__(self, status_code: int, detail: str, payload: Any = None) -> None:
        super().__init__(f"Kaly HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail
        self.payload = payload


class KalyTransportError(KalyError):
    """Raised on network, timeout, or malformed JSON errors talking to Kaly."""

    def __init__(self, message: str, *, is_timeout: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.is_timeout = is_timeout


@dataclass(frozen=True)
class KalyRawResponse:
    """Raw HTTP response returned by binary-capable file upload/download endpoints."""

    status_code: int
    content: bytes
    content_type: str | None = None
    content_disposition: str | None = None


def _seg(value: str) -> str:
    """Percent-encode a single URL path segment."""
    return quote(value, safe="")


def _extract_error_detail(response: httpx.Response, payload: Any) -> str:
    if isinstance(payload, Mapping):
        for key in ("detail", "message", "error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, Mapping):
                nested = value.get("message") or value.get("detail")
                if isinstance(nested, str) and nested.strip():
                    return nested
    text_body = response.text.strip()
    if text_body:
        return text_body
    return response.reason_phrase or f"HTTP {response.status_code}"


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    payload: Any = None
    content_type = response.headers.get("content-type", "")
    if "json" in content_type.lower() or response.content.lstrip().startswith((b"{", b"[")):
        try:
            payload = response.json()
        except ValueError:
            payload = None
    detail = _extract_error_detail(response, payload)
    raise KalyHTTPStatusError(
        status_code=response.status_code,
        detail=detail,
        payload=payload,
    )


class KalyHTTPClient:
    """Pooled async HTTP client covering Kaly's external ``/v3/*`` contract.

    Owns a single ``httpx.AsyncClient`` instance configured with a fixed 5.0s
    connect timeout and caller-configured ``timeout_seconds`` for read/write/pool.
    Callers must close it via ``await client.aclose()`` (or use it as an async
    context manager) during shutdown.

    Shared request/response contract across all methods:
    - Sends ``Authorization: Bearer <api_token>`` when ``api_token`` is set,
      and omits the ``Authorization`` header when ``api_token`` is ``None``.
    - Percent-encodes every dynamic path segment with ``urllib.parse.quote(..., safe="")``.
    - JSON methods return ``{}`` for ``204 No Content`` or empty bodies, parse
      JSON otherwise, and raise ``KalyTransportError`` on non-JSON 2xx bodies.
    - Upstream responses with status ``>= 400`` raise ``KalyHTTPStatusError``
      preserving status code and parsed JSON payload (when present).
    - Network errors raise ``KalyTransportError(is_timeout=False)`` and
      timeouts raise ``KalyTransportError(is_timeout=True)``.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | None = None,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers: dict[str, str] = {}
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds, connect=5.0),
            transport=transport,
        )

    @property
    def base_url(self) -> str:
        """Normalized Kaly Gateway base URL."""
        return self._base_url

    @property
    def timeout_seconds(self) -> float:
        """Configured request timeout in seconds."""
        return self._timeout_seconds

    @property
    def transport(self) -> httpx.AsyncBaseTransport | None:
        """Optional injected transport (e.g. ``httpx.MockTransport`` for tests)."""
        return self._transport

    async def aclose(self) -> None:
        """Close the underlying pooled ``httpx.AsyncClient``."""
        await self._client.aclose()

    async def __aenter__(self) -> KalyHTTPClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        params: httpx.QueryParams | Sequence[tuple[str, str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        query_params = (
            params
            if isinstance(params, httpx.QueryParams) or params is None
            else httpx.QueryParams(list(params))
        )
        try:
            response = await self._client.request(
                method,
                path,
                json=dict(json_body) if json_body is not None else None,
                content=content,
                params=query_params,
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise KalyTransportError(
                f"Kaly request timed out: {method} {path}",
                is_timeout=True,
            ) from exc
        except httpx.TransportError as exc:
            raise KalyTransportError(
                f"Kaly transport error for {method} {path}: {exc}",
                is_timeout=False,
            ) from exc
        _raise_for_status(response)
        return response

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: httpx.QueryParams | Sequence[tuple[str, str]] | None = None,
    ) -> Any:
        response = await self._send(method, path, json_body=json_body, params=params)
        if response.status_code == 204 or not response.content.strip():
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise KalyTransportError(
                f"Kaly returned non-JSON response for {method} {path}",
                is_timeout=False,
            ) from exc

    async def _request_raw(
        self,
        method: str,
        path: str,
        *,
        content: bytes | None = None,
        params: httpx.QueryParams | Sequence[tuple[str, str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> KalyRawResponse:
        response = await self._send(
            method,
            path,
            content=content,
            params=params,
            headers=headers,
        )
        return KalyRawResponse(
            status_code=response.status_code,
            content=response.content,
            content_type=response.headers.get("content-type"),
            content_disposition=response.headers.get("content-disposition"),
        )

    # ------------------------------------------------------------------
    # ResourceGroup (/v3/resource-groups)
    # ------------------------------------------------------------------

    async def create_resource_group(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/resource-groups", json_body=payload)

    async def get_resource_group(self, group_id: str) -> Any:
        return await self._request_json("GET", f"/v3/resource-groups/{_seg(group_id)}")

    async def list_resource_group_channels(self, group_id: str) -> Any:
        return await self._request_json(
            "GET", f"/v3/resource-groups/{_seg(group_id)}/channels"
        )

    async def list_resource_group_threads(self, group_id: str) -> Any:
        return await self._request_json(
            "GET", f"/v3/resource-groups/{_seg(group_id)}/threads"
        )

    async def update_resource_group_credits(
        self, group_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/resource-groups/{_seg(group_id)}/credits",
            json_body=payload,
        )

    async def retire_resource_group(
        self, group_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/resource-groups/{_seg(group_id)}/retire",
            json_body=payload,
        )

    # ------------------------------------------------------------------
    # Channel (/v3/channels & /v3/messages/search)
    # ------------------------------------------------------------------

    async def create_channel(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/channels", json_body=payload)

    async def get_channel(self, channel_id: str) -> Any:
        return await self._request_json("GET", f"/v3/channels/{_seg(channel_id)}")

    async def patch_channel(self, channel_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "PATCH",
            f"/v3/channels/{_seg(channel_id)}",
            json_body=payload,
        )

    async def upsert_channel_member(self, channel_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/channels/{_seg(channel_id)}/members",
            json_body=payload,
        )

    async def delete_channel_member(
        self,
        channel_id: str,
        *,
        actor_kind: str,
        actor_id: str,
    ) -> Any:
        return await self._request_json(
            "DELETE",
            f"/v3/channels/{_seg(channel_id)}/members",
            params=[("actor_kind", actor_kind), ("actor_id", actor_id)],
        )

    async def list_channel_messages(
        self,
        channel_id: str,
        *,
        after_seq: int | None = None,
        limit: int | None = None,
        target_member: str | None = None,
    ) -> Any:
        """Fetch committed channel messages by monotonic ``seq`` with optional member filter."""
        params: list[tuple[str, str]] = []
        if after_seq is not None:
            params.append(("after_seq", str(after_seq)))
        if limit is not None:
            params.append(("limit", str(limit)))
        if target_member:
            params.append(("target_member", target_member))
        return await self._request_json(
            "GET",
            f"/v3/channels/{_seg(channel_id)}/messages",
            params=params or None,
        )

    async def search_messages(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/messages/search", json_body=payload)

    async def archive_channel(self, channel_id: str) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/channels/{_seg(channel_id)}/archive",
        )

    # ------------------------------------------------------------------
    # Switchboard v1 (/v3/switchboard/endpoints/*)
    # ------------------------------------------------------------------

    async def get_switchboard_endpoint(self, endpoint_id: str) -> Any:
        return await self._request_json(
            "GET", f"/v3/switchboard/endpoints/{_seg(endpoint_id)}"
        )

    async def patch_switchboard_endpoint(
        self, endpoint_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "PATCH",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}",
            json_body=payload,
        )

    async def bind_switchboard_source(
        self, endpoint_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}/sources",
            json_body=payload,
        )

    async def unbind_switchboard_source(
        self, endpoint_id: str, *, source_id: str
    ) -> Any:
        return await self._request_json(
            "DELETE",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}/sources",
            params=[("source_id", source_id)],
        )

    async def enqueue_switchboard_inbox(
        self, endpoint_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}/inbox",
            json_body=payload,
        )

    async def poll_switchboard_endpoint(self, endpoint_id: str) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}/poll",
        )

    async def withdraw_switchboard_inbox(
        self, endpoint_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/switchboard/endpoints/{_seg(endpoint_id)}/withdraw",
            json_body=payload,
        )

    # ------------------------------------------------------------------
    # Thread (/v3/threads)
    # ------------------------------------------------------------------

    async def create_thread(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/threads", json_body=payload)

    async def get_thread(self, thread_id: str) -> Any:
        return await self._request_json("GET", f"/v3/threads/{_seg(thread_id)}")

    async def list_thread_events(
        self,
        thread_id: str,
        *,
        after_seq: int | None = None,
        limit: int | None = None,
        event_types: Sequence[str] | None = None,
        turn_id: str | None = None,
    ) -> Any:
        params: list[tuple[str, str]] = []
        if after_seq is not None:
            params.append(("after_seq", str(after_seq)))
        if limit is not None:
            params.append(("limit", str(limit)))
        if event_types:
            for event_type in event_types:
                params.append(("event_types", event_type))
        if turn_id:
            params.append(("turn_id", turn_id))
        return await self._request_json(
            "GET",
            f"/v3/threads/{_seg(thread_id)}/events",
            params=params or None,
        )

    async def enqueue_thread_inbox(
        self, thread_id: str, payload: Mapping[str, Any]
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/inbox",
            json_body=payload,
        )

    async def poll_thread(self, thread_id: str) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/poll",
        )

    async def mount_thread_machine(self, thread_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/machines",
            json_body=payload,
        )

    async def unmount_thread_machine(self, thread_id: str, machine_id: str) -> Any:
        return await self._request_json(
            "DELETE",
            f"/v3/threads/{_seg(thread_id)}/machines/{_seg(machine_id)}",
        )

    async def cancel_thread(
        self, thread_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/cancel",
            json_body=payload,
        )

    async def withdraw_thread_input(self, thread_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/withdraw",
            json_body=payload,
        )

    async def compact_thread(
        self, thread_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/compact",
            json_body=payload,
        )

    async def rebuild_thread_context(
        self, thread_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/rebuild-context",
            json_body=payload,
        )

    async def archive_thread(
        self, thread_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/archive",
            json_body=payload,
        )

    # ------------------------------------------------------------------
    # Machine & Snapshot (/v3/machine-backends, /v3/machines, /v3/snapshots)
    # ------------------------------------------------------------------

    async def list_machine_backends(self) -> Any:
        return await self._request_json("GET", "/v3/machine-backends")

    async def create_machine(self, group_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/resource-groups/{_seg(group_id)}/machines",
            json_body=payload,
        )

    async def list_machines(self, group_id: str) -> Any:
        return await self._request_json(
            "GET",
            f"/v3/resource-groups/{_seg(group_id)}/machines",
        )

    async def get_machine(self, machine_id: str) -> Any:
        return await self._request_json("GET", f"/v3/machines/{_seg(machine_id)}")

    async def fork_machine(
        self, machine_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/fork",
            json_body=payload,
        )

    async def exec_machine(self, machine_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/exec",
            json_body=payload,
        )

    async def keep_awake_machine(self, machine_id: str, payload: Mapping[str, Any]) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/keep-awake",
            json_body=payload,
        )

    async def machine_file_op(
        self,
        machine_id: str,
        op: MachineFileOp,
        payload: Mapping[str, Any],
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/{op}",
            json_body=payload,
        )

    async def upload_machine_file(
        self,
        machine_id: str,
        *,
        content: bytes,
        content_type: str | None = None,
        content_disposition: str | None = None,
        params: httpx.QueryParams | Sequence[tuple[str, str]] | None = None,
    ) -> KalyRawResponse:
        """Forward raw file upload bytes plus ``Content-Type``/``Content-Disposition`` headers.

        Preserves binary, multipart, or JSON upload bodies byte-for-byte without
        re-encoding and returns the raw upstream response.
        """
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        if content_disposition:
            headers["Content-Disposition"] = content_disposition
        return await self._request_raw(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/upload",
            content=content,
            params=params,
            headers=headers or None,
        )

    async def download_machine_file(
        self,
        machine_id: str,
        *,
        content: bytes | None = None,
        content_type: str | None = None,
        params: httpx.QueryParams | Sequence[tuple[str, str]] | None = None,
    ) -> KalyRawResponse:
        """Request a raw file download from a Machine preserving binary bytes and headers.

        Forwards raw request bytes (e.g. JSON path descriptor) and ``Content-Type``
        untouched and returns ``KalyRawResponse`` carrying raw body bytes plus
        upstream ``Content-Type`` and ``Content-Disposition`` headers.
        """
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        return await self._request_raw(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/download",
            content=content,
            params=params,
            headers=headers or None,
        )

    async def create_machine_snapshot(
        self, machine_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/snapshots",
            json_body=payload,
        )

    async def delete_snapshot(
        self, snapshot_id: str, *, backend_type: str | None = None
    ) -> Any:
        params: list[tuple[str, str]] | None = (
            [("backend_type", backend_type)] if backend_type else None
        )
        return await self._request_json(
            "DELETE",
            f"/v3/snapshots/{_seg(snapshot_id)}",
            params=params,
        )

    async def retire_machine(
        self, machine_id: str, payload: Mapping[str, Any] | None = None
    ) -> Any:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/retire",
            json_body=payload,
        )

    # ------------------------------------------------------------------
    # Governance & Ops (/v3/revocations, /v3/tombstones, /healthz, /readyz)
    # ------------------------------------------------------------------

    async def create_revocations(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/revocations", json_body=payload)

    async def create_tombstones(self, payload: Mapping[str, Any]) -> Any:
        return await self._request_json("POST", "/v3/tombstones", json_body=payload)

    async def healthz(self) -> Any:
        return await self._request_json("GET", "/healthz")

    async def readyz(self) -> Any:
        return await self._request_json("GET", "/readyz")
