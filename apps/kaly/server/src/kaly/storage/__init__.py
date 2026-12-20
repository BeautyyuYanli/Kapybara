"""Independent PostgreSQL (SQLModel) and Redis storage layer for Kaly.

All 16 ``kaly_*`` runtime tables belong exclusively to this package and
migrate via ``apps/kaly/server/migrations/``. Plaintext credentials must
never be stored here.
"""

from __future__ import annotations

from . import models, repositories
from .db import Database, dispose_db, init_db, normalize_database_url
from .errors import (
    BadRequestError,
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
    MachineSnapshot,
    MemberCallback,
    MemberCallbackDelivery,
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
    MEMBER_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    member_control_key,
    thread_control_key,
    thread_events_key,
)

__all__ = [
    "MEMBER_CALLBACK_WAKE_CHANNEL",
    "WAKE_CHANNEL",
    "BadRequestError",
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
    "MachineSnapshot",
    "MemberCallback",
    "MemberCallbackDelivery",
    "NotFoundError",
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
    "member_control_key",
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
