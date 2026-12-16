"""Authentication dependencies for Kapy's frontend and internal SPI surfaces.

- ``/api/*`` HTTP endpoints: optional ``KAPY_WEB_TOKEN`` validated via
  ``Authorization: Bearer <token>`` using constant-time comparison.
- ``WS /api/stream``: first-frame JSON authentication
  ``{"type": "auth", "token": "..."}`` -> ``{"type": "auth_ok"}`` (or ``4001``).
- ``/internal/voltagent/*``: strictly fail-closed ``X-Kapy-Internal-Token``
  validated with constant-time comparison (always ``401`` when unset).
"""

from __future__ import annotations

import asyncio
import hmac
import json
from contextlib import suppress
from typing import Annotated

from fastapi import Depends, Header, Request, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.websockets import WebSocketState

from kapy.config import KapySettings

_bearer_scheme = HTTPBearer(auto_error=False)


class UnauthorizedError(Exception):
    """Raised when an HTTP request fails web or internal authentication."""

    def __init__(self, detail: str, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.headers = headers


async def require_web_auth(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ] = None,
) -> None:
    """Enforce optional ``KAPY_WEB_TOKEN`` Bearer auth on ``/api/*`` HTTP routes."""
    settings: KapySettings = request.app.state.settings
    if settings.web_token is None:
        return

    expected = settings.web_token.get_secret_value()
    if (
        credentials is None
        or not credentials.credentials
        or not hmac.compare_digest(credentials.credentials, expected)
    ):
        raise UnauthorizedError(
            "Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def require_internal_auth(
    request: Request,
    x_kapy_internal_token: Annotated[
        str | None, Header(alias="X-Kapy-Internal-Token")
    ] = None,
) -> None:
    """Enforce fail-closed ``X-Kapy-Internal-Token`` auth on ``/internal/voltagent/*``."""
    settings: KapySettings = request.app.state.settings
    if settings.internal_token is None or not x_kapy_internal_token:
        raise UnauthorizedError("Invalid or missing internal token")

    expected = settings.internal_token.get_secret_value()
    if not hmac.compare_digest(x_kapy_internal_token, expected):
        raise UnauthorizedError("Invalid or missing internal token")


async def _reject_ws(
    websocket: WebSocket, *, code: int, error_code: str, message: str
) -> None:
    if websocket.application_state != WebSocketState.DISCONNECTED:
        with suppress(RuntimeError, WebSocketDisconnect):
            await websocket.send_json(
                {
                    "type": "error",
                    "code": error_code,
                    "message": message,
                }
            )
        with suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=code, reason=error_code)


async def _reject_ws_unauthorized(websocket: WebSocket, message: str) -> None:
    await _reject_ws(websocket, code=4001, error_code="unauthorized", message=message)


async def _send_auth_ok(websocket: WebSocket) -> bool:
    """Send ``{"type": "auth_ok"}``; return ``False`` if the client already disconnected."""
    try:
        await websocket.send_json({"type": "auth_ok"})
        return True
    except (WebSocketDisconnect, RuntimeError):
        return False


async def authenticate_websocket(
    websocket: WebSocket,
    settings: KapySettings,
    *,
    auth_timeout_seconds: float = 10.0,
) -> tuple[bool, list[str]]:
    """Accept and authenticate a frontend ``WS /api/stream`` connection.

    Returns ``(authenticated, initial_frames)``.
    - When ``KAPY_WEB_TOKEN`` is set: requires a first JSON text frame
      ``{"type": "auth", "token": "<token>"}`` within ``auth_timeout_seconds``;
      replies ``{"type": "auth_ok"}`` on constant-time match, or rejects
      timeouts, binary frames, malformed JSON, and invalid tokens with ``4001``.
    - When ``KAPY_WEB_TOKEN`` is unset: waits for the client's first frame
      before opening the upstream VoltAgent stream so an optional
      ``{"type": "auth", ...}`` frame can be answered with ``{"type": "auth_ok"}``
      and never leaked upstream; any non-auth text frame (such as ``subscribe``
      or ``ping``) is returned in ``initial_frames`` for immediate relay, while
      binary frames are rejected cleanly with close code ``1003``.
    """
    await websocket.accept()

    if settings.web_token is not None:
        expected = settings.web_token.get_secret_value()
        try:
            message = await asyncio.wait_for(
                websocket.receive(),
                timeout=auth_timeout_seconds,
            )
        except TimeoutError:
            await _reject_ws_unauthorized(websocket, "WebSocket authentication timed out")
            return (False, [])
        except WebSocketDisconnect:
            return (False, [])

        if message["type"] == "websocket.disconnect":
            return (False, [])

        raw_frame = message.get("text")
        if raw_frame is None:
            await _reject_ws_unauthorized(
                websocket, "Authentication frame must be a JSON text message"
            )
            return (False, [])

        try:
            parsed = json.loads(raw_frame)
        except json.JSONDecodeError:
            await _reject_ws_unauthorized(websocket, "Authentication frame must be valid JSON")
            return (False, [])

        if (
            not isinstance(parsed, dict)
            or parsed.get("type") != "auth"
            or not isinstance(parsed.get("token"), str)
            or not hmac.compare_digest(parsed["token"], expected)
        ):
            await _reject_ws_unauthorized(websocket, "Invalid WebSocket authentication token")
            return (False, [])

        if not await _send_auth_ok(websocket):
            return (False, [])
        return (True, [])

    # Unauthenticated local-dev mode: wait for first client frame so an optional
    # auth handshake is answered locally and never forwarded to VoltAgent /v3/stream.
    try:
        message = await websocket.receive()
    except WebSocketDisconnect:
        return (False, [])

    if message["type"] == "websocket.disconnect":
        return (False, [])

    first_frame = message.get("text")
    if first_frame is None:
        await _reject_ws(
            websocket,
            code=1003,
            error_code="unsupported_frame",
            message="Binary WebSocket frames are not supported",
        )
        return (False, [])

    try:
        parsed_first = json.loads(first_frame)
    except json.JSONDecodeError:
        return (True, [first_frame])

    if isinstance(parsed_first, dict) and parsed_first.get("type") == "auth":
        if not await _send_auth_ok(websocket):
            return (False, [])
        return (True, [])

    return (True, [first_frame])
