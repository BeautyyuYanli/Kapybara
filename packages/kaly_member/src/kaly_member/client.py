"""Async ``MemberClient``, ``MessageContext``, and unified stream/webhook runtime."""

from __future__ import annotations

import asyncio
import inspect
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx

from .auth import MemberCredentials
from .coalescer import OutboundReplyStream
from .models import (
    ChannelDetail,
    JoinedChannel,
    KalyMemberHTTPError,
    KalyMemberTransportError,
    MemberCallbackConfig,
    MemberCallbackMode,
    MemberCallbackTrigger,
    MemberDeltaKind,
    MessageContent,
    MessageEnvelope,
    PriorityHint,
    SendMessageResponse,
    WebhookDispatchResult,
)
from .stream import run_member_stream
from .webhook import parse_and_verify_webhook

_UNSET = object()

MessageHandler = Callable[["MessageContext"], Awaitable[Any] | Any]
_WsDeltaSender = Callable[
    [str, str, MemberDeltaKind, str | None, str | None, int],
    Awaitable[None],
]


def _extract_error_fields(response: httpx.Response) -> tuple[str, str, dict[str, Any]]:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip() or f"HTTP {response.status_code}"
        return f"http_{response.status_code}", text, {}
    if isinstance(payload, dict):
        code = str(payload.get("code") or f"http_{response.status_code}")
        message = str(payload.get("message") or payload.get("detail") or response.reason_phrase)
        details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
        return code, message, details
    return f"http_{response.status_code}", str(payload), {}


