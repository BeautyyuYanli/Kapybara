"""Worker-side ``/mcp/ext/{server_id}`` zero-secrets upstream MCP forwarding proxy.

Implements Design 06 §2.2 and Proposal §3.5:
- Resolves ``server_id`` strictly from ``TunnelContext.mcp_servers`` (``404`` if
  unconfigured).
- Strips sandbox-supplied auth and forwarding/hop-by-hop headers before upstream
  forwarding, then applies headers in precedence order:
  1. Filtered non-sensitive client headers (with ``accept-encoding: identity``).
  2. Static ``server.headers`` (overriding any colliding client headers).
  3. Secret resolved by ``server.credential_key`` from
     ``TunnelContext.ephemeral_credentials`` (exact key first, then dotted path
     traversal; fails closed with HTTP ``503`` if missing/empty).
- Streams ``POST``, ``GET`` (SSE, read timeout disabled), and ``DELETE`` over
  ``ManagedAsyncClient`` with zero buffering; mid-stream upstream errors after
  response headers are sent are re-raised so Reverse-H2 resets the stream cleanly.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from voltagent.spi.plumbing import ManagedAsyncClient

from ._asgi import (
    STRIPPED_REQUEST_HEADERS,
    ClientDisconnectedError,
    PayloadTooLargeError,
    filter_request_headers,
    read_bounded_body,
    require_tunnel_context,
    stream_upstream_http,
)
from .context import ExternalMcpServerConfig
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

_ALLOWED_METHODS: frozenset[str] = frozenset({"POST", "GET", "DELETE"})


def _lookup_credential(credentials: Mapping[str, Any], key: str) -> Any:
    """Resolve ``key`` by exact lookup first, then dot-separated nested mapping traversal."""
    if key in credentials:
        return credentials[key]
    current: Any = credentials
    for part in key.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def _inject_secret_headers(headers: dict[str, str], secret: Any) -> bool:
    """Inject resolved secret into ``headers``; returns ``False`` if secret is empty/invalid."""
    if isinstance(secret, str):
        cleaned = secret.strip()
        if not cleaned:
            return False
        if cleaned.lower().startswith(("bearer ", "basic ", "token ")):
            headers["authorization"] = cleaned
        else:
            headers["authorization"] = f"Bearer {cleaned}"
        return True
    if isinstance(secret, Mapping):
        if not secret:
            return False
        injected = False
        for k, v in secret.items():
            if not isinstance(v, str) or not v.strip():
                continue
            low = str(k).lower()
            if low in ("token", "access_token", "bearer_token", "api_key"):
                headers.setdefault("authorization", f"Bearer {v.strip()}")
            else:
                headers[low] = v.strip()
            injected = True
        return injected
    return False


def _build_upstream_url(
    server: ExternalMcpServerConfig,
    subpath: str,
    query_bytes: bytes,
) -> str:
    base = server.url.rstrip("/")
    url = f"{base}/{subpath.lstrip('/')}" if subpath else base
    if query_bytes:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{query_bytes.decode('latin-1')}"
    return url


class ExternalMcpProxyApp:
    """Zero-secrets ASGI streaming proxy for ``/mcp/ext/{server_id}[/...]``."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        max_request_body_bytes: int = 4 * 1024 * 1024,
        default_timeout_seconds: float = 60.0,
    ) -> None:
        self._max_request_body_bytes = max_request_body_bytes
        self._default_timeout_seconds = max(1.0, default_timeout_seconds)
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx.Timeout(
                None, connect=10.0, write=self._default_timeout_seconds, pool=10.0
            ),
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

        method = str(scope.get("method") or "POST").upper()
        if method not in _ALLOWED_METHODS:
            await send_json_response(
                send,
                405,
                {"error": "method_not_allowed", "message": f"method {method} not allowed"},
            )
            return

        path = str(scope.get("path") or "")
        if not path.startswith("/mcp/ext/"):
            await send_json_response(
                send, 404, {"error": "not_found", "message": f"invalid external MCP route: {path}"}
            )
            return

        remainder = path.removeprefix("/mcp/ext/")
        server_id, _, subpath = remainder.partition("/")
        server = ctx.mcp_servers.get(server_id)
        if server is None:
            await send_json_response(
                send,
                404,
                {
                    "error": "mcp_server_not_found",
                    "message": f"external MCP server '{server_id}' is not configured",
                },
            )
            return

        body = b""
        if method == "POST":
            try:
                body = await read_bounded_body(receive, self._max_request_body_bytes)
            except ClientDisconnectedError:
                return
            except PayloadTooLargeError:
                await send_json_response(
                    send,
                    413,
                    {
                        "error": "payload_too_large",
                        "message": f"MCP request body exceeds {self._max_request_body_bytes} bytes",
                    },
                )
                return

        upstream_headers = filter_request_headers(scope, STRIPPED_REQUEST_HEADERS)
        # Prevent upstream gzip buffering on SSE streams.
        upstream_headers["accept-encoding"] = "identity"

        # Inject server-configured static headers.
        for k, v in server.headers.items():
            upstream_headers[k.lower()] = v

        # Inject secret from Worker-memory ephemeral_credentials if credential_key is declared.
        if server.credential_key is not None:
            secret = _lookup_credential(ctx.ephemeral_credentials, server.credential_key)
            if secret is None or not _inject_secret_headers(upstream_headers, secret):
                await send_json_response(
                    send,
                    503,
                    {
                        "error": "credentials_unavailable",
                        "message": (
                            f"credential '{server.credential_key}' unavailable for "
                            f"external MCP server '{server_id}'"
                        ),
                    },
                )
                return

        query_bytes = bytes(scope.get("query_string") or b"")
        target_url = _build_upstream_url(server, subpath, query_bytes)
        effective_timeout = (
            server.timeout_seconds
            if server.timeout_seconds > 0
            else self._default_timeout_seconds
        )
        req_timeout = httpx.Timeout(
            None if method == "GET" else effective_timeout,
            connect=min(10.0, effective_timeout),
            write=effective_timeout,
            pool=10.0,
        )

        await stream_upstream_http(
            self._http.get(),
            method=method,
            target_url=target_url,
            headers=upstream_headers,
            body=body,
            send=send,
            request_timeout=req_timeout,
            error_label="upstream MCP",
        )

    async def aclose(self) -> None:
        """Close the owned HTTP client pool (never closes caller-injected clients)."""
        await self._http.aclose()


__all__ = ["ExternalMcpProxyApp"]
