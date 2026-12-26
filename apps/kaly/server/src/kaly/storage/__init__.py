"""Independent PostgreSQL (SQLModel) and Redis storage layer for Kaly.

All 18 ``kaly_*`` runtime tables belong exclusively to this package and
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
    Machine,
    MachineSnapshot,
    MemberCallback,
    MemberCallbackDelivery,
    ResourceGroup,
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardSource,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    Tombstone,
    ToolEffect,
    serialize_thread_event,
    target_metadata,
)
from .redis import (
    MEMBER_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    PostCommitNotification,
    RedisClient,
    channel_stream_key,
    member_control_key,
    publish_notifications_best_effort,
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
    "Machine",
    "MachineSnapshot",
    "MemberCallback",
    "MemberCallbackDelivery",
    "NotFoundError",
    "PostCommitNotification",
    "RedisClient",
    "ResourceGroup",
    "StorageError",
    "SwitchboardEndpoint",
    "SwitchboardInboxItem",
    "SwitchboardSource",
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
    "publish_notifications_best_effort",
    "repositories",
    "serialize_thread_event",
    "target_metadata",
    "thread_control_key",
    "thread_events_key",
    "uuid7",
]
