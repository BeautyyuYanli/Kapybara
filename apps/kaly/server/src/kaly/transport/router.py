"""ASGI Transport Router and double-decode path-traversal security gate (Design 06 §1.3).

Every request entering the Worker-side Reverse-H2 transport passes through
``DoubleDecodeTraversalMiddleware`` before strict prefix dispatch in
``TransportRouter``:
- ``/llm/*`` -> ``LlmProxyApp``
- ``/mcp/runtime`` (exact or trailing slash) -> ``RuntimeMcpApp``
- ``/mcp/ext/{server_id}`` (and subpaths) -> ``ExternalMcpProxyApp``
- ``/artifacts/*`` -> ``ArtifactsProxyApp``
- ``/host/*`` -> optional host-mounted ``host_asgi_app`` (stripping ``/host`` into
  ``root_path``), returning ``404`` when disabled.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

from .reverse_h2 import ASGIApp, ASGIReceive, ASGISend


async def send_json_response(
    send: ASGISend,
    status: int,
    payload: Any,
    *,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    """Send a compact JSON HTTP response over an ASGI ``send`` channel."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _check_path_safety(raw_path_text: str | None, decoded_path: str) -> tuple[int, str, str] | None:
    """Inspect ``raw_path`` and ``path`` across up to 3 URL-decode passes.

    Returns ``(status_code, error_code, message)`` on violation, or ``None`` if safe.
    """
    candidates: list[str] = []
    if raw_path_text is not None:
        candidates.append(raw_path_text)
    candidates.append(decoded_path)

    for candidate in candidates:
        current = candidate
        for _pass in range(4):
            low = current.lower()
            if "\x00" in current or "%00" in low:
                return (400, "invalid_path", "path contains forbidden NUL byte")
            if "\\" in current or "%5c" in low:
                return (403, "path_traversal", "path contains forbidden backslash")
            if "%2f" in low:
                return (403, "path_traversal", "path contains forbidden encoded slash")
            if "%2e" in low:
                return (403, "path_traversal", "path contains forbidden encoded dot")
            if ".." in current.split("/"):
                return (403, "path_traversal", "path contains forbidden parent traversal segment")
            next_val = urllib.parse.unquote(current)
            if next_val == current:
                break
            current = next_val

    return None


class DoubleDecodeTraversalMiddleware:
    """ASGI middleware rejecting NUL, backslash, encoded slash/dot, and ``..``."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        raw_path_obj = scope.get("raw_path")
        raw_path_text: str | None = None
        if isinstance(raw_path_obj, (bytes, bytearray)):
            raw_path_text = bytes(raw_path_obj).decode("latin-1")
        elif isinstance(raw_path_obj, str):
            raw_path_text = raw_path_obj

        decoded_path = str(scope.get("path") or "/")
        violation = _check_path_safety(raw_path_text, decoded_path)
        if violation is not None:
            status_code, error_code, message = violation
            await send_json_response(
                send,
                status_code,
                {"error": error_code, "message": message},
            )
            return

        await self._app(scope, receive, send)


class TransportRouter:
    """Prefix-dispatched ASGI Transport Router protected by ``DoubleDecodeTraversalMiddleware``."""

    def __init__(
        self,
        *,
        llm_app: ASGIApp | None = None,
        runtime_mcp_app: ASGIApp | None = None,
        ext_mcp_app: ASGIApp | None = None,
        artifacts_app: ASGIApp | None = None,
        host_asgi_app: ASGIApp | None = None,
    ) -> None:
        self._llm_app = llm_app
        self._runtime_mcp_app = runtime_mcp_app
        self._ext_mcp_app = ext_mcp_app
        self._artifacts_app = artifacts_app
        self._host_asgi_app = host_asgi_app
        self._guarded: ASGIApp = DoubleDecodeTraversalMiddleware(self._dispatch)

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        await self._guarded(scope, receive, send)

    async def _dispatch(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        if scope.get("type") != "http":
            await send_json_response(
                send, 404, {"error": "not_found", "message": "unsupported ASGI scope type"}
            )
            return

        path = str(scope.get("path") or "/")

        if path == "/llm" or path.startswith("/llm/"):
            if self._llm_app is None:
                await send_json_response(
                    send, 404, {"error": "not_found", "message": "llm proxy route is not mounted"}
                )
                return
            await self._llm_app(scope, receive, send)
            return

        if path == "/mcp/runtime" or path == "/mcp/runtime/":
            if self._runtime_mcp_app is None:
                await send_json_response(
                    send,
                    404,
                    {"error": "not_found", "message": "runtime MCP route is not mounted"},
                )
                return
            await self._runtime_mcp_app(scope, receive, send)
            return

        if path.startswith("/mcp/ext/") and len(path) > len("/mcp/ext/"):
            if self._ext_mcp_app is None:
                await send_json_response(
                    send,
                    404,
                    {"error": "not_found", "message": "external MCP proxy route is not mounted"},
                )
                return
            await self._ext_mcp_app(scope, receive, send)
            return

        if path == "/artifacts" or path.startswith("/artifacts/"):
            if self._artifacts_app is None:
                await send_json_response(
                    send,
                    404,
                    {"error": "not_found", "message": "artifacts proxy route is not mounted"},
                )
                return
            await self._artifacts_app(scope, receive, send)
            return

        if path == "/host" or path.startswith("/host/"):
            if self._host_asgi_app is None:
                await send_json_response(
                    send,
                    404,
                    {"error": "not_found", "message": "host route is not enabled"},
                )
                return
            child_scope = dict(scope)
            existing_root = str(scope.get("root_path") or "").rstrip("/")
            child_scope["root_path"] = f"{existing_root}/host"
            stripped_path = path.removeprefix("/host")
            child_scope["path"] = stripped_path if stripped_path else "/"
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, (bytes, bytearray)):
                raw_bytes = bytes(raw_path)
                if raw_bytes.startswith(b"/host"):
                    rem = raw_bytes[len(b"/host") :]
                    child_scope["raw_path"] = rem if rem else b"/"
            await self._host_asgi_app(child_scope, receive, send)
            return

        await send_json_response(
            send,
            404,
            {"error": "not_found", "message": f"unregistered transport route: {path}"},
        )


__all__ = [
    "DoubleDecodeTraversalMiddleware",
    "TransportRouter",
    "send_json_response",
]
