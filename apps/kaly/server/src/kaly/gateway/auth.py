"""Constant-time Bearer token authentication for HTTP ``/v3/*`` and ``WS /v3/stream``.

Security invariants (Design 05 §1–2, LD-1):
- When ``api_token`` is configured (non-empty), every ``/v3/*`` HTTP route
  except HMAC-signed ``PUT|GET /v3/artifacts/blob/{token}`` requires
  ``Authorization: Bearer <api_token>`` verified via ``hmac.compare_digest``.
- When ``api_token`` is ``None`` or empty, authentication passes (open local/dev mode).
- ``WS /v3/stream`` inspects strictly the HTTP upgrade ``Authorization`` header
  (never URL query parameters); unauthorized upgrades accept, emit a structured
  ``{"type": "error", "code": "unauthorized", "message": "..."}`` JSON frame,
  and close with standard code ``4001`` (``WS_CLOSE_UNAUTHORIZED``).
"""

from __future__ import annotations

import hmac
from contextlib import suppress

from fastapi import Request, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from .deps import GatewayDepsDep
from .errors import GatewayHTTPError

WS_CLOSE_UNAUTHORIZED = 4001
WS_CLOSE_FORBIDDEN = 4003


def extract_bearer_token(authorization_header: str | None) -> str | None:
    """Extract the raw token from an ``Authorization: Bearer <token>`` header, or ``None``."""
    if not authorization_header:
        return None
    parts = authorization_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def verify_bearer_token(
    authorization_header: str | None,
    expected_token: str | None,
) -> bool:
    """Verify ``Authorization: Bearer <token>`` against ``expected_token`` in constant time."""
    if not expected_token:
        return True
    token = extract_bearer_token(authorization_header)
    if token is None:
        return False
    return hmac.compare_digest(token, expected_token)


async def require_gateway_auth(
    request: Request,
    deps: GatewayDepsDep,
) -> None:
    """FastAPI dependency enforcing Bearer auth on protected ``/v3/*`` HTTP routes."""
    if not verify_bearer_token(request.headers.get("authorization"), deps.api_token):
        raise GatewayHTTPError(
            status_code=401,
            code="unauthorized",
            message="Missing or invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def reject_ws_upgrade(
    websocket: WebSocket,
    *,
    code: str,
    message: str,
    close_code: int,
) -> None:
    """Accept a connecting WebSocket, emit a structured JSON ``error`` frame, and close it."""
    if websocket.application_state == WebSocketState.CONNECTING:
        await websocket.accept()
    with suppress(RuntimeError, WebSocketDisconnect):
        await websocket.send_json({"type": "error", "code": code, "message": message})
    if websocket.application_state != WebSocketState.DISCONNECTED:
        with suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=close_code, reason=code)


async def authenticate_ws_upgrade(
    websocket: WebSocket,
    expected_token: str | None,
) -> bool:
    """Validate ``Authorization: Bearer`` on the WS upgrade request (never query params).

    On failure, accepts the handshake if still connecting, sends a structured
    ``unauthorized`` error JSON frame, closes with ``WS_CLOSE_UNAUTHORIZED``
    (``4001``), and returns ``False``. On success, returns ``True`` without
    altering connection state.
    """
    if verify_bearer_token(websocket.headers.get("authorization"), expected_token):
        return True

    await reject_ws_upgrade(
        websocket,
        code="unauthorized",
        message="Missing or invalid Bearer token",
        close_code=WS_CLOSE_UNAUTHORIZED,
    )
    return False


__all__ = [
    "WS_CLOSE_FORBIDDEN",
    "WS_CLOSE_UNAUTHORIZED",
    "authenticate_ws_upgrade",
    "extract_bearer_token",
    "reject_ws_upgrade",
    "require_gateway_auth",
    "verify_bearer_token",
]
