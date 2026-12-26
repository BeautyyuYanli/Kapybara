"""Unit and live tests for storage IDs, error hierarchy, DB setup, and Redis Pub/Sub."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from kaly.config import KalySettings
from kaly.storage.db import Database, dispose_db, init_db, normalize_database_url
from kaly.storage.errors import (
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
    StorageError,
    TombstonedError,
)
from kaly.storage.ids import new_artifact_uri, new_id, uuid7
from kaly.storage.redis import (
    OUTBOUND_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    RedisClient,
    resource_group_control_key,
    thread_control_key,
    thread_events_key,
)


def test_uuid7_rfc9562_and_strict_monotonic_ordering() -> None:
    generated = [uuid7() for _ in range(500)]
    for item in generated:
        assert isinstance(item, uuid.UUID)
        assert item.version == 7
        assert item.variant == uuid.RFC_4122

    as_strings = [str(u) for u in generated]
    assert len(set(as_strings)) == len(as_strings)
    assert as_strings == sorted(as_strings)


def test_new_id_and_artifact_uri() -> None:
    prefixed = new_id("th")
    assert prefixed.startswith("th_")
    assert uuid.UUID(prefixed.removeprefix("th_")).version == 7

    normalized = new_id("rg_")
    assert normalized.startswith("rg_")
    assert not normalized.startswith("rg__")

    raw = new_id("")
    assert uuid.UUID(raw).version == 7

    uri = new_artifact_uri()
    assert uri.startswith("artifact://")
    assert uuid.UUID(uri.removeprefix("artifact://")).version == 7


def test_storage_error_hierarchy_and_codes() -> None:
    base = StorageError("Custom failure", code="custom_code", details={"k": "v"})
    assert base.code == "custom_code"
    assert base.message == "Custom failure"
    assert base.to_dict() == {
        "code": "custom_code",
        "message": "Custom failure",
        "details": {"k": "v"},
    }

    nf = NotFoundError("Thread missing")
    assert isinstance(nf, StorageError)
    assert nf.code == "not_found"
    assert nf.message == "Thread missing"

    fb = ForbiddenError("Denied", code="cross_namespace_forbidden")
    assert fb.code == "cross_namespace_forbidden"

    cf = ConflictError("Archived", code="channel_retired")
    assert cf.code == "channel_retired"

    tb = TombstonedError("Scope purged")
    assert isinstance(tb, ConflictError)
    assert tb.code == "tombstoned"

    fe = FencingError("Stale token")
    assert isinstance(fe, ConflictError)
    assert fe.code == "fencing_token_mismatch"


def test_normalize_database_url() -> None:
    assert (
        normalize_database_url("postgresql://u:p@localhost:5432/db")
        == "postgresql+psycopg://u:p@localhost:5432/db"
    )
    assert (
        normalize_database_url("postgres://u:p@localhost:5432/db")
        == "postgresql+psycopg://u:p@localhost:5432/db"
    )
    assert (
        normalize_database_url("postgresql+psycopg://u:p@localhost:5432/db")
        == "postgresql+psycopg://u:p@localhost:5432/db"
    )


async def test_init_and_dispose_db_eagerly_configures_engine() -> None:
    settings = KalySettings(
        database_url="postgresql://kaly:kaly@127.0.0.1:5432/kaly",
        db_pool_size=4,
        db_max_overflow=6,
        db_pool_timeout=15.0,
    )
    db = init_db(settings)
    try:
        assert isinstance(db, Database)
        assert db.url == "postgresql+psycopg://kaly:kaly@127.0.0.1:5432/kaly"
        pool: Any = db.engine.sync_engine.pool
        assert pool.size() == 4
        assert pool._max_overflow == 6  # noqa: SLF001
        assert pool._timeout == 15.0  # noqa: SLF001
    finally:
        await dispose_db(db)


async def test_database_from_url_ignores_unrelated_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KALY_PORT", "not-a-valid-port")
    db = Database.from_url(
        "postgresql://kaly:kaly@127.0.0.1:5432/kaly",
        pool_size=3,
        max_overflow=2,
        pool_timeout=9.0,
    )
    try:
        pool: Any = db.engine.sync_engine.pool
        assert pool.size() == 3
        assert pool._max_overflow == 2  # noqa: SLF001
        assert pool._timeout == 9.0  # noqa: SLF001
    finally:
        await db.dispose()


def test_redis_key_helpers() -> None:
    assert WAKE_CHANNEL == "kaly:wake"
    assert OUTBOUND_CALLBACK_WAKE_CHANNEL == "kaly:outbound_callbacks:wake"
    assert resource_group_control_key("rg_1") == "kaly:resource_group:rg_1:control"
    assert thread_events_key("th_1") == "kaly:thread:th_1:events"
    assert thread_control_key("th_1") == "kaly:thread:th_1:control"


class _FakePubSub:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = messages
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:
        self.subscribed.extend(channels)

    async def unsubscribe(self, *channels: str) -> None:
        self.unsubscribed.extend(channels)

    async def aclose(self) -> None:
        self.closed = True

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        for msg in self._messages:
            yield msg


class _FakeRedis:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self.published: list[tuple[str, str]] = []
        self.pubsub_instance = _FakePubSub(messages or [])

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        return 1

    def pubsub(self) -> _FakePubSub:
        return self.pubsub_instance

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


async def test_redis_client_publish_and_subscribe_json_filters_malformed() -> None:
    fake = _FakeRedis(
        messages=[
            {"type": "subscribe", "channel": WAKE_CHANNEL, "data": 1},
            {"type": "message", "channel": WAKE_CHANNEL, "data": "not-json"},
            {"type": "message", "channel": WAKE_CHANNEL, "data": "[1, 2, 3]"},
            {
                "type": "message",
                "channel": thread_control_key("th_9"),
                "data": json.dumps({"kind": "cancel", "mode": "force"}),
            },
        ]
    )
    client = RedisClient(client=fake)  # type: ignore[arg-type]

    assert await client.ping() is True
    assert await client.publish_wake("th_9") == 1
    assert await client.publish_outbound_callback_wake() == 1
    assert await client.publish_thread_event("th_9", {"seq": 2}) == 1
    assert await client.publish_thread_control("th_9", {"kind": "cancel"}) == 1

    assert [ch for ch, _ in fake.published] == [
        WAKE_CHANNEL,
        OUTBOUND_CALLBACK_WAKE_CHANNEL,
        "kaly:thread:th_9:events",
        "kaly:thread:th_9:control",
    ]
    assert json.loads(fake.published[0][1]) == {"thread_id": "th_9", "type": "wake"}

    received = [
        item async for item in client.subscribe_json(WAKE_CHANNEL, thread_control_key("th_9"))
    ]
    assert received == [(thread_control_key("th_9"), {"kind": "cancel", "mode": "force"})]
    assert fake.pubsub_instance.unsubscribed == [WAKE_CHANNEL, thread_control_key("th_9")]
    assert fake.pubsub_instance.closed is True


async def test_redis_client_live_pubsub_roundtrip(redis_client: RedisClient) -> None:
    topic = thread_control_key(new_id("th"))
    received: list[tuple[str, dict[str, Any]]] = []

    async def _consumer() -> None:
        async for ch, msg in redis_client.subscribe_json(topic):
            received.append((ch, msg))
            break

    task = asyncio.create_task(_consumer())
    try:
        # Poll publish until Redis confirms >= 1 active subscriber on the topic.
        deadline = time.monotonic() + 3.0
        delivered = 0
        while time.monotonic() < deadline and delivered == 0:
            delivered = await redis_client.publish_json(
                topic, {"kind": "cancel", "mode": "cooperative"}
            )
            if delivered == 0:
                await asyncio.sleep(0.01)
        assert delivered >= 1
        async with asyncio.timeout(3.0):
            await task
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert received == [(topic, {"kind": "cancel", "mode": "cooperative"})]
