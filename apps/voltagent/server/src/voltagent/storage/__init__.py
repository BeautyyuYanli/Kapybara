"""Independent PostgreSQL (SQLModel) and Redis storage layer for VoltAgent.

All 14 ``voltagent_*`` runtime tables belong exclusively to this package and
migrate via ``apps/voltagent/server/migrations/``. Plaintext credentials must
never be stored here.
"""

from __future__ import annotations

from . import models, repositories
from .db import Database, dispose_db, init_db, normalize_database_url
from .errors import (
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
    StorageError,
    TombstonedError,
)
from .ids import new_artifact_uri, new_id, uuid7
from .models import (
    Channel,
    ChannelMember,
    ChannelMessage,
    ControlSignal,
    InboxDelivery,
    Machine,
    PendingAction,
    ResourceGroup,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    Tombstone,
    ToolEffect,
    target_metadata,
)
from .redis import (
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)

__all__ = [
    "WAKE_CHANNEL",
    "Channel",
    "ChannelMember",
    "ChannelMessage",
    "ConflictError",
    "ControlSignal",
    "Database",
    "FencingError",
    "ForbiddenError",
    "InboxDelivery",
    "Machine",
    "NotFoundError",
    "PendingAction",
    "RedisClient",
    "ResourceGroup",
    "StorageError",
    "Thread",
    "ThreadCheckpoint",
    "ThreadEvent",
    "ThreadMachine",
    "Tombstone",
    "TombstonedError",
    "ToolEffect",
    "channel_stream_key",
    "dispose_db",
    "init_db",
    "models",
    "new_artifact_uri",
    "new_id",
    "normalize_database_url",
    "repositories",
    "target_metadata",
    "thread_control_key",
    "thread_events_key",
    "uuid7",
]
