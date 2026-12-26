"""Top-level FastAPI router assembly and registration entrypoints for ``kaly.gateway``.

Provides a single integration hook for ``app.py`` (Wave 3 N8) and standalone tests:
- ``register_gateway(app, deps)`` (preferred) registers domain exception
  handlers, attaches ``app.state.gateway_deps``, includes the combined HTTP +
  WebSocket router, and returns ``deps.stream_registry`` for graceful
  ``SIGTERM`` WebSocket draining.
- ``create_gateway_router(deps)`` builds only the combined ``APIRouter``.
  Callers mounting it directly via ``app.include_router(...)`` MUST also call
  ``register_exception_handlers(app)`` so domain storage/gateway exceptions map
  to HTTP status codes instead of 500, and should retain ``deps.stream_registry``
  to invoke ``await deps.stream_registry.close_all_going_away()`` on shutdown.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from starlette.requests import HTTPConnection

from . import (
    routes_channels,
    routes_governance,
    routes_machines,
    routes_member,
    routes_resource_groups,
    routes_switchboard,
    routes_threads,
)
from .deps import GatewayDependencies
from .errors import register_exception_handlers
from .stream import GatewayStreamRegistry, ws_stream_router


def create_gateway_router(deps: GatewayDependencies) -> APIRouter:
    """Build the combined Control/Member HTTP, ops, artifact, and WS router.

    Includes ``/v3/*``, ``/v3/member/*``, ops/artifact endpoints, ``WS /v3/stream``,
    and full-duplex ``WS /v3/member/stream``. Binds ``deps`` onto
    ``connection.state.gateway_deps`` (for both HTTP and WebSocket scopes via
    Starlette ``HTTPConnection``) when ``app.state`` has no ``gateway_deps``
    attached. Does NOT register FastAPI exception handlers; callers mounting this
    router directly must call ``register_exception_handlers(app)`` or use
    ``register_gateway(app, deps)``.
    """

    async def _bind_fallback_deps(connection: HTTPConnection) -> None:
        if not hasattr(connection.app.state, "gateway_deps"):
            connection.state.gateway_deps = deps

    combined = APIRouter(dependencies=[Depends(_bind_fallback_deps)])
    combined.include_router(routes_resource_groups.router)
    combined.include_router(routes_channels.router)
    combined.include_router(routes_switchboard.router)
    combined.include_router(routes_threads.router)
    combined.include_router(routes_machines.router)
    combined.include_router(routes_member.router)
    combined.include_router(routes_governance.protected_router)
    combined.include_router(routes_governance.public_router)
    combined.include_router(ws_stream_router)
    return combined


def register_gateway(app: FastAPI, deps: GatewayDependencies) -> GatewayStreamRegistry:
    """Attach exception handlers, dependencies, and all Gateway routes onto ``app``."""
    register_exception_handlers(app)
    app.state.gateway_deps = deps
    app.include_router(create_gateway_router(deps))
    return deps.stream_registry


__all__ = ["create_gateway_router", "register_gateway"]
