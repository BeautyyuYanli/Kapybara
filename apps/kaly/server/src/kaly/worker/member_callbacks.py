"""Worker-owned zero-delay signed HTTP webhook dispatcher (`MemberCallbackWorker`).

Implements Proposal §3.5 and honors LD-5 / LD-6:
- Owned exclusively by ``WorkerRuntime`` in ``KALY_MODE=worker`` and
  ``KALY_MODE=all`` (never instantiated in stateless ``KALY_MODE=gateway``).
- Subscribes to ``MEMBER_CALLBACK_WAKE_CHANNEL`` backed by periodic PG polling
  (``poll_interval_seconds``) so transient Redis jitter never strands outbox rows.
- Claims due ``kaly_member_callback_deliveries`` batches up to ``concurrency``
  using ``FOR UPDATE SKIP LOCKED`` over the single partial index
  ``ix_kaly_mcbd_claim``.
- Verifies live scope tombstones, callback existence, and ``kaly_channel_members``
  membership immediately prior to outbound HTTP I/O (marking stale rows
  ``dropped``) while performing **zero** ``last_consumed_seq`` suppression so
  online WebSocket streams and webhooks operate with zero mutual delay.
- Signs requests with ``X-Kaly-Signature: v1=<hmac-sha256>`` using Worker-only
  in-memory ``member_webhook_secret`` alongside ``X-Kaly-Message-Id``,
  ``X-Kaly-Delivery-Id``, and ``X-Kaly-Timestamp``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from kaly.egress.router import serialize_channel_message
from kaly.spi.plumbing import (
    ManagedAsyncClient,
    compute_backoff_seconds,
    parse_retry_after,
    sign_webhook_payload,
)
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import TombstonedError
from kaly.storage.ids import new_id
from kaly.storage.models import ChannelMember, ChannelMessage, MemberCallbackDelivery
from kaly.storage.redis import MEMBER_CALLBACK_WAKE_CHANNEL, RedisClient

logger = logging.getLogger(__name__)


def serialize_member_callback_event(
    delivery: MemberCallbackDelivery,
    msg: ChannelMessage,
) -> dict[str, Any]:
    """Serialize a ``MemberCallbackDelivery`` + ``ChannelMessage`` webhook payload."""
    return {
        "delivery_id": delivery.delivery_id,
        "message_id": msg.message_id,
        "channel_id": msg.channel_id,
        "seq": msg.seq,
        "event_type": "channel.message",
        "trigger": delivery.trigger,
        "member": {
            "kind": delivery.actor_kind,
            "id": delivery.actor_id,
        },
        "message": serialize_channel_message(msg),
    }


class MemberCallbackWorker:
    """PostgreSQL ``SKIP LOCKED`` background dispatcher for external member webhooks."""

    def __init__(
        self,
        *,
        database: Database,
        redis: RedisClient | None = None,
        webhook_secret: str | None = None,
        worker_id: str | None = None,
        concurrency: int = 8,
        lease_ttl_seconds: int = 30,
        poll_interval_seconds: float = 1.5,
        max_attempts: int = 6,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if lease_ttl_seconds < 1:
            raise ValueError("lease_ttl_seconds must be >= 1")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")

        self._database = database
        self._redis = redis
        self._webhook_secret = webhook_secret
        self._worker_id = worker_id or new_id("cbw")
        self._concurrency = concurrency
        self._lease_ttl_seconds = lease_ttl_seconds
        self._poll_interval = poll_interval_seconds
        self._max_attempts = max_attempts
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
            pool=connect_timeout,
        )
        self._http = ManagedAsyncClient(client=http_client, timeout=self._timeout)

        self._stopping = False
        self._wake_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._claim_task: asyncio.Task[None] | None = None
        self._sub_task: asyncio.Task[None] | None = None

    @property
    def worker_id(self) -> str:
        """Unique lease owner identifier for this callback worker instance."""
        return self._worker_id

    def start(self) -> None:
        """Start background claim and Redis wake subscription loops."""
        self._stopping = False
        if self._claim_task is None or self._claim_task.done():
            self._claim_task = asyncio.create_task(
                self._claim_loop(),
                name=f"kaly-member-callbacks-claim-{self._worker_id}",
            )
        if self._redis is not None and (self._sub_task is None or self._sub_task.done()):
            self._sub_task = asyncio.create_task(
                self._wake_listener_loop(),
                name=f"kaly-member-callbacks-wake-{self._worker_id}",
            )

    async def stop(self, *, drain_timeout: float = 10.0) -> None:
        """Stop claiming new deliveries, wait for in-flight HTTP deliveries, and close pools."""
        self._stopping = True
        self._wake_event.set()

        for task in (self._sub_task, self._claim_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._sub_task = None
        self._claim_task = None

        if self._active_tasks:
            pending = list(self._active_tasks)
            _, still_running = await asyncio.wait(pending, timeout=max(0.0, drain_timeout))
            for task in still_running:
                task.cancel()
            if still_running:
                await asyncio.gather(*still_running, return_exceptions=True)

        await self._http.aclose()

    async def process_once(self, *, now: datetime | None = None) -> int:
        """Claim and deliver one batch up to ``concurrency``; returns claimed count."""
        async with self._database.session() as session:
            claimed = await repositories.claim_pending_member_callback_deliveries(
                session,
                worker_id=self._worker_id,
                batch_size=self._concurrency,
                lease_ttl_seconds=self._lease_ttl_seconds,
                now=now,
            )
            await session.commit()

        if not claimed:
            return 0

        await asyncio.gather(
            *(self._deliver_claimed_row(row, now=now) for row in claimed),
            return_exceptions=False,
        )
        return len(claimed)

    async def _wake_listener_loop(self) -> None:
        assert self._redis is not None
        while not self._stopping:
            try:
                async for _channel, _payload in self._redis.subscribe_json(
                    MEMBER_CALLBACK_WAKE_CHANNEL
                ):
                    self._wake_event.set()
                    if self._stopping:
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "MemberCallbackWorker wake listener reconnecting after transient error",
                    exc_info=True,
                )
                await asyncio.sleep(1.0)

    def _on_delivery_task_done(self, task: asyncio.Task[None]) -> None:
        self._active_tasks.discard(task)
        self._wake_event.set()

    async def _claim_loop(self) -> None:
        while not self._stopping:
            self._wake_event.clear()
            try:
                available = self._concurrency - len(self._active_tasks)
                if available > 0:
                    async with self._database.session() as session:
                        claimed = await repositories.claim_pending_member_callback_deliveries(
                            session,
                            worker_id=self._worker_id,
                            batch_size=available,
                            lease_ttl_seconds=self._lease_ttl_seconds,
                        )
                        await session.commit()

                    for row in claimed:
                        task = asyncio.create_task(
                            self._deliver_claimed_row(row),
                            name=f"kaly-member-cbk-{row.delivery_id}",
                        )
                        self._active_tasks.add(task)
                        task.add_done_callback(self._on_delivery_task_done)

                    if len(claimed) >= available:
                        # More deliveries may still be queued; yield and re-check slots.
                        await asyncio.sleep(0)
                        continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("MemberCallbackWorker claim cycle failed", exc_info=True)

            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._poll_interval)
            except TimeoutError:
                pass

    async def _deliver_claimed_row(
        self,
        delivery: MemberCallbackDelivery,
        *,
        now: datetime | None = None,
    ) -> None:
        """Verify live authorization, POST signed payload without holding PG, and record outcome."""
        target_url: str | None = None
        drop_reason: str | None = None
        payload_bytes: bytes = b""
        message_id = delivery.channel_message_id

        # Step 1: Verify live scope, callback registration, and membership in PG.
        async with self._database.session() as session:
            msg = await repositories.get_channel_message(session, delivery.channel_message_id)
            channel = await repositories.get_channel(session, delivery.channel_id)
            if msg is None or channel is None:
                drop_reason = "message_or_channel_missing"
            else:
                try:
                    await repositories.assert_not_tombstoned(
                        session,
                        namespace=delivery.namespace,
                        resource_group_id=channel.resource_group_id,
                    )
                except TombstonedError:
                    drop_reason = "scope_tombstoned"

            if drop_reason is None:
                cb = await repositories.get_member_callback(
                    session,
                    namespace=delivery.namespace,
                    actor_kind=delivery.actor_kind,
                    actor_id=delivery.actor_id,
                )
                if cb is None:
                    drop_reason = "callback_deleted"
                elif cb.channel_ids is not None and delivery.channel_id not in cb.channel_ids:
                    drop_reason = "channel_unsubscribed"
                else:
                    member = await session.get(
                        ChannelMember,
                        (delivery.channel_id, delivery.actor_kind, delivery.actor_id),
                    )
                    if member is None:
                        drop_reason = "membership_removed"
                    else:
                        target_url = cb.target_url
                        assert msg is not None
                        envelope = serialize_member_callback_event(delivery, msg)
                        payload_bytes = json.dumps(
                            envelope,
                            separators=(",", ":"),
                            sort_keys=True,
                            ensure_ascii=False,
                        ).encode("utf-8")

            if drop_reason is not None:
                await repositories.complete_member_callback_delivery(
                    session,
                    delivery_id=delivery.delivery_id,
                    lease_owner=self._worker_id,
                    status="dropped",
                    last_error=drop_reason,
                    now=now,
                )
                await session.commit()
                return

        assert target_url is not None

        # Step 2: Outbound signed HTTP POST (outside any PG session/transaction).
        ts = str(int(time.time()))
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Kaly-Message-Id": message_id,
            "X-Kaly-Delivery-Id": delivery.delivery_id,
            "X-Kaly-Timestamp": ts,
        }
        if self._webhook_secret:
            headers["X-Kaly-Signature"] = sign_webhook_payload(
                self._webhook_secret, ts, payload_bytes
            )

        delivered = False
        retryable = False
        retry_after: float | None = None
        error_msg: str | None = None

        try:
            client = self._http.get()
            response = await client.post(
                target_url,
                content=payload_bytes,
                headers=headers,
                timeout=self._timeout,
                follow_redirects=False,
            )
            status_code = response.status_code
            if 200 <= status_code < 300:
                delivered = True
            elif status_code == 429 or status_code >= 500:
                retryable = True
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                error_msg = f"http_{status_code}"
            else:
                error_msg = f"http_{status_code}"
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            retryable = True
            error_msg = f"{type(exc).__name__}: {exc}"
        except (httpx.InvalidURL, httpx.RequestError, ValueError) as exc:
            retryable = False
            error_msg = f"{type(exc).__name__}: {exc}"

        # Step 3: Persist terminal or retry state in PG without mutating last_consumed_seq.
        effective_now = now if now is not None else datetime.now(UTC)
        async with self._database.session() as session:
            if delivered:
                await repositories.complete_member_callback_delivery(
                    session,
                    delivery_id=delivery.delivery_id,
                    lease_owner=self._worker_id,
                    status="delivered",
                    last_error=None,
                    now=effective_now,
                )
            elif retryable and delivery.attempts < self._max_attempts:
                delay = compute_backoff_seconds(
                    delivery.attempts,
                    base_seconds=self._base_backoff_seconds,
                    max_seconds=self._max_backoff_seconds,
                    retry_after_seconds=retry_after,
                )
                await repositories.complete_member_callback_delivery(
                    session,
                    delivery_id=delivery.delivery_id,
                    lease_owner=self._worker_id,
                    status="pending",
                    next_attempt_at=effective_now + timedelta(seconds=delay),
                    last_error=error_msg,
                    now=effective_now,
                )
            else:
                await repositories.complete_member_callback_delivery(
                    session,
                    delivery_id=delivery.delivery_id,
                    lease_owner=self._worker_id,
                    status="failed",
                    last_error=error_msg,
                    now=effective_now,
                )
            await session.commit()


__all__ = ["MemberCallbackWorker", "serialize_member_callback_event"]
