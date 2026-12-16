"""Multi-replica PostgreSQL ``SKIP LOCKED`` Worker claim pool, lease heartbeat, and drain.

Implements Design 01 §1–2 (LD-5) and Proposal §4.2:
- Subscribes to Redis ``WAKE_CHANNEL`` (auto-reconnecting on transient errors)
  backed by a periodic ``poll_interval_seconds`` PostgreSQL fallback sweep so
  Redis jitter never drops pending Threads.
- Claims up to ``concurrency - active_count`` pending Threads atomically via
  ``repositories.claim_pending_threads`` (``FOR UPDATE SKIP LOCKED`` +
  monotonic ``fencing_token`` increment).
- Renews every active Thread lease every ``lease_ttl_seconds / 3`` via
  ``repositories.renew_lease``; on ``FencingError``, immediately cancels the
  local turn task so a partitioned/stalled Worker can never corrupt state.
- Updates ``VoltAgentMetrics.set_worker_active_leases`` on every lease
  acquisition/release and atomically writes an ISO-8601 heartbeat to
  ``worker_health_file`` (when configured) on every claim-loop tick for
  zero-port Docker ``HEALTHCHECK``.
- Graceful ``drain()``: stops claiming new work immediately, waits up to
  ``drain_grace_seconds`` for active turns to finish naturally, then signals
  ``worker_draining`` so remaining active turns checkpoint ``interrupted``,
  preserve pending work, and release leases for millisecond-scale takeover.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import anyio

from voltagent.spi.plumbing import VoltAgentMetrics
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.errors import FencingError
from voltagent.storage.ids import new_id
from voltagent.storage.redis import WAKE_CHANNEL, RedisClient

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
    """Atomically write an ISO-8601 UTC heartbeat timestamp to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = f"{datetime.now(UTC).isoformat()}\n".encode("ascii")
    write_bytes_atomic(path, payload, prefix=".tmp-health-", fsync=False)


class WorkerPool:
    """Sticky-free multi-replica Thread claim pool with fenced lease renewal and graceful drain.

    ``runner`` must satisfy ``ThreadTurnRunner`` (``await runner.run_turn(thread_id,
    fencing_token, drain_event=...)``). The pool owns lease heartbeats and cancels
    the turn task immediately upon ``FencingError``; ``runner`` owns checkpointing
    and normal lease release, while ``WorkerPool`` releases to ``interrupted`` as a
    safety fallback if ``runner.run_turn`` raises an unhandled exception.
    """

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
        metrics: VoltAgentMetrics | None = None,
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
        """Unique replica identifier stamped into ``voltagent_threads.lease_owner``."""
        return self._worker_id

    @property
    def active_lease_count(self) -> int:
        """Number of Thread leases currently held by this Worker replica."""
        return len(self._active_tasks)

    @property
    def is_draining(self) -> bool:
        """Return ``True`` once graceful drain has started."""
        return self._draining

    def nudge(self) -> None:
        """Wake the claim loop immediately (e.g., from Redis or in-process tests)."""
        self._wake_event.set()

    def start(self) -> None:
        """Launch the Redis wake subscriber (if configured) and DB claim loop."""
        self._draining = False
        self._stopped = False
        self._drain_event.clear()
        self._wake_event.set()
        if self._redis is not None and (self._sub_task is None or self._sub_task.done()):
            self._sub_task = asyncio.create_task(
                self._wake_subscriber_loop(),
                name=f"voltagent-wake-sub-{self._worker_id}",
            )
        if self._claim_task is None or self._claim_task.done():
            self._claim_task = asyncio.create_task(
                self._claim_loop(),
                name=f"voltagent-claim-pool-{self._worker_id}",
            )

    async def touch_health_file(self) -> None:
        """Atomically update ``worker_health_file`` with the current UTC timestamp."""
        if self._health_file is None:
            return
        try:
            await anyio.to_thread.run_sync(_touch_health_file_sync, self._health_file)
        except Exception:
            logger.warning(
                "Failed to update worker_health_file %s", self._health_file, exc_info=True
            )

    async def claim_once(self) -> list[str]:
        """Claim up to remaining local concurrency slots and spawn leased turn tasks."""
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
        for thread in claimed:
            tid = thread.thread_id
            token = thread.fencing_token
            claimed_ids.append(tid)
            task = asyncio.create_task(
                self._run_leased_thread(tid, token),
                name=f"voltagent-thread-{tid}",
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
            # Clear BEFORE claim_once so nudges arriving during claim_once are never lost.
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
                    await repositories.renew_lease(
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
            name=f"voltagent-turn-{thread_id}",
        )
        hb_task = asyncio.create_task(
            self._lease_heartbeat_loop(thread_id, fencing_token, turn_task, fencing_lost),
            name=f"voltagent-hb-{thread_id}",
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
                        await repositories.release_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            status="interrupted",
                            has_pending_work=False,
                        )
                        await session.commit()
        finally:
            if not hb_task.done():
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

    async def drain(self, *, grace_seconds: float | None = None) -> None:
        """Stop claiming new work, wait for natural completion, then interrupt remaining turns."""
        self._draining = True
        self._wake_event.set()

        if self._sub_task is not None and not self._sub_task.done():
            self._sub_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sub_task
        self._sub_task = None

        if self._claim_task is not None and not self._claim_task.done():
            self._claim_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._claim_task
        self._claim_task = None

        effective_grace = (
            self._drain_grace_seconds if grace_seconds is None else max(0.0, grace_seconds)
        )

        # Phase 1: Wait up to drain_grace_seconds for in-flight turns to finish naturally.
        active = list(self._active_tasks.values())
        if active and effective_grace > 0:
            _done, pending = await asyncio.wait(active, timeout=effective_grace)
        else:
            pending = set(active)

        # Phase 2: Signal worker_draining so remaining turns checkpoint & release leases.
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
