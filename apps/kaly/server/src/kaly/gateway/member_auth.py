"""Member Plane authentication for HTTP ``/v3/member/*`` and ``WS /v3/member/stream``.

Resolves an authenticated ``MemberPrincipal(namespace, actor_kind, actor_id,
display_name)`` strictly from HTTP / WebSocket upgrade headers (never URL query
parameters per LD-1) via two mechanisms:

1. **Stateless server-minted HMAC-SHA256 member token**
   (``Authorization: Bearer kmt_v1.<claims_b64url>.<sig_b64url>``).
2. **Control-Plane on-behalf-of delegation**: Control Plane Bearer token
   (or open dev mode when ``api_token`` is unset) paired with
   ``X-Kaly-Member: <actor_kind>:<actor_id>`` (plus optional
   ``X-Kaly-Namespace``, defaulting to ``"default"``, and optional
   ``X-Kaly-Display-Name``).

Security invariant:
- External authentication ALWAYS rejects ``actor_kind == "thread"`` with HTTP
  ``403 thread_impersonation_forbidden`` (WS close ``4003``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated

from fastapi import Depends, Request, WebSocket

from kaly.member.principal import MemberPrincipal
from kaly.member.tokens import MemberTokenError, is_member_token, verify_member_token

from .auth import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_UNAUTHORIZED,
    extract_bearer_token,
    reject_ws_upgrade,
    verify_bearer_token,
)
from .deps import GatewayDependencies, GatewayDepsDep
from .errors import GatewayHTTPError


def resolve_member_principal_from_headers(
    headers: Mapping[str, str],
    deps: GatewayDependencies,
) -> MemberPrincipal:
    """Resolve ``MemberPrincipal`` from request/upgrade headers or raise ``GatewayHTTPError``."""
    auth_header = headers.get("authorization")
    bearer = extract_bearer_token(auth_header)

    # Path 1: Stateless server-minted kmt_v1.* member token.
    if bearer is not None and is_member_token(bearer):
        try:
            return verify_member_token(bearer, signing_key=deps.member_signing_key)
        except MemberTokenError as exc:
            raise GatewayHTTPError(
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                headers={"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None,
            ) from exc

    # Path 2: Control Plane On-Behalf-Of delegation.
    if not verify_bearer_token(auth_header, deps.api_token):
        raise GatewayHTTPError(
            status_code=401,
            code="unauthorized",
            message="Missing or invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_member = (headers.get("x-kaly-member") or "").strip()
    if not raw_member or ":" not in raw_member:
        raise GatewayHTTPError(
            status_code=401,
            code="unauthorized",
            message="Missing or invalid X-Kaly-Member header (expected '<actor_kind>:<actor_id>')",
            headers={"WWW-Authenticate": "Bearer"},
        )
    actor_kind, _, actor_id = raw_member.partition(":")
    actor_kind = actor_kind.strip()
    actor_id = actor_id.strip()
    if not actor_kind or not actor_id:
        raise GatewayHTTPError(
            status_code=401,
            code="unauthorized",
            message="X-Kaly-Member must contain non-empty '<actor_kind>:<actor_id>'",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if actor_kind == "thread":
        raise GatewayHTTPError(
            status_code=403,
            code="thread_impersonation_forbidden",
            message="External member authentication cannot impersonate internal 'thread' actors",
        )

    raw_ns = (headers.get("x-kaly-namespace") or "").strip()
    namespace = raw_ns if raw_ns else "default"
    raw_dn = (headers.get("x-kaly-display-name") or "").strip()
    display_name = raw_dn if raw_dn else None

    return MemberPrincipal(
        namespace=namespace,
        actor_kind=actor_kind,
        actor_id=actor_id,
        display_name=display_name,
    )


async def require_member_auth(
    request: Request,
    deps: GatewayDepsDep,
) -> MemberPrincipal:
    """FastAPI dependency resolving the authenticated ``MemberPrincipal`` on ``/v3/member/*``."""
    return resolve_member_principal_from_headers(request.headers, deps)


async def authenticate_member_ws_upgrade(
    websocket: WebSocket,
    deps: GatewayDependencies,
) -> MemberPrincipal | None:
    """Authenticate ``WS /v3/member/stream`` strictly via HTTP upgrade headers (never query params).

    On failure, accepts if connecting, emits a structured JSON ``error`` frame,
    closes with ``4001`` (unauthorized) or ``4003`` (forbidden), and returns ``None``.
    """
    try:
        return resolve_member_principal_from_headers(websocket.headers, deps)
    except GatewayHTTPError as exc:
        close_code = WS_CLOSE_FORBIDDEN if exc.status_code == 403 else WS_CLOSE_UNAUTHORIZED
        await reject_ws_upgrade(
            websocket,
            code=exc.code,
            message=exc.message,
            close_code=close_code,
        )
        return None


MemberPrincipalDep = Annotated[MemberPrincipal, Depends(require_member_auth)]

__all__ = [
    "MemberPrincipalDep",
    "authenticate_member_ws_upgrade",
    "require_member_auth",
    "resolve_member_principal_from_headers",
]
