"""FastAPI routers and authentication helpers for Kapy.

Exposes ``/api/*`` and ``WS /api/stream`` for ``apps/kapy/frontend`` plus
``/internal/voltagent/*`` for ``packages/kapy_integration``.
"""

from __future__ import annotations

from .auth import (
    UnauthorizedError,
    authenticate_websocket,
    require_internal_auth,
    require_web_auth,
)
from .config_routes import router as config_router
from .deps import get_repository, get_secret_manager, get_voltagent_client
from .internal_routes import router as internal_router
from .proxy_routes import http_router as proxy_http_router
from .proxy_routes import ws_router as proxy_ws_router

__all__ = [
    "UnauthorizedError",
    "authenticate_websocket",
    "config_router",
    "get_repository",
    "get_secret_manager",
    "get_voltagent_client",
    "internal_router",
    "proxy_http_router",
    "proxy_ws_router",
    "require_internal_auth",
    "require_web_auth",
]
