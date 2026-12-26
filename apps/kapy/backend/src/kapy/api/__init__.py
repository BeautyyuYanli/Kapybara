"""HTTP and SSE routers for Kapy's standalone backend."""

from . import config_routes, internal_routes, room_routes
from .auth import UnauthorizedError, require_admission_auth, require_web_auth

__all__ = [
    "UnauthorizedError",
    "config_routes",
    "internal_routes",
    "require_admission_auth",
    "require_web_auth",
    "room_routes",
]
