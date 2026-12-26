"""Standard HTTP Server-Sent Events (SSE) observation stream (Design 03 §2 / Design 05 §2).

Endpoint:
- ``GET /v3/threads/{thread_id}/stream?after_seq=0&include_deltas=true``

Invariants:
- Auth strictly via ``Authorization: Bearer <KALY_API_TOKEN>`` HTTP header
  (never URL query strings).
- Cursor resolution: ``Last-Event-ID`` HTTP header overrides ``after_seq`` when
  present and valid.
- Subscribe-before-replay handoff:
  1. Subscribe to Redis ``kaly:thread:{id}:events`` and
     ``kaly:resource_group:{rg_id}:control`` BEFORE reading PostgreSQL replay.
  2. Stream durable PG rows with ``seq > cursor`` as ``event: replay_event``
     (carrying ``id: <seq>``), followed by ``event: replay_end``.
  3. Drain buffered and live Redis messages:
     - ``live_event`` with ``seq > last_sent_seq`` -> ``id: <seq>`` +
       ``event: live_event``;
     - ``delta`` (when ``include_deltas=true``) -> ``event: delta`` (NO ``id:``);
     - ``stream_control`` (``retired | revoked``), ``slow_consumer``, or
       ``going_away`` -> single terminal ``event: error`` frame and clean close.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncGenerator, Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from kaly.spi.plumbing import KalyMetrics
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import serialize_thread_event
from kaly.storage.redis import resource_group_control_key, thread_events_key

from .auth import require_gateway_auth
from .deps import GatewayDepsDep
from .errors import GatewayHTTPError

logger = logging.getLogger(__name__)

sse_stream_router = APIRouter(
    prefix="/v3",
    tags=["stream"],
    dependencies=[Depends(require_gateway_auth)],
)


def format_sse_frame(
    *,
    event: str,
    data: Mapping[str, Any],
    event_id: int | str | None = None,
) -> str:
    """Format one canonical Server-Sent Event frame."""
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    encoded = json.dumps(dict(data), separators=(",", ":"), ensure_ascii=False)
    lines.append(f"data: {encoded}")
    return "\n".join(lines) + "\n\n"


class SseStreamRegistry:
    """Tracks active SSE connections for metrics and graceful ``going_away`` shutdown."""

    def __init__(self, *, metrics: KalyMetrics | None = None) -> None:
        self._metrics = metrics
        self._shutdown_events: set[asyncio.Event] = set()

    @property
    def active_count(self) -> int:
        return len(self._shutdown_events)

    def register(self) -> asyncio.Event:
        ev = asyncio.Event()
        self._shutdown_events.add(ev)
        self._sync_metrics()
        return ev

    def unregister(self, ev: asyncio.Event) -> None:
        self._shutdown_events.discard(ev)
        self._sync_metrics()

    async def close_all_going_away(self) -> None:
        """Signal all active SSE streams to emit ``error(code='going_away')`` and close."""
        for ev in list(self._shutdown_events):
            ev.set()

    def _sync_metrics(self) -> None:
        if self._metrics is not None:
            self._metrics.set_sse_active_streams(len(self._shutdown_events))


def _resolve_cursor(after_seq: int, last_event_id: str | None) -> int:
    if last_event_id is not None and last_event_id.strip():
        try:
            parsed = int(last_event_id.strip())
            if parsed >= 0:
                return parsed
        except ValueError:
            pass
    return max(0, after_seq)


@sse_stream_router.get("/threads/{thread_id}/stream")
async def stream_thread_events(
    thread_id: str,
    request: Request,
    deps: GatewayDepsDep,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    include_deltas: Annotated[bool, Query()] = True,
) -> StreamingResponse:
    """Stream durable ``kaly_thread_events`` replay + live events + optional Scheme-2 deltas."""
    cursor = _resolve_cursor(after_seq, request.headers.get("last-event-id"))

    # Pre-stream validation before opening text/event-stream response
    async with deps.database.session() as session:
        thread = await repositories.get_thread(session, thread_id)
        if thread is None:
            raise NotFoundError(
                f"Thread '{thread_id}' not found",
                details={"thread_id": thread_id},
            )
        await repositories.assert_not_tombstoned(
            session,
            namespace=thread.namespace,
            resource_group_id=thread.resource_group_id,
        )
        min_seq = await repositories.get_thread_min_event_seq(session, thread_id)
        if cursor > 0 and min_seq is not None and cursor < (min_seq - 1):
            raise GatewayHTTPError(
                410,
                "cursor_expired",
                f"Cursor {cursor} predates earliest retained event seq {min_seq}",
                details={"after_seq": cursor, "min_seq": min_seq},
            )
        rg_id = thread.resource_group_id

    async def _event_generator() -> AsyncGenerator[str]:
        shutdown_event = deps.sse_registry.register()
        live_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=deps.sse_queue_size)
        sub_ready = asyncio.Event()
        slow_consumer = asyncio.Event()
        stop_sub = asyncio.Event()

        topics = (thread_events_key(thread_id), resource_group_control_key(rg_id))

        async def _redis_pump() -> None:
            try:
                sub_iter = deps.redis.subscribe_json(*topics)
                # Mark ready as soon as subscription iterator is created; first yield begins below.
                sub_ready.set()
                async for _channel, payload in sub_iter:
                    if stop_sub.is_set() or shutdown_event.is_set():
                        return
                    try:
                        live_queue.put_nowait(payload)
                    except asyncio.QueueFull:
                        slow_consumer.set()
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                sub_ready.set()
                logger.debug("SSE Redis subscriber for %s ended", thread_id, exc_info=True)

        pump_task = asyncio.create_task(_redis_pump(), name=f"kaly-sse-{thread_id}")
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sub_ready.wait(), timeout=2.0)

            # Phase 1: Durable PG replay strictly > cursor
            last_sent_seq = cursor
            while True:
                if await request.is_disconnected():
                    return
                if shutdown_event.is_set():
                    yield format_sse_frame(
                        event="error",
                        data={"code": "going_away", "message": "Gateway shutting down"},
                    )
                    return

                async with deps.database.session() as session:
                    batch = await repositories.list_thread_events(
                        session,
                        thread_id=thread_id,
                        after_seq=last_sent_seq,
                        limit=deps.sse_replay_batch_size,
                    )
                if not batch:
                    break
                for ev in batch:
                    last_sent_seq = ev.seq
                    yield format_sse_frame(
                        event="replay_event",
                        event_id=ev.seq,
                        data=serialize_thread_event(ev),
                    )
                if len(batch) < deps.sse_replay_batch_size:
                    break

            yield format_sse_frame(
                event="replay_end",
                data={"thread_id": thread_id, "last_seq": last_sent_seq},
            )

            # Phase 2: Live Redis fan-out with deduplication and keepalives
            while True:
                if await request.is_disconnected():
                    return
                if slow_consumer.is_set():
                    yield format_sse_frame(
                        event="error",
                        data={
                            "code": "slow_consumer",
                            "message": "SSE consumer queue overflow; reconnect with Last-Event-ID",
                        },
                    )
                    return
                if shutdown_event.is_set():
                    yield format_sse_frame(
                        event="error",
                        data={"code": "going_away", "message": "Gateway shutting down"},
                    )
                    return

                get_task = asyncio.create_task(live_queue.get())
                shutdown_wait = asyncio.create_task(shutdown_event.wait())
                slow_wait = asyncio.create_task(slow_consumer.wait())
                try:
                    done, pending = await asyncio.wait(
                        {get_task, shutdown_wait, slow_wait},
                        timeout=deps.sse_keepalive_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                except asyncio.CancelledError:
                    for task in (get_task, shutdown_wait, slow_wait):
                        if not task.done():
                            task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await task
                    raise

                if not done:
                    yield ": keepalive\n\n"
                    continue

                if slow_wait in done:
                    yield format_sse_frame(
                        event="error",
                        data={
                            "code": "slow_consumer",
                            "message": "SSE consumer queue overflow; reconnect with Last-Event-ID",
                        },
                    )
                    return

                if shutdown_wait in done:
                    yield format_sse_frame(
                        event="error",
                        data={"code": "going_away", "message": "Gateway shutting down"},
                    )
                    return

                msg = get_task.result()
                msg_type = str(msg.get("type") or "")

                if msg_type == "live_event":
                    ev_dict = msg.get("event")
                    seq = msg.get("seq")
                    if isinstance(ev_dict, Mapping) and isinstance(seq, int):
                        if seq <= last_sent_seq:
                            continue
                        last_sent_seq = seq
                        yield format_sse_frame(
                            event="live_event",
                            event_id=seq,
                            data=ev_dict,
                        )
                elif msg_type == "delta":
                    if not include_deltas:
                        continue
                    yield format_sse_frame(
                        event="delta",
                        data={
                            "thread_id": str(msg.get("thread_id") or thread_id),
                            "turn_id": msg.get("turn_id"),
                            "step": msg.get("step", 0),
                            "kind": str(msg.get("kind") or "text"),
                            "text": str(msg.get("text") or ""),
                        },
                    )
                elif msg_type == "stream_control":
                    action = str(msg.get("action") or "revoked")
                    reason = str(msg.get("reason") or action)
                    yield format_sse_frame(
                        event="error",
                        data={"code": action, "message": reason},
                    )
                    return
        finally:
            stop_sub.set()
            if not pump_task.done():
                pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pump_task
            deps.sse_registry.unregister(shutdown_event)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


__all__ = ["SseStreamRegistry", "format_sse_frame", "sse_stream_router"]
