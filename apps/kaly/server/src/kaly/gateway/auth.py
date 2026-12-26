"""Constant-time Bearer token authentication for Kaly HTTP API v3 and SSE streams.

Security invariants (Design 05 §1–2):
- When ``api_token`` is configured (non-empty), every protected ``/v3/*`` HTTP
  and SSE route requires ``Authorization: Bearer <api_token>`` verified via
  ``hmac.compare_digest`` (never URL query strings).
- When ``api_token`` is ``None`` or empty, authentication passes (local dev).
"""

from __future__ import annotations

import hmac

from fastapi import Request

from .deps import GatewayDepsDep
from .errors import GatewayHTTPError


def extract_bearer_token(authorization_header: str | None) -> str | None:
    """Extract raw token from ``Authorization: Bearer <token>``, or ``None``."""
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
    """FastAPI dependency enforcing Bearer auth on protected ``/v3/*`` routes."""
    if not verify_bearer_token(request.headers.get("authorization"), deps.api_token):
        raise GatewayHTTPError(
            status_code=401,
            code="unauthorized",
            message="Missing or invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


__all__ = [
    "extract_bearer_token",
    "require_gateway_auth",
    "verify_bearer_token",
]
