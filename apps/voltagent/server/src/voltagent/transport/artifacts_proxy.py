"""Worker-side ``/artifacts/*`` namespace-scoped streaming ``ArtifactStore`` proxy.

Implements Design 04 §4, Design 06 §1.2, and Proposal §3.5:
- Binds every upload and download strictly to ``(TunnelContext.namespace,
  TunnelContext.resource_group_id)``, ignoring any caller-supplied namespace or
  resource-group hints.
- ``POST /artifacts/upload`` (query params ``filename``, ``mime``): persists
  immutably via ``ArtifactStore`` and returns
  ``201 {"artifact_uri", "size", "sha256", "filename", "mime"}``.
- ``GET /artifacts/download?uri=<artifact_uri>`` and ``GET /artifacts/{artifact_id}``:
  reads strictly within ``TunnelContext.namespace`` (``404`` for missing or
  cross-namespace artifacts) and streams bytes with ``Content-Type`` and
  ``Content-Length``. Supports host-customized URI schemes (``<scheme>://<id>``)
  for custom ``ArtifactStore`` SPI plugins while enforcing strict ``artifact://``
  single-segment validation for ``LocalFsArtifactStore``.
- Mid-stream download errors after response headers are sent are re-raised so
  Reverse-H2 resets the stream rather than emitting a clean truncated HTTP 200.
"""

from __future__ import annotations

import functools
import hashlib
import re
import urllib.parse
from typing import Any

import anyio
import httpx

from voltagent.spi.plumbing import ManagedAsyncClient
from voltagent.spi.protocols import ArtifactStore
from voltagent.spi.standalone import LocalFsArtifactStore
from voltagent.storage.ids import new_artifact_uri

from ._asgi import (
    ClientDisconnectedError,
    PayloadTooLargeError,
    read_bounded_body,
    require_tunnel_context,
)
from .context import TunnelContext
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

_SCHEME_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*$")


def _validate_single_segment(raw: str) -> str | None:
    if not raw or raw in (".", "..") or "/" in raw or "\\" in raw or "\x00" in raw:
        return None
    return raw


def _validate_artifact_uri(uri: str, *, require_artifact_scheme: bool) -> str | None:
    if "://" not in uri or "\x00" in uri or "\\" in uri or any(ch.isspace() for ch in uri):
        return None
    scheme, _, rest = uri.partition("://")
    if require_artifact_scheme:
        if scheme != "artifact":
            return None
        return uri if _validate_single_segment(rest) is not None else None

    if not _SCHEME_PATTERN.match(scheme.lower()):
        return None
    if not rest:
        return None
    segments = rest.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    return uri


