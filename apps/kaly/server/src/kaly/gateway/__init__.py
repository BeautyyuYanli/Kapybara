"""Kaly HTTP API v3 & SSE Gateway package."""

from .auth import extract_bearer_token, require_gateway_auth, verify_bearer_token
from .deps import GatewayDependencies, get_db_session, get_gateway_deps
from .errors import GatewayHTTPError, register_exception_handlers
from .router import create_gateway_router, register_gateway
from .stream import SseStreamRegistry, format_sse_frame, sse_stream_router

__all__ = [
    "GatewayDependencies",
    "GatewayHTTPError",
    "SseStreamRegistry",
    "create_gateway_router",
    "extract_bearer_token",
    "format_sse_frame",
    "get_db_session",
    "get_gateway_deps",
    "register_exception_handlers",
    "register_gateway",
    "require_gateway_auth",
    "sse_stream_router",
    "verify_bearer_token",
]
