"""Bounded Layer-1 keep-awake lease manager and periodic heartbeat runner (LD-7).

Implements Design 04 §2.3 & Overlay §5.1:
- Strictly Layer-1 physical liveness control, orthogonal to Layer-3 ProcessManager.
- Caps every keep-awake request at
  ``min(max_keep_awake_seconds, caps.max_keep_awake_seconds)``.
- Returns ``KeepAwakeState(supported=False, awake_until=None, ...)`` without
  spawning background tasks for non-sleeping/unsupported or ``attached`` Machines.
- Passing ``requested_ttl_seconds <= 0`` cancels any active lease/heartbeat and
  clears ``awake_until``.
- For ``sleep_behavior == "hibernate_on_idle"`` (e.g. native ``set_timeout`` O1)
  or when ``enable_heartbeat=True`` is requested, runs a periodic background
  heartbeat calling ``backend.keep_alive(...)`` until ``awake_until`` expires,
  replacement, explicit cancellation, or ``aclose()``.
- For ``sleep_behavior == "ephemeral"``, validates reachability once via
  ``backend.keep_alive(...)`` and relies on ``awake_until`` for the Generalized
  Worker Idle Stopper without spawning long-lived heartbeat tasks.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .backend import MachineBackend, MachineHandle, MachineLostError

logger = logging.getLogger(__name__)


def _default_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class KeepAwakeState:
    """Result and current status of a bounded keep-awake lease on a Machine."""

    machine_id: str
    supported: bool
    awake_until: datetime | None
    effective_ttl_seconds: int
    heartbeat_active: bool = False
    reason: str | None = None


@dataclass
class _ActiveLease:
    state: KeepAwakeState
    task: asyncio.Task[None] | None = None
    created_at: datetime = field(default_factory=_default_clock)


class KeepAwakeManager:
    """Enforces capped ``awake_until`` windows and periodic ``keep_alive`` heartbeats.

    Concurrency & lifecycle contract:
    - Per-``machine_id`` ``asyncio.Lock`` serializes concurrent ``keep_awake()``,
      ``cancel()``, and ``aclose()`` calls for the same machine so replacement or
      shutdown can never orphan a background heartbeat task.
    - Calling ``keep_awake()`` after ``aclose()`` (or concurrently as ``aclose()``
      runs) raises ``RuntimeError`` without spawning any background task.
    """

    def __init__(
        self,
        *,
        max_keep_awake_seconds: int = 3600,
        heartbeat_interval_seconds: float = 60.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_keep_awake_seconds <= 0:
            raise ValueError("max_keep_awake_seconds must be positive")
        if heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat_interval_seconds must be positive")
        self._max_keep_awake_seconds = max_keep_awake_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._clock = clock or _default_clock
        self._leases: dict[str, _ActiveLease] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_waiters: dict[str, int] = {}
        self._closed = False

    @property
    def tracked_lock_count(self) -> int:
        """Number of per-machine locks currently retained in memory."""
        return len(self._locks)

    @property
    def lock_waiter_count(self) -> int:
        """Total number of callers currently holding or queued on per-machine locks."""
        return sum(self._lock_waiters.values())

    def _now(self) -> datetime:
        ts = self._clock()
        if ts.tzinfo is None:
            return ts.replace(tzinfo=UTC)
        return ts

    @asynccontextmanager
    async def _hold_machine_lock(self, machine_id: str) -> AsyncGenerator[None]:
        """Acquire per-machine lock with explicit waiter refcounting for race-free pruning."""
        lock = self._locks.get(machine_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[machine_id] = lock
        self._lock_waiters[machine_id] = self._lock_waiters.get(machine_id, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._lock_waiters.get(machine_id, 1) - 1
            if remaining <= 0:
                self._lock_waiters.pop(machine_id, None)
            else:
                self._lock_waiters[machine_id] = remaining
            self._prune_lock_if_idle(machine_id)

    async def _cancel_locked(self, machine_id: str) -> bool:
        lease = self._leases.pop(machine_id, None)
        if lease is None:
            return False
        if lease.task is not None and not lease.task.done():
            lease.task.cancel()
            try:
                await lease.task
            except asyncio.CancelledError:
                pass
        return True

    def _prune_expired_leases(self) -> None:
        """Remove expired non-heartbeat (ephemeral) leases and idle locks."""
        now = self._now()
        expired_ids = [
            mid
            for mid, lease in self._leases.items()
            if lease.state.awake_until is not None
            and now >= lease.state.awake_until
            and (lease.task is None or lease.task.done())
        ]
        for mid in expired_ids:
            self._leases.pop(mid, None)
            self._prune_lock_if_idle(mid)

    async def keep_awake(
        self,
        backend: MachineBackend,
        handle: MachineHandle,
        *,
        requested_ttl_seconds: int,
        enable_heartbeat: bool | None = None,
    ) -> KeepAwakeState:
        """Apply, replace, or cancel a bounded keep-awake lease for ``handle``."""
        if self._closed:
            raise RuntimeError("KeepAwakeManager is closed")
        self._prune_expired_leases()

        async with self._hold_machine_lock(handle.machine_id):
            if self._closed:
                raise RuntimeError("KeepAwakeManager is closed")

            if handle.ownership_mode == "attached":
                await self._cancel_locked(handle.machine_id)
                return KeepAwakeState(
                    machine_id=handle.machine_id,
                    supported=False,
                    awake_until=None,
                    effective_ttl_seconds=0,
                    heartbeat_active=False,
                    reason="attached_machine",
                )

            caps = (
                handle.capabilities
                if handle.capabilities is not None
                else backend.capabilities()
            )
            if caps.sleep_behavior == "never" or not caps.supports_keep_awake:
                await self._cancel_locked(handle.machine_id)
                return KeepAwakeState(
                    machine_id=handle.machine_id,
                    supported=False,
                    awake_until=None,
                    effective_ttl_seconds=0,
                    heartbeat_active=False,
                    reason="unsupported_backend",
                )

            if requested_ttl_seconds <= 0:
                await self._cancel_locked(handle.machine_id)
                if (
                    caps.sleep_behavior == "hibernate_on_idle"
                    or caps.supports_native_set_timeout
                ):
                    should_reset = True
                    try:
                        inspected = await backend.inspect(handle)
                        should_reset = inspected.state == "running"
                    except MachineLostError:
                        raise
                    except NotImplementedError:
                        should_reset = True
                    except Exception:
                        should_reset = False
                        logger.warning(
                            "Best-effort inspect before keep_awake(0) reset failed for %s",
                            handle.machine_id,
                            exc_info=True,
                        )
                    if should_reset:
                        reset_ttl = max(1, caps.default_idle_sleep_seconds or 300)
                        try:
                            await backend.keep_alive(handle, ttl_seconds=reset_ttl)
                        except MachineLostError:
                            raise
                        except Exception:
                            logger.warning(
                                "Best-effort native idle timeout reset failed on "
                                "keep_awake(0) for %s",
                                handle.machine_id,
                                exc_info=True,
                            )
                return KeepAwakeState(
                    machine_id=handle.machine_id,
                    supported=True,
                    awake_until=None,
                    effective_ttl_seconds=0,
                    heartbeat_active=False,
                    reason="cancelled",
                )

            cap = max(1, min(self._max_keep_awake_seconds, caps.max_keep_awake_seconds))
            effective_ttl = min(requested_ttl_seconds, cap)
            now = self._now()
            awake_until = now + timedelta(seconds=effective_ttl)

            # Cancel any prior lease/heartbeat before activating the replacement.
            await self._cancel_locked(handle.machine_id)

            # Validate reachability and refresh immediately so MachineLostError surfaces.
            await backend.keep_alive(handle, ttl_seconds=effective_ttl)

            if self._closed:
                raise RuntimeError("KeepAwakeManager was closed during keep_awake")

            uses_native_timeout = (
                caps.sleep_behavior == "hibernate_on_idle"
                or caps.supports_native_set_timeout
            )
            should_heartbeat = (
                uses_native_timeout if enable_heartbeat is None else enable_heartbeat
            )
            state = KeepAwakeState(
                machine_id=handle.machine_id,
                supported=True,
                awake_until=awake_until,
                effective_ttl_seconds=effective_ttl,
                heartbeat_active=should_heartbeat,
            )

            task: asyncio.Task[None] | None = None
            if should_heartbeat:
                task = asyncio.create_task(
                    self._heartbeat_loop(backend, handle, awake_until),
                    name=f"kaly-keepawake-{handle.machine_id}",
                )
            self._leases[handle.machine_id] = _ActiveLease(
                state=state, task=task, created_at=now
            )
            return state

    def _prune_lock_if_idle(self, machine_id: str) -> None:
        """Drop per-machine lock entry when neither leased nor actively held/awaited."""
        if machine_id in self._leases or self._lock_waiters.get(machine_id, 0) > 0:
            return
        lock = self._locks.get(machine_id)
        if lock is not None and not lock.locked():
            self._locks.pop(machine_id, None)

    def get_state(self, machine_id: str) -> KeepAwakeState | None:
        """Return the active ``KeepAwakeState`` for ``machine_id``, or ``None`` if expired."""
        lease = self._leases.get(machine_id)
        if lease is None:
            self._prune_lock_if_idle(machine_id)
            return None
        awake_until = lease.state.awake_until
        if awake_until is not None and self._now() >= awake_until:
            if lease.task is None or lease.task.done():
                self._leases.pop(machine_id, None)
                self._prune_lock_if_idle(machine_id)
            return None
        return lease.state

    def is_awake(self, machine_id: str) -> bool:
        """Return ``True`` if ``machine_id`` currently holds an unexpired keep-awake lease."""
        return self.get_state(machine_id) is not None

    async def cancel(
        self,
        machine_id: str,
        *,
        if_created_before: datetime | None = None,
    ) -> bool:
        """Cancel and await any active keep-awake lease/heartbeat for ``machine_id``.

        When ``if_created_before`` is provided, only cancels leases created strictly
        before that timestamp (safe cross-worker lease replacement without racing a
        newer lease started on the same worker).
        """
        self._prune_expired_leases()
        async with self._hold_machine_lock(machine_id):
            if if_created_before is not None:
                cur = self._leases.get(machine_id)
                if cur is None:
                    return False
                cutoff = (
                    if_created_before.replace(tzinfo=UTC)
                    if if_created_before.tzinfo is None
                    else if_created_before
                )
                if cur.created_at >= cutoff:
                    return False
            return await self._cancel_locked(machine_id)

    async def aclose(self) -> None:
        """Mark manager closed and cancel/await all active background heartbeat tasks."""
        self._closed = True
        machine_ids = list(set(self._leases) | set(self._locks))
        for machine_id in machine_ids:
            async with self._hold_machine_lock(machine_id):
                await self._cancel_locked(machine_id)
        self._locks.clear()
        self._lock_waiters.clear()

    async def _heartbeat_loop(
        self,
        backend: MachineBackend,
        handle: MachineHandle,
        awake_until: datetime,
    ) -> None:
        try:
            while not self._closed:
                remaining = (awake_until - self._now()).total_seconds()
                if remaining <= 0:
                    return
                sleep_for = min(self._heartbeat_interval_seconds, remaining)
                await asyncio.sleep(sleep_for)
                if self._closed:
                    return
                remaining_after = (awake_until - self._now()).total_seconds()
                if remaining_after <= 0:
                    return
                ttl_arg = max(1, math.ceil(remaining_after))
                try:
                    await backend.keep_alive(handle, ttl_seconds=ttl_arg)
                except MachineLostError:
                    logger.warning(
                        "KeepAwake heartbeat detected MachineLostError for %s; stopping lease",
                        handle.machine_id,
                    )
                    return
                except Exception:
                    logger.warning(
                        "KeepAwake heartbeat failed transiently for %s",
                        handle.machine_id,
                        exc_info=True,
                    )
        finally:
            current = self._leases.get(handle.machine_id)
            if current is not None and current.task is asyncio.current_task():
                self._leases.pop(handle.machine_id, None)
            self._prune_lock_if_idle(handle.machine_id)


__all__ = ["KeepAwakeManager", "KeepAwakeState"]
