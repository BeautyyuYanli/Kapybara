"""Shared FastAPI request-state dependency accessors for Kapy routers.

All runtime singletons are initialized once inside ``kapy.app.create_app``'s
lifespan and attached to ``app.state``. Routers depend on these helpers rather
than reaching into ``request.app.state`` directly.
"""

from __future__ import annotations

import httpx
from fastapi import Request

from kapy.config import KapySettings
from kapy.kaly_client import KalyHTTPClient
from kapy.storage import KapyRepository, SecretManager


def get_settings(request: Request) -> KapySettings:
    """Return the resolved ``KapySettings`` from ``app.state``."""
    return request.app.state.settings


def get_repository(request: Request) -> KapyRepository:
    """Return the lifespan-managed ``KapyRepository`` from ``app.state``."""
    return request.app.state.repository


def get_secret_manager(request: Request) -> SecretManager:
    """Return the lifespan-managed ``SecretManager`` from ``app.state``."""
    return request.app.state.secret_manager


def get_kaly_client(request: Request) -> KalyHTTPClient:
    """Return the lifespan-managed ``KalyHTTPClient`` from ``app.state``."""
    return request.app.state.kaly_client


def get_member_http_client(request: Request) -> httpx.AsyncClient:
    """Return the lifespan-managed pooled ``httpx.AsyncClient`` for ``kaly_member`` calls."""
    return request.app.state.member_http_client
