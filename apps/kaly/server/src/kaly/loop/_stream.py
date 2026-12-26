"""Scheme-2 read-only Thread observation delta coalescer and event commit helpers.

Implements Design 03 §1 (LD-3):
- Token deltas (``kind: "thinking" | "text"``) are emitted strictly as read-only
  observation frames on ``kaly:thread:{thread_id}:events`` tagged with
  ``(thread_id, turn_id, step, kind, text)``.
- Zero Switchboard egress routing, zero ``@to:``/``DONE`` byte buffering, zero
  ``StagedDraft`` state machine, and zero draft retraction on tool calls.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from kaly.spi.protocols import TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.models import Machine, ThreadEvent, serialize_thread_event
from kaly.storage.redis import (
    OUTBOUND_CALLBACK_WAKE_CHANNEL,
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
    thread_events_key,
)

logger = logging.getLogger(__name__)

DeltaKind = Literal["thinking", "text"]


def build_thread_live_notification(
    event: ThreadEvent,
    *,
    turn_id: str | None = None,
) -> PostCommitNotification:
    """Build a Redis ``live_event`` notification targeting ``thread_events_key``."""
    return PostCommitNotification(
        topic=thread_events_key(event.thread_id),
        payload={
            "type": "live_event",
            "thread_id": event.thread_id,
            "seq": event.seq,
            "turn_id": turn_id if turn_id is not None else event.turn_id,
            "event": serialize_thread_event(event),
        },
    )


class DeltaCoalescer:
    """Coalesce Scheme-2 read-only observation deltas for one ``(turn_id, step, kind)``."""

    def __init__(
        self,
        *,
        redis: RedisClient | None,
        thread_id: str,
        turn_id: str,
        step: int,
        kind: DeltaKind,
        flush_interval_seconds: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> None:
        self._redis = redis
        self._thread_id = thread_id
        self._turn_id = turn_id
        self._step = step
        self._kind = kind
        self._interval = max(0.01, flush_interval_seconds)
        self._max_chars = max(1, flush_max_chars)
        self._buf: list[str] = []
        self._buffered_chars = 0
        self._last_flush = 0.0
        self._emitted_any = False

    @property
    def emitted_any(self) -> bool:
        """Return ``True`` if at least one delta frame was published."""
        return self._emitted_any

    async def append(self, text: str) -> None:
        """Buffer ``text`` and flush once size or interval window is reached."""
        if not text:
            return
        self._buf.append(text)
        self._buffered_chars += len(text)
        now = time.monotonic()
        if (
            self._buffered_chars >= self._max_chars
            or (now - self._last_flush) >= self._interval
        ):
            await self.flush(force=True)

    async def flush(self, *, force: bool = True) -> None:
        """Publish buffered delta text onto ``kaly:thread:{thread_id}:events``."""
        if not self._buf:
            return
        now = time.monotonic()
        if (
            not force
            and self._buffered_chars < self._max_chars
            and (now - self._last_flush) < self._interval
        ):
            return
        joined = "".join(self._buf)
        self._buf.clear()
        self._buffered_chars = 0
        self._last_flush = now
        if self._redis is None or not joined:
            return
        self._emitted_any = True
        with contextlib.suppress(Exception):
            await self._redis.publish_json(
                thread_events_key(self._thread_id),
                {
                    "type": "delta",
                    "thread_id": self._thread_id,
                    "turn_id": self._turn_id,
                    "step": self._step,
                    "kind": self._kind,
                    "text": joined,
                },
            )


async def append_thread_event_committed(
    *,
    database: Database,
    redis: RedisClient | None,
    thread_id: str,
    fencing_token: int,
    event_type: str,
    turn_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
    enqueue_callback: bool = False,
    suppress_errors: bool = False,
) -> ThreadEvent | None:
    """Persist one fenced ``ThreadEvent`` (and optional outbox row) and publish live frame."""
    try:
        async with database.session() as session:
            ev, delivery = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                event_type=event_type,
                turn_id=turn_id,
                payload_json=payload,
                enqueue_callback=enqueue_callback,
            )
            await session.commit()
    except (FencingError, ConflictError):
        if suppress_errors:
            return None
        raise

    notifications: list[PostCommitNotification] = [
        build_thread_live_notification(ev, turn_id=turn_id)
    ]
    if delivery is not None:
        notifications.append(
            PostCommitNotification(
                topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                payload={"type": "wake", "delivery_id": delivery.delivery_id},
            )
        )
    await publish_notifications_best_effort(redis, notifications)
    return ev


async def touch_machine_last_used(database: Database, machine_id: str) -> None:
    """Refresh ``last_used_at`` / ``updated_at`` for an active ``Machine`` row."""
    async with database.session() as session:
        await repositories.touch_machine_last_used(session, machine_id, now=datetime.now(UTC))
        await session.commit()


async def report_machine_lost(
    *,
    database: Database,
    redis: RedisClient | None,
    telemetry: TelemetrySink | None,
    thread_id: str,
    resource_group_id: str,
    namespace: str,
    fencing_token: int,
    turn_id: str,
    machine: Machine,
    alias: str | None,
    exc: Exception,
) -> None:
    """Record ``machine_lost`` telemetry and persist an honest ``machine_lost`` ``ThreadEvent``."""
    if telemetry is not None:
        try:
            await telemetry.record_usage(
                metrics={
                    "event": "machine_lost",
                    "machine_id": machine.machine_id,
                    "backend_type": machine.backend_type,
                    "machine_owner_rg_id": machine.resource_group_id,
                    "resource_group_id": resource_group_id,
                    "namespace": namespace,
                    "thread_id": thread_id,
                }
            )
        except Exception:
            logger.warning("Failed to emit machine_lost telemetry", exc_info=True)

    try:
        await append_thread_event_committed(
            database=database,
            redis=redis,
            thread_id=thread_id,
            fencing_token=fencing_token,
            event_type="machine_lost",
            turn_id=turn_id,
            payload={
                "machine_id": machine.machine_id,
                "alias": alias,
                "backend_type": machine.backend_type,
                "message": str(exc),
            },
            suppress_errors=True,
        )
    except Exception:
        logger.warning("Failed to record machine_lost ThreadEvent", exc_info=True)


__all__ = [
    "DeltaCoalescer",
    "DeltaKind",
    "append_thread_event_committed",
    "build_thread_live_notification",
    "report_machine_lost",
    "touch_machine_last_used",
]
