"""Outbound delta coalescer and async context manager (`OutboundReplyStream`).

Coalesces incremental `.write(chunk)` calls into `ephemeral_delta` frames sent
over an active full-duplex `WS /v3/member/stream` connection when attached
(falling back transparently to HTTP `POST /v3/member/channels/{id}/deltas` when
unconnected), supports `.reset(reason=...)` and `.abort(reason=...)`, emits
`kind="abort"` automatically on unhandled exceptions after emitting deltas, and
commits the final `ChannelMessage(stream_id=...)` on clean exit.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import TYPE_CHECKING, Any

from .models import PriorityHint, SendMessageResponse

if TYPE_CHECKING:
    from .client import MemberClient


def _new_stream_id() -> str:
    return f"str_{secrets.token_hex(12)}"


class OutboundReplyStream:
    """Async context manager streaming outbound ``ephemeral_delta`` frames and committing.

    Optionally carries ``priority_hint`` (``PriorityHint``: ``"low" | "normal" | "high"``)
    into the final ``POST /v3/member/channels/{id}/messages`` commit (where ``"low"``
    always downgrades delivery priority and ``"high"`` elevates only for ``user``
    senders or ``moderator`` members).
    """

    def __init__(
        self,
        *,
        client: MemberClient,
        channel_id: str,
        to: Sequence[str] = (),
        reply_to: str | None = None,
        display_name: str | None = None,
        idempotency_key: str | None = None,
        priority_hint: PriorityHint | None = None,
        metadata: Mapping[str, Any] | None = None,
        stream_id: str | None = None,
        part_index: int = 0,
        flush_interval: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> None:
        self._client = client
        self._channel_id = channel_id
        self._to = tuple(to)
        self._reply_to = reply_to
        self._display_name = display_name
        self._idempotency_key = idempotency_key
        self._priority_hint = priority_hint
        self._metadata = dict(metadata) if metadata is not None else None
        self._stream_id = (stream_id or "").strip() or _new_stream_id()
        self._part_index = max(0, part_index)
        self._flush_interval = max(0.0, flush_interval)
        self._flush_max_chars = max(1, flush_max_chars)

        self._buf: list[str] = []
        self._buffered_chars = 0
        self._committed_parts: list[str] = []
        self._last_flush = 0.0
        self._emitted_any = False
        self._aborted = False
        self._closed = False
        self._result: SendMessageResponse | None = None

    @property
    def stream_id(self) -> str:
        """Correlation identifier shared between ``ephemeral_delta`` frames and final message."""
        return self._stream_id

    @property
    def channel_id(self) -> str:
        """Target Channel ID."""
        return self._channel_id

    @property
    def emitted_any(self) -> bool:
        """Return ``True`` once at least one delta frame has been published."""
        return self._emitted_any

    @property
    def aborted(self) -> bool:
        """Return ``True`` if this stream was aborted rather than committed."""
        return self._aborted

    @property
    def result(self) -> SendMessageResponse | None:
        """Committed ``SendMessageResponse`` populated upon clean context exit."""
        return self._result

    @property
    def text(self) -> str:
        """Accumulated message body text currently staged for commit."""
        return "".join(self._committed_parts)

    async def __aenter__(self) -> OutboundReplyStream:
        return self

    async def write(self, chunk: str) -> None:
        """Append ``chunk`` and flush when the first-delta, char, or interval threshold trips."""
        if self._closed or self._aborted:
            raise RuntimeError("Cannot write to a closed or aborted OutboundReplyStream")
        if not chunk:
            return
        self._committed_parts.append(chunk)
        self._buf.append(chunk)
        self._buffered_chars += len(chunk)

        now = time.monotonic()
        if (
            self._last_flush == 0.0
            or self._buffered_chars >= self._flush_max_chars
            or (now - self._last_flush) >= self._flush_interval
        ):
            await self.flush()

    async def flush(self) -> None:
        """Immediately emit any buffered text chunks as a single ``text_delta`` frame."""
        if not self._buf:
            return
        joined = "".join(self._buf)
        self._buf.clear()
        self._buffered_chars = 0
        self._last_flush = time.monotonic()
        self._emitted_any = True
        await self._client._publish_outbound_delta(
            self._channel_id,
            stream_id=self._stream_id,
            kind="text_delta",
            text=joined,
            part_index=self._part_index,
        )

    async def reset(self, *, reason: str = "reset") -> None:
        """Clear accumulated draft text and emit ``kind='reset'`` if deltas were sent."""
        if self._closed or self._aborted:
            return
        self._buf.clear()
        self._buffered_chars = 0
        self._committed_parts.clear()
        self._last_flush = 0.0
        if self._emitted_any:
            await self._client._publish_outbound_delta(
                self._channel_id,
                stream_id=self._stream_id,
                kind="reset",
                reason=reason,
                part_index=self._part_index,
            )

    async def abort(self, *, reason: str = "aborted") -> None:
        """Idempotently abort the stream and emit ``kind='abort'`` if deltas were sent."""
        if self._aborted:
            return
        self._aborted = True
        self._closed = True
        self._buf.clear()
        self._buffered_chars = 0
        if self._emitted_any:
            await self._client._publish_outbound_delta(
                self._channel_id,
                stream_id=self._stream_id,
                kind="abort",
                reason=reason,
                part_index=self._part_index,
            )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        del tb
        if exc_type is not None:
            if not self._aborted and self._emitted_any:
                reason = str(exc) if exc and str(exc) else exc_type.__name__
                await self.abort(reason=reason)
            else:
                self._closed = True
            return False

        if self._aborted or self._closed:
            return False

        await self.flush()
        self._closed = True
        self._result = await self._client.send_message(
            self._channel_id,
            "".join(self._committed_parts),
            to=self._to,
            reply_to=self._reply_to,
            stream_id=self._stream_id,
            display_name=self._display_name,
            idempotency_key=self._idempotency_key,
            priority_hint=self._priority_hint,
            metadata=self._metadata,
        )
        return False


__all__ = ["OutboundReplyStream"]