class ArtifactsProxyApp:
    """ASGI proxy exposing namespace-isolated ``/artifacts/*`` backed by ``ArtifactStore``."""

    def __init__(
        self,
        artifact_store: ArtifactStore,
        *,
        client: httpx.AsyncClient | None = None,
        max_upload_bytes: int = 64 * 1024 * 1024,
        chunk_size: int = 65536,
        timeout_seconds: float = 120.0,
    ) -> None:
        self._store = artifact_store
        self._max_upload_bytes = max_upload_bytes
        self._chunk_size = max(1024, chunk_size)
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx.Timeout(timeout_seconds, connect=10.0),
        )

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        ctx = await require_tunnel_context(scope, send)
        if ctx is None:
            return

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "")
        query_str = bytes(scope.get("query_string") or b"").decode("utf-8", errors="replace")
        params = urllib.parse.parse_qs(query_str, keep_blank_values=False)

        if path == "/artifacts/upload":
            if method != "POST":
                await send_json_response(
                    send,
                    405,
                    {"error": "method_not_allowed", "message": "POST required for upload"},
                )
                return
            await self._handle_upload(ctx, params, receive, send)
            return

        if path == "/artifacts/download":
            if method != "GET":
                await send_json_response(
                    send,
                    405,
                    {"error": "method_not_allowed", "message": "GET required for download"},
                )
                return
            uri_list = params.get("uri")
            raw_uri = uri_list[0] if uri_list else ""
            if not raw_uri:
                await send_json_response(
                    send,
                    400,
                    {"error": "invalid_param", "message": "'uri' query parameter is required"},
                )
                return
            await self._handle_download(ctx, raw_uri, send)
            return

        # Convenience normalization: GET /artifacts/{artifact_id} -> artifact://{artifact_id}
        if path.startswith("/artifacts/"):
            rest = path.removeprefix("/artifacts/")
            if rest and "/" not in rest:
                if method != "GET":
                    await send_json_response(
                        send,
                        405,
                        {"error": "method_not_allowed", "message": "GET required for download"},
                    )
                    return
                await self._handle_download(ctx, f"artifact://{rest}", send)
                return

        await send_json_response(
            send, 404, {"error": "not_found", "message": f"unknown artifacts route: {path}"}
        )

    async def _handle_upload(
        self,
        ctx: TunnelContext,
        params: dict[str, list[str]],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        raw_filename = (params.get("filename") or ["artifact.bin"])[0]
        filename = _validate_single_segment(raw_filename)
        if filename is None:
            await send_json_response(
                send,
                400,
                {"error": "invalid_filename", "message": f"invalid filename {raw_filename!r}"},
            )
            return
        mime = (
            (params.get("mime") or ["application/octet-stream"])[0].strip()
            or "application/octet-stream"
        )

        try:
            data = await read_bounded_body(receive, self._max_upload_bytes)
        except ClientDisconnectedError:
            return
        except PayloadTooLargeError:
            await send_json_response(
                send,
                413,
                {
                    "error": "payload_too_large",
                    "message": f"artifact upload exceeds {self._max_upload_bytes} bytes",
                },
            )
            return

        digest = hashlib.sha256(data).hexdigest()

        if isinstance(self._store, LocalFsArtifactStore):
            artifact_uri = new_artifact_uri()
            artifact_id = artifact_uri.removeprefix("artifact://")
            try:
                await anyio.to_thread.run_sync(
                    functools.partial(
                        self._store.write_blob,
                        namespace=ctx.namespace,
                        resource_group_id=ctx.resource_group_id,
                        artifact_id=artifact_id,
                        data=data,
                        filename=filename,
                        mime=mime,
                    )
                )
            except Exception as exc:
                await send_json_response(
                    send,
                    500,
                    {"error": "artifact_upload_failed", "message": str(exc)},
                )
                return
        else:
            try:
                descriptor = await self._store.issue_upload_url(
                    namespace=ctx.namespace,
                    resource_group_id=ctx.resource_group_id,
                    filename=filename,
                    mime=mime,
                )
                artifact_uri = descriptor["artifact_uri"]
                upload_url = descriptor["upload_url"]
                upload_method = descriptor.get("method", "PUT").upper()
                resp = await self._http.get().request(
                    upload_method,
                    upload_url,
                    content=data,
                    headers={"Content-Type": mime},
                )
                resp.raise_for_status()
            except Exception as exc:
                await send_json_response(
                    send,
                    502,
                    {"error": "artifact_upload_failed", "message": str(exc)},
                )
                return

        await send_json_response(
            send,
            201,
            {
                "artifact_uri": artifact_uri,
                "size": len(data),
                "sha256": digest,
                "filename": filename,
                "mime": mime,
            },
        )

    async def _handle_download(
        self,
        ctx: TunnelContext,
        raw_uri: str,
        send: ASGISend,
    ) -> None:
        is_local_fs = isinstance(self._store, LocalFsArtifactStore)
        validated_uri = _validate_artifact_uri(raw_uri, require_artifact_scheme=is_local_fs)
        if validated_uri is None:
            await send_json_response(
                send,
                400,
                {"error": "invalid_uri", "message": f"invalid artifact URI: {raw_uri!r}"},
            )
            return

        if isinstance(self._store, LocalFsArtifactStore):
            try:
                data, meta = await anyio.to_thread.run_sync(
                    functools.partial(
                        self._store.read_blob,
                        namespace=ctx.namespace,
                        artifact_uri=validated_uri,
                    )
                )
            except FileNotFoundError:
                await send_json_response(
                    send,
                    404,
                    {
                        "error": "artifact_not_found",
                        "message": f"artifact '{validated_uri}' not found",
                    },
                )
                return
            except ValueError as exc:
                await send_json_response(send, 400, {"error": "invalid_uri", "message": str(exc)})
                return

            content_type = str(meta.get("mime") or "application/octet-stream")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", content_type.encode("latin-1")),
                        (b"content-length", str(len(data)).encode("ascii")),
                    ],
                }
            )
            if not data:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            for offset in range(0, len(data), self._chunk_size):
                chunk = data[offset : offset + self._chunk_size]
                more = (offset + self._chunk_size) < len(data)
                await send({"type": "http.response.body", "body": chunk, "more_body": more})
            return

        # Remote ArtifactStore SPI (e.g. S3ArtifactStore or custom host plugin).
        try:
            download_url = await self._store.issue_download_url(
                namespace=ctx.namespace,
                artifact_uri=validated_uri,
            )
        except FileNotFoundError:
            await send_json_response(
                send,
                404,
                {
                    "error": "artifact_not_found",
                    "message": f"artifact '{validated_uri}' not found",
                },
            )
            return
        except ValueError as exc:
            await send_json_response(send, 400, {"error": "invalid_uri", "message": str(exc)})
            return

        response_started = False
        try:
            async with self._http.get().stream(
                "GET",
                download_url,
                headers={"accept-encoding": "identity"},
            ) as upstream_resp:
                if upstream_resp.status_code == 404:
                    await send_json_response(
                        send,
                        404,
                        {
                            "error": "artifact_not_found",
                            "message": f"artifact '{validated_uri}' not found",
                        },
                    )
                    return
                upstream_resp.raise_for_status()
                upstream_ct = (
                    upstream_resp.headers.get("content-type") or "application/octet-stream"
                )
                headers: list[tuple[bytes, bytes]] = [
                    (b"content-type", upstream_ct.encode("latin-1"))
                ]
                if (
                    "content-length" in upstream_resp.headers
                    and "content-encoding" not in upstream_resp.headers
                ):
                    headers.append(
                        (
                            b"content-length",
                            upstream_resp.headers["content-length"].encode("ascii"),
                        )
                    )
                await send({"type": "http.response.start", "status": 200, "headers": headers})
                response_started = True
                async for chunk in upstream_resp.aiter_bytes():
                    if chunk:
                        await send(
                            {
                                "type": "http.response.body",
                                "body": chunk,
                                "more_body": True,
                            }
                        )
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        except httpx.HTTPError as exc:
            if response_started:
                raise
            await send_json_response(
                send,
                502,
                {"error": "artifact_download_failed", "message": str(exc)},
            )

    async def aclose(self) -> None:
        """Close the owned HTTP client pool (never closes caller-injected clients)."""
        await self._http.aclose()


__all__ = ["ArtifactsProxyApp"]
