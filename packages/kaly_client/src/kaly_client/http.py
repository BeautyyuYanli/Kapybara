"""External async HTTP client for Kaly v3 Control Plane APIs (zero ``kaly.*`` imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote

import httpx2


def _seg(value: str) -> str:
    """Percent-encode a single dynamic URL path segment."""
    return quote(value, safe="")


class KalyClientError(Exception):
    """Base error raised by ``KalyHTTPClient`` and ``KalySseClient``."""


class KalyUpstreamError(KalyClientError):
    """Raised when Kaly responds with HTTP >= 400."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.body = body


class KalyUnavailableError(KalyClientError):
    """Raised on network or timeout failure talking to Kaly."""


@dataclass(frozen=True)
class BinaryDownload:
    """Raw binary response payload returned by Kaly ``files/download``."""

    content: bytes
    content_type: str
    content_disposition: str | None = None


def _extract_error(response: httpx2.Response) -> tuple[str, str | None, Any]:
    try:
        parsed = response.json()
    except ValueError:
        text = response.text.strip()
        return (text or f"Kaly HTTP {response.status_code}", None, text or None)
    if isinstance(parsed, Mapping):
        code = str(parsed["code"]) if parsed.get("code") else None
        msg = parsed.get("message") or parsed.get("detail") or f"Kaly HTTP {response.status_code}"
        return (str(msg), code, dict(parsed))
    return (f"Kaly HTTP {response.status_code}", None, parsed)


