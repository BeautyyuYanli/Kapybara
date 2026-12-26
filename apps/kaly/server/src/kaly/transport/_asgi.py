"""Shared internal ASGI body, header, MCP JSON-RPC, context, and upstream-streaming helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import httpx

from .context import TunnelContext, get_tunnel_context
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

STRIPPED_REQUEST_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "x-tunnel-token",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "upgrade",
    }
)

STRIPPED_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-connection",
        "upgrade",
        "te",
    }
)


class ClientDisconnectedError(Exception):
    """Raised when an ASGI client disconnects before completing its HTTP request body."""


class PayloadTooLargeError(Exception):
    """Raised when an ASGI HTTP request body exceeds a handler's configured byte cap."""


async def require_tunnel_context(
    scope: Mapping[str, Any],
    send: ASGISend,
) -> TunnelContext | None:
    """Return ``TunnelContext`` from ``scope``, or send HTTP 401 JSON and return ``None``."""
    ctx = get_tunnel_context(scope)
    if ctx is None:
        await send_json_response(
            send,
            401,
            {"error": "missing_tunnel_context", "message": "trusted TunnelContext is required"},
        )
        return None
    return ctx


async def read_bounded_body(receive: ASGIReceive, max_bytes: int) -> bytes:
    """Read an ASGI HTTP request body up to ``max_bytes``.

    Raises:
        ClientDisconnectedError: if ``http.disconnect`` arrives before ``more_body=False``.
        PayloadTooLargeError: if the accumulated request body exceeds ``max_bytes``.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        ev_type = event.get("type")
        if ev_type == "http.disconnect":
            raise ClientDisconnectedError("client disconnected before finishing request body")
        if ev_type != "http.request":
            continue
        part = bytes(event.get("body") or b"")
        if part:
            total += len(part)
            if total > max_bytes:
                raise PayloadTooLargeError(f"request body exceeds {max_bytes} bytes")
            chunks.append(part)
        if not event.get("more_body", False):
            break
    return b"".join(chunks)


def header_value(scope: Mapping[str, Any], name: str) -> str | None:
    """Return the first case-insensitive header value from an ASGI ``scope``, or ``None``."""
    target = name.lower().encode("latin-1")
    for raw_k, raw_v in scope.get("headers") or []:
        if raw_k.lower() == target:
            return raw_v.decode("latin-1")
    return None


def extract_mcp_tool_call_id(
    scope: Mapping[str, Any], params: Mapping[str, Any]
) -> str | None:
    """Extract ``tool_call_id`` in precedence: ``X-Tool-Call-Id`` > ``params`` > ``_meta``."""
    hdr = header_value(scope, "x-tool-call-id")
    if hdr and hdr.strip():
        return hdr.strip()
    direct = params.get("tool_call_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    meta = params.get("_meta")
    if isinstance(meta, Mapping):
        meta_id = meta.get("tool_call_id")
        if isinstance(meta_id, str) and meta_id.strip():
            return meta_id.strip()
    return None


def mcp_rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success envelope."""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def mcp_rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error envelope."""
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def make_mcp_tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    """Wrap a tool outcome into an MCP ``CallToolResult`` dictionary."""
    if (
        isinstance(payload, Mapping)
        and isinstance(payload.get("content"), list)
        and "isError" in payload
    ):
        result = dict(payload)
        result["isError"] = bool(payload.get("isError")) or is_error
        return result
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def filter_request_headers(
    scope: Mapping[str, Any],
    stripped: frozenset[str] = STRIPPED_REQUEST_HEADERS,
    *,
    drop_prefixes: tuple[str, ...] = ("proxy-", "x-forwarded-"),
) -> dict[str, str]:
    """Extract lowercase request headers from ``scope`` excluding sensitive/hop-by-hop headers."""
    filtered: dict[str, str] = {}
    for raw_k, raw_v in scope.get("headers") or []:
        k = raw_k.decode("latin-1").lower()
        if k in stripped or any(k.startswith(prefix) for prefix in drop_prefixes):
            continue
        filtered[k] = raw_v.decode("latin-1")
    return filtered


async def stream_upstream_http(
    client: httpx.AsyncClient,
    *,
    method: str,
    target_url: str,
    headers: Mapping[str, str],
    body: bytes,
    send: ASGISend,
    request_timeout: httpx.Timeout | None = None,
    error_label: str = "upstream",
) -> None:
    """Stream an upstream HTTP/SSE response back over ASGI with zero buffering.

    Before ``http.response.start`` is sent, upstream timeouts and transport errors
    produce HTTP ``504`` / ``502`` JSON errors. Once response headers have been
    sent (``response_started=True``), any mid-stream upstream error is re-raised
    so ``ReverseH2TunnelClient`` resets the H2 stream (``RST_STREAM``) rather
    than emitting a deceptive clean HTTP 200 EOF.
    """
    stream_kwargs: dict[str, Any] = {
        "headers": dict(headers),
        "content": body if body else None,
    }
    if request_timeout is not None:
        stream_kwargs["timeout"] = request_timeout

    response_started = False
    try:
        async with client.stream(method, target_url, **stream_kwargs) as upstream_resp:
            had_content_encoding = "content-encoding" in upstream_resp.headers
            resp_headers: list[tuple[bytes, bytes]] = []
            for k, v in upstream_resp.headers.multi_items():
                low = k.lower()
                if low in STRIPPED_RESPONSE_HEADERS or low.startswith("proxy-"):
                    continue
                if had_content_encoding and low in ("content-encoding", "content-length"):
                    continue
                resp_headers.append((low.encode("latin-1"), v.encode("latin-1")))

            await send(
                {
                    "type": "http.response.start",
                    "status": upstream_resp.status_code,
                    "headers": resp_headers,
                }
            )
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
    except httpx.TimeoutException as exc:
        if response_started:
            raise
        await send_json_response(
            send,
            504,
            {"error": "upstream_timeout", "message": f"{error_label} timed out: {exc}"},
        )
    except httpx.HTTPError as exc:
        if response_started:
            raise
        await send_json_response(
            send,
            502,
            {"error": "upstream_error", "message": f"{error_label} request failed: {exc}"},
        )


__all__ = [
    "ClientDisconnectedError",
    "PayloadTooLargeError",
    "STRIPPED_REQUEST_HEADERS",
    "STRIPPED_RESPONSE_HEADERS",
    "extract_mcp_tool_call_id",
    "filter_request_headers",
    "header_value",
    "make_mcp_tool_result",
    "mcp_rpc_error",
    "mcp_rpc_result",
    "read_bounded_body",
    "require_tunnel_context",
    "stream_upstream_http",
]
