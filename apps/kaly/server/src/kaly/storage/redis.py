"""Async Redis wrapper and Pub/Sub key helpers for Kaly live fan-out and nudges.

Redis is strictly a low-latency nudge and live SSE observation channel (LD-5 /
LD-6): PostgreSQL remains the durable source of truth, plaintext credentials
never enter Redis, and Redis is strictly forbidden as a synchronous RPC
transport or binary file relay.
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
OUTBOUND_CALLBACK_WAKE_CHANNEL = "kaly:outbound_callbacks:wake"
MACHINE_REVOCATIONS_CHANNEL = "kaly:machine:revocations"


def thread_events_key(thread_id: str) -> str:
    """Pub/Sub channel name for committed ThreadEvents and read-only SSE deltas."""
    return f"kaly:thread:{thread_id}:events"


def thread_control_key(thread_id: str) -> str:
    """Pub/Sub channel name for in-flight steer/cancel/revocation nudges to a leased Worker."""
    return f"kaly:thread:{thread_id}:control"


def resource_group_control_key(resource_group_id: str) -> str:
    """Pub/Sub channel name for ResourceGroup-wide ``retired`` / ``revoked`` SSE control."""
    return f"kaly:resource_group:{resource_group_id}:control"


class RedisClient:
    """Async Redis client wrapper providing JSON Pub/Sub helpers and health checks."""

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

    async def publish_outbound_callback_wake(self) -> int:
        """Publish a lightweight wake nudge to ``kaly:outbound_callbacks:wake``."""
        return await self.publish_json(OUTBOUND_CALLBACK_WAKE_CHANNEL, {"type": "wake"})

    async def publish_thread_event(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        """Publish a committed ThreadEvent or read-only observation delta."""
        return await self.publish_json(thread_events_key(thread_id), payload)

    async def publish_thread_control(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        """Publish a steer/cancel/revocation nudge to a leased Thread's control topic."""
        return await self.publish_json(thread_control_key(thread_id), payload)

    async def publish_machine_revocation(self, payload: Mapping[str, Any]) -> int:
        """Publish a credential/pool revocation notice to Gateway & Worker runtimes."""
        return await self.publish_json(MACHINE_REVOCATIONS_CHANNEL, payload)

    async def subscribe_json(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield ``(channel, decoded_payload)`` pairs from one or more Pub/Sub channels."""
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
    "OUTBOUND_CALLBACK_WAKE_CHANNEL",
    "WAKE_CHANNEL",
    "PostCommitNotification",
    "RedisClient",
    "publish_notifications_best_effort",
    "resource_group_control_key",
    "thread_control_key",
    "thread_events_key",
]
