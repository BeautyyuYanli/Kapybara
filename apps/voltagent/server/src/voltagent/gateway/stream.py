"""Multiplexed WebSocket real-time stream (``WS /v3/stream``, Design 05 §2).

Implements the single authoritative deduplication and backpressure state machine:

1. **Upgrade authentication**: Inspects strictly the HTTP upgrade
   ``Authorization: Bearer`` header (never query params), rejecting unauthorized
   clients with an ``unauthorized`` error frame and close code ``4001``
   (``WS_CLOSE_UNAUTHORIZED``).
2. **Subscribe-before-replay lossless handoff**:
   - Accepts ``target`` as either ``{"kind": ..., "id": ...}`` or compact
     ``"kind:id"`` for ``channel``, ``thread``, and ``resource_group``.
   - Validates target existence, tombstone status, and (for ``channel`` and
     ``thread`` targets when ``after_seq > 0``) unfiltered ``MIN(seq)`` cursor
     retention (emitting ``error(sub_id, code="cursor_expired")`` if pruned).
   - Opens and confirms Redis Pub/Sub subscriptions FIRST, then re-checks
     PostgreSQL tombstone/retirement status so concurrent transitions during
     the subscribe window are never missed, replays durable PG rows as
     ``replay_event`` -> ``replay_end``, and drains buffered live frames
     dropping any ``seq <= watermark``.
   - For ``resource_group`` targets: snapshots the group's Channels present at
     subscribe time, tracks independent per-channel watermarks
     (``last_seq_by_channel`` on ``replay_end``), attaches ``channel_id`` to
     emitted frames, ignores individual channel ``retired`` frames while the
     group remains active, and terminates on group-level ``retired`` or any
     ``revoked`` control frame.
3. **Isolated per-subscription & connection backpressure**:
   - Each ``sub_id`` buffers live Redis frames in a bounded queue
     (``ws_sub_queue_size``) with a reserved terminal sentinel slot (zero
     per-frame task allocation). Queue overflow sets ``overflowed`` and emits
     ``error(sub_id, code="slow_subscription")`` without affecting sibling
     subscriptions; Redis disconnect/failure emits
     ``error(sub_id, code="stream_interrupted")`` cleanly instead of hanging.
   - Each connection drains a bounded outbound queue (``ws_conn_queue_size``)
     through a single writer coroutine; connection-wide overflow closes the
     socket with ``4008 slow_consumer``.
4. **Standard close codes & graceful drain**:
   - ``WS_CLOSE_GOING_AWAY`` (``1001``), ``WS_CLOSE_UNSUPPORTED_DATA``
     (``1003``), ``WS_CLOSE_UNAUTHORIZED`` (``4001``), and
     ``WS_CLOSE_SLOW_CONSUMER`` (``4008``) are emitted directly by the Gateway.
   - ``WS_CLOSE_FORBIDDEN`` (``4003``) and ``WS_CLOSE_CURSOR_EXPIRED``
     (``4010``) are exported as standard close-code constants for edge proxies
     and standalone clients (Design 05 §2.3); on a shared multiplexed
     connection the Gateway emits per-subscription ``error`` frames
     (``revoked`` / ``cursor_expired``) rather than dropping sibling streams.
   - ``GatewayStreamRegistry.close_all_going_away()`` closes all active
     connections cleanly with ``1001 going_away`` during ``SIGTERM`` drain.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, WebSocket
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)
from sqlmodel import col, select
from starlette.websockets import WebSocketDisconnect, WebSocketState

from voltagent.egress.router import serialize_channel_message, serialize_thread_event
from voltagent.spi.plumbing import VoltAgentMetrics
from voltagent.storage import repositories
from voltagent.storage.models import (
    Channel,
    ChannelMessage,
    MessageKind,
    ResourceGroup,
    Thread,
    ThreadEvent,
)
from voltagent.storage.redis import RedisClient, channel_stream_key, thread_events_key

from .auth import WS_CLOSE_UNAUTHORIZED, authenticate_ws_upgrade
from .deps import GatewayDependencies, GatewayDepsDep, resource_group_control_key

logger = logging.getLogger(__name__)

# Standard VoltAgent WS /v3/stream close codes (Design 05 §2.3)
WS_CLOSE_GOING_AWAY = 1001
WS_CLOSE_UNSUPPORTED_DATA = 1003
WS_CLOSE_FORBIDDEN = 4003
WS_CLOSE_SLOW_CONSUMER = 4008
WS_CLOSE_CURSOR_EXPIRED = 4010

TargetKind = Literal["channel", "thread", "resource_group"]
_VALID_TARGET_KINDS: frozenset[str] = frozenset({"channel", "thread", "resource_group"})

# Terminal queue sentinels pushed by the Redis pubsub pump into its reserved slot.
_PUMP_OVERFLOW = object()
_PUMP_CLOSED = object()
_PUMP_ERROR = object()


class _SubscribeTargetObject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: TargetKind
    id: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("target.id must be a non-empty string")
        return cleaned


class _SubscribeFrameInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sub_id: str = Field(min_length=1)
    target: _SubscribeTargetObject | str
    after_seq: StrictInt = Field(default=0, ge=0)
    include_ephemeral: StrictBool = True
    include_execution_steps: StrictBool = False
    message_kinds: list[MessageKind] | None = None

    @field_validator("sub_id")
    @classmethod
    def _strip_sub_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("subscribe requires a non-empty string sub_id")
        return cleaned


@dataclass(frozen=True)
class ParsedSubscribe:
    """Validated ``subscribe`` client frame."""

    sub_id: str
    target_kind: TargetKind
    target_id: str
    after_seq: int
    include_ephemeral: bool
    include_execution_steps: bool
    message_kinds: tuple[MessageKind, ...] | None


def parse_subscribe_target(raw: Any) -> tuple[TargetKind, str]:
    """Parse ``target`` from ``{"kind": ..., "id": ...}`` or compact ``"kind:id"`` string."""
    if isinstance(raw, _SubscribeTargetObject):
        return raw.kind, raw.id
    if isinstance(raw, dict):
        validated = _SubscribeTargetObject.model_validate(raw)
        return validated.kind, validated.id
    if isinstance(raw, str) and ":" in raw:
        kind, target_id = raw.split(":", 1)
        if kind not in _VALID_TARGET_KINDS:
            raise ValueError(
                f"Invalid target.kind {kind!r}; expected one of {sorted(_VALID_TARGET_KINDS)}"
            )
        cleaned_id = target_id.strip()
        if not cleaned_id:
            raise ValueError("target.id must be a non-empty string")
        return kind, cleaned_id  # type: ignore[return-value]
    raise ValueError("target must be an object {kind, id} or 'kind:id' string")


def parse_subscribe_frame(frame: dict[str, Any]) -> ParsedSubscribe:
    """Validate a client ``subscribe`` JSON frame via Pydantic v2 into ``ParsedSubscribe``."""
    model = _SubscribeFrameInput.model_validate(frame)
    target_kind, target_id = parse_subscribe_target(model.target)
    return ParsedSubscribe(
        sub_id=model.sub_id,
        target_kind=target_kind,
        target_id=target_id,
        after_seq=model.after_seq,
        include_ephemeral=model.include_ephemeral,
        include_execution_steps=model.include_execution_steps,
        message_kinds=tuple(model.message_kinds) if model.message_kinds is not None else None,
    )


class GatewayStreamRegistry:
    """Tracks active ``WS /v3/stream`` connections and synchronizes Prometheus metrics.

    Used by ``WS /v3/stream`` handlers and by process shutdown hooks
    (``await registry.close_all_going_away()``) to implement lossless rolling
    deploys with ``1001 going_away``.
    """

    def __init__(self, *, metrics: VoltAgentMetrics | None = None) -> None:
        self._metrics = metrics
        self._connections: set[_StreamConnection] = set()
        self._subscription_count = 0

    @property
    def active_connections(self) -> int:
        """Number of currently registered WebSocket connections."""
        return len(self._connections)

    @property
    def active_subscriptions(self) -> int:
        """Total number of active multiplexed ``sub_id`` streams across all connections."""
        return self._subscription_count

    def _sync_metrics(self) -> None:
        if self._metrics is not None:
            self._metrics.set_ws_active_subscriptions(self._subscription_count)

    def register_connection(self, conn: _StreamConnection) -> None:
        """Register an accepted stream connection."""
        self._connections.add(conn)

    def unregister_connection(self, conn: _StreamConnection) -> None:
        """Remove a closed stream connection."""
        self._connections.discard(conn)

    def on_subscription_added(self) -> None:
        """Increment the active subscription gauge."""
        self._subscription_count += 1
        self._sync_metrics()

    def on_subscription_removed(self) -> None:
        """Decrement the active subscription gauge (clamped at 0)."""
        self._subscription_count = max(0, self._subscription_count - 1)
        self._sync_metrics()

    async def close_all_going_away(self) -> int:
        """Close every active WebSocket connection with ``1001 going_away`` for drain."""
        snapshot = list(self._connections)
        if not snapshot:
            return 0
        await asyncio.gather(
            *(conn.close_with_code(WS_CLOSE_GOING_AWAY, "going_away") for conn in snapshot),
            return_exceptions=True,
        )
        return len(snapshot)


@dataclass
class _PubSubStream:
    """Bounded per-subscription Redis message buffer with reserved terminal sentinel slot."""

    max_items: int
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | object] = field(init=False)
    overflowed: bool = False
    error_reason: str | None = None

    def __post_init__(self) -> None:
        # Reserve 1 extra slot strictly for a single terminal sentinel so the
        # pump can always notify the consumer without blocking or dropping it.
        self.queue = asyncio.Queue(maxsize=self.max_items + 1)


async def _pump_pubsub_to_stream(pubsub: Any, stream: _PubSubStream) -> None:
    """Drain Redis Pub/Sub messages into ``stream`` and emit a sentinel on exit/error."""
    terminal_sentinel: object = _PUMP_CLOSED
    try:
        async for message in pubsub.listen():
            if message.get("type") != "message":
                continue
            raw_channel = message.get("channel")
            channel_name = (
                raw_channel.decode("utf-8") if isinstance(raw_channel, bytes) else str(raw_channel)
            )
            raw_data = message.get("data")
            text = raw_data.decode("utf-8") if isinstance(raw_data, bytes) else str(raw_data)
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                logger.warning("Skipping malformed JSON on Redis channel %s", channel_name)
                continue
            if not isinstance(decoded, dict):
                continue
            if stream.queue.qsize() >= stream.max_items:
                stream.overflowed = True
                terminal_sentinel = _PUMP_OVERFLOW
                return
            stream.queue.put_nowait((channel_name, decoded))
        stream.error_reason = "Redis pubsub stream closed unexpectedly"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Redis pubsub pump terminated unexpectedly: %s", exc, exc_info=True)
        stream.error_reason = f"Redis stream interrupted: {exc}"
        terminal_sentinel = _PUMP_ERROR
    finally:
        with suppress(asyncio.QueueFull):
            stream.queue.put_nowait(terminal_sentinel)


@asynccontextmanager
async def _open_pubsub_stream(
    redis: RedisClient,
    topics: Sequence[str],
    *,
    queue_size: int,
    sub_id: str,
) -> AsyncGenerator[_PubSubStream]:
    """Subscribe to ``topics`` BEFORE yielding, pump into a bounded queue, and clean up safely."""
    pubsub = redis.raw.pubsub()
    await pubsub.subscribe(*topics)
    stream = _PubSubStream(max_items=max(1, queue_size))
    pump_task = asyncio.create_task(
        _pump_pubsub_to_stream(pubsub, stream),
        name=f"voltagent-pubsub-{sub_id}",
    )
    try:
        yield stream
    finally:
        pump_task.cancel()
        with suppress(asyncio.CancelledError):
            await pump_task
        with suppress(Exception):
            if topics:
                await pubsub.unsubscribe(*topics)
        with suppress(Exception):
            await pubsub.aclose()


async def _safe_close_ws(websocket: WebSocket, *, code: int, reason: str = "") -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    with suppress(RuntimeError, WebSocketDisconnect):
        await websocket.close(code=code, reason=reason)


def _is_cursor_expired(*, after_seq: int, min_seq: int | None, last_seq: int) -> bool:
    if after_seq <= 0:
        return False
    if min_seq is not None:
        return min_seq > after_seq + 1
    return last_seq > after_seq


class _StreamConnection:
    """Manages one multiplexed ``WS /v3/stream`` connection, writer task, and subscriptions."""

    def __init__(self, websocket: WebSocket, deps: GatewayDependencies) -> None:
        self._ws = websocket
        self._deps = deps
        self._registry = deps.stream_registry
        self._outbound: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=max(1, deps.ws_conn_queue_size)
        )
        self._subs: dict[str, asyncio.Task[None]] = {}
        self._closing = False
        self._close_code: int | None = None
        self._close_reason: str = ""
        self._final_error_frame: dict[str, Any] | None = None
        self._close_event = asyncio.Event()

    def enqueue_frame(self, frame: dict[str, Any]) -> bool:
        """Non-blockingly enqueue an outbound JSON frame; triggers ``4008`` on overflow."""
        if self._closing:
            return False
        try:
            self._outbound.put_nowait(frame)
            return True
        except asyncio.QueueFull:
            self._trigger_close(WS_CLOSE_SLOW_CONSUMER, "slow_consumer")
            return False

    def enqueue_error(
        self,
        *,
        code: str,
        message: str,
        sub_id: str | None = None,
    ) -> bool:
        """Enqueue a structured JSON ``error`` frame."""
        frame: dict[str, Any] = {"type": "error", "code": code, "message": message}
        if sub_id is not None:
            frame["sub_id"] = sub_id
        return self.enqueue_frame(frame)

    def _trigger_close(self, code: int, reason: str) -> None:
        if not self._closing:
            self._closing = True
            self._close_code = code
            self._close_reason = reason
            self._close_event.set()

    async def close_with_code(self, code: int, reason: str) -> None:
        """Forcefully terminate this connection with the requested WebSocket close code."""
        self._trigger_close(code, reason)
        await self._cancel_all_subs()
        await _safe_close_ws(self._ws, code=code, reason=reason)

    async def run(self) -> None:
        """Execute reader and writer loops until disconnect, error, or graceful drain."""
        self._registry.register_connection(self)
        writer_task = asyncio.create_task(self._writer_loop(), name="voltagent-ws-writer")
        reader_task = asyncio.create_task(self._reader_loop(), name="voltagent-ws-reader")
        close_waiter = asyncio.create_task(self._close_event.wait(), name="voltagent-ws-close")

        try:
            done, pending = await asyncio.wait(
                {reader_task, writer_task, close_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if close_waiter in done and self._close_code is not None:
                # Forced close (slow_consumer, going_away, unsupported_frame):
                # cancel subs and writer first so any final error frame is sent
                # without contending with _writer_loop.
                await self._cancel_all_subs()
                for task in pending:
                    task.cancel()
                for task in pending:
                    with suppress(asyncio.CancelledError):
                        await task
                if (
                    self._final_error_frame is not None
                    and self._ws.application_state != WebSocketState.DISCONNECTED
                ):
                    with suppress(RuntimeError, WebSocketDisconnect):
                        await self._ws.send_json(self._final_error_frame)
                await _safe_close_ws(self._ws, code=self._close_code, reason=self._close_reason)
                return

            # Reader finished first (normal disconnect) or writer died on send error.
            self._closing = True
            await self._cancel_all_subs()
            if not writer_task.done():
                with suppress(asyncio.QueueFull):
                    self._outbound.put_nowait(None)
                writer_task.cancel()
            for task in (reader_task, writer_task, close_waiter):
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

            if self._close_code is not None:
                await _safe_close_ws(self._ws, code=self._close_code, reason=self._close_reason)
        finally:
            self._closing = True
            await self._cancel_all_subs()
            self._registry.unregister_connection(self)

    async def _writer_loop(self) -> None:
        try:
            while True:
                frame = await self._outbound.get()
                if frame is None:
                    return
                if self._ws.application_state == WebSocketState.DISCONNECTED:
                    return
                await self._ws.send_json(frame)
        except (WebSocketDisconnect, RuntimeError):
            return
        except asyncio.CancelledError:
            raise

    async def _reader_loop(self) -> None:
        try:
            while not self._closing:
                message = await self._ws.receive()
                if message["type"] == "websocket.disconnect":
                    return

                if message.get("bytes") is not None:
                    self._final_error_frame = {
                        "type": "error",
                        "code": "unsupported_frame",
                        "message": "Binary WebSocket frames are not supported",
                    }
                    self._trigger_close(WS_CLOSE_UNSUPPORTED_DATA, "unsupported_frame")
                    return

                text_frame = message.get("text")
                if text_frame is None:
                    continue

                try:
                    decoded = json.loads(text_frame)
                except json.JSONDecodeError:
                    self.enqueue_error(
                        code="invalid_request",
                        message="WebSocket frame must be valid JSON",
                    )
                    continue

                if not isinstance(decoded, dict):
                    self.enqueue_error(
                        code="invalid_request",
                        message="WebSocket frame must be a JSON object",
                    )
                    continue

                await self._handle_client_frame(decoded)
        except WebSocketDisconnect:
            return
        except asyncio.CancelledError:
            raise

    async def _handle_client_frame(self, frame: dict[str, Any]) -> None:
        frame_type = frame.get("type")
        if frame_type == "ping":
            self.enqueue_frame({"type": "pong", "ts": frame.get("ts")})
            return

        if frame_type == "unsubscribe":
            sub_id = frame.get("sub_id")
            if not isinstance(sub_id, str) or not sub_id.strip():
                self.enqueue_error(
                    code="invalid_request",
                    message="unsubscribe requires a non-empty string sub_id",
                )
                return
            await self._cancel_sub(sub_id.strip())
            return

        if frame_type == "subscribe":
            raw_sub_id = frame.get("sub_id")
            sub_id_hint = raw_sub_id if isinstance(raw_sub_id, str) else None
            try:
                parsed = parse_subscribe_frame(frame)
            except ValueError as exc:
                self.enqueue_error(
                    code="invalid_request",
                    message=str(exc),
                    sub_id=sub_id_hint,
                )
                return
            if parsed.sub_id in self._subs:
                self.enqueue_error(
                    code="invalid_request",
                    message=f"Subscription '{parsed.sub_id}' is already active",
                    sub_id=parsed.sub_id,
                )
                return
            self._start_sub(parsed)
            return

        raw_sub_id = frame.get("sub_id")
        self.enqueue_error(
            code="invalid_request",
            message=f"Unsupported frame type {frame_type!r}",
            sub_id=raw_sub_id if isinstance(raw_sub_id, str) else None,
        )

    def _start_sub(self, sub: ParsedSubscribe) -> None:
        self._registry.on_subscription_added()
        task = asyncio.create_task(
            self._run_subscription(sub),
            name=f"voltagent-ws-sub-{sub.sub_id}",
        )
        self._subs[sub.sub_id] = task

        def _on_done(finished: asyncio.Task[None]) -> None:
            if self._subs.get(sub.sub_id) is finished:
                del self._subs[sub.sub_id]
            self._registry.on_subscription_removed()

        task.add_done_callback(_on_done)

    async def _cancel_sub(self, sub_id: str) -> None:
        task = self._subs.pop(sub_id, None)
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _cancel_all_subs(self) -> None:
        tasks = list(self._subs.values())
        self._subs.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    async def _yield_if_queue_half_full(self) -> None:
        if self._outbound.qsize() >= max(1, self._outbound.maxsize // 2):
            await asyncio.sleep(0)

    # ------------------------------------------------------------------
    # Shared Subscription Lifecycle Helpers
    # ------------------------------------------------------------------

    async def _replay_channel_rows(
        self,
        sub: ParsedSubscribe,
        channel_id: str,
        *,
        include_channel_id: bool,
    ) -> int | None:
        """Paginate durable ``ChannelMessage`` rows after ``sub.after_seq``; return watermark."""
        watermark = sub.after_seq
        cursor = sub.after_seq
        batch_size = max(1, self._deps.ws_replay_batch_size)
        while True:
            async with self._deps.database.session() as session:
                rows = await repositories.list_channel_messages(
                    session,
                    channel_id,
                    after_seq=cursor,
                    limit=batch_size,
                    message_kinds=sub.message_kinds,
                )
            if not rows:
                break
            for msg in rows:
                frame: dict[str, Any] = {
                    "type": "replay_event",
                    "sub_id": sub.sub_id,
                    "seq": msg.seq,
                    "event": serialize_channel_message(msg),
                }
                if include_channel_id:
                    frame["channel_id"] = channel_id
                if not self.enqueue_frame(frame):
                    return None
                watermark = max(watermark, msg.seq)
                cursor = msg.seq
                await self._yield_if_queue_half_full()
            if len(rows) < batch_size:
                break
        return watermark

    async def _replay_thread_rows(self, sub: ParsedSubscribe) -> int | None:
        """Paginate durable ``ThreadEvent`` rows after ``sub.after_seq``; return watermark."""
        watermark = sub.after_seq
        cursor = sub.after_seq
        batch_size = max(1, self._deps.ws_replay_batch_size)
        while True:
            async with self._deps.database.session() as session:
                events = await repositories.list_thread_events(
                    session,
                    sub.target_id,
                    after_seq=cursor,
                    limit=batch_size,
                )
            if not events:
                break
            for event in events:
                if not self.enqueue_frame(
                    {
                        "type": "replay_event",
                        "sub_id": sub.sub_id,
                        "seq": event.seq,
                        "event": serialize_thread_event(event),
                    }
                ):
                    return None
                watermark = max(watermark, event.seq)
                cursor = event.seq
                await self._yield_if_queue_half_full()
            if len(events) < batch_size:
                break
        return watermark

    async def _consume_live_stream(
        self,
        sub: ParsedSubscribe,
        stream: _PubSubStream,
        on_frame: Callable[[str, dict[str, Any]], bool],
    ) -> None:
        """Drain buffered + live frames from ``stream`` without per-frame task allocation.

        ``on_frame(source_topic, payload)`` returns ``True`` to keep streaming
        or ``False`` to terminate this subscription cleanly.
        """
        while not self._closing:
            if stream.overflowed:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="slow_subscription",
                    message=(
                        f"Subscription '{sub.sub_id}' queue overflowed; reconnect from latest seq"
                    ),
                )
                return

            item = await stream.queue.get()
            if item is _PUMP_OVERFLOW:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="slow_subscription",
                    message=(
                        f"Subscription '{sub.sub_id}' queue overflowed; reconnect from latest seq"
                    ),
                )
                return
            if item is _PUMP_ERROR or item is _PUMP_CLOSED:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="stream_interrupted",
                    message=stream.error_reason or "Stream interrupted; reconnect from latest seq",
                )
                return

            source_topic, payload = item  # type: ignore[misc]
            if not on_frame(source_topic, payload):
                return

    def _forward_channel_live_frame(
        self,
        sub: ParsedSubscribe,
        payload: dict[str, Any],
        *,
        watermarks: dict[str, int],
        kind_allowlist: set[MessageKind] | None,
        include_channel_id: bool,
        control_filter: Callable[[str], bool],
    ) -> bool:
        """Dispatch one channel/resource_group Redis frame; return ``False`` to stop sub."""
        frame_type = payload.get("type")
        if frame_type == "subscription_control":
            action = str(payload.get("action") or "revoked")
            if control_filter(action):
                reason = str(payload.get("reason") or f"Subscription {action}")
                self.enqueue_error(sub_id=sub.sub_id, code=action, message=reason)
                return False
            return True

        if frame_type == "live_event":
            ch_id = payload.get("channel_id") if include_channel_id else sub.target_id
            seq = payload.get("seq")
            if not isinstance(ch_id, str) or not isinstance(seq, int):
                return True
            if seq <= watermarks.get(ch_id, 0):
                return True
            watermarks[ch_id] = seq
            if kind_allowlist is not None:
                mk = payload.get("message_kind")
                if mk is None and isinstance(payload.get("event"), dict):
                    mk = payload["event"].get("message_kind")
                if mk not in kind_allowlist:
                    return True
            out: dict[str, Any] = {
                "type": "live_event",
                "sub_id": sub.sub_id,
                "seq": seq,
                "event": payload.get("event"),
            }
            if include_channel_id:
                out["channel_id"] = ch_id
            if "turn_id" in payload and payload["turn_id"] is not None:
                out["turn_id"] = payload["turn_id"]
            return self.enqueue_frame(out)

        if frame_type == "execution_step":
            if not sub.include_execution_steps:
                return True
            out = {
                "type": "execution_step",
                "sub_id": sub.sub_id,
                "thread_id": payload.get("thread_id"),
                "thread_seq": payload.get("thread_seq"),
                "turn_id": payload.get("turn_id"),
                "causation_message_id": payload.get("causation_message_id"),
                "event": payload.get("event"),
            }
            if include_channel_id:
                out["channel_id"] = payload.get("channel_id")
            return self.enqueue_frame(out)

        if frame_type == "ephemeral_delta":
            if not sub.include_ephemeral:
                return True
            out = {
                "type": "ephemeral_delta",
                "sub_id": sub.sub_id,
                "thread_id": payload.get("thread_id"),
                "turn_id": payload.get("turn_id"),
                "part_index": payload.get("part_index", 0),
                "delta": payload.get("delta"),
            }
            if include_channel_id:
                out["channel_id"] = payload.get("channel_id")
            return self.enqueue_frame(out)

        return True

    async def _recheck_post_subscribe_status(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        fetch_status: Callable[[Any], Awaitable[str | None]],
    ) -> tuple[bool, str | None]:
        """Re-check tombstone and entity status in PG AFTER Redis subscription is active."""
        async with self._deps.database.session() as session:
            tombstone = await repositories.find_tombstone(
                session, namespace=namespace, resource_group_id=resource_group_id
            )
            if tombstone is not None:
                return True, None
            return False, await fetch_status(session)

    # ------------------------------------------------------------------
    # Target Subscription Runners
    # ------------------------------------------------------------------

    async def _run_subscription(self, sub: ParsedSubscribe) -> None:
        try:
            if sub.target_kind == "channel":
                await self._run_channel_subscription(sub)
            elif sub.target_kind == "thread":
                await self._run_thread_subscription(sub)
            else:
                await self._run_resource_group_subscription(sub)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in WS subscription %s", sub.sub_id)
            self.enqueue_error(
                sub_id=sub.sub_id,
                code="internal_error",
                message="Subscription terminated due to an internal error",
            )

    async def _run_channel_subscription(self, sub: ParsedSubscribe) -> None:
        async with self._deps.database.session() as session:
            channel = await repositories.get_channel(session, sub.target_id)
            if channel is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="not_found",
                    message=f"Channel '{sub.target_id}' not found",
                )
                return
            tombstone = await repositories.find_tombstone(
                session,
                namespace=channel.namespace,
                resource_group_id=channel.resource_group_id,
            )
            if tombstone is not None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"Channel '{sub.target_id}' has been tombstoned",
                )
                return
            if sub.after_seq > 0:
                min_seq = (
                    await session.execute(
                        select(sa.func.min(col(ChannelMessage.seq))).where(
                            col(ChannelMessage.channel_id) == sub.target_id
                        )
                    )
                ).scalar_one()
                if _is_cursor_expired(
                    after_seq=sub.after_seq, min_seq=min_seq, last_seq=channel.last_seq
                ):
                    self.enqueue_error(
                        sub_id=sub.sub_id,
                        code="cursor_expired",
                        message=(
                            f"Cursor after_seq={sub.after_seq} has been pruned "
                            f"for channel '{sub.target_id}'"
                        ),
                    )
                    return
            namespace = channel.namespace
            rg_id = channel.resource_group_id

        topic = channel_stream_key(sub.target_id)
        async with _open_pubsub_stream(
            self._deps.redis,
            (topic,),
            queue_size=self._deps.ws_sub_queue_size,
            sub_id=sub.sub_id,
        ) as stream:
            # Re-verify tombstone & status AFTER subscribing so transitions in the
            # pre-subscribe window are never lost.
            is_tombstoned, status_now = await self._recheck_post_subscribe_status(
                namespace=namespace,
                resource_group_id=rg_id,
                fetch_status=lambda s: s.scalar(
                    select(col(Channel.status)).where(col(Channel.channel_id) == sub.target_id)
                ),
            )
            if is_tombstoned or status_now is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"Channel '{sub.target_id}' has been tombstoned",
                )
                return

            watermark = await self._replay_channel_rows(
                sub, sub.target_id, include_channel_id=False
            )
            if watermark is None:
                return
            if not self.enqueue_frame(
                {"type": "replay_end", "sub_id": sub.sub_id, "last_seq": watermark}
            ):
                return
            if status_now == "archived":
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="retired",
                    message=f"Channel '{sub.target_id}' is archived",
                )
                return

            watermarks = {sub.target_id: watermark}
            kind_allowlist = set(sub.message_kinds) if sub.message_kinds is not None else None
            await self._consume_live_stream(
                sub,
                stream,
                lambda _topic, payload: self._forward_channel_live_frame(
                    sub,
                    payload,
                    watermarks=watermarks,
                    kind_allowlist=kind_allowlist,
                    include_channel_id=False,
                    control_filter=lambda _action: True,
                ),
            )

    async def _run_thread_subscription(self, sub: ParsedSubscribe) -> None:
        async with self._deps.database.session() as session:
            thread = await repositories.get_thread(session, sub.target_id)
            if thread is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="not_found",
                    message=f"Thread '{sub.target_id}' not found",
                )
                return
            tombstone = await repositories.find_tombstone(
                session,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
            )
            if tombstone is not None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"Thread '{sub.target_id}' has been tombstoned",
                )
                return
            if sub.after_seq > 0:
                min_seq = (
                    await session.execute(
                        select(sa.func.min(col(ThreadEvent.seq))).where(
                            col(ThreadEvent.thread_id) == sub.target_id
                        )
                    )
                ).scalar_one()
                if _is_cursor_expired(
                    after_seq=sub.after_seq, min_seq=min_seq, last_seq=thread.last_seq
                ):
                    self.enqueue_error(
                        sub_id=sub.sub_id,
                        code="cursor_expired",
                        message=(
                            f"Cursor after_seq={sub.after_seq} has been pruned "
                            f"for thread '{sub.target_id}'"
                        ),
                    )
                    return
            namespace = thread.namespace
            rg_id = thread.resource_group_id

        topic = thread_events_key(sub.target_id)
        async with _open_pubsub_stream(
            self._deps.redis,
            (topic,),
            queue_size=self._deps.ws_sub_queue_size,
            sub_id=sub.sub_id,
        ) as stream:
            is_tombstoned, status_now = await self._recheck_post_subscribe_status(
                namespace=namespace,
                resource_group_id=rg_id,
                fetch_status=lambda s: s.scalar(
                    select(col(Thread.status)).where(col(Thread.thread_id) == sub.target_id)
                ),
            )
            if is_tombstoned or status_now is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"Thread '{sub.target_id}' has been tombstoned",
                )
                return

            watermark = await self._replay_thread_rows(sub)
            if watermark is None:
                return
            if not self.enqueue_frame(
                {"type": "replay_end", "sub_id": sub.sub_id, "last_seq": watermark}
            ):
                return
            if status_now == "archived":
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="retired",
                    message=f"Thread '{sub.target_id}' is archived",
                )
                return

            state_wm = [watermark]

            def _on_thread_frame(_topic: str, payload: dict[str, Any]) -> bool:
                frame_type = payload.get("type")
                if frame_type == "subscription_control":
                    action = str(payload.get("action") or "revoked")
                    reason = str(payload.get("reason") or f"Subscription {action}")
                    self.enqueue_error(sub_id=sub.sub_id, code=action, message=reason)
                    return False
                if frame_type == "live_event":
                    seq = payload.get("seq")
                    if not isinstance(seq, int) or seq <= state_wm[0]:
                        return True
                    state_wm[0] = seq
                    out: dict[str, Any] = {
                        "type": "live_event",
                        "sub_id": sub.sub_id,
                        "seq": seq,
                        "event": payload.get("event"),
                    }
                    if "turn_id" in payload and payload["turn_id"] is not None:
                        out["turn_id"] = payload["turn_id"]
                    return self.enqueue_frame(out)
                if frame_type == "ephemeral_delta":
                    if not sub.include_ephemeral:
                        return True
                    return self.enqueue_frame(
                        {
                            "type": "ephemeral_delta",
                            "sub_id": sub.sub_id,
                            "thread_id": payload.get("thread_id", sub.target_id),
                            "turn_id": payload.get("turn_id"),
                            "part_index": payload.get("part_index", 0),
                            "delta": payload.get("delta"),
                        }
                    )
                return True

            await self._consume_live_stream(sub, stream, _on_thread_frame)

    async def _run_resource_group_subscription(self, sub: ParsedSubscribe) -> None:
        async with self._deps.database.session() as session:
            rg = await repositories.get_resource_group(session, sub.target_id)
            if rg is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="not_found",
                    message=f"ResourceGroup '{sub.target_id}' not found",
                )
                return
            tombstone = await repositories.find_tombstone(
                session,
                namespace=rg.namespace,
                resource_group_id=rg.resource_group_id,
            )
            if tombstone is not None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"ResourceGroup '{sub.target_id}' has been tombstoned",
                )
                return
            channel_ids = list(
                (
                    await session.execute(
                        select(col(Channel.channel_id))
                        .where(col(Channel.resource_group_id) == rg.resource_group_id)
                        .order_by(col(Channel.channel_id).asc())
                    )
                )
                .scalars()
                .all()
            )
            namespace = rg.namespace

        rg_control_topic = resource_group_control_key(sub.target_id)
        topics = [rg_control_topic, *(channel_stream_key(cid) for cid in channel_ids)]
        async with _open_pubsub_stream(
            self._deps.redis,
            topics,
            queue_size=self._deps.ws_sub_queue_size,
            sub_id=sub.sub_id,
        ) as stream:
            is_tombstoned, status_now = await self._recheck_post_subscribe_status(
                namespace=namespace,
                resource_group_id=sub.target_id,
                fetch_status=lambda s: s.scalar(
                    select(col(ResourceGroup.status)).where(
                        col(ResourceGroup.resource_group_id) == sub.target_id
                    )
                ),
            )
            if is_tombstoned or status_now is None:
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="revoked",
                    message=f"ResourceGroup '{sub.target_id}' has been tombstoned",
                )
                return

            # Independent per-channel watermarks keep sibling channel seqs isolated.
            watermarks: dict[str, int] = {}
            for cid in channel_ids:
                wm = await self._replay_channel_rows(sub, cid, include_channel_id=True)
                if wm is None:
                    return
                watermarks[cid] = wm

            if not self.enqueue_frame(
                {
                    "type": "replay_end",
                    "sub_id": sub.sub_id,
                    "last_seq": max(watermarks.values(), default=sub.after_seq),
                    "last_seq_by_channel": dict(watermarks),
                }
            ):
                return
            if status_now == "retired":
                self.enqueue_error(
                    sub_id=sub.sub_id,
                    code="retired",
                    message=f"ResourceGroup '{sub.target_id}' is retired",
                )
                return

            kind_allowlist = set(sub.message_kinds) if sub.message_kinds is not None else None
            await self._consume_live_stream(
                sub,
                stream,
                lambda source_topic, payload: self._forward_channel_live_frame(
                    sub,
                    payload,
                    watermarks=watermarks,
                    kind_allowlist=kind_allowlist,
                    include_channel_id=True,
                    # Ignore single-channel "retired" on an active RG subscription;
                    # terminate on RG-level control frames or any "revoked" frame.
                    control_filter=lambda action: (
                        source_topic == rg_control_topic or action == "revoked"
                    ),
                ),
            )


async def handle_stream_websocket(websocket: WebSocket, deps: GatewayDependencies) -> None:
    """Authenticate and serve a single ``WS /v3/stream`` connection."""
    ok = await authenticate_ws_upgrade(websocket, deps.api_token)
    if not ok:
        return
    if websocket.application_state == WebSocketState.CONNECTING:
        await websocket.accept()
    conn = _StreamConnection(websocket, deps)
    await conn.run()


ws_stream_router = APIRouter(tags=["voltagent-stream"])


@ws_stream_router.websocket("/v3/stream")
async def stream_endpoint(websocket: WebSocket, deps: GatewayDepsDep) -> None:
    """Multiplexed ``WS /v3/stream`` endpoint resolving dependencies via ``HTTPConnection``."""
    await handle_stream_websocket(websocket, deps)


__all__ = [
    "WS_CLOSE_CURSOR_EXPIRED",
    "WS_CLOSE_FORBIDDEN",
    "WS_CLOSE_GOING_AWAY",
    "WS_CLOSE_SLOW_CONSUMER",
    "WS_CLOSE_UNAUTHORIZED",
    "WS_CLOSE_UNSUPPORTED_DATA",
    "GatewayStreamRegistry",
    "ParsedSubscribe",
    "handle_stream_websocket",
    "parse_subscribe_frame",
    "parse_subscribe_target",
    "ws_stream_router",
]
