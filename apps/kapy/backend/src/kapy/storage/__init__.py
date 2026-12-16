"""Independent lightweight SQLModel database layer for Kapy.

Stores only Kapy-owned product configuration (providers, machine profiles,
agents) and thin channel bookmarks. Never duplicates VoltAgent runtime state.
Importing this package registers all four SQLModel tables on ``target_metadata``
so Alembic autogenerate and runtime initialization see the complete schema.
"""

from __future__ import annotations

from sqlmodel import SQLModel

from .db import (
    create_async_db_engine,
    create_session_maker,
    normalize_async_database_url,
    normalize_sync_database_url,
)
from .models import (
    KapyAgent,
    KapyChannelBookmark,
    KapyMachineProfile,
    KapyProvider,
    UTCDateTime,
    compute_agent_snapshot_hash,
    generate_prefixed_id,
    utc_now,
)
from .repository import (
    AgentPatch,
    BookmarkPatch,
    ConflictError,
    KapyRepository,
    MachineProfilePatch,
    NotFoundError,
    ProviderPatch,
    StorageError,
)
from .secrets import SecretManager, SecretResolutionError, SecretValidationError

target_metadata = SQLModel.metadata

__all__ = [
    "AgentPatch",
    "BookmarkPatch",
    "ConflictError",
    "KapyAgent",
    "KapyChannelBookmark",
    "KapyMachineProfile",
    "KapyProvider",
    "KapyRepository",
    "MachineProfilePatch",
    "NotFoundError",
    "ProviderPatch",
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
