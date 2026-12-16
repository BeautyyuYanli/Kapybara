"""Shared FastAPI request-state dependency accessors for Kapy routers.

All runtime singletons are initialized once inside ``kapy.app.create_app``'s
lifespan and attached to ``app.state``. Routers depend on these helpers rather
than reaching into ``request.app.state`` directly.
"""

from __future__ import annotations

from fastapi import Request

from kapy.storage import KapyRepository, SecretManager
from kapy.voltagent_client import VoltAgentHTTPClient


def get_repository(request: Request) -> KapyRepository:
    """Return the lifespan-managed ``KapyRepository`` from ``app.state``."""
    return request.app.state.repository


def get_secret_manager(request: Request) -> SecretManager:
    """Return the lifespan-managed ``SecretManager`` from ``app.state``."""
    return request.app.state.secret_manager


def get_voltagent_client(request: Request) -> VoltAgentHTTPClient:
    """Return the lifespan-managed ``VoltAgentHTTPClient`` from ``app.state``."""
    return request.app.state.voltagent_client