class KalyHTTPClient:
    """Thin typed HTTP client encapsulating Kaly's 4 ``/v3/*`` API groups."""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | None = None,
        timeout_seconds: float = 30.0,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_token = api_token.strip() if api_token and api_token.strip() else None
        self._owns_client = client is None
        headers: dict[str, str] = {}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        self._client = (
            client
            if client is not None
            else httpx2.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=httpx2.Timeout(timeout_seconds, connect=5.0),
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def api_token(self) -> str | None:
        return self._api_token

    async def aclose(self) -> None:
        """Close the owned ``httpx2.AsyncClient`` (no-op when caller injected one)."""
        if self._owns_client:
            await self._client.aclose()

    def _auth_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        out: dict[str, str] = dict(extra or {})
        if self._api_token and "Authorization" not in out:
            out["Authorization"] = f"Bearer {self._api_token}"
        return out

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        content: bytes | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx2.Response:
        try:
            resp = await self._client.request(
                method,
                path,
                json=json_body,
                content=content,
                params=params,
                headers=self._auth_headers(headers),
            )
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            raise KalyUnavailableError(f"Kaly request failed: {exc}") from exc

        if resp.status_code >= 400:
            detail, code, body = _extract_error(resp)
            raise KalyUpstreamError(resp.status_code, detail, code=code, body=body)
        return resp

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        content: bytes | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        resp = await self._request(
            method, path, json_body=json_body, content=content, params=params, headers=headers
        )
        if not resp.content:
            return {}
        data = resp.json()
        return dict(data) if isinstance(data, Mapping) else {"data": data}

    # ------------------------------------------------------------------
    # 1. ResourceGroup API
    # ------------------------------------------------------------------

    async def create_resource_group(
        self,
        *,
        namespace: str = "default",
        resource_group_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"namespace": namespace}
        if resource_group_id is not None:
            body["resource_group_id"] = resource_group_id
        if metadata is not None:
            body["metadata"] = dict(metadata)
        return await self._request_json("POST", "/v3/resource-groups", json_body=body)

    async def get_resource_group(self, group_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/resource-groups/{_seg(group_id)}")

    async def list_resource_group_threads(self, group_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/resource-groups/{_seg(group_id)}/threads")

    async def list_resource_group_machines(self, group_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/resource-groups/{_seg(group_id)}/machines")

    async def retire_resource_group(
        self, group_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        body = {"reason": reason} if reason is not None else {}
        return await self._request_json(
            "POST", f"/v3/resource-groups/{_seg(group_id)}/retire", json_body=body
        )

    # ------------------------------------------------------------------
    # 2. Thread & Integrated Switchboard API
    # ------------------------------------------------------------------

    async def create_thread(
        self,
        *,
        resource_group_id: str,
        thread_id: str | None = None,
        profile_id: str | None = None,
        runtime_config: Mapping[str, Any] | None = None,
        sources: Sequence[Mapping[str, Any]] = (),
        machine_mounts: Sequence[Mapping[str, Any]] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "resource_group_id": resource_group_id,
            "sources": [dict(s) for s in sources],
            "machine_mounts": [dict(m) for m in machine_mounts],
        }
        if thread_id is not None:
            body["thread_id"] = thread_id
        if profile_id is not None:
            body["profile_id"] = profile_id
        if runtime_config is not None:
            body["runtime_config"] = dict(runtime_config)
        if metadata is not None:
            body["metadata"] = dict(metadata)
        return await self._request_json("POST", "/v3/threads", json_body=body)

    async def get_thread(self, thread_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/threads/{_seg(thread_id)}")

    async def list_thread_events(
        self,
        thread_id: str,
        *,
        after_seq: int = 0,
        limit: int = 100,
        event_types: Sequence[str] | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"after_seq": after_seq, "limit": limit}
        if event_types:
            params["event_types"] = ",".join(event_types)
        if turn_id:
            params["turn_id"] = turn_id
        return await self._request_json(
            "GET", f"/v3/threads/{_seg(thread_id)}/events", params=params
        )

    async def list_thread_sources(self, thread_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/threads/{_seg(thread_id)}/sources")

    async def bind_thread_source(
        self,
        thread_id: str,
        *,
        source_id: str,
        display_name: str | None = None,
        writable: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"source_id": source_id, "writable": writable}
        if display_name is not None:
            body["display_name"] = display_name
        if metadata is not None:
            body["metadata"] = dict(metadata)
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/sources", json_body=body
        )

    async def unbind_thread_source(self, thread_id: str, *, source_id: str) -> dict[str, Any]:
        return await self._request_json(
            "DELETE",
            f"/v3/threads/{_seg(thread_id)}/sources",
            params={"source_id": source_id},
        )

    async def enqueue_thread_inbox(
        self,
        thread_id: str,
        *,
        source_id: str,
        text: str,
        priority: str = "normal",
        sender: str | None = None,
        attachments: Sequence[Mapping[str, Any]] = (),
        idempotency_key: str | None = None,
        external_message_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source_id": source_id,
            "priority": priority,
            "content": {"text": text, "attachments": [dict(a) for a in attachments]},
            "metadata": dict(metadata or {}),
        }
        if sender is not None:
            body["sender"] = sender
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        if external_message_id is not None:
            body["external_message_id"] = external_message_id
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/inbox", json_body=body
        )

    async def poll_thread(self, thread_id: str) -> dict[str, Any]:
        return await self._request_json("POST", f"/v3/threads/{_seg(thread_id)}/poll")

    async def withdraw_thread_input(
        self,
        thread_id: str,
        *,
        inbox_id: str | None = None,
        external_message_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if inbox_id is not None:
            body["inbox_id"] = inbox_id
        if external_message_id is not None:
            body["external_message_id"] = external_message_id
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/withdraw", json_body=body
        )

    async def mount_machine(
        self,
        thread_id: str,
        *,
        machine_id: str,
        alias: str,
        is_default: bool = False,
        permissions: str = "rw",
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/v3/threads/{_seg(thread_id)}/machines",
            json_body={
                "machine_id": machine_id,
                "alias": alias,
                "is_default": is_default,
                "permissions": permissions,
            },
        )

    async def unmount_machine(self, thread_id: str, machine_id: str) -> dict[str, Any]:
        return await self._request_json(
            "DELETE", f"/v3/threads/{_seg(thread_id)}/machines/{_seg(machine_id)}"
        )

    async def cancel_thread(
        self, thread_id: str, *, mode: str = "cooperative", reason: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"mode": mode}
        if reason is not None:
            body["reason"] = reason
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/cancel", json_body=body
        )

    async def compact_thread(
        self, thread_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        body = {"reason": reason} if reason is not None else {}
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/compact", json_body=body
        )

    async def reset_thread_context(
        self, thread_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        body = {"reason": reason} if reason is not None else {}
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/reset-context", json_body=body
        )

    async def archive_thread(
        self,
        thread_id: str,
        *,
        retire_exclusive_machines: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"retire_exclusive_machines": retire_exclusive_machines}
        if reason is not None:
            body["reason"] = reason
        return await self._request_json(
            "POST", f"/v3/threads/{_seg(thread_id)}/archive", json_body=body
        )

    # ------------------------------------------------------------------
    # 3. Direct Machine & Snapshot API
    # ------------------------------------------------------------------

    async def create_machine(
        self, group_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST", f"/v3/resource-groups/{_seg(group_id)}/machines", json_body=dict(payload)
        )

    async def get_machine(self, machine_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/v3/machines/{_seg(machine_id)}")

    async def fork_machine(
        self, machine_id: str, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST", f"/v3/machines/{_seg(machine_id)}/fork", json_body=dict(payload or {})
        )

    async def create_snapshot(
        self, machine_id: str, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST", f"/v3/machines/{_seg(machine_id)}/snapshots", json_body=dict(payload or {})
        )

    async def delete_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        return await self._request_json("DELETE", f"/v3/snapshots/{_seg(snapshot_id)}")

    async def exec_machine(
        self, machine_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST", f"/v3/machines/{_seg(machine_id)}/exec", json_body=dict(payload)
        )

    async def keep_awake_machine(
        self, machine_id: str, *, duration_seconds: int
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/keep-awake",
            json_body={"duration_seconds": duration_seconds},
        )

    async def read_machine_file(
        self,
        machine_id: str,
        *,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"path": path}
        if offset is not None:
            body["offset"] = offset
        if limit is not None:
            body["limit"] = limit
        return await self._request_json(
            "POST", f"/v3/machines/{_seg(machine_id)}/files/read", json_body=body
        )

    async def write_machine_file(
        self,
        machine_id: str,
        *,
        path: str,
        content: str,
        create_dirs: bool = True,
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/write",
            json_body={"path": path, "content": content, "create_dirs": create_dirs},
        )

    async def upload_machine_file(
        self,
        machine_id: str,
        *,
        path: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/upload",
            params={"path": path},
            content=content,
            headers={"Content-Type": content_type},
        )

    async def download_machine_file(self, machine_id: str, *, path: str) -> BinaryDownload:
        resp = await self._request(
            "POST",
            f"/v3/machines/{_seg(machine_id)}/files/download",
            json_body={"path": path},
        )
        return BinaryDownload(
            content=resp.content,
            content_type=resp.headers.get("content-type", "application/octet-stream"),
            content_disposition=resp.headers.get("content-disposition"),
        )

    async def retire_machine(
        self, machine_id: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        body = {"reason": reason} if reason is not None else {}
        return await self._request_json(
            "POST", f"/v3/machines/{_seg(machine_id)}/retire", json_body=body
        )

    # ------------------------------------------------------------------
    # 4. Governance & Health API
    # ------------------------------------------------------------------

    async def list_backends(self) -> dict[str, Any]:
        return await self._request_json("GET", "/v3/backends")

    async def create_revocations(
        self,
        *,
        resource_group_ids: Sequence[str] = (),
        thread_ids: Sequence[str] = (),
        reason: str = "revoked",
    ) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            "/v3/revocations",
            json_body={
                "resource_group_ids": list(resource_group_ids),
                "thread_ids": list(thread_ids),
                "reason": reason,
            },
        )

    async def create_tombstone(
        self, *, scope_type: str, scope_id: str, reason: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"scope_type": scope_type, "scope_id": scope_id}
        if reason is not None:
            body["reason"] = reason
        return await self._request_json("POST", "/v3/tombstones", json_body=body)

    async def healthz(self) -> dict[str, Any]:
        return await self._request_json("GET", "/healthz")

    async def readyz(self) -> dict[str, Any]:
        return await self._request_json("GET", "/readyz")
