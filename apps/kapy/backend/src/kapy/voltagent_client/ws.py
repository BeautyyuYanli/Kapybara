"""Opaque WebSocket stream relay from Kapy ``WS /api/stream`` to VoltAgent ``WS /v3/stream``.

Relays JSON text frames verbatim in both directions without duplicating
VoltAgent's deduplication or ``after_seq`` cursor state machine. Authenticates
to VoltAgent strictly via the HTTP upgrade ``Authorization: Bearer`` header and
never puts tokens in the URL query string (LD-1).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from urllib.parse import urlsplit, urlunsplit

from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

logger = logging.getLogger("kapy.voltagent_client.ws")

# Standard VoltAgent WS /v3/stream close codes forwarded verbatim to browsers.
FORWARDABLE_CLOSE_CODES: frozenset[int] = frozenset({1000, 1001, 4001, 4003, 4008, 4010})

# RFC 6455 section 5.5 caps control frame payloads at 125 bytes (2-byte code + 123-byte reason).
_MAX_CLOSE_REASON_BYTES = 123


def build_voltagent_ws_url(base_url: str) -> str:
    """Convert VoltAgent's HTTP(S) base URL to ``ws(s)://.../v3/stream``.

    Always omits query parameters and fragments so credentials can never appear
    in the WebSocket upgrade URL (LD-1).
    """
    parts = urlsplit(base_url.strip())
    scheme_map = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}
    ws_scheme = scheme_map.get(parts.scheme.lower())
    if ws_scheme is None or not parts.netloc:
        raise ValueError(f"Unsupported VoltAgent base URL for WebSocket stream: {base_url!r}")
    base_path = parts.path.rstrip("/")
    stream_path = f"{base_path}/v3/stream" if base_path else "/v3/stream"
    return urlunsplit((ws_scheme, parts.netloc, stream_path, "", ""))


def _truncate_close_reason(reason: str) -> str:
    """Truncate a WebSocket close reason to the RFC 6455 123-byte UTF-8 limit."""
    encoded = reason.encode("utf-8")
    if len(encoded) <= _MAX_CLOSE_REASON_BYTES:
        return reason
    return encoded[:_MAX_CLOSE_REASON_BYTES].decode("utf-8", errors="ignore")


def _resolve_upstream_close(
    close_code: int | None, close_reason: str | None
) -> tuple[int, str]:
    """Map an upstream close code to a client-safe close code and reason.

    Preserves VoltAgent's standard codes in ``FORWARDABLE_CLOSE_CODES`` verbatim
    and maps unexpected or non-standard close codes to ``1011`` (internal error).
    """
    code = close_code if close_code in FORWARDABLE_CLOSE_CODES else 1011
    return (code, close_reason or "")


def _close_from_exception(exc: ConnectionClosed) -> tuple[int, str]:
    if exc.rcvd is None:
        return _resolve_upstream_close(None, None)
    return _resolve_upstream_close(exc.rcvd.code, exc.rcvd.reason)


async def _safe_close_client(client_ws: WebSocket, *, code: int, reason: str = "") -> None:
    if client_ws.application_state == WebSocketState.DISCONNECTED:
        return
    with suppress(RuntimeError, WebSocketDisconnect):
        await client_ws.close(code=code, reason=_truncate_close_reason(reason))


class VoltAgentStreamRelay:
    """Bidirectional opaque relay between a frontend WebSocket and VoltAgent ``WS /v3/stream``."""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | None = None,
        open_timeout: float = 10.0,
    ) -> None:
        self._ws_url = build_voltagent_ws_url(base_url)
        self._api_token = api_token
        self._open_timeout = open_timeout

    def build_headers(self) -> dict[str, str]:
        """Build HTTP upgrade headers for connecting to VoltAgent ``WS /v3/stream``."""
        if self._api_token:
            return {"Authorization": f"Bearer {self._api_token}"}
        return {}

    async def relay(
        self,
        client_ws: WebSocket,
        *,
        initial_frames: Sequence[str] = (),
    ) -> None:
        """Connect to VoltAgent ``WS /v3/stream`` and relay frames until either side closes.

        Precondition: ``client_ws`` must already be accepted and authenticated
        (via ``authenticate_websocket``).

        Behavior:
        - Sends ``initial_frames`` upstream immediately before pumping traffic.
        - Rejects client binary frames cleanly with an ``unsupported_frame``
          error JSON frame and close code ``1003`` (VoltAgent ``/v3/stream`` is
          a JSON text protocol).
        - Forwards upstream close codes in ``FORWARDABLE_CLOSE_CODES`` verbatim
          and maps other upstream close codes to ``1011``.
        - On upstream connection or handshake failure, sends
          ``{"type": "error", "code": "upstream_unavailable", "message": "..."}``
          and closes ``client_ws`` with ``1011``.
        """
        headers = self.build_headers()
        connected = False
        try:
            async with connect(
                self._ws_url,
                additional_headers=headers or None,
                open_timeout=self._open_timeout,
            ) as upstream_ws:
                connected = True
                await self._pump(client_ws, upstream_ws, initial_frames=initial_frames)
        except (OSError, WebSocketException) as exc:
            if not connected:
                logger.warning(
                    "voltagent_stream_connect_failed",
                    extra={"ws_url": self._ws_url, "error": str(exc)},
                )
                if client_ws.application_state != WebSocketState.DISCONNECTED:
                    with suppress(RuntimeError, WebSocketDisconnect):
                        await client_ws.send_json(
                            {
                                "type": "error",
                                "code": "upstream_unavailable",
                                "message": f"Unable to connect to VoltAgent stream: {exc}",
                            }
                        )
                await _safe_close_client(client_ws, code=1011, reason="upstream_unavailable")

    async def _pump(
        self,
        client_ws: WebSocket,
        upstream_ws: ClientConnection,
        *,
        initial_frames: Sequence[str],
    ) -> None:
        try:
            for frame in initial_frames:
                await upstream_ws.send(frame)
        except ConnectionClosed as exc:
            code, reason = _close_from_exception(exc)
            await _safe_close_client(client_ws, code=code, reason=reason)
            return

        async def client_to_upstream() -> tuple[str, int, str]:
            try:
                while True:
                    message = await client_ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return ("client_disconnected", 1000, "")
                    text_frame = message.get("text")
                    if text_frame is not None:
                        await upstream_ws.send(text_frame)
                        continue
                    if message.get("bytes") is not None:
                        if client_ws.application_state != WebSocketState.DISCONNECTED:
                            with suppress(RuntimeError, WebSocketDisconnect):
                                await client_ws.send_json(
                                    {
                                        "type": "error",
                                        "code": "unsupported_frame",
                                        "message": "Binary WebSocket frames are not supported",
                                    }
                                )
                        return ("unsupported_frame", 1003, "unsupported_frame")
            except WebSocketDisconnect:
                return ("client_disconnected", 1000, "")
            except ConnectionClosed as exc:
                code, reason = _close_from_exception(exc)
                return ("upstream_closed", code, reason)

        async def upstream_to_client() -> tuple[str, int, str]:
            try:
                async for message in upstream_ws:
                    if isinstance(message, bytes):
                        await client_ws.send_bytes(message)
                    else:
                        await client_ws.send_text(message)
                code, reason = _resolve_upstream_close(
                    upstream_ws.close_code,
                    upstream_ws.close_reason,
                )
                return ("upstream_closed", code, reason)
            except ConnectionClosed as exc:
                code, reason = _close_from_exception(exc)
                return ("upstream_closed", code, reason)
            except (WebSocketDisconnect, RuntimeError):
                return ("client_disconnected", 1000, "")

        c2u_task = asyncio.create_task(client_to_upstream())
        u2c_task = asyncio.create_task(upstream_to_client())

        done, pending = await asyncio.wait(
            {c2u_task, u2c_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with suppress(asyncio.CancelledError):
                await task

        # Inspect tasks deterministically rather than iterating the unordered `done` set.
        if u2c_task in done and not u2c_task.cancelled():
            outcome, code, reason = u2c_task.result()
        elif c2u_task in done and not c2u_task.cancelled():
            outcome, code, reason = c2u_task.result()
        else:
            outcome, code, reason = ("client_disconnected", 1000, "")

        if outcome in ("upstream_closed", "unsupported_frame"):
            await _safe_close_client(client_ws, code=code, reason=reason)
