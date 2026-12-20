"""Full-duplex ``WS /v3/member/stream`` runner with cursor tracking and dynamic membership."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import websockets.asyncio.client as ws_client
import websockets.exceptions as ws_exceptions

from .models import KalyMemberHTTPError, MemberDeltaKind, MessageEnvelope

if TYPE_CHECKING:
    from .client import MemberClient

logger = logging.getLogger(__name__)

_NON_RETRYABLE_CLOSE_CODES: frozenset[int] = frozenset({4001, 4003})


def build_member_stream_ws_url(base_url: str) -> str:
    """Derive the ``ws://`` or ``wss://`` ``/v3/member/stream`` URL from HTTP ``base_url``."""
    parsed = urlsplit(base_url.rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    base_path = parsed.path.rstrip("/")
    path = f"{base_path}/v3/member/stream"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


async def _drive_single_ws_session(
    *,
    ws: Any,
    client: MemberClient,
    target_channels: Sequence[str],
    dynamic_membership: bool,
    woken_only: bool,
    cursors: dict[str, int],
    ensure_channel_worker: Callable[[str], asyncio.Queue[MessageEnvelope | None]],
    stop_event: asyncio.Event,
) -> None:
    """Drive one connected ``WS /v3/member/stream`` session until disconnect or ``stop_event``."""
    send_lock = asyncio.Lock()

    async def _ws_send(payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":"))
        async with send_lock:
            await ws.send(raw)

    async def _publish_delta_ws(
        channel_id: str,
        stream_id: str,
        kind: MemberDeltaKind,
        text: str | None,
        reason: str | None,
        part_index: int,
    ) -> None:
        frame: dict[str, Any] = {
            "type": "publish_delta",
            "channel_id": channel_id,
            "stream_id": stream_id,
            "part_index": part_index,
            "kind": kind,
        }
        if text is not None:
            frame["text"] = text
        if reason is not None:
            frame["reason"] = reason
        await _ws_send(frame)

    client._attach_ws_delta_sender(_publish_delta_ws)
    active_sub_by_channel: dict[str, str] = {}
    channel_by_sub: dict[str, str] = {}
    sub_counter = 0

    async def _subscribe_channel(cid: str) -> None:
        nonlocal sub_counter
        if cid in active_sub_by_channel:
            return
        sub_counter += 1
        sub_id = f"sub_ch_{sub_counter}"
        active_sub_by_channel[cid] = sub_id
        channel_by_sub[sub_id] = cid
        after_seq: int | str = cursors[cid] if cid in cursors else "unread"
        await _ws_send(
            {
                "type": "subscribe",
                "sub_id": sub_id,
                "target": {"kind": "channel", "id": cid},
                "after_seq": after_seq,
                "include_ephemeral": False,
                "woken_only": woken_only,
            }
        )

    async def _unsubscribe_channel(cid: str) -> None:
        sub_id = active_sub_by_channel.pop(cid, None)
        if sub_id is None:
            return
        channel_by_sub.pop(sub_id, None)
        with contextlib.suppress(Exception):
            await _ws_send({"type": "unsubscribe", "sub_id": sub_id})

    try:
        if dynamic_membership:
            await _ws_send(
                {
                    "type": "subscribe",
                    "sub_id": "sub_membership",
                    "target": {"kind": "membership"},
                }
            )
        for cid in target_channels:
            await _subscribe_channel(cid)

        stop_task = asyncio.create_task(stop_event.wait())
        try:
            while not stop_event.is_set():
                recv_task = asyncio.create_task(ws.recv())
                done, _ = await asyncio.wait(
                    {recv_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done:
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await recv_task
                    break

                raw_msg = recv_task.result()
                if isinstance(raw_msg, bytes):
                    continue
                try:
                    frame = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue

                ftype = frame.get("type")
                if ftype in ("replay_event", "live_event"):
                    sub_id = str(frame.get("sub_id") or "")
                    cid = channel_by_sub.get(sub_id)
                    raw_ev = frame.get("event")
                    if cid is None or not isinstance(raw_ev, dict):
                        continue
                    seq = frame.get("seq")
                    if isinstance(seq, int):
                        cursors[cid] = max(cursors.get(cid, 0), seq)
                    envelope = MessageEnvelope.model_validate(raw_ev)
                    queue = ensure_channel_worker(cid)
                    await queue.put(envelope)
                elif ftype == "replay_end":
                    sub_id = str(frame.get("sub_id") or "")
                    cid = channel_by_sub.get(sub_id)
                    last_seq = frame.get("last_seq")
                    if cid is not None and isinstance(last_seq, int):
                        cursors[cid] = max(cursors.get(cid, 0), last_seq)
                elif ftype == "membership_event" and dynamic_membership:
                    action = frame.get("action")
                    ch_id = frame.get("channel_id")
                    if isinstance(ch_id, str) and ch_id:
                        if action == "joined":
                            await _subscribe_channel(ch_id)
                        elif action == "left":
                            cursors.pop(ch_id, None)
                            await _unsubscribe_channel(ch_id)
                elif ftype == "error":
                    sub_id = frame.get("sub_id")
                    code = str(frame.get("code") or "error")
                    if isinstance(sub_id, str) and sub_id in channel_by_sub:
                        cid = channel_by_sub.pop(sub_id)
                        active_sub_by_channel.pop(cid, None)
                        if code in ("slow_subscription", "stream_interrupted"):
                            await _subscribe_channel(cid)
                        elif code == "cursor_expired":
                            cursors[cid] = 0
                            await _subscribe_channel(cid)
                        elif code == "revoked":
                            cursors.pop(cid, None)
        finally:
            if not stop_task.done():
                stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
    finally:
        client._detach_ws_delta_sender(_publish_delta_ws)


async def run_member_stream(
    client: MemberClient,
    *,
    channel_ids: Sequence[str] | None = None,
    woken_only: bool = False,
    auto_ack: bool = True,
    stop_event: asyncio.Event | None = None,
    reconnect_base_seconds: float = 0.5,
    reconnect_max_seconds: float = 15.0,
    ws_connect: Callable[..., Any] | None = None,
) -> None:
    """Maintain a full-duplex ``WS /v3/member/stream`` session until ``stop_event`` is set.

    Contracts & lifecycle caveats:
    - **Single active runner**: Call at most one active ``run_member_stream`` /
      ``client.run_stream()`` per ``MemberClient`` instance (the live WebSocket
      sender is attached to ``client`` so ``client.stream_reply()`` emits
      upstream ``publish_delta`` frames with zero extra HTTP handshakes).
    - **Dynamic membership & cursors**: When ``channel_ids is None``, lists
      currently joined channels and subscribes to ``target="membership"`` to
      follow dynamic ``joined`` / ``left`` events. Each channel tracks its
      latest observed ``seq`` as its reconnect cursor (starting from
      ``after_seq="unread"``); ``error(code="cursor_expired")`` resets the
      channel cursor to ``0`` to replay from the earliest retained message,
      while ``left`` and ``error(code="revoked")`` clear the cached cursor.
    - **Fail-fast auth errors**: Permanent authorization failures — WS close
      codes ``4001`` / ``4003`` or HTTP ``401`` / ``403`` from
      ``client.list_channels()`` — raise ``KalyMemberHTTPError`` immediately
      without retrying. Transient disconnects and 5xx/transport errors reconnect
      with bounded exponential backoff.
    - **Per-channel handler execution**: Messages execute sequentially per
      channel through ``client._dispatch_message`` sharing ``client``'s bounded
      ``seen_message_ids`` LRU cache. Unhandled handler exceptions are logged,
      unmark ``message_id`` from the dedup cache, and skip ``auto_ack`` without
      stopping the stream worker.
    """
    effective_stop = stop_event if stop_event is not None else asyncio.Event()
    connector = ws_connect if ws_connect is not None else ws_client.connect
    ws_url = build_member_stream_ws_url(client.base_url)

    dynamic_membership = channel_ids is None
    explicit_channels = list(dict.fromkeys(channel_ids)) if channel_ids is not None else []
    cursors: dict[str, int] = {}

    channel_queues: dict[str, asyncio.Queue[MessageEnvelope | None]] = {}
    channel_workers: dict[str, asyncio.Task[None]] = {}

    def _ensure_channel_worker(cid: str) -> asyncio.Queue[MessageEnvelope | None]:
        queue = channel_queues.get(cid)
        if queue is None:
            queue = asyncio.Queue()
            channel_queues[cid] = queue
            channel_workers[cid] = asyncio.create_task(
                _channel_worker_loop(cid, queue),
                name=f"kaly-member-ch-{cid}",
            )
        return queue

    async def _channel_worker_loop(
        cid: str,
        queue: asyncio.Queue[MessageEnvelope | None],
    ) -> None:
        while True:
            msg = await queue.get()
            try:
                if msg is None:
                    return
                await client._dispatch_message(msg, auto_ack=auto_ack)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Unhandled error in kaly_member handler for channel %s", cid
                )
            finally:
                queue.task_done()

    async def _shutdown_workers() -> None:
        for queue in channel_queues.values():
            await queue.put(None)
        if channel_workers:
            await asyncio.gather(*channel_workers.values(), return_exceptions=True)
        channel_workers.clear()
        channel_queues.clear()

    async def _sleep_backoff(retry_attempt: int) -> None:
        delay = min(reconnect_max_seconds, reconnect_base_seconds * (2 ** (retry_attempt - 1)))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(effective_stop.wait(), timeout=delay)

    attempt = 0
    try:
        while not effective_stop.is_set():
            try:
                target_channels = (
                    [ch.channel_id for ch in await client.list_channels()]
                    if dynamic_membership
                    else list(explicit_channels)
                )
                headers = client.credentials.build_headers()
                async with connector(ws_url, additional_headers=headers) as ws:
                    attempt = 0
                    await _drive_single_ws_session(
                        ws=ws,
                        client=client,
                        target_channels=target_channels,
                        dynamic_membership=dynamic_membership,
                        woken_only=woken_only,
                        cursors=cursors,
                        ensure_channel_worker=_ensure_channel_worker,
                        stop_event=effective_stop,
                    )
            except asyncio.CancelledError:
                raise
            except KalyMemberHTTPError as exc:
                if exc.status_code in (401, 403):
                    raise
                if effective_stop.is_set():
                    break
                attempt += 1
                logger.warning(
                    "Transient HTTP %s before WS /v3/member/stream connect; retrying",
                    exc.status_code,
                )
                await _sleep_backoff(attempt)
            except ws_exceptions.ConnectionClosed as exc:
                close_code = exc.rcvd.code if exc.rcvd is not None else None
                if close_code in _NON_RETRYABLE_CLOSE_CODES:
                    raise KalyMemberHTTPError(
                        status_code=403 if close_code == 4003 else 401,
                        code="forbidden" if close_code == 4003 else "unauthorized",
                        message=f"WS /v3/member/stream closed with code {close_code}",
                    ) from exc
                if effective_stop.is_set():
                    break
                attempt += 1
                logger.info(
                    "WS /v3/member/stream disconnected (code=%s); reconnecting",
                    close_code,
                )
                await _sleep_backoff(attempt)
            except Exception:
                if effective_stop.is_set():
                    break
                attempt += 1
                logger.warning("WS /v3/member/stream error; reconnecting", exc_info=True)
                await _sleep_backoff(attempt)
    finally:
        await _shutdown_workers()


__all__ = ["build_member_stream_ws_url", "run_member_stream"]
