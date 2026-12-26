"""Async Redis wrapper and Pub/Sub key helpers for Kaly live fan-out and nudges.

Redis is strictly a low-latency nudge and ephemeral delta channel in Kaly
(LD-5 / LD-6): PostgreSQL remains the durable source of truth, and plaintext
credentials must never be written to Redis keys or Pub/Sub payloads.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PostCommitNotification:
    """Single Redis Pub/Sub notification queued for publication strictly after PG commit."""

    topic: str
    payload: dict[str, Any]


async def publish_notifications_best_effort(
    redis: RedisClient | None,
    notifications: Sequence[PostCommitNotification],
) -> int:
    """Publish queued post-commit Redis notifications best-effort; returns published count."""
    if redis is None or not notifications:
        return 0
    published = 0
    for note in notifications:
        try:
            await redis.publish_json(note.topic, note.payload)
            published += 1
        except Exception:
            logger.warning(
                "Failed to publish post-commit notification to Redis topic %s",
                note.topic,
                exc_info=True,
            )
    return published

WAKE_CHANNEL = "kaly:wake"
MACHINE_REVOCATIONS_CHANNEL = "kaly:machine:revocations"
MEMBER_CALLBACK_WAKE_CHANNEL = "kaly:member_callbacks:wake"


def channel_stream_key(channel_id: str) -> str:
    """Pub/Sub channel name for committed messages and live stream deltas on a Channel."""
    return f"kaly:channel:{channel_id}:stream"


def member_control_key(namespace: str, actor_kind: str, actor_id: str) -> str:
    """Pub/Sub channel name for ``membership_changed`` notifications to Member streams."""
    return f"kaly:member:{namespace}:{actor_kind}:{actor_id}:control"


def thread_events_key(thread_id: str) -> str:
    """Pub/Sub channel name for execution events and ephemeral deltas on a Thread."""
    return f"kaly:thread:{thread_id}:events"


def thread_control_key(thread_id: str) -> str:
    """Pub/Sub channel name for in-flight steer/cancel/revocation nudges to a leased Worker."""
    return f"kaly:thread:{thread_id}:control"


class RedisClient:
    """Async Redis client wrapper providing JSON Pub/Sub helpers and health checks.

    Accepts either a ``redis_url`` or a pre-constructed ``redis.asyncio.Redis``
    client (for dependency injection in tests). Call ``await close()`` on
    shutdown when constructed with ``redis_url``.
    """

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        client: Redis | None = None,
    ) -> None:
        if client is not None:
            self._redis: Redis = client
            self._owns_client = False
        elif redis_url is not None:
            self._redis = Redis.from_url(redis_url, decode_responses=True)
            self._owns_client = True
        else:
            raise ValueError("RedisClient requires either redis_url or client")

    @property
    def raw(self) -> Redis:
        """Underlying ``redis.asyncio.Redis`` instance."""
        return self._redis

    async def publish_json(self, channel: str, payload: Mapping[str, Any]) -> int:
        """Serialize ``payload`` as compact JSON and publish to ``channel``."""
        encoded = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
        return await self._redis.publish(channel, encoded)

    async def publish_wake(
        self,
        thread_id: str | None = None,
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        """Publish a lightweight wake nudge to ``kaly:wake``."""
        body: dict[str, Any] = dict(payload) if payload is not None else {}
        if thread_id is not None:
            body.setdefault("thread_id", thread_id)
        body.setdefault("type", "wake")
        return await self.publish_json(WAKE_CHANNEL, body)

    async def publish_channel_event(self, channel_id: str, payload: Mapping[str, Any]) -> int:
        """Publish a live message or delta frame to a Channel's stream topic."""
        return await self.publish_json(channel_stream_key(channel_id), payload)

    async def publish_thread_event(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        """Publish an execution milestone or ephemeral delta to a Thread's event topic."""
        return await self.publish_json(thread_events_key(thread_id), payload)

    async def publish_thread_control(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        """Publish a steer/cancel/revocation nudge to a leased Thread's control topic."""
        return await self.publish_json(thread_control_key(thread_id), payload)

    async def publish_machine_revocation(self, payload: Mapping[str, Any]) -> int:
        """Publish a credential/pool revocation notice to all active Workers."""
        return await self.publish_json(MACHINE_REVOCATIONS_CHANNEL, payload)

    async def subscribe_json(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield ``(channel, decoded_payload)`` pairs from one or more Pub/Sub channels.

        Ignores subscription bookkeeping frames and logs/skips malformed or
        non-object JSON frames so a bad producer cannot crash a subscriber loop.
        """
        if not channels:
            return
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(*channels)
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                raw_channel = message.get("channel")
                channel_name = (
                    raw_channel.decode("utf-8")
                    if isinstance(raw_channel, bytes)
                    else str(raw_channel)
                )
                raw_data = message.get("data")
                text = raw_data.decode("utf-8") if isinstance(raw_data, bytes) else str(raw_data)
                try:
                    decoded = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning("Skipping malformed JSON on Redis channel %s", channel_name)
                    continue
                if isinstance(decoded, dict):
                    yield channel_name, decoded
                else:
                    logger.warning(
                        "Skipping non-object JSON payload on Redis channel %s", channel_name
                    )
        finally:
            try:
                await pubsub.unsubscribe(*channels)
            finally:
                await pubsub.aclose()

    async def ping(self) -> bool:
        """Verify Redis connectivity via ``PING``."""
        return await self._redis.ping()

    async def close(self) -> None:
        """Close the underlying Redis connection pool if owned by this wrapper."""
        if self._owns_client:
            await self._redis.aclose()


__all__ = [
    "MACHINE_REVOCATIONS_CHANNEL",
    "MEMBER_CALLBACK_WAKE_CHANNEL",
    "WAKE_CHANNEL",
    "PostCommitNotification",
    "RedisClient",
    "channel_stream_key",
    "member_control_key",
    "publish_notifications_best_effort",
    "thread_control_key",
    "thread_events_key",
]
