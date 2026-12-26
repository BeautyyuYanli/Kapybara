"""Worker-side ``/mcp/ext/{server_id}`` zero-secrets upstream MCP forwarding proxy.

Implements Design 06 §2.2–2.3 and Proposal §3.5:
- Resolves ``server_id`` strictly from ``TunnelContext.mcp_servers`` (``404`` if
  unconfigured).
- Enforces binary ``TunnelContext.tool_policies`` on JSON-RPC 2.0 ``tools/call``
  requests before forwarding upstream (default ``"allow"``; explicit ``"deny"``
  fails closed with ``CallToolResult(isError=True, {"error": "policy_denied"})``),
  resolving keys in precedence order:
  ``{server_id}:{tool_name}``, ``{server_id}__{tool_name}``,
  ``{server_id}.{tool_name}``, ``{server_id}/{tool_name}``,
  ``ext_mcp:{server_id}:{tool_name}``, ``{server_id}:*``, ``{tool_name}``.
- Correlates caller ``tool_call_id`` in precedence ``X-Tool-Call-Id`` >
  ``params.tool_call_id`` > ``params._meta.tool_call_id`` (falling back to a
  fresh ``ext_tc_*`` ID) and notifies an optional ``ExternalMcpObserver`` so
  ``OarTurnDriver`` records two-phase ``ToolEffect`` and faithful ``tool_call``
  / ``tool_result`` (``origin="ext_mcp"``) trajectory events without buffering
  streams (teeing at most ``_MAX_OBSERVED_RESPONSE_BYTES`` = 4 MiB of response
  body for outcome decoding).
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

import json
from collections.abc import Mapping
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

from kaly.spi.plumbing import ManagedAsyncClient
from kaly.storage.ids import new_id

from ._asgi import (
    STRIPPED_REQUEST_HEADERS,
    ClientDisconnectedError,
    PayloadTooLargeError,
    extract_mcp_tool_call_id,
    filter_request_headers,
    make_mcp_tool_result,
    mcp_rpc_result,
    read_bounded_body,
    require_tunnel_context,
    stream_upstream_http,
)
from .context import ExternalMcpServerConfig, ToolPolicyDecision, TunnelContext
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

_ALLOWED_METHODS: frozenset[str] = frozenset({"POST", "GET", "DELETE"})
_MAX_OBSERVED_RESPONSE_BYTES = 4 * 1024 * 1024


@runtime_checkable
class ExternalMcpObserver(Protocol):
    """Optional trajectory & ``ToolEffect`` observer for proxied ``/mcp/ext/*`` tool calls."""

    async def on_tool_denied(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        tool_call_id: str,
    ) -> None:
        """Record a ``policy_denied`` external MCP tool call."""
        ...

    async def on_tool_start(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        tool_call_id: str,
    ) -> None:
        """Record ``ToolEffect(started)`` + ``tool_call(origin='ext_mcp')`` before forwarding."""
        ...

    async def on_tool_finish(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        tool_call_id: str,
        status: Literal["completed", "failed"],
        output: Any,
    ) -> None:
        """Record ``ToolEffect`` finish + ``tool_result`` after upstream completes or fails."""
        ...


def _parse_ext_tools_call(
    scope: Mapping[str, Any], body: bytes
) -> tuple[Any, str, dict[str, Any], str] | None:
    """Return ``(req_id, tool_name, arguments, tool_call_id)`` if ``body`` is ``tools/call``."""
    if not body:
        return None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, Mapping) or parsed.get("method") != "tools/call":
        return None
    params = parsed.get("params")
    if not isinstance(params, Mapping):
        return None
    tool_name = params.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    raw_args = params.get("arguments")
    arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    tool_call_id = extract_mcp_tool_call_id(scope, params) or new_id("ext_tc")
    return parsed.get("id"), tool_name, arguments, tool_call_id


def _resolve_ext_tool_policy(
    ctx: TunnelContext, server_id: str, tool_name: str
) -> ToolPolicyDecision:
    """Resolve binary policy for an external MCP tool (defaults to ``"allow"``).

    Evaluates ``ctx.tool_policies`` in precedence order:
    1. ``"{server_id}:{tool_name}"``
    2. ``"{server_id}__{tool_name}"``
    3. ``"{server_id}.{tool_name}"``
    4. ``"{server_id}/{tool_name}"``
    5. ``"ext_mcp:{server_id}:{tool_name}"``
    6. ``"{server_id}:*"``
    7. ``"{tool_name}"``
    """
    policies = ctx.tool_policies
    for key in (
        f"{server_id}:{tool_name}",
        f"{server_id}__{tool_name}",
        f"{server_id}.{tool_name}",
        f"{server_id}/{tool_name}",
        f"ext_mcp:{server_id}:{tool_name}",
        f"{server_id}:*",
        tool_name,
    ):
        raw = policies.get(key)
        if raw in ("allow", "deny"):
            return raw  # type: ignore[return-value]
    return "allow"


def _extract_ext_mcp_outcome(
    status_code: int, raw_body: bytes
) -> tuple[Literal["completed", "failed"], Any]:
    """Decode captured JSON/SSE MCP response into ``(status, output)``."""
    text = raw_body.decode("utf-8", errors="replace").strip()
    decoded: Any = None
    if text:
        try:
            decoded = json.loads(text)
        except ValueError:
            # Handle Streamable HTTP SSE single/multi-event payload (`data: {...}`).
            for line in reversed(text.splitlines()):
                stripped = line.strip()
                if stripped.startswith("data:"):
                    candidate = stripped.removeprefix("data:").strip()
                    try:
                        decoded = json.loads(candidate)
                        break
                    except ValueError:
                        continue

    if status_code >= 400 or status_code == 0:
        fallback_err: Any = (
            decoded if decoded is not None else {"status_code": status_code, "body": text}
        )
        return "failed", fallback_err

    if isinstance(decoded, Mapping):
        if "error" in decoded and decoded["error"] is not None:
            return "failed", decoded["error"]
        result = decoded.get("result")
        if isinstance(result, Mapping):
            is_err = bool(result.get("isError"))
            return ("failed" if is_err else "completed"), dict(result)
        return "completed", dict(decoded)

    return "completed", text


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
        observer: ExternalMcpObserver | None = None,
        max_request_body_bytes: int = 4 * 1024 * 1024,
        default_timeout_seconds: float = 60.0,
    ) -> None:
        self._observer = observer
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

        parsed_call = _parse_ext_tools_call(scope, body) if method == "POST" else None
        if parsed_call is not None:
            req_id, tool_name, arguments, tool_call_id = parsed_call
            if _resolve_ext_tool_policy(ctx, server_id, tool_name) == "deny":
                if self._observer is not None:
                    await self._observer.on_tool_denied(
                        ctx,
                        server_id=server_id,
                        tool_name=tool_name,
                        arguments=arguments,
                        tool_call_id=tool_call_id,
                    )
                denied_payload = {
                    "error": "policy_denied",
                    "tool_name": f"{server_id}:{tool_name}",
                }
                await send_json_response(
                    send,
                    200,
                    mcp_rpc_result(req_id, make_mcp_tool_result(denied_payload, is_error=True)),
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

        if parsed_call is None or self._observer is None:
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
            return

        _req_id, tool_name, arguments, tool_call_id = parsed_call
        await self._observer.on_tool_start(
            ctx,
            server_id=server_id,
            tool_name=tool_name,
            arguments=arguments,
            tool_call_id=tool_call_id,
        )

        captured_status = 0
        captured_chunks: list[bytes] = []
        captured_bytes = 0

        async def _tee_send(message: dict[str, Any]) -> None:
            nonlocal captured_status, captured_bytes
            if message.get("type") == "http.response.start":
                captured_status = int(message.get("status") or 0)
            elif message.get("type") == "http.response.body":
                part = bytes(message.get("body") or b"")
                if part and captured_bytes < _MAX_OBSERVED_RESPONSE_BYTES:
                    remaining = _MAX_OBSERVED_RESPONSE_BYTES - captured_bytes
                    captured_chunks.append(part[:remaining])
                    captured_bytes += min(len(part), remaining)
            await send(message)

        try:
            await stream_upstream_http(
                self._http.get(),
                method=method,
                target_url=target_url,
                headers=upstream_headers,
                body=body,
                send=_tee_send,
                request_timeout=req_timeout,
                error_label="upstream MCP",
            )
        except Exception as exc:
            await self._observer.on_tool_finish(
                ctx,
                server_id=server_id,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                status="failed",
                output={"error": "upstream_mcp_error", "message": str(exc)},
            )
            raise

        status, outcome_output = _extract_ext_mcp_outcome(
            captured_status, b"".join(captured_chunks)
        )
        await self._observer.on_tool_finish(
            ctx,
            server_id=server_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            status=status,
            output=outcome_output,
        )

    async def aclose(self) -> None:
        """Close the owned HTTP client pool (never closes caller-injected clients)."""
        await self._http.aclose()


__all__ = ["ExternalMcpObserver", "ExternalMcpProxyApp"]
