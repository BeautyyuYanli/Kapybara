"""Async HTTP client for the Go ``packages/kaly-machine`` Forward Control Plane.

Speaks the exact HTTP/SSE wire contracts implemented in
``packages/kaly-machine`` (embedded by host executables such as ``kapy daemon``):
- ``GET /healthz`` (unauthenticated)
- ``GET /v1/capabilities`` (Bearer-authenticated; zero Landlock fields)
- ``GET /v1/state`` (Bearer-authenticated; active tunnels & OAR sessions)
- ``POST /v1/reset-ephemeral`` (Bearer-authenticated; post-fork ephemeral state reset)
- ``POST /v1/tunnels``, ``DELETE /v1/tunnels/{id}``
- ``GET /v1/files/list``, ``GET /v1/files/read``, ``PUT /v1/files/write``,
  ``POST /v1/files/upload``, ``GET /v1/files/download``
- ``POST /v1/oar/sessions``, ``POST /v1/oar/sessions/{id}/{prompt,steer,compact,abort}``,
  ``GET /v1/oar/sessions/{id}/events`` (SSE), ``DELETE /v1/oar/sessions/{id}``
"""

from __future__ import annotations

import json
import ssl
import urllib.parse
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import httpx

from kaly.spi.plumbing import ManagedAsyncClient

from .backend import (
    ControlEndpoint,
    FileEntry,
    MachineConfigError,
    MachineDaemonError,
    MachineUnavailableError,
)


@dataclass(frozen=True)
class DaemonCapabilities:
    """Response payload of Bearer-authenticated ``GET /v1/capabilities``."""

    app_name: str
    tunnel_enabled: bool
    proxy_uds_enabled: bool
    files_enabled: bool
    files_mode: str | None
    oar_enabled: bool
    extra_capabilities: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "tunnel": {
                "enabled": self.tunnel_enabled,
                "proxy_uds_enabled": self.proxy_uds_enabled,
            },
            "files": {
                "enabled": self.files_enabled,
                **({"mode": self.files_mode} if self.files_mode else {}),
            },
            "oar": {"enabled": self.oar_enabled},
            "extra_capabilities": dict(self.extra_capabilities),
        }


@dataclass(frozen=True)
class DaemonState:
    """Response payload of Bearer-authenticated ``GET /v1/state``."""

    active_tunnels: int
    active_oar_sessions: int

    @property
    def is_busy(self) -> bool:
        return self.active_tunnels > 0 or self.active_oar_sessions > 0


@dataclass(frozen=True)
class ResetEphemeralResult:
    """Response payload of Bearer-authenticated ``POST /v1/reset-ephemeral``."""

    reset: bool
    tunnels_cleared: int
    oar_sessions_terminated: int
    oar_session_dirs_purged: bool


@dataclass(frozen=True)
class FileReadResult:
    """Response payload and metadata for ``GET /v1/files/read``."""

    content: bytes
    total_size: int | None
    truncated: bool


@dataclass(frozen=True)
class TunnelDescriptor:
    """Response payload of ``POST /v1/tunnels`` (plaintext ``tunnel_token`` never returned)."""

    tunnel_id: str
    token_file: str
    proxy_url: str
    proxy_uds: str
    created_at: str


@dataclass(frozen=True)
class FileWriteResult:
    """Response payload of ``PUT /v1/files/write`` and ``POST /v1/files/upload``."""

    path: str
    bytes_written: int


@dataclass(frozen=True)
class OarSessionDescriptor:
    """Response payload of ``POST /v1/oar/sessions``."""

    session_id: str
    thread_id: str
    tunnel_id: str
    session_dir: str
    pid: int
    pgid: int
    status: str


@dataclass(frozen=True)
class OarEvent:
    """Single ordered SSE event yielded by ``GET /v1/oar/sessions/{id}/events``."""

    seq: int
    event_type: str
    data: Any
    raw_data: str


def _parse_daemon_error(
    resp: httpx.Response, raw_body: bytes | None = None
) -> MachineDaemonError:
    body_bytes = raw_body if raw_body is not None else resp.content
    code = "machine_daemon_error"
    message = f"machine daemon HTTP {resp.status_code}"
    try:
        parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            if isinstance(parsed.get("error"), str) and parsed["error"]:
                code = parsed["error"]
            if isinstance(parsed.get("message"), str) and parsed["message"]:
                message = parsed["message"]
    except ValueError:
        text = body_bytes.decode("utf-8", errors="replace").strip()
        if text:
            message = text
    return MachineDaemonError(message, status_code=resp.status_code, code=code)


