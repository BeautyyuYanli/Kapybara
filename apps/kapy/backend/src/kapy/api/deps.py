"""FastAPI dependency accessors for Kapy's shared application state."""

from __future__ import annotations

from fastapi import Request
from kaly_client import KalyHTTPClient, KalySseClient

from kapy.config import KapySettings
from kapy.rooms import RoomEventHub, RoomService
from kapy.storage import KapyRepository, SecretManager


def get_settings(request: Request) -> KapySettings:
    return request.app.state.settings


def get_repository(request: Request) -> KapyRepository:
    return request.app.state.repo


def get_secret_manager(request: Request) -> SecretManager:
    return request.app.state.secret_manager


def get_kaly_client(request: Request) -> KalyHTTPClient:
    return request.app.state.kaly_client


def get_kaly_sse_client(request: Request) -> KalySseClient:
    return request.app.state.kaly_sse_client


def get_room_hub(request: Request) -> RoomEventHub:
    return request.app.state.room_hub


def get_room_service(request: Request) -> RoomService:
    return request.app.state.room_service
