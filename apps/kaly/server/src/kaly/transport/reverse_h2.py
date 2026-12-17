"""Worker-side Reverse-H2-over-WebSocket server multiplexing concurrent ASGI streams.

Implements Plane 2 of Design 06 §1.2-1.3 (LD-5 / LD-13):
- Worker initiates an outbound binary WebSocket connection to the Machine daemon
  (``GET /v1/tunnels/{tunnel_id}/stream``, served by ``packages/kaly-machine``
  embedded in host binaries such as ``kapy daemon``) with
  ``compression=None``, Bearer control authentication, duplicate-free ``Host``
  header override, optional mTLS ``SSLContext``, and ``use_env_proxy`` control.
- Inside that single binary WebSocket, roles invert at the HTTP/2 layer:
  the Machine daemon acts as an ``h2c`` HTTP/2 client while
  ``ReverseH2TunnelClient`` runs ``h2.connection.H2Connection(client_side=False)``
  as an HTTP/2 server.
- Each inbound HTTP/2 stream launches an independent ASGI task with a sanitized
  HTTP/2 scope and trusted ``scope["kaly.tunnel"] = tunnel_context``,
  end-to-end H2 flow-control backpressure (always replenishing the connection
  inbound window even when handlers reject unread bodies or streams reset),
  immediate zero-buffering flush for SSE / Streamable HTTP MCP, and bounded
  reconnect within ``reconnect_grace_seconds`` (stopping immediately on
  permanent 401/403/404 handshake rejections).
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import websockets.asyncio.client as ws_client
import websockets.exceptions as ws_exceptions
from websockets.asyncio.client import ClientConnection

from .context import TUNNEL_SCOPE_KEY, TunnelContext

logger = logging.getLogger(__name__)

ASGIReceive = Callable[[], Awaitable[dict[str, Any]]]
ASGISend = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[dict[str, Any], ASGIReceive, ASGISend], Awaitable[None]]

INTERNAL_AUTHORITY: str = "kaly-transport.internal"
_PERMANENT_HANDSHAKE_STATUSES: frozenset[int] = frozenset({401, 403, 404})

# Inbound headers unconditionally stripped before forwarding to ASGI routes.
_STRIPPED_INBOUND_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "x-tunnel-token",
        "connection",
        "upgrade",
        "te",
        "keep-alive",
        "transfer-encoding",
        "host",
    }
)

# RFC 7540 §8.1.2.2 connection-specific headers illegal in HTTP/2 responses.
_FORBIDDEN_H2_RESPONSE_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "transfer-encoding",
        "upgrade",
        "te",
    }
)


@dataclass(frozen=True)
class TunnelDialConfig:
    """Outbound dial configuration for connecting Worker Reverse-H2 to the Machine daemon."""

    ws_url: str
    control_token: str = field(repr=False)
    host_override: str | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    ssl_context: ssl.SSLContext | None = None
    use_env_proxy: bool = False
    ping_interval: float = 20.0
    ping_timeout: float = 10.0
    max_concurrent_streams: int = 64
    reconnect_grace_seconds: float = 30.0
    reconnect_initial_backoff: float = 0.1
    reconnect_max_backoff: float = 2.0


def _make_host_override_connection_cls(host_override: str) -> type[ClientConnection]:
    """Build a ``ClientConnection`` subclass that replaces ``Host`` without duplicating it.

    ``websockets`` appends keys when applying ``additional_headers``, which
    would otherwise emit two ``Host`` headers. Replacing ``Host`` directly on
    the generated handshake request guarantees a single ``Host`` header.
    """

    class _HostOverrideClientConnection(ClientConnection):
        async def handshake(
            self,
            additional_headers: Any = None,
            user_agent_header: str | None = None,
        ) -> None:
            orig_connect = self.protocol.connect

            def _connect_with_host() -> Any:
                req = orig_connect()
                del req.headers["Host"]
                req.headers["Host"] = host_override
                return req

            self.protocol.connect = _connect_with_host  # type: ignore[method-assign]
            try:
                await super().handshake(
                    additional_headers=additional_headers,
                    user_agent_header=user_agent_header,
                )
            finally:
                self.protocol.connect = orig_connect  # type: ignore[method-assign]

    return _HostOverrideClientConnection


def _prepare_ws_headers_and_host(config: TunnelDialConfig) -> tuple[dict[str, str], str | None]:
    headers: dict[str, str] = {}
    effective_host = config.host_override
    for key, value in config.extra_headers.items():
        if key.lower() == "host":
            if effective_host is None:
                effective_host = value
            continue
        if key.lower() == "authorization":
            continue
        headers[key] = value
    headers["Authorization"] = f"Bearer {config.control_token}"
    return headers, effective_host


def _sanitize_h2_request_headers(
    raw_headers: list[tuple[str, str]],
) -> tuple[str, str, str, list[tuple[bytes, bytes]]]:
    """Parse HTTP/2 pseudo-headers and sanitize regular headers for ASGI scope."""
    method = "GET"
    target = "/"
    scheme = "http"

    nominated: set[str] = set()
    regular: list[tuple[str, str]] = []
    for name, value in raw_headers:
        low = name.lower()
        if low == ":method":
            method = value
        elif low == ":path":
            target = value
        elif low == ":scheme":
            scheme = value
        elif low == ":authority":
            continue
        elif low.startswith(":"):
            continue
        else:
            if low == "connection":
                for token in value.split(","):
                    tok = token.strip().lower()
                    if tok:
                        nominated.add(tok)
            regular.append((low, value))

    sanitized: list[tuple[bytes, bytes]] = [(b"host", INTERNAL_AUTHORITY.encode("ascii"))]
    for low, value in regular:
        if (
            low in _STRIPPED_INBOUND_HEADERS
            or low in nominated
            or low.startswith("proxy-")
            or low.startswith("x-forwarded-")
        ):
            continue
        sanitized.append((low.encode("latin-1"), value.encode("latin-1")))

    return method, target, scheme, sanitized


@dataclass
class _InboundChunk:
    data: bytes
    flow_len: int
    more_body: bool
    disconnect: bool = False


class _StreamState:
    """Per-stream state coordinating inbound request chunks and outbound H2 window."""

    def __init__(self, stream_id: int) -> None:
        self.stream_id = stream_id
        # Unbounded queue whose queued payload is naturally bounded by deferred HTTP/2
        # inbound flow-control WINDOW_UPDATE acknowledgements. Every enqueued flow_len
        # is acknowledged either when ASGI receive() consumes the chunk or when the
        # stream resets/exits, preventing connection-level window exhaustion.
        self.recv_queue: asyncio.Queue[_InboundChunk] = asyncio.Queue()
        self.window_event: asyncio.Event = asyncio.Event()
        self.window_event.set()
        self.request_ended: bool = False
        self.response_started: bool = False
        self.response_ended: bool = False
        self.stream_finished: bool = False
        self.disconnected: bool = False
        # Total inbound flow-controlled bytes received for this stream not yet
        # acknowledged via H2 WINDOW_UPDATE. Guarded by _H2Session.io_lock so
        # chunks popped from recv_queue before io_lock acquisition can never leak
        # out of the shared connection window on StreamReset or task cancellation.
        self.unacked_flow_len: int = 0
        self.task: asyncio.Task[None] | None = None

    def mark_disconnected(self) -> None:
        self.disconnected = True
        self.window_event.set()
        self.recv_queue.put_nowait(
            _InboundChunk(data=b"", flow_len=0, more_body=False, disconnect=True)
        )


class _H2Session:
    """Single active WebSocket + ``h2`` server session."""

    def __init__(
        self,
        ws: ClientConnection,
        *,
        asgi_app: ASGIApp,
        tunnel_context: TunnelContext,
        max_concurrent_streams: int,
    ) -> None:
        self.ws = ws
        self.asgi_app = asgi_app
        self.tunnel_context = tunnel_context
        self.conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        # Single lock serializes all H2Connection mutations + outbound WS sends so
        # HPACK-encoded frames never interleave out of order on the wire.
        self.io_lock = asyncio.Lock()
        self.streams: dict[int, _StreamState] = {}
        self.closed = False
        self._max_concurrent_streams = max_concurrent_streams

    async def flush_locked(self) -> None:
        """Flush all pending outbound HTTP/2 frames over binary WS (caller holds ``io_lock``)."""
        data = self.conn.data_to_send()
        if data:
            await self.ws.send(data)

    def _acknowledge_flow_locked(self, flow_len: int, stream_id: int) -> bool:
        """Replenish H2 connection/stream inbound window safely (caller holds ``io_lock``)."""
        if flow_len <= 0 or self.closed:
            return False
        try:
            self.conn.acknowledge_received_data(flow_len, stream_id)
            return True
        except h2.exceptions.H2Error:
            # Connection-level window still needs replenishment even if stream_id is gone.
            try:
                self.conn.increment_flow_control_window(flow_len, stream_id=None)
                return True
            except h2.exceptions.H2Error:
                return False

    def _drain_and_acknowledge_locked(self, state: _StreamState) -> bool:
        """Clear queued DATA and acknowledge all ``unacked_flow_len`` (caller holds ``io_lock``)."""
        while True:
            try:
                state.recv_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        total_flow = state.unacked_flow_len
        state.unacked_flow_len = 0
        return self._acknowledge_flow_locked(total_flow, state.stream_id)

    async def _ack_chunk_flow(self, state: _StreamState, flow_len: int) -> None:
        """Atomically account for and acknowledge a consumed inbound DATA chunk's flow length."""
        if flow_len <= 0 or self.closed:
            return
        async with self.io_lock:
            to_ack = min(flow_len, state.unacked_flow_len)
            if to_ack <= 0:
                return
            state.unacked_flow_len -= to_ack
            if self._acknowledge_flow_locked(to_ack, state.stream_id):
                try:
                    await self.flush_locked()
                except (ws_exceptions.WebSocketException, OSError):
                    state.mark_disconnected()

    async def _end_stream_locked(self, state: _StreamState) -> None:
        """Send an empty END_STREAM frame if the response stream is still open."""
        if state.disconnected or self.closed or state.response_ended:
            return
        try:
            self.conn.end_stream(state.stream_id)
            await self.flush_locked()
            state.response_ended = True
        except (h2.exceptions.H2Error, ws_exceptions.WebSocketException, OSError):
            state.mark_disconnected()

    async def initialize(self) -> None:
        async with self.io_lock:
            self.conn.initiate_connection()
            self.conn.update_settings(
                {
                    h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: self._max_concurrent_streams,
                    h2.settings.SettingCodes.ENABLE_PUSH: 0,
                }
            )
            await self.flush_locked()

    async def serve(self) -> None:
        try:
            async for message in self.ws:
                if isinstance(message, str):
                    logger.warning("Ignoring unexpected text WS frame on Reverse-H2 tunnel")
                    continue
                payload = message
                async with self.io_lock:
                    try:
                        events = self.conn.receive_data(payload)
                    except h2.exceptions.ProtocolError as exc:
                        logger.warning("Reverse-H2 protocol error: %s", exc)
                        await self.flush_locked()
                        break

                    terminate = False
                    for event in events:
                        if isinstance(event, h2.events.RequestReceived):
                            self._on_request_received(event)
                        elif isinstance(event, h2.events.DataReceived):
                            self._on_data_received(event)
                        elif isinstance(event, h2.events.StreamEnded):
                            self._on_stream_ended(event)
                        elif isinstance(event, h2.events.WindowUpdated):
                            self._on_window_updated(event)
                        elif isinstance(event, h2.events.StreamReset):
                            self._on_stream_reset(event)
                        elif isinstance(event, h2.events.ConnectionTerminated):
                            terminate = True

                    await self.flush_locked()
                    if terminate:
                        break
        finally:
            await self.shutdown()

    def _on_request_received(self, event: h2.events.RequestReceived) -> None:
        stream_id = event.stream_id
        if stream_id is None:
            return
        raw_headers = [(str(k), str(v)) for k, v in (event.headers or [])]
        method, target, scheme, sanitized_headers = _sanitize_h2_request_headers(raw_headers)

        raw_path_str, _, query_str = target.partition("?")
        if not raw_path_str:
            raw_path_str = "/"
        raw_path_bytes = raw_path_str.encode("utf-8", errors="surrogateescape")
        query_bytes = query_str.encode("utf-8", errors="surrogateescape")
        decoded_path = urllib.parse.unquote(raw_path_str)

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "2",
            "method": method,
            "scheme": scheme or "http",
            "path": decoded_path,
            "raw_path": raw_path_bytes,
            "query_string": query_bytes,
            "root_path": "",
            "headers": sanitized_headers,
            "client": ("127.0.0.1", 0),
            "server": (INTERNAL_AUTHORITY, 80),
            TUNNEL_SCOPE_KEY: self.tunnel_context,
        }

        state = _StreamState(stream_id)
        if event.stream_ended is not None:
            state.request_ended = True
            state.recv_queue.put_nowait(_InboundChunk(data=b"", flow_len=0, more_body=False))
        self.streams[stream_id] = state
        state.task = asyncio.create_task(
            self._run_asgi_stream(state, scope),
            name=f"kaly-h2-stream-{self.tunnel_context.tunnel_id}-{stream_id}",
        )

    def _on_data_received(self, event: h2.events.DataReceived) -> None:
        """Buffer inbound DATA for ``receive()``, deferring WINDOW_UPDATE for backpressure.

        When the target stream is already missing, disconnected, or finished,
        acknowledges ``flow_controlled_length`` immediately so the shared H2
        connection-level inbound window is never leaked.
        """
        stream_id = event.stream_id
        if stream_id is None:
            return
        state = self.streams.get(stream_id)
        flow_len = event.flow_controlled_length or 0
        if state is None or state.disconnected or state.stream_finished:
            self._acknowledge_flow_locked(flow_len, stream_id)
            return

        if flow_len > 0:
            state.unacked_flow_len += flow_len
        chunk = _InboundChunk(data=event.data or b"", flow_len=flow_len, more_body=True)
        state.recv_queue.put_nowait(chunk)

    def _on_stream_ended(self, event: h2.events.StreamEnded) -> None:
        stream_id = event.stream_id
        if stream_id is None:
            return
        state = self.streams.get(stream_id)
        if state is None or state.request_ended or state.stream_finished:
            return
        state.request_ended = True
        state.recv_queue.put_nowait(_InboundChunk(data=b"", flow_len=0, more_body=False))

    def _on_window_updated(self, event: h2.events.WindowUpdated) -> None:
        stream_id = event.stream_id
        if stream_id == 0:
            for st in self.streams.values():
                st.window_event.set()
        elif stream_id is not None:
            st = self.streams.get(stream_id)
            if st is not None:
                st.window_event.set()

    def _on_stream_reset(self, event: h2.events.StreamReset) -> None:
        stream_id = event.stream_id
        if stream_id is None:
            return
        state = self.streams.pop(stream_id, None)
        if state is not None:
            self._drain_and_acknowledge_locked(state)
            state.mark_disconnected()
            if state.task is not None and not state.task.done():
                state.task.cancel()

    async def _run_asgi_stream(self, state: _StreamState, scope: dict[str, Any]) -> None:
        stream_id = state.stream_id
        body_finished = False

        async def receive() -> dict[str, Any]:
            nonlocal body_finished
            if state.disconnected or self.closed:
                return {"type": "http.disconnect"}
            if body_finished:
                # Wait until stream/connection disconnects so SSE handlers listening
                # on receive() detect client cancellation cleanly.
                while not state.disconnected and not self.closed:
                    item = await state.recv_queue.get()
                    await self._ack_chunk_flow(state, item.flow_len)
                    if item.disconnect:
                        return {"type": "http.disconnect"}
                return {"type": "http.disconnect"}

            item = await state.recv_queue.get()
            await self._ack_chunk_flow(state, item.flow_len)
            if item.disconnect:
                return {"type": "http.disconnect"}
            if not item.more_body:
                body_finished = True
            return {
                "type": "http.request",
                "body": item.data,
                "more_body": item.more_body,
            }

        async def send(message: dict[str, Any]) -> None:
            if state.disconnected or self.closed:
                return
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status = int(message["status"])
                raw_hdrs = message.get("headers") or []
                h2_headers: list[tuple[str, str]] = [(":status", str(status))]
                for raw_k, raw_v in raw_hdrs:
                    k_str = (
                        raw_k.decode("latin-1")
                        if isinstance(raw_k, (bytes, bytearray))
                        else str(raw_k)
                    ).lower()
                    if k_str in _FORBIDDEN_H2_RESPONSE_HEADERS or k_str.startswith(":"):
                        continue
                    v_str = (
                        raw_v.decode("latin-1")
                        if isinstance(raw_v, (bytes, bytearray))
                        else str(raw_v)
                    )
                    h2_headers.append((k_str, v_str))
                async with self.io_lock:
                    if state.disconnected or self.closed:
                        return
                    try:
                        self.conn.send_headers(stream_id, h2_headers, end_stream=False)
                        await self.flush_locked()
                        state.response_started = True
                    except (h2.exceptions.H2Error, ws_exceptions.WebSocketException, OSError):
                        state.mark_disconnected()
                return

            if msg_type == "http.response.body":
                body = bytes(message.get("body") or b"")
                more_body = bool(message.get("more_body", False))
                await self._send_body_flow_controlled(state, body, more_body=more_body)

        try:
            await self.asgi_app(scope, receive, send)
            if not state.disconnected and not self.closed:
                if not state.response_started:
                    await self._send_internal_error(state, "ASGI app exited without response")
                elif not state.response_ended:
                    async with self.io_lock:
                        await self._end_stream_locked(state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unhandled error in Reverse-H2 ASGI stream %d", stream_id)
            if not state.disconnected and not self.closed:
                if not state.response_started:
                    await self._send_internal_error(state, str(exc))
                elif not state.response_ended:
                    async with self.io_lock:
                        if not self.closed:
                            try:
                                self.conn.reset_stream(
                                    stream_id, error_code=h2.errors.ErrorCodes.INTERNAL_ERROR
                                )
                                await self.flush_locked()
                            except (
                                h2.exceptions.H2Error,
                                ws_exceptions.WebSocketException,
                                OSError,
                            ):
                                pass
        finally:
            state.stream_finished = True
            self.streams.pop(stream_id, None)
            if not self.closed:
                # Drain any unread request body chunks so rejected requests (4xx/5xx)
                # never leak bytes out of the shared H2 connection inbound window.
                async with self.io_lock:
                    if self._drain_and_acknowledge_locked(state):
                        try:
                            await self.flush_locked()
                        except (ws_exceptions.WebSocketException, OSError):
                            pass

    async def _send_body_flow_controlled(
        self,
        state: _StreamState,
        body: bytes,
        *,
        more_body: bool,
    ) -> None:
        stream_id = state.stream_id
        if not body:
            if not more_body and not state.response_ended:
                async with self.io_lock:
                    await self._end_stream_locked(state)
            return

        offset = 0
        total = len(body)
        while offset < total:
            if state.disconnected or self.closed:
                return
            need_wait = False
            async with self.io_lock:
                if state.disconnected or self.closed:
                    return
                try:
                    window = self.conn.local_flow_control_window(stream_id)
                    max_frame = self.conn.max_outbound_frame_size
                except h2.exceptions.H2Error:
                    state.mark_disconnected()
                    return

                if window <= 0:
                    state.window_event.clear()
                    need_wait = True
                else:
                    chunk_size = min(total - offset, window, max_frame)
                    chunk = body[offset : offset + chunk_size]
                    offset += chunk_size
                    is_last = (not more_body) and (offset >= total)
                    try:
                        self.conn.send_data(stream_id, chunk, end_stream=is_last)
                        await self.flush_locked()
                        if is_last:
                            state.response_ended = True
                    except (h2.exceptions.H2Error, ws_exceptions.WebSocketException, OSError):
                        state.mark_disconnected()
                        return

            if need_wait:
                await state.window_event.wait()

    async def _send_internal_error(self, state: _StreamState, detail: str) -> None:
        payload = json.dumps({"error": "internal_error", "message": detail}).encode("utf-8")
        async with self.io_lock:
            if state.disconnected or self.closed or state.response_started:
                return
            try:
                self.conn.send_headers(
                    state.stream_id,
                    [
                        (":status", "500"),
                        ("content-type", "application/json"),
                        ("content-length", str(len(payload))),
                    ],
                    end_stream=False,
                )
                self.conn.send_data(state.stream_id, payload, end_stream=True)
                await self.flush_locked()
                state.response_started = True
                state.response_ended = True
            except (h2.exceptions.H2Error, ws_exceptions.WebSocketException, OSError):
                state.mark_disconnected()

    async def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        states = list(self.streams.values())
        self.streams.clear()
        tasks: list[asyncio.Task[None]] = []
        for st in states:
            st.mark_disconnected()
            if st.task is not None and not st.task.done():
                st.task.cancel()
                tasks.append(st.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class ReverseH2TunnelClient:
    """Outbound WebSocket dialer serving Reverse-H2 ASGI streams with grace-window reconnect.

    Lifecycle:
    - ``await start()`` spawns the connection loop and waits until the initial
      WebSocket + HTTP/2 server preface handshake completes (raising immediately
      on permanent 401/403/404 handshake rejection or unexpected startup error).
    - On unexpected WebSocket drop, automatically reconnects with bounded
      exponential backoff up to ``config.reconnect_grace_seconds`` (default 30s).
    - Permanent handshake rejections (401/403/404) terminate the reconnect loop
      immediately without retrying.
    - ``await aclose()`` cleanly shuts down the active connection, cancels all
      in-flight ASGI stream tasks, and stops reconnecting.
    """

    def __init__(
        self,
        config: TunnelDialConfig,
        *,
        asgi_app: ASGIApp,
        tunnel_context: TunnelContext,
    ) -> None:
        self._config = config
        self._asgi_app = asgi_app
        self._tunnel_context = tunnel_context

        self._closed = False
        self._stopped = False
        self._runner_task: asyncio.Task[None] | None = None
        self._active_ws: ClientConnection | None = None
        self._active_session: _H2Session | None = None

        self._connected = False
        self._state_cond = asyncio.Condition()
        self._terminal_error: BaseException | None = None
        self._connection_count = 0

    @property
    def is_connected(self) -> bool:
        """Return ``True`` while a Reverse-H2 WebSocket session is actively connected."""
        return self._connected and not self._closed

    @property
    def connection_count(self) -> int:
        """Total successful Reverse-H2 handshakes completed (1 = initial, >1 = reconnected)."""
        return self._connection_count

    @property
    def reconnect_count(self) -> int:
        """Number of successful reconnects completed after the initial connection."""
        return max(0, self._connection_count - 1)

    @property
    def closed(self) -> bool:
        """Return ``True`` if ``aclose()`` has been called."""
        return self._closed

    @property
    def terminal_error(self) -> BaseException | None:
        """Terminal error (e.g. 401/403/404 or grace expiry) if the loop stopped permanently."""
        return self._terminal_error

    async def _notify_state(self) -> None:
        async with self._state_cond:
            self._state_cond.notify_all()

    async def start(self, *, connect_timeout: float = 15.0) -> None:
        """Launch the background Reverse-H2 loop and await the initial connection."""
        if self._closed:
            raise RuntimeError("ReverseH2TunnelClient is already closed")
        if self._runner_task is None or self._runner_task.done():
            self._stopped = False
            self._terminal_error = None
            self._runner_task = asyncio.create_task(
                self.run_forever(),
                name=f"kaly-reverse-h2-{self._tunnel_context.tunnel_id}",
            )
        async with asyncio.timeout(connect_timeout):
            await self.wait_for_connection_count(1)

    async def wait_connected(self, *, wait_seconds: float | None = None) -> None:
        """Wait until the Reverse-H2 tunnel is currently connected (or raises on stop)."""
        if wait_seconds is None:
            await self.wait_for_connection_count(max(1, self._connection_count))
        else:
            async with asyncio.timeout(wait_seconds):
                await self.wait_for_connection_count(max(1, self._connection_count))

    async def wait_for_connection_count(self, min_count: int) -> None:
        """Wait until ``connection_count >= min_count`` while connected.

        Returns immediately when ``aclose()`` has been called. If the reconnect
        loop stops permanently (e.g., permanent 401/403/404 rejection, reconnect
        grace window exhaustion, or an unexpected error) before reaching
        ``min_count``, raises ``self.terminal_error`` (or ``RuntimeError``) so
        callers never hang indefinitely.
        """
        async with self._state_cond:
            await self._state_cond.wait_for(
                lambda: self._closed
                or self._stopped
                or (self._connection_count >= min_count and self._connected)
            )
        if self._closed:
            return
        if self._connection_count >= min_count and self._connected:
            return
        if self._terminal_error is not None:
            raise self._terminal_error
        raise RuntimeError(
            f"ReverseH2TunnelClient stopped before reaching connection_count={min_count}"
        )

    async def drop_active_connection(self) -> None:
        """Close only the active WebSocket transport without closing the client."""
        ws = self._active_ws
        if ws is not None:
            await ws.close()

    async def run_forever(self) -> None:
        """Connect, serve H2 frames, and automatically reconnect within the grace window."""
        headers, host_override = _prepare_ws_headers_and_host(self._config)
        create_conn_cls = (
            _make_host_override_connection_cls(host_override)
            if host_override is not None
            else None
        )

        connect_kwargs: dict[str, Any] = {
            "compression": None,
            "additional_headers": headers,
            "proxy": True if self._config.use_env_proxy else None,
            "ping_interval": self._config.ping_interval,
            "ping_timeout": self._config.ping_timeout,
            "max_size": None,
        }
        if create_conn_cls is not None:
            connect_kwargs["create_connection"] = create_conn_cls
        if self._config.ssl_context is not None:
            connect_kwargs["ssl"] = self._config.ssl_context

        backoff = max(0.01, self._config.reconnect_initial_backoff)
        disconnect_started: float | None = None

        try:
            while not self._closed:
                try:
                    async with ws_client.connect(self._config.ws_url, **connect_kwargs) as ws:
                        session = _H2Session(
                            ws,
                            asgi_app=self._asgi_app,
                            tunnel_context=self._tunnel_context,
                            max_concurrent_streams=self._config.max_concurrent_streams,
                        )
                        await session.initialize()
                        self._active_ws = ws
                        self._active_session = session
                        self._connection_count += 1
                        disconnect_started = None
                        backoff = max(0.01, self._config.reconnect_initial_backoff)
                        self._connected = True
                        await self._notify_state()
                        try:
                            await session.serve()
                        finally:
                            self._connected = False
                            self._active_ws = None
                            self._active_session = None
                            await self._notify_state()
                except asyncio.CancelledError:
                    raise
                except ws_exceptions.InvalidStatus as exc:
                    status_code = exc.response.status_code
                    if status_code in _PERMANENT_HANDSHAKE_STATUSES:
                        logger.warning(
                            "Reverse-H2 tunnel %s rejected permanently with HTTP %d; stopping",
                            self._tunnel_context.tunnel_id,
                            status_code,
                        )
                        self._terminal_error = exc
                        return
                    logger.warning(
                        "Reverse-H2 tunnel %s handshake failed transiently with HTTP %d",
                        self._tunnel_context.tunnel_id,
                        status_code,
                    )
                except ssl.SSLError as exc:
                    if isinstance(
                        exc,
                        (
                            ssl.SSLEOFError,
                            ssl.SSLWantReadError,
                            ssl.SSLWantWriteError,
                            ssl.SSLZeroReturnError,
                            ssl.SSLSyscallError,
                        ),
                    ):
                        if not self._closed:
                            logger.info(
                                "Reverse-H2 tunnel %s TLS transport interrupted (%s); reconnecting",
                                self._tunnel_context.tunnel_id,
                                type(exc).__name__,
                            )
                    else:
                        logger.warning(
                            "Reverse-H2 tunnel %s permanent TLS error (%s); stopping",
                            self._tunnel_context.tunnel_id,
                            type(exc).__name__,
                        )
                        self._terminal_error = exc
                        return
                except (ws_exceptions.WebSocketException, OSError) as exc:
                    if not self._closed:
                        logger.info(
                            "Reverse-H2 tunnel %s disconnected (%s); attempting reconnect",
                            self._tunnel_context.tunnel_id,
                            type(exc).__name__,
                        )
                except Exception as exc:
                    logger.exception(
                        "Unexpected error in Reverse-H2 tunnel %s; stopping",
                        self._tunnel_context.tunnel_id,
                    )
                    self._terminal_error = exc
                    return

                if self._closed:
                    return

                now = time.monotonic()
                if disconnect_started is None:
                    disconnect_started = now
                elapsed = now - disconnect_started
                remaining = self._config.reconnect_grace_seconds - elapsed
                if remaining <= 0:
                    logger.warning(
                        "Reverse-H2 tunnel %s exhausted %.1fs reconnect grace window",
                        self._tunnel_context.tunnel_id,
                        self._config.reconnect_grace_seconds,
                    )
                    self._terminal_error = TimeoutError(
                        f"Reverse-H2 tunnel {self._tunnel_context.tunnel_id} exhausted "
                        f"{self._config.reconnect_grace_seconds}s reconnect grace window"
                    )
                    return

                sleep_for = min(backoff, remaining)
                await asyncio.sleep(sleep_for)
                backoff = min(backoff * 2.0, self._config.reconnect_max_backoff)
        finally:
            self._connected = False
            self._stopped = True
            await self._notify_state()

    async def aclose(self) -> None:
        """Close the Reverse-H2 client, active WS connection, and all active ASGI streams."""
        self._closed = True
        self._connected = False
        await self._notify_state()

        ws = self._active_ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

        session = self._active_session
        if session is not None:
            await session.shutdown()

        task = self._runner_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._runner_task = None
        self._active_ws = None
        self._active_session = None

    async def __aenter__(self) -> ReverseH2TunnelClient:
        await self.start()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()


__all__ = [
    "ASGIApp",
    "ASGIReceive",
    "ASGISend",
    "INTERNAL_AUTHORITY",
    "ReverseH2TunnelClient",
    "TunnelDialConfig",
]
