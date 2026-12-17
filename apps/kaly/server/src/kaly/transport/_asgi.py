"""Shared internal ASGI body, header, context, and upstream-streaming helpers."""

from __future__ import annotations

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
    "filter_request_headers",
    "read_bounded_body",
    "require_tunnel_context",
    "stream_upstream_http",
]
