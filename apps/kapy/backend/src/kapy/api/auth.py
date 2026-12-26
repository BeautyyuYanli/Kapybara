"""Authentication & webhook signature verification for Kapy's API surfaces.

- ``/api/*`` (HTTP & SSE): optional ``KAPY_WEB_TOKEN`` validated strictly via
  ``Authorization: Bearer <token>`` (never query strings).
- ``POST /internal/kaly/wake-admission``: fail-closed shared token validated
  via ``X-Kaly-Admission-Token``, ``Authorization: Bearer``, or
  ``X-Kapy-Internal-Token`` against ``KAPY_INTERNAL_TOKEN``.
- ``POST /internal/kaly/callbacks``: fail-closed HMAC-SHA256 verification of
  ``X-Kaly-Signature: v1=<hex>`` over ``f"{X-Kaly-Timestamp}.{raw_body}"``
  against ``KAPY_CALLBACK_SECRET`` (or ``KAPY_INTERNAL_TOKEN`` fallback).
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from kaly_client import verify_webhook_signature

from kapy.config import KapySettings

_bearer_scheme = HTTPBearer(auto_error=False)


class UnauthorizedError(Exception):
    """Raised when an HTTP/SSE request fails authentication."""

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
    """Enforce optional ``KAPY_WEB_TOKEN`` Bearer auth on ``/api/*`` routes."""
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


async def require_admission_auth(
    request: Request,
    x_kaly_admission_token: Annotated[
        str | None, Header(alias="X-Kaly-Admission-Token")
    ] = None,
    x_kapy_internal_token: Annotated[
        str | None, Header(alias="X-Kapy-Internal-Token")
    ] = None,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ] = None,
) -> None:
    """Fail-closed token verification for ``POST /internal/kaly/wake-admission``."""
    settings: KapySettings = request.app.state.settings
    if settings.internal_token is None:
        raise UnauthorizedError("Internal admission token is not configured")
    expected = settings.internal_token.get_secret_value()
    supplied = (
        x_kaly_admission_token
        or x_kapy_internal_token
        or (credentials.credentials if credentials else None)
    )
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise UnauthorizedError("Invalid or missing admission token")


def verify_callback_request(
    settings: KapySettings,
    *,
    raw_body: bytes,
    timestamp: str | None,
    signature: str | None,
    internal_token_header: str | None = None,
) -> None:
    """Fail-closed authentication for ``POST /internal/kaly/callbacks``."""
    secret = (
        settings.callback_secret.get_secret_value()
        if settings.callback_secret is not None
        else (
            settings.internal_token.get_secret_value()
            if settings.internal_token is not None
            else None
        )
    )
    if secret is None:
        raise UnauthorizedError("Callback verification secret is not configured")

    if timestamp and signature:
        if verify_webhook_signature(
            secret=secret,
            timestamp=timestamp,
            raw_body=raw_body,
            signature=signature,
        ):
            return
        raise UnauthorizedError("Invalid webhook signature")

    if internal_token_header and settings.internal_token is not None:
        if hmac.compare_digest(
            internal_token_header, settings.internal_token.get_secret_value()
        ):
            return

    raise UnauthorizedError("Missing or invalid callback signature")