@dataclass(frozen=True)
class MessageContext:
    """Context passed to ``@client.on_wake`` and ``@client.on_message`` handlers."""

    client: MemberClient
    channel_id: str
    message: MessageEnvelope
    trigger: MemberCallbackTrigger

    async def reply(
        self,
        content: str | MessageContent | Mapping[str, Any],
        *,
        to: Sequence[str] = (),
        reply_to: str | None | object = _UNSET,
        display_name: str | None = None,
        idempotency_key: str | None = None,
        priority_hint: PriorityHint | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendMessageResponse:
        """Commit a reply defaulting ``reply_to`` to ``self.message.message_id``."""
        effective_reply_to: str | None = (
            self.message.message_id if reply_to is _UNSET else reply_to  # type: ignore[assignment]
        )
        return await self.client.send_message(
            self.channel_id,
            content,
            to=to,
            reply_to=effective_reply_to,
            display_name=display_name,
            idempotency_key=idempotency_key,
            priority_hint=priority_hint,
            metadata=metadata,
        )

    def stream_reply(
        self,
        *,
        to: Sequence[str] = (),
        reply_to: str | None | object = _UNSET,
        display_name: str | None = None,
        idempotency_key: str | None = None,
        priority_hint: PriorityHint | None = None,
        metadata: Mapping[str, Any] | None = None,
        stream_id: str | None = None,
        part_index: int = 0,
        flush_interval: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> OutboundReplyStream:
        """Open a streaming reply context defaulting ``reply_to`` to ``self.message.message_id``."""
        effective_reply_to: str | None = (
            self.message.message_id if reply_to is _UNSET else reply_to  # type: ignore[assignment]
        )
        return self.client.stream_reply(
            self.channel_id,
            to=to,
            reply_to=effective_reply_to,
            display_name=display_name,
            idempotency_key=idempotency_key,
            priority_hint=priority_hint,
            metadata=metadata,
            stream_id=stream_id,
            part_index=part_index,
            flush_interval=flush_interval,
            flush_max_chars=flush_max_chars,
        )


class MemberClient:
    """Async Channel Member Plane client with full-duplex streaming and webhook deduplication.

    Ownership, URL resolution & pooling contract:
    - When ``http_client`` is supplied by the caller (e.g. a shared application
      pool), ``MemberClient`` never mutates its default headers and never closes
      it on ``aclose()`` / ``__aexit__()``. If the injected ``http_client``
      already has a non-empty ``base_url``, HTTP requests resolve relative
      paths against ``http_client.base_url``; otherwise ``base_url`` is
      prepended to each request path (``base_url`` is always used to derive the
      ``WS /v3/member/stream`` URL).
    - Maintains one bounded ``seen_message_ids`` LRU cache shared across
      ``run_stream`` and ``dispatch_webhook`` so parallel WS + zero-delay
      webhook deliveries deduplicate deterministically by immutable ``message_id``.
    - At most one active ``run_stream()`` call should run per ``MemberClient``
      instance.
    """

    def __init__(
        self,
        base_url: str,
        *,
        credentials: MemberCredentials,
        timeout: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
        max_dedup_cache_size: int = 4096,
    ) -> None:
        if max_dedup_cache_size < 1:
            raise ValueError("max_dedup_cache_size must be >= 1")
        self._base_url = base_url.rstrip("/")
        self._credentials = credentials
        self._timeout = timeout
        self._external_http = http_client
        self._owned_http: httpx.AsyncClient | None = None
        self._max_dedup_cache_size = max_dedup_cache_size
        self._seen_message_ids: OrderedDict[str, None] = OrderedDict()
        self._wake_handlers: list[MessageHandler] = []
        self._message_handlers: list[MessageHandler] = []
        self._ws_delta_sender: _WsDeltaSender | None = None

    @property
    def base_url(self) -> str:
        """Normalized Gateway base URL without trailing slash."""
        return self._base_url

    @property
    def credentials(self) -> MemberCredentials:
        """Authentication credentials bound to this client."""
        return self._credentials

    @property
    def is_ws_streaming_attached(self) -> bool:
        """Return ``True`` while an active ``run_stream`` WebSocket is attached for deltas."""
        return self._ws_delta_sender is not None

    def _get_http(self) -> httpx.AsyncClient:
        if self._external_http is not None:
            return self._external_http
        if self._owned_http is None:
            self._owned_http = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
            )
        return self._owned_http

    async def aclose(self) -> None:
        """Close the internal ``httpx.AsyncClient`` if owned by this client."""
        if self._owned_http is not None:
            await self._owned_http.aclose()
            self._owned_http = None

    async def __aenter__(self) -> MemberClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        await self.aclose()

    def _attach_ws_delta_sender(self, sender: _WsDeltaSender) -> None:
        self._ws_delta_sender = sender

    def _detach_ws_delta_sender(self, sender: _WsDeltaSender) -> None:
        if self._ws_delta_sender is sender:
            self._ws_delta_sender = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_http()
        url = path if client.base_url and str(client.base_url) else f"{self._base_url}{path}"
        headers = self._credentials.build_headers()
        try:
            response = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise KalyMemberTransportError(f"{method} {path} failed: {exc}") from exc

        if response.status_code >= 400:
            code, message, details = _extract_error_fields(response)
            raise KalyMemberHTTPError(
                status_code=response.status_code,
                code=code,
                message=message,
                details=details,
            )
        data = response.json()
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # Channel, Message, Watermark, Delta, and Callback HTTP Methods
    # ------------------------------------------------------------------

    async def list_channels(self) -> list[JoinedChannel]:
        """List all Channels joined by this authenticated member."""
        data = await self._request("GET", "/v3/member/channels")
        raw_channels = data.get("channels") or []
        return [JoinedChannel.model_validate(item) for item in raw_channels]

    async def get_channel(self, channel_id: str) -> ChannelDetail:
        """Read Member-pure Channel metadata and member roster for ``channel_id``."""
        data = await self._request("GET", f"/v3/member/channels/{channel_id}")
        return ChannelDetail.model_validate(data)

    async def read_messages(
        self,
        channel_id: str,
        *,
        after_seq: int = 0,
        limit: int = 50,
        unread_only: bool = False,
        woken_only: bool = False,
    ) -> list[MessageEnvelope]:
        """Read-only pagination of committed messages on ``channel_id``."""
        params: dict[str, Any] = {
            "after_seq": after_seq,
            "limit": limit,
            "unread_only": unread_only,
            "woken_only": woken_only,
        }
        data = await self._request(
            "GET",
            f"/v3/member/channels/{channel_id}/messages",
            params=params,
        )
        raw_messages = data.get("messages") or []
        return [MessageEnvelope.model_validate(item) for item in raw_messages]

    async def search_messages(
        self,
        query: str,
        *,
        channel_id: str | None = None,
        woken_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> list[MessageEnvelope]:
        """Full-text search hard-scoped to this member's joined Channels."""
        body: dict[str, Any] = {
            "query": query,
            "woken_only": woken_only,
            "limit": limit,
            "offset": offset,
        }
        if channel_id is not None:
            body["channel_id"] = channel_id
        data = await self._request("POST", "/v3/member/messages/search", json_body=body)
        raw_messages = data.get("messages") or []
        return [MessageEnvelope.model_validate(item) for item in raw_messages]

    async def ack(self, channel_id: str, last_consumed_seq: int) -> int:
        """Monotonically advance this member's ``last_consumed_seq`` watermark."""
        data = await self._request(
            "POST",
            f"/v3/member/channels/{channel_id}/ack",
            json_body={"last_consumed_seq": last_consumed_seq},
        )
        return int(data["last_consumed_seq"])

    async def send_message(
        self,
        channel_id: str,
        content: str | MessageContent | Mapping[str, Any],
        *,
        to: Sequence[str] = (),
        reply_to: str | None = None,
        stream_id: str | None = None,
        display_name: str | None = None,
        idempotency_key: str | None = None,
        priority_hint: PriorityHint | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SendMessageResponse:
        """Commit a structured Channel message authored by this member.

        Optional ``priority_hint`` (``"low" | "normal" | "high"``) advises
        downstream Switchboard scheduling: ``"low"`` always downgrades woken
        deliveries, whereas ``"high"`` elevates priority only when the sender
        is ``user`` or holds ``role == "moderator"``.
        """
        if isinstance(content, MessageContent):
            content_payload: str | dict[str, Any] = content.model_dump()
        elif isinstance(content, Mapping):
            content_payload = dict(content)
        else:
            content_payload = content

        body: dict[str, Any] = {
            "content": content_payload,
            "to": list(to),
        }
        if reply_to is not None:
            body["reply_to"] = reply_to
        if stream_id is not None:
            body["stream_id"] = stream_id
        if display_name is not None:
            body["display_name"] = display_name
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        if priority_hint is not None:
            body["priority_hint"] = priority_hint
        if metadata is not None:
            body["metadata"] = dict(metadata)

        data = await self._request(
            "POST",
            f"/v3/member/channels/{channel_id}/messages",
            json_body=body,
        )
        return SendMessageResponse.model_validate(data)

    async def emit_delta(
        self,
        channel_id: str,
        *,
        stream_id: str,
        kind: MemberDeltaKind,
        text: str | None = None,
        reason: str | None = None,
        part_index: int = 0,
    ) -> bool:
        """Publish an outbound ``ephemeral_delta`` via stateless HTTP ``/deltas``."""
        body: dict[str, Any] = {
            "stream_id": stream_id,
            "kind": kind,
            "part_index": part_index,
        }
        if text is not None:
            body["text"] = text
        if reason is not None:
            body["reason"] = reason
        data = await self._request(
            "POST",
            f"/v3/member/channels/{channel_id}/deltas",
            json_body=body,
        )
        return bool(data.get("published", False))

    async def _publish_outbound_delta(
        self,
        channel_id: str,
        *,
        stream_id: str,
        kind: MemberDeltaKind,
        text: str | None = None,
        reason: str | None = None,
        part_index: int = 0,
    ) -> bool:
        """Send via attached full-duplex WS ``publish_delta`` or fall back to HTTP ``/deltas``."""
        sender = self._ws_delta_sender
        if sender is not None:
            try:
                await sender(channel_id, stream_id, kind, text, reason, part_index)
                return True
            except Exception:
                # Fall back transparently to stateless HTTP if WS drops mid-stream.
                pass
        return await self.emit_delta(
            channel_id,
            stream_id=stream_id,
            kind=kind,
            text=text,
            reason=reason,
            part_index=part_index,
        )

    async def set_callback(
        self,
        target_url: str,
        *,
        mode: MemberCallbackMode = "wake",
        channel_ids: Sequence[str] | None = None,
    ) -> MemberCallbackConfig:
        """Register or update this member's zero-delay webhook callback."""
        body: dict[str, Any] = {
            "target_url": target_url,
            "mode": mode,
            "channel_ids": list(channel_ids) if channel_ids is not None else None,
        }
        data = await self._request("PUT", "/v3/member/callback", json_body=body)
        return MemberCallbackConfig.model_validate(data)

    async def get_callback(self) -> MemberCallbackConfig | None:
        """Read this member's webhook callback registration, or ``None`` if unset."""
        try:
            data = await self._request("GET", "/v3/member/callback")
        except KalyMemberHTTPError as exc:
            if exc.status_code == 404:
                return None
            raise
        return MemberCallbackConfig.model_validate(data)

    async def delete_callback(self) -> bool:
        """Delete this member's webhook callback registration."""
        data = await self._request("DELETE", "/v3/member/callback")
        return bool(data.get("deleted", False))

    def stream_reply(
        self,
        channel_id: str,
        *,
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
    ) -> OutboundReplyStream:
        """Open an ``OutboundReplyStream`` coalescing deltas and committing on exit.

        Passes ``priority_hint`` (``"low" | "normal" | "high"``) through to the
        final ``send_message()`` commit (with the same sender-role elevation
        rules as ``send_message()``).
        """
        return OutboundReplyStream(
            client=self,
            channel_id=channel_id,
            to=to,
            reply_to=reply_to,
            display_name=display_name,
            idempotency_key=idempotency_key,
            priority_hint=priority_hint,
            metadata=metadata,
            stream_id=stream_id,
            part_index=part_index,
            flush_interval=flush_interval,
            flush_max_chars=flush_max_chars,
        )

    # ------------------------------------------------------------------
    # Unified Handler Runtime & Shared message_id LRU Deduplication
    # ------------------------------------------------------------------

    def on_wake(self, fn: MessageHandler) -> MessageHandler:
        """Register a handler invoked when this member appears in ``message.woken_members``.

        When both ``@on_wake`` and ``@on_message`` handlers are registered and a
        non-self message wakes this member, all ``@on_wake`` handlers execute
        first (``ctx.trigger == "wake"``), followed by all ``@on_message``
        handlers (``ctx.trigger == "message"``). Self-authored messages never
        invoke handlers.
        """
        self._wake_handlers.append(fn)
        return fn

    def on_message(self, fn: MessageHandler) -> MessageHandler:
        """Register a handler invoked on non-self Channel messages (``ctx.trigger == "message"``).

        Runs after any matching ``@on_wake`` handlers on the same message.
        Self-authored messages never invoke handlers.
        """
        self._message_handlers.append(fn)
        return fn

    def _mark_seen(self, message_id: str) -> bool:
        """Record ``message_id`` in the shared bounded LRU; return ``False`` if already seen."""
        if message_id in self._seen_message_ids:
            self._seen_message_ids.move_to_end(message_id)
            return False
        self._seen_message_ids[message_id] = None
        while len(self._seen_message_ids) > self._max_dedup_cache_size:
            self._seen_message_ids.popitem(last=False)
        return True

    def _unmark_seen(self, message_id: str) -> None:
        self._seen_message_ids.pop(message_id, None)

    async def _invoke_handler(self, handler: MessageHandler, ctx: MessageContext) -> None:
        res = handler(ctx)
        if inspect.isawaitable(res):
            await res

    async def _dispatch_message(
        self,
        message: MessageEnvelope,
        *,
        auto_ack: bool,
        self_compact_override: str | None = None,
        forced_trigger: MemberCallbackTrigger | None = None,
    ) -> tuple[bool, bool]:
        """Deduplicate ``message`` and invoke registered handlers; return ``(duplicate, handled)``.

        Skips self-authored messages cleanly. If a handler raises, removes
        ``message.message_id`` from ``_seen_message_ids`` before re-raising so a
        webhook retry can re-attempt delivery.
        """
        self_compact = self_compact_override or self._credentials.actor_compact
        if self_compact is not None and message.from_actor.compact() == self_compact:
            if auto_ack:
                await self.ack(message.channel_id, message.seq)
            return False, False

        if not self._mark_seen(message.message_id):
            return True, False

        is_woken = (
            (self_compact in message.woken_members)
            if self_compact is not None
            else (forced_trigger == "wake")
        )
        handled = False
        try:
            if is_woken and self._wake_handlers:
                wake_ctx = MessageContext(
                    client=self,
                    channel_id=message.channel_id,
                    message=message,
                    trigger="wake",
                )
                for handler in self._wake_handlers:
                    await self._invoke_handler(handler, wake_ctx)
                handled = True

            if self._message_handlers:
                msg_ctx = MessageContext(
                    client=self,
                    channel_id=message.channel_id,
                    message=message,
                    trigger="message",
                )
                for handler in self._message_handlers:
                    await self._invoke_handler(handler, msg_ctx)
                handled = True
        except Exception:
            self._unmark_seen(message.message_id)
            raise

        if auto_ack:
            await self.ack(message.channel_id, message.seq)

        return False, handled

    async def run_stream(
        self,
        *,
        channel_ids: Sequence[str] | None = None,
        woken_only: bool = False,
        auto_ack: bool = True,
        stop_event: asyncio.Event | None = None,
        reconnect_base_seconds: float = 0.5,
        reconnect_max_seconds: float = 15.0,
        ws_connect: Callable[..., Any] | None = None,
    ) -> None:
        """Run the persistent full-duplex ``WS /v3/member/stream`` handler loop.

        Expects at most one active ``run_stream()`` per ``MemberClient``
        instance. Raises ``KalyMemberHTTPError`` immediately without retry on
        permanent auth failures (WS close ``4001`` / ``4003`` or HTTP
        ``401`` / ``403`` from ``list_channels()``). Unhandled handler
        exceptions are logged, unmark ``message_id`` from the shared dedup
        cache, and skip ``auto_ack`` without terminating the stream worker.
        """
        await run_member_stream(
            self,
            channel_ids=channel_ids,
            woken_only=woken_only,
            auto_ack=auto_ack,
            stop_event=stop_event,
            reconnect_base_seconds=reconnect_base_seconds,
            reconnect_max_seconds=reconnect_max_seconds,
            ws_connect=ws_connect,
        )

    async def dispatch_webhook(
        self,
        *,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        webhook_secret: str | None = None,
        max_age_seconds: float | None = 300.0,
        now_epoch: float | None = None,
        auto_ack: bool = False,
    ) -> WebhookDispatchResult:
        """Verify a signed webhook request, deduplicate by ``message_id``, and run handlers.

        Args:
            headers: Inbound HTTP request headers (matched case-insensitively).
            raw_body: Exact raw HTTP body bytes or UTF-8 string used for HMAC verification.
            webhook_secret: Shared secret matching Kaly Worker's
                ``KALY_MEMBER_WEBHOOK_SECRET``; when ``None``, HMAC signature
                verification is skipped (suitable only for trusted local/dev).
            max_age_seconds: Maximum allowed timestamp skew in seconds (``None``
                disables timestamp freshness validation).
            now_epoch: Optional fixed UNIX timestamp override for deterministic tests.
            auto_ack: Defaults to ``False`` so receiving a webhook does not
                silently advance ``last_consumed_seq`` unless opted in.

        Raises:
            WebhookVerificationError: On missing/invalid signature, expired
                timestamp, malformed JSON payload, or ``X-Kaly-Message-Id``
                mismatch against ``payload.message_id``.

        If a registered handler raises, ``message_id`` is removed from the
        shared dedup cache before re-raising so webhook retries can recover.
        """
        envelope = parse_and_verify_webhook(
            headers=headers,
            raw_body=raw_body,
            webhook_secret=webhook_secret,
            max_age_seconds=max_age_seconds,
            now_epoch=now_epoch,
        )
        duplicate, handled = await self._dispatch_message(
            envelope.message,
            auto_ack=auto_ack,
            self_compact_override=envelope.member.compact(),
            forced_trigger=envelope.trigger,
        )
        return WebhookDispatchResult(
            delivery_id=envelope.delivery_id,
            message_id=envelope.message_id,
            channel_id=envelope.channel_id,
            seq=envelope.seq,
            trigger=envelope.trigger,
            duplicate=duplicate,
            handled=handled,
        )


__all__ = [
    "MemberClient",
    "MessageContext",
    "MessageHandler",
]
