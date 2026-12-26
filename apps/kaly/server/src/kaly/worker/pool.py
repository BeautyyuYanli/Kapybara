"""Multi-replica PostgreSQL ``SKIP LOCKED`` Worker claim pool, lease heartbeat, and drain.

Implements Design 01 §1–2 (LD-5):
- Subscribes to Redis ``WAKE_CHANNEL`` backed by a periodic PostgreSQL fallback
  sweep so Redis jitter never drops pending Threads.
- Claims pending Threads atomically via ``repositories.claim_pending_threads``
  (``FOR UPDATE SKIP LOCKED`` + monotonic ``fencing_token`` increment).
- Renews every active Thread lease every ``lease_ttl_seconds / 3`` via
  ``repositories.renew_thread_lease``; cancels the local turn immediately on
  ``FencingError``.
- Updates ``KalyMetrics.set_worker_active_leases`` and writes an atomic
  ISO-8601 heartbeat to ``worker_health_file`` for zero-port container probes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import anyio

from kaly.spi.plumbing import KalyMetrics
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import FencingError
from kaly.storage.ids import new_id
from kaly.storage.redis import WAKE_CHANNEL, RedisClient

from ._fs import write_bytes_atomic

logger = logging.getLogger(__name__)


class ThreadTurnRunner(Protocol):
    """Execution protocol required by ``WorkerPool`` for each claimed Thread lease."""

    async def run_turn(
        self,
        thread_id: str,
        fencing_token: int,
        *,
        drain_event: asyncio.Event | None = None,
    ) -> Any:
        """Execute one leased Thread turn under ``(thread_id, fencing_token)``."""
        ...


def _touch_health_file_sync(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = f"{datetime.now(UTC).isoformat()}\n".encode("ascii")
    write_bytes_atomic(path, payload, prefix=".tmp-health-", fsync=False)


class WorkerPool:
    """Sticky-free multi-replica Thread claim pool with fenced lease renewal and graceful drain."""

    def __init__(
        self,
        *,
        database: Database,
        redis: RedisClient | None,
        runner: ThreadTurnRunner,
        worker_id: str | None = None,
        concurrency: int = 8,
        lease_ttl_seconds: int = 30,
        poll_interval_seconds: float = 1.5,
        drain_grace_seconds: float = 30.0,
        health_file: str | Path | None = None,
        metrics: KalyMetrics | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if lease_ttl_seconds < 1:
            raise ValueError("lease_ttl_seconds must be >= 1")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        if drain_grace_seconds < 0:
            raise ValueError("drain_grace_seconds must be >= 0")

        self._database = database
        self._redis = redis
        self._runner = runner
        self._worker_id = worker_id or new_id("wk")
        self._concurrency = concurrency
        self._lease_ttl_seconds = lease_ttl_seconds
        self._heartbeat_interval = max(0.05, lease_ttl_seconds / 3.0)
        self._poll_interval = poll_interval_seconds
        self._drain_grace_seconds = drain_grace_seconds
        self._health_file: Path | None = Path(health_file) if health_file else None
        self._metrics = metrics

        self._draining = False
        self._stopped = False
        self._wake_event = asyncio.Event()
        self._drain_event = asyncio.Event()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._claim_task: asyncio.Task[None] | None = None
        self._sub_task: asyncio.Task[None] | None = None

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def active_lease_count(self) -> int:
        return len(self._active_tasks)

    @property
    def is_draining(self) -> bool:
        return self._draining

    def nudge(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        self._draining = False
        self._stopped = False
        self._drain_event.clear()
        self._wake_event.set()
        if self._redis is not None and (self._sub_task is None or self._sub_task.done()):
            self._sub_task = asyncio.create_task(
                self._wake_subscriber_loop(),
                name=f"kaly-wake-sub-{self._worker_id}",
            )
        if self._claim_task is None or self._claim_task.done():
            self._claim_task = asyncio.create_task(
                self._claim_loop(),
                name=f"kaly-claim-pool-{self._worker_id}",
            )

    async def touch_health_file(self) -> None:
        if self._health_file is None:
            return
        try:
            await anyio.to_thread.run_sync(_touch_health_file_sync, self._health_file)
        except Exception:
            logger.warning(
                "Failed to update worker_health_file %s", self._health_file, exc_info=True
            )

    async def claim_once(self) -> list[str]:
        if self._draining or self._stopped:
            return []
        slots = self._concurrency - len(self._active_tasks)
        if slots <= 0:
            return []

        async with self._database.session() as session:
            claimed = await repositories.claim_pending_threads(
                session,
                worker_id=self._worker_id,
                batch_size=slots,
                lease_ttl_seconds=self._lease_ttl_seconds,
            )
            await session.commit()

        claimed_ids: list[str] = []
        for entry in claimed:
            tid = entry.thread.thread_id
            token = entry.fencing_token
            claimed_ids.append(tid)
            task = asyncio.create_task(
                self._run_leased_thread(tid, token),
                name=f"kaly-thread-{tid}",
            )
            self._active_tasks[tid] = task
            task.add_done_callback(lambda _t, _tid=tid: self._on_thread_done(_tid))
        self._update_metrics()
        return claimed_ids

    def _on_thread_done(self, thread_id: str) -> None:
        self._active_tasks.pop(thread_id, None)
        self._update_metrics()
        if not self._draining and not self._stopped:
            self._wake_event.set()

    def _update_metrics(self) -> None:
        if self._metrics is not None:
            self._metrics.set_worker_active_leases(len(self._active_tasks))

    async def _claim_loop(self) -> None:
        while not self._draining and not self._stopped:
            await self.touch_health_file()
            self._wake_event.clear()
            try:
                claimed = await self.claim_once()
                if claimed and len(self._active_tasks) < self._concurrency:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("WorkerPool claim_once failed on worker %s", self._worker_id)

            if self._draining or self._stopped:
                break

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._poll_interval)

    async def _wake_subscriber_loop(self) -> None:
        assert self._redis is not None
        backoff = 0.25
        while not self._draining and not self._stopped:
            try:
                async for _chan, _payload in self._redis.subscribe_json(WAKE_CHANNEL):
                    backoff = 0.25
                    self._wake_event.set()
                    if self._draining or self._stopped:
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "WorkerPool Redis WAKE_CHANNEL subscriber disconnected; reconnecting in %.2fs",
                    backoff,
                    exc_info=True,
                )
                await asyncio.sleep(backoff)
                backoff = min(5.0, backoff * 2.0)

    async def _lease_heartbeat_loop(
        self,
        thread_id: str,
        fencing_token: int,
        turn_task: asyncio.Task[Any],
        fencing_lost: asyncio.Event,
    ) -> None:
        while not turn_task.done():
            await asyncio.sleep(self._heartbeat_interval)
            if turn_task.done():
                return
            try:
                async with self._database.session() as session:
                    await repositories.renew_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        lease_ttl_seconds=self._lease_ttl_seconds,
                    )
                    await session.commit()
            except FencingError:
                logger.warning(
                    "Lease heartbeat lost fencing on thread %s (token=%d); cancelling turn",
                    thread_id,
                    fencing_token,
                )
                fencing_lost.set()
                turn_task.cancel()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Transient error renewing lease for thread %s (token=%d)",
                    thread_id,
                    fencing_token,
                    exc_info=True,
                )

    async def _run_leased_thread(self, thread_id: str, fencing_token: int) -> None:
        fencing_lost = asyncio.Event()
        turn_task = asyncio.create_task(
            self._runner.run_turn(
                thread_id,
                fencing_token,
                drain_event=self._drain_event,
            ),
            name=f"kaly-turn-{thread_id}",
        )
        hb_task = asyncio.create_task(
            self._lease_heartbeat_loop(thread_id, fencing_token, turn_task, fencing_lost),
            name=f"kaly-hb-{thread_id}",
        )
        try:
            await turn_task
        except asyncio.CancelledError:
            if not fencing_lost.is_set():
                raise
        except Exception:
            logger.exception(
                "Unhandled error executing thread %s on worker %s", thread_id, self._worker_id
            )
            if not fencing_lost.is_set():
                with contextlib.suppress(Exception):
                    async with self._database.session() as session:
                        await repositories.release_thread_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            target_status="interrupted",
                            has_pending_work=False,
                        )
                        await session.commit()
        finally:
            if not hb_task.done():
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

    async def drain(self, *, grace_seconds: float | None = None) -> None:
        self._draining = True
        self._wake_event.set()

        for task in (self._sub_task, self._claim_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._sub_task = None
        self._claim_task = None

        effective_grace = (
            self._drain_grace_seconds if grace_seconds is None else max(0.0, grace_seconds)
        )
        active = list(self._active_tasks.values())
        if active and effective_grace > 0:
            _done, pending = await asyncio.wait(active, timeout=effective_grace)
        else:
            pending = set(active)

        if pending:
            self._drain_event.set()
            teardown_timeout = min(10.0, max(2.0, effective_grace))
            _done2, stubborn = await asyncio.wait(pending, timeout=teardown_timeout)
            for task in stubborn:
                task.cancel()
            if stubborn:
                await asyncio.gather(*stubborn, return_exceptions=True)

        self._stopped = True
        self._active_tasks.clear()
        self._update_metrics()


__all__ = ["ThreadTurnRunner", "WorkerPool"]
