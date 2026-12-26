"""Kapy independent database models, engine setup, secret manager, and repository."""

from __future__ import annotations

from sqlmodel import SQLModel

from .db import (
    create_async_db_engine,
    create_session_maker,
    normalize_async_database_url,
    normalize_sync_database_url,
)
from .models import (
    AGENT_ID_PREFIX,
    MACHINE_PROFILE_ID_PREFIX,
    MESSAGE_ID_PREFIX,
    PROVIDER_ID_PREFIX,
    ROOM_ID_PREFIX,
    KapyAgent,
    KapyMachineProfile,
    KapyProvider,
    KapyRoom,
    KapyRoomMember,
    KapyRoomMessage,
    UTCDateTime,
    compute_agent_snapshot_hash,
    generate_prefixed_id,
    utc_now,
)
from .repository import (
    AgentPatch,
    ConflictError,
    KapyRepository,
    MachineProfilePatch,
    NotFoundError,
    ProviderPatch,
    RoomPatch,
    StorageError,
)
from .secrets import SecretManager, SecretResolutionError, SecretValidationError

target_metadata = SQLModel.metadata

__all__ = [
    "AGENT_ID_PREFIX",
    "MACHINE_PROFILE_ID_PREFIX",
    "MESSAGE_ID_PREFIX",
    "PROVIDER_ID_PREFIX",
    "ROOM_ID_PREFIX",
    "AgentPatch",
    "ConflictError",
    "KapyAgent",
    "KapyMachineProfile",
    "KapyProvider",
    "KapyRepository",
    "KapyRoom",
    "KapyRoomMember",
    "KapyRoomMessage",
    "MachineProfilePatch",
    "NotFoundError",
    "ProviderPatch",
    "RoomPatch",
    "SecretManager",
    "SecretResolutionError",
    "SecretValidationError",
    "StorageError",
    "UTCDateTime",
    "compute_agent_snapshot_hash",
    "create_async_db_engine",
    "create_session_maker",
    "generate_prefixed_id",
    "normalize_async_database_url",
    "normalize_sync_database_url",
    "target_metadata",
    "utc_now",
]
