"""In-process async SSE fan-out hub for Kapy Room updates."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RoomEvent:
    """One Room-scoped event emitted to connected SSE observers."""

    event: str
    data: dict[str, Any]
    event_id: str | None = None


class RoomEventHub:
    """Lightweight in-process per-room pub/sub hub for SSE room streams."""

    def __init__(self, *, max_queue_size: int = 256) -> None:
        self._max_queue_size = max(16, max_queue_size)
        self._subscribers: dict[str, set[asyncio.Queue[RoomEvent]]] = {}

    def publish(
        self,
        room_id: str,
        *,
        event: str,
        data: Mapping[str, Any],
        event_id: str | None = None,
    ) -> int:
        queues = list(self._subscribers.get(room_id, ()))
        if not queues:
            return 0
        frame = RoomEvent(event=event, data=dict(data), event_id=event_id)
        delivered = 0
        for q in queues:
            try:
                q.put_nowait(frame)
                delivered += 1
            except asyncio.QueueFull:
                pass
        return delivered

    async def subscribe(self, room_id: str) -> AsyncIterator[RoomEvent]:
        q: asyncio.Queue[RoomEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.setdefault(room_id, set()).add(q)
        try:
            while True:
                yield await q.get()
        finally:
            subs = self._subscribers.get(room_id)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    self._subscribers.pop(room_id, None)