async def _collect_bytes(data: bytes | AsyncIterator[bytes]) -> bytes:
    if isinstance(data, bytes):
        return data
    parts: list[bytes] = []
    async for chunk in data:
        parts.append(chunk)
    return b"".join(parts)


class MachineDaemonClient:
    """Async ``httpx`` client for the Machine daemon Forward Control Plane.

    Uses ``ManagedAsyncClient`` so caller-injected ``httpx.AsyncClient``
    instances are never closed on ``aclose()``, while lazily owned pools are
    closed cleanly. Honors ``ControlEndpoint.tls_ca`` when supplied.
    """

    def __init__(
        self,
        endpoint: ControlEndpoint | str,
        *,
        control_token: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        tls_ca: str | None = None
        if isinstance(endpoint, ControlEndpoint):
            self._base_url = endpoint.control_url.strip().rstrip("/")
            self._control_token = (
                control_token if control_token is not None else endpoint.control_token
            )
            self._extra_headers = dict(endpoint.extra_headers)
            self._host_override = endpoint.host_override
            tls_ca = endpoint.tls_ca
        else:
            if not control_token:
                raise MachineConfigError(
                    "control_token is required when constructing MachineDaemonClient "
                    "from a URL string"
                )
            self._base_url = endpoint.strip().rstrip("/")
            self._control_token = control_token
            self._extra_headers = {}
            self._host_override = None

        verify: Any = True
        if (
            client is None
            and tls_ca
            and urllib.parse.urlparse(self._base_url).scheme.lower() == "https"
        ):
            try:
                verify = ssl.create_default_context(cadata=tls_ca)
            except (ssl.SSLError, ValueError, TypeError) as exc:
                raise MachineUnavailableError(
                    f"Invalid TLS CA bundle for machine daemon '{self._base_url}': {exc}",
                    code="daemon_tls_error",
                ) from exc

        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx.Timeout(timeout_seconds, connect=10.0),
            verify=verify,
        )

    def _url(self, path: str) -> str:
        return f"{self._base_url}{path}"

    def _headers(
        self,
        *,
        auth: bool = True,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = dict(self._extra_headers)
        if self._host_override:
            headers["Host"] = self._host_override
        if auth:
            headers["Authorization"] = f"Bearer {self._control_token}"
        if extra:
            headers.update(extra)
        return headers

    def _check_response(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            raise _parse_daemon_error(resp)

    # ------------------------------------------------------------------
    # Health, Capabilities, State, & Ephemeral Reset
    # ------------------------------------------------------------------

    async def healthz(self) -> bool:
        """Probe unauthenticated ``GET /healthz``."""
        try:
            resp = await self._http.get().get(
                self._url("/healthz"), headers=self._headers(auth=False)
            )
            if resp.status_code != 200:
                return False
            data = resp.json()
            return isinstance(data, dict) and data.get("status") == "ok"
        except (httpx.HTTPError, ValueError):
            return False

    async def get_capabilities(self) -> DaemonCapabilities:
        """Query Bearer-authenticated ``GET /v1/capabilities``."""
        resp = await self._http.get().get(
            self._url("/v1/capabilities"),
            headers=self._headers(),
        )
        self._check_response(resp)
        body = resp.json()
        tunnel = body.get("tunnel") if isinstance(body.get("tunnel"), Mapping) else {}
        files = body.get("files") if isinstance(body.get("files"), Mapping) else {}
        oar = body.get("oar") if isinstance(body.get("oar"), Mapping) else {}
        extra = (
            body.get("extra_capabilities")
            if isinstance(body.get("extra_capabilities"), Mapping)
            else {}
        )
        return DaemonCapabilities(
            app_name=str(body.get("app_name") or ""),
            tunnel_enabled=bool(tunnel.get("enabled", False)),
            proxy_uds_enabled=bool(tunnel.get("proxy_uds_enabled", False)),
            files_enabled=bool(files.get("enabled", False)),
            files_mode=str(files["mode"]) if files.get("mode") else None,
            oar_enabled=bool(oar.get("enabled", False)),
            extra_capabilities=dict(extra),
        )

    async def get_state(self) -> DaemonState:
        """Query Bearer-authenticated ``GET /v1/state`` for active tunnel & OAR counts."""
        resp = await self._http.get().get(
            self._url("/v1/state"),
            headers=self._headers(),
        )
        self._check_response(resp)
        body = resp.json()
        return DaemonState(
            active_tunnels=int(body.get("active_tunnels", 0)),
            active_oar_sessions=int(body.get("active_oar_sessions", 0)),
        )

    async def reset_ephemeral(self, *, purge_oar_session_dirs: bool = True) -> ResetEphemeralResult:
        """Reset cloned tunnels & OAR state via Bearer ``POST /v1/reset-ephemeral``."""
        resp = await self._http.get().post(
            self._url("/v1/reset-ephemeral"),
            headers=self._headers(),
            json={"purge_oar_session_dirs": purge_oar_session_dirs},
        )
        self._check_response(resp)
        body = resp.json()
        return ResetEphemeralResult(
            reset=bool(body.get("reset", True)),
            tunnels_cleared=int(body.get("tunnels_cleared", 0)),
            oar_sessions_terminated=int(body.get("oar_sessions_terminated", 0)),
            oar_session_dirs_purged=bool(body.get("oar_session_dirs_purged", False)),
        )

    # ------------------------------------------------------------------
    # Tunnels (/v1/tunnels)
    # ------------------------------------------------------------------

    async def create_tunnel(
        self,
        *,
        thread_id: str = "",
        machine_id: str = "",
    ) -> TunnelDescriptor:
        """Allocate a Reverse-H2 ``TransportTunnel`` via ``POST /v1/tunnels``."""
        payload: dict[str, str] = {}
        if thread_id:
            payload["thread_id"] = thread_id
        if machine_id:
            payload["machine_id"] = machine_id
        resp = await self._http.get().post(
            self._url("/v1/tunnels"),
            headers=self._headers(),
            json=payload,
        )
        self._check_response(resp)
        body = resp.json()
        return TunnelDescriptor(
            tunnel_id=str(body["tunnel_id"]),
            token_file=str(body["token_file"]),
            proxy_url=str(body.get("proxy_url", "")),
            proxy_uds=str(body.get("proxy_uds", "")),
            created_at=str(body.get("created_at", "")),
        )

    async def delete_tunnel(self, tunnel_id: str) -> bool:
        """Idempotently delete a tunnel via ``DELETE /v1/tunnels/{tunnel_id}``."""
        encoded = urllib.parse.quote(tunnel_id, safe="")
        resp = await self._http.get().delete(
            self._url(f"/v1/tunnels/{encoded}"),
            headers=self._headers(),
        )
        self._check_response(resp)
        body = resp.json()
        return bool(body.get("deleted", False))

    # ------------------------------------------------------------------
    # Streaming Files (/v1/files/*)
    # ------------------------------------------------------------------

    async def list_files(self, path: str = ".") -> list[FileEntry]:
        """List directory entries via ``GET /v1/files/list``."""
        resp = await self._http.get().get(
            self._url("/v1/files/list"),
            params={"path": path},
            headers=self._headers(),
        )
        self._check_response(resp)
        body = resp.json()
        entries: list[FileEntry] = []
        for item in body.get("entries") or []:
            entries.append(
                FileEntry(
                    name=str(item["name"]),
                    path=str(item["path"]),
                    is_dir=bool(item["is_dir"]),
                    size=int(item["size"]),
                    mode=str(item.get("mode", "")),
                    mod_time=str(item.get("mod_time", "")),
                )
            )
        return entries

    async def read_file_with_meta(
        self,
        path: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> FileReadResult:
        """Read bounded bytes via ``GET /v1/files/read`` and compute exact ``truncated``."""
        params: dict[str, str] = {"path": path}
        if offset:
            params["offset"] = str(offset)
        if limit is not None:
            params["limit"] = str(limit)
        resp = await self._http.get().get(
            self._url("/v1/files/read"),
            params=params,
            headers=self._headers(),
        )
        self._check_response(resp)
        raw_total = resp.headers.get("x-file-size")
        total_size: int | None = None
        if raw_total is not None:
            try:
                total_size = int(raw_total)
            except ValueError:
                total_size = None
        data = resp.content
        truncated = total_size is not None and (offset + len(data)) < total_size
        return FileReadResult(content=data, total_size=total_size, truncated=truncated)

    async def read_file(
        self,
        path: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> bytes:
        """Read bounded bytes via ``GET /v1/files/read``."""
        res = await self.read_file_with_meta(path, offset=offset, limit=limit)
        return res.content

    async def write_file(
        self,
        path: str,
        data: bytes,
        *,
        mkdir: bool = False,
    ) -> FileWriteResult:
        """Atomically write bytes via ``PUT /v1/files/write``."""
        params: dict[str, str] = {"path": path, "mkdir": "true" if mkdir else "false"}
        resp = await self._http.get().put(
            self._url("/v1/files/write"),
            params=params,
            headers=self._headers(extra={"Content-Type": "application/octet-stream"}),
            content=data,
        )
        self._check_response(resp)
        body = resp.json()
        return FileWriteResult(
            path=str(body["path"]),
            bytes_written=int(body["bytes_written"]),
        )

    async def upload_file(
        self,
        path: str | None,
        data: bytes | AsyncIterator[bytes],
        *,
        filename: str | None = None,
        mkdir: bool = False,
        multipart: bool = True,
    ) -> FileWriteResult:
        """Upload file via ``POST /v1/files/upload`` (multipart or raw streaming body)."""
        params: dict[str, str] = {"mkdir": "true" if mkdir else "false"}
        if path is not None:
            params["path"] = path

        if multipart:
            raw_bytes = await _collect_bytes(data)
            part_name = filename or (PurePosixPath(path).name if path else "upload.bin")
            resp = await self._http.get().post(
                self._url("/v1/files/upload"),
                params=params,
                headers=self._headers(),
                files={"file": (part_name, raw_bytes, "application/octet-stream")},
            )
        else:
            if not path:
                raise MachineConfigError("path is required for non-multipart upload_file")
            resp = await self._http.get().post(
                self._url("/v1/files/upload"),
                params=params,
                headers=self._headers(extra={"Content-Type": "application/octet-stream"}),
                content=data,
            )
        self._check_response(resp)
        body = resp.json()
        return FileWriteResult(
            path=str(body["path"]),
            bytes_written=int(body["bytes_written"]),
        )

    async def download_file(self, path: str) -> AsyncIterator[bytes]:
        """Stream file bytes via ``GET /v1/files/download``."""
        async with self._http.get().stream(
            "GET",
            self._url("/v1/files/download"),
            params={"path": path},
            headers=self._headers(),
        ) as resp:
            if resp.status_code >= 400:
                raw_err = await resp.aread()
                raise _parse_daemon_error(resp, raw_err)
            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield chunk

    # ------------------------------------------------------------------
    # OAR Control (/v1/oar/sessions/*)
    # ------------------------------------------------------------------

    async def create_oar_session(
        self,
        *,
        thread_id: str,
        tunnel_id: str,
        oar_runtime: str = "",
        harness_session_id: str = "",
        cwd: str = "",
        env: Mapping[str, str] | None = None,
    ) -> OarSessionDescriptor:
        """Spawn a Machine-local OAR runner via ``POST /v1/oar/sessions``."""
        payload: dict[str, Any] = {
            "thread_id": thread_id,
            "tunnel_id": tunnel_id,
        }
        if oar_runtime:
            payload["oar_runtime"] = oar_runtime
        if harness_session_id:
            payload["harness_session_id"] = harness_session_id
        if cwd:
            payload["cwd"] = cwd
        if env:
            payload["env"] = dict(env)

        resp = await self._http.get().post(
            self._url("/v1/oar/sessions"),
            headers=self._headers(),
            json=payload,
        )
        self._check_response(resp)
        body = resp.json()
        return OarSessionDescriptor(
            session_id=str(body["session_id"]),
            thread_id=str(body["thread_id"]),
            tunnel_id=str(body["tunnel_id"]),
            session_dir=str(body["session_dir"]),
            pid=int(body["pid"]),
            pgid=int(body["pgid"]),
            status=str(body["status"]),
        )

    async def _oar_action(
        self,
        session_id: str,
        action: str,
        *,
        response_key: str,
        payload: Mapping[str, Any] | None = None,
        send_body: bool = True,
    ) -> bool:
        encoded = urllib.parse.quote(session_id, safe="")
        kwargs: dict[str, Any] = {"headers": self._headers()}
        if send_body:
            kwargs["json"] = dict(payload) if payload is not None else {}
        resp = await self._http.get().post(
            self._url(f"/v1/oar/sessions/{encoded}/{action}"),
            **kwargs,
        )
        self._check_response(resp)
        body = resp.json()
        return bool(body.get(response_key, False))

    async def oar_prompt(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        """Send a ``prompt`` command to an active OAR session."""
        return await self._oar_action(
            session_id, "prompt", response_key="accepted", payload=payload
        )

    async def oar_steer(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        """Send a ``steer`` command to an active OAR session."""
        return await self._oar_action(session_id, "steer", response_key="accepted", payload=payload)

    async def oar_compact(
        self, session_id: str, payload: Mapping[str, Any] | None = None
    ) -> bool:
        """Send a ``compact`` command to an active OAR session."""
        return await self._oar_action(
            session_id, "compact", response_key="accepted", payload=payload
        )

    async def oar_abort(self, session_id: str) -> bool:
        """Abort an OAR session via ``POST /v1/oar/sessions/{id}/abort``."""
        return await self._oar_action(
            session_id, "abort", response_key="aborted", send_body=False
        )

    async def stream_oar_events(
        self,
        session_id: str,
        *,
        after_seq: int | None = None,
        last_event_id: str | None = None,
    ) -> AsyncIterator[OarEvent]:
        """Stream ordered SSE records from ``GET /v1/oar/sessions/{id}/events``."""
        encoded = urllib.parse.quote(session_id, safe="")
        params: dict[str, str] = {}
        if after_seq is not None:
            params["after_seq"] = str(after_seq)
        extra: dict[str, str] = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            extra["Last-Event-ID"] = last_event_id

        stream_timeout = httpx.Timeout(None, connect=10.0, write=30.0, pool=10.0)
        async with self._http.get().stream(
            "GET",
            self._url(f"/v1/oar/sessions/{encoded}/events"),
            params=params,
            headers=self._headers(extra=extra),
            timeout=stream_timeout,
        ) as resp:
            if resp.status_code >= 400:
                raw_err = await resp.aread()
                raise _parse_daemon_error(resp, raw_err)

            event_id_raw: str | None = None
            event_type: str = "message"
            data_lines: list[str] = []

            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r\n")
                if not line:
                    if data_lines:
                        yield _build_oar_event(event_id_raw, event_type, "\n".join(data_lines))
                        data_lines = []
                    event_id_raw = None
                    event_type = "message"
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("id:"):
                    event_id_raw = line.removeprefix("id:").strip()
                elif line.startswith("event:"):
                    event_type = line.removeprefix("event:").strip() or "message"
                elif line.startswith("data:"):
                    value = line.removeprefix("data:")
                    if value.startswith(" "):
                        value = value[1:]
                    data_lines.append(value)

            if data_lines:
                yield _build_oar_event(event_id_raw, event_type, "\n".join(data_lines))

    async def delete_oar_session(self, session_id: str, *, cleanup: bool = False) -> bool:
        """Idempotently delete an OAR session via ``DELETE /v1/oar/sessions/{id}``."""
        encoded = urllib.parse.quote(session_id, safe="")
        resp = await self._http.get().delete(
            self._url(f"/v1/oar/sessions/{encoded}"),
            params={"cleanup": "true" if cleanup else "false"},
            headers=self._headers(),
        )
        self._check_response(resp)
        body = resp.json()
        return bool(body.get("deleted", False))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """Close owned HTTP pools (never closes caller-injected clients)."""
        await self._http.aclose()

    async def __aenter__(self) -> MachineDaemonClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()


def _build_oar_event(event_id_raw: str | None, event_type: str, raw_data: str) -> OarEvent:
    seq = 0
    if event_id_raw:
        try:
            seq = int(event_id_raw)
        except ValueError:
            seq = 0
    parsed: Any
    try:
        parsed = json.loads(raw_data)
    except ValueError:
        parsed = raw_data
    return OarEvent(seq=seq, event_type=event_type, data=parsed, raw_data=raw_data)


__all__ = [
    "DaemonCapabilities",
    "DaemonState",
    "FileReadResult",
    "FileWriteResult",
    "MachineDaemonClient",
    "OarEvent",
    "OarSessionDescriptor",
    "ResetEphemeralResult",
    "TunnelDescriptor",
]
