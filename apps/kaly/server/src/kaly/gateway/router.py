"""Top-level FastAPI router assembly and registration entrypoints for ``kaly.gateway``."""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from starlette.requests import HTTPConnection

from . import (
    routes_governance,
    routes_machines,
    routes_resource_groups,
    routes_threads,
)
from .deps import GatewayDependencies
from .errors import register_exception_handlers
from .stream import SseStreamRegistry, sse_stream_router


def create_gateway_router(deps: GatewayDependencies) -> APIRouter:
    """Build the combined Kaly HTTP API v3, SSE, artifact, and ops router."""

    async def _bind_fallback_deps(connection: HTTPConnection) -> None:
        if not hasattr(connection.app.state, "gateway_deps"):
            connection.state.gateway_deps = deps

    combined = APIRouter(dependencies=[Depends(_bind_fallback_deps)])
    combined.include_router(routes_resource_groups.router)
    combined.include_router(routes_threads.router)
    combined.include_router(routes_machines.router)
    combined.include_router(routes_governance.protected_router)
    combined.include_router(routes_governance.public_router)
    combined.include_router(sse_stream_router)
    return combined


def register_gateway(app: FastAPI, deps: GatewayDependencies) -> SseStreamRegistry:
    """Attach exception handlers, dependencies, and all Gateway routes onto ``app``."""
    register_exception_handlers(app)
    app.state.gateway_deps = deps
    app.include_router(create_gateway_router(deps))
    return deps.sse_registry


__all__ = ["create_gateway_router", "register_gateway"]
