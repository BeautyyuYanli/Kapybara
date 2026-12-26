"""Durable PG ``SKIP LOCKED`` Outbox dispatcher for Kaly outbound host callbacks (D3-B).

Implements Design 03 §3:
- Runs exclusively inside ``kaly-worker`` (``MODE=worker | all``).
- Claims due rows from ``kaly_outbound_deliveries`` via
  ``repositories.claim_due_outbound_deliveries`` (``FOR UPDATE SKIP LOCKED``),
  nudged immediately by Redis ``OUTBOUND_CALLBACK_WAKE_CHANNEL`` with a
  PostgreSQL poll fallback so Redis hiccups never lose deliveries.
- Re-checks ``kaly_tombstones`` before every outbound attempt (marking
  tombstoned scopes ``dropped``).
- Delivers compact sorted JSON with ``X-Kaly-Event-Id`` (idempotency key),
  ``X-Kaly-Delivery-Id``, ``X-Kaly-Timestamp``, and ``X-Kaly-Signature: v1=...``
  HMAC-SHA256 headers when ``callback_url`` is configured, or delegates to an
  optional custom ``ActorCallbackSink`` SPI override.
- Retries HTTP ``429`` / ``5xx`` / transport errors with bounded exponential
  backoff (honoring ``Retry-After``) up to ``max_attempts``; marks non-429
  ``4xx`` responses terminally ``failed``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx2

from kaly.spi.plumbing import (
    ManagedAsyncClient,
    compute_backoff_seconds,
    sign_webhook_payload,
)
from kaly.spi.protocols import ActorCallbackSink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.ids import new_id
from kaly.storage.models import OutboundDelivery
from kaly.storage.redis import OUTBOUND_CALLBACK_WAKE_CHANNEL, RedisClient

logger = logging.getLogger(__name__)


def _parse_retry_after_seconds(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        secs = float(cleaned)
        return max(0.5, secs)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.5, delta)
    except Exception:
        return None


def _validate_callback_host(url: str, allowed_hosts: Sequence[str] | None) -> None:
    if not allowed_hosts:
        return
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    allowed = {h.strip().lower() for h in allowed_hosts if h and h.strip()}
    if not host or host not in allowed:
        raise ValueError(
            f"Callback host '{host}' is not permitted by KALY_CALLBACK_ALLOWED_HOSTS"
        )


def serialize_outbound_delivery_envelope(row: OutboundDelivery) -> dict[str, Any]:
    """Build canonical outbound webhook JSON envelope for one ``OutboundDelivery`` row."""
    raw = dict(row.payload_json or {})
    return {
        "delivery_id": row.delivery_id,
        "event_id": row.event_id,
        "event_type": row.event_type,
        "namespace": row.namespace,
        "resource_group_id": row.resource_group_id,
        "thread_id": row.thread_id,
        "seq": raw.get("seq"),
        "turn_id": raw.get("turn_id"),
        "payload": dict(raw.get("payload")) if isinstance(raw.get("payload"), dict) else raw,
        "occurred_at": str(raw.get("created_at") or row.created_at.isoformat()),
    }


def serialize_outbound_delivery_body(row: OutboundDelivery) -> bytes:
    """Serialize one ``OutboundDelivery`` row into canonical compact sorted JSON bytes."""
    envelope = serialize_outbound_delivery_envelope(row)
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


class OutboundCallbackWorker:
    """PG ``SKIP LOCKED`` Worker loop dispatching durable ``kaly_outbound_deliveries``."""

    def __init__(
        self,
        *,
        database: Database,
        redis: RedisClient | None = None,
        callback_url: str | None = None,
        callback_secret: str | None = None,
        allowed_hosts: Sequence[str] | None = None,
        actor_callbacks: ActorCallbackSink | None = None,
        worker_id: str | None = None,
        batch_size: int = 16,
        lease_seconds: int = 60,
        max_attempts: int = 6,
        poll_interval_seconds: float = 2.0,
        timeout_seconds: float = 10.0,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._database = database
        self._redis = redis
        self._callback_url = (
            callback_url.strip() if callback_url and callback_url.strip() else None
        )
        self._callback_secret = (
            callback_secret.strip() if callback_secret and callback_secret.strip() else None
        )
        self._allowed_hosts = tuple(allowed_hosts) if allowed_hosts else ()
        self._actor_callbacks = actor_callbacks
        self._worker_id = worker_id or new_id("cbw")
        self._batch_size = max(1, batch_size)
        self._lease_seconds = max(5, lease_seconds)
        self._max_attempts = max(1, max_attempts)
        self._poll_interval = max(0.05, poll_interval_seconds)
        self._http = ManagedAsyncClient(
            client=http_client,
            timeout=httpx2.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds)),
        )
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._sub_task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        """Return ``True`` when either an HTTP ``callback_url`` or SPI sink is active."""
        return self._callback_url is not None or self._actor_callbacks is not None

    def nudge(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        """Start background Redis wake subscriber and PG claim loop."""
        self._stop_event.clear()
        self._wake_event.set()
        if self._redis is not None and (self._sub_task is None or self._sub_task.done()):
            self._sub_task = asyncio.create_task(
                self._wake_subscriber_loop(),
                name=f"kaly-outbox-sub-{self._worker_id}",
            )
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(
                self._dispatch_loop(),
                name=f"kaly-outbox-loop-{self._worker_id}",
            )

    async def stop(self) -> None:
        """Stop background tasks and close owned HTTP client."""
        self._stop_event.set()
        self._wake_event.set()
        for task in (self._sub_task, self._loop_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._sub_task = None
        self._loop_task = None
        await self._http.aclose()

    async def process_once(self, *, now: datetime | None = None) -> int:
        """Claim and dispatch one batch of due ``kaly_outbound_deliveries`` rows."""
        async with self._database.session() as session:
            claimed = await repositories.claim_due_outbound_deliveries(
                session,
                worker_id=self._worker_id,
                lease_seconds=self._lease_seconds,
                batch_size=self._batch_size,
                now=now,
            )
            await session.commit()

        for row in claimed:
            await self._deliver_one(row)
        return len(claimed)

    async def _deliver_one(self, row: OutboundDelivery) -> None:
        # 1. Re-check tombstone fence before outbound I/O.
        async with self._database.session() as session:
            tomb = await repositories.is_tombstoned(
                session,
                namespace=row.namespace,
                resource_group_id=row.resource_group_id,
            )
            if tomb is not None:
                await repositories.mark_outbound_delivery_terminal(
                    session,
                    row.delivery_id,
                    status="dropped",
                    error="scope_tombstoned",
                )
                await session.commit()
                return

        # 2. If neither callback_url nor custom SPI sink is configured, mark delivered/no-op.
        if not self.enabled:
            async with self._database.session() as session:
                await repositories.mark_outbound_delivery_terminal(
                    session,
                    row.delivery_id,
                    status="dropped",
                    error="callback_sink_unconfigured",
                )
                await session.commit()
            return

        # 3. Prefer direct signed HTTP webhook when callback_url is set; else custom SPI sink.
        try:
            if self._callback_url is not None:
                await self._post_webhook(row, self._callback_url)
            else:
                assert self._actor_callbacks is not None
                await self._actor_callbacks.emit(
                    event_type=row.event_type,
                    payload=serialize_outbound_delivery_envelope(row),
                )
        except _NonRetryableDeliveryError as exc:
            async with self._database.session() as session:
                await repositories.mark_outbound_delivery_terminal(
                    session,
                    row.delivery_id,
                    status="failed",
                    error=str(exc),
                )
                await session.commit()
            return
        except _RetryableDeliveryError as exc:
            await self._handle_retry_or_fail(row, error=str(exc), retry_after=exc.retry_after)
            return
        except Exception as exc:
            await self._handle_retry_or_fail(row, error=f"{type(exc).__name__}: {exc}")
            return

        async with self._database.session() as session:
            await repositories.mark_outbound_delivery_delivered(session, row.delivery_id)
            await session.commit()

    async def _post_webhook(self, row: OutboundDelivery, url: str) -> None:
        try:
            _validate_callback_host(url, self._allowed_hosts)
        except ValueError as exc:
            raise _NonRetryableDeliveryError(str(exc)) from exc

        raw_body = serialize_outbound_delivery_body(row)
        timestamp = int(time.time())
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Kaly-Event-Id": row.event_id,
            "X-Kaly-Delivery-Id": row.delivery_id,
            "X-Kaly-Timestamp": str(timestamp),
        }
        if self._callback_secret is not None:
            headers["X-Kaly-Signature"] = sign_webhook_payload(
                self._callback_secret, timestamp, raw_body
            )

        try:
            resp = await self._http.get().post(url, content=raw_body, headers=headers)
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            raise _RetryableDeliveryError(f"Webhook transport error: {exc}") from exc

        if 200 <= resp.status_code < 300:
            return
        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = _parse_retry_after_seconds(resp.headers.get("retry-after"))
            raise _RetryableDeliveryError(
                f"HTTP {resp.status_code}: {resp.text[:200]}",
                retry_after=retry_after,
            )
        raise _NonRetryableDeliveryError(f"HTTP {resp.status_code}: {resp.text[:200]}")

    async def _handle_retry_or_fail(
        self,
        row: OutboundDelivery,
        *,
        error: str,
        retry_after: float | None = None,
    ) -> None:
        async with self._database.session() as session:
            if row.attempts >= self._max_attempts:
                await repositories.mark_outbound_delivery_terminal(
                    session,
                    row.delivery_id,
                    status="failed",
                    error=error,
                )
            else:
                delay = (
                    retry_after
                    if retry_after is not None
                    else compute_backoff_seconds(row.attempts, base_seconds=2.0, max_seconds=300.0)
                )
                await repositories.mark_outbound_delivery_retry(
                    session,
                    row.delivery_id,
                    error=error,
                    delay_seconds=delay,
                )
            await session.commit()

    async def _dispatch_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                count = await self.process_once()
                if count >= self._batch_size:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("OutboundCallbackWorker process_once failed")
            if self._stop_event.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._poll_interval)

    async def _wake_subscriber_loop(self) -> None:
        assert self._redis is not None
        backoff = 0.25
        while not self._stop_event.is_set():
            try:
                async for _chan, _payload in self._redis.subscribe_json(
                    OUTBOUND_CALLBACK_WAKE_CHANNEL
                ):
                    backoff = 0.25
                    self._wake_event.set()
                    if self._stop_event.is_set():
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "OutboundCallbackWorker Redis wake subscriber reconnecting in %.2fs",
                    backoff,
                    exc_info=True,
                )
                await asyncio.sleep(backoff)
                backoff = min(5.0, backoff * 2.0)


class _RetryableDeliveryError(Exception):
    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _NonRetryableDeliveryError(Exception):
    pass


__all__ = ["OutboundCallbackWorker", "serialize_outbound_delivery_body"]
