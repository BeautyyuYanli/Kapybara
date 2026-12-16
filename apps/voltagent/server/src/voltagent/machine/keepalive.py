"""Bounded keep-awake lease manager and periodic heartbeat runner (LD-7).

Implements Design 04 §2.3 and Proposal §2.6:
- Caps every keep-awake request at
  ``min(max_keep_awake_seconds, backend.capabilities().max_keep_awake_seconds)``.
- Returns ``KeepAwakeState(supported=False, awake_until=None, ...)`` without
  spawning background tasks for non-sleeping/unsupported backends (``local``, ``ssh``).
- Passing ``requested_ttl_seconds <= 0`` cancels any active lease/heartbeat and
  clears ``awake_until``.
- For ``native_idle_ttl=True`` backends (such as E2B) or when ``enable_heartbeat=True``
  is requested, runs a periodic background heartbeat calling ``backend.keep_alive(...)``
  until ``awake_until`` expires, replacement, explicit cancellation, or ``aclose()``.
- For ``native_idle_ttl=False`` backends (Docker, OpenShell, K8s ``agent-sandbox``),
  validates reachability once via ``backend.keep_alive(...)`` and relies on
  ``awake_until`` for the Generalized Worker Idle Stopper without spawning long-lived
  heartbeat tasks.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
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
        self._closed = False

    def _now(self) -> datetime:
        ts = self._clock()
        if ts.tzinfo is None:
            return ts.replace(tzinfo=UTC)
        return ts

    def _lock_for(self, machine_id: str) -> asyncio.Lock:
        lock = self._locks.get(machine_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[machine_id] = lock
        return lock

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

        async with self._lock_for(handle.machine_id):
            if self._closed:
                raise RuntimeError("KeepAwakeManager is closed")

            caps = backend.capabilities()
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

            should_heartbeat = (
                caps.native_idle_ttl if enable_heartbeat is None else enable_heartbeat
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
                    name=f"voltagent-keepawake-{handle.machine_id}",
                )
            self._leases[handle.machine_id] = _ActiveLease(state=state, task=task)
            return state

    def get_state(self, machine_id: str) -> KeepAwakeState | None:
        """Return the active ``KeepAwakeState`` for ``machine_id``, or ``None`` if expired."""
        lease = self._leases.get(machine_id)
        if lease is None:
            return None
        awake_until = lease.state.awake_until
        if awake_until is not None and self._now() >= awake_until:
            if lease.task is None or lease.task.done():
                self._leases.pop(machine_id, None)
            return None
        return lease.state

    def is_awake(self, machine_id: str) -> bool:
        """Return ``True`` if ``machine_id`` currently holds an unexpired keep-awake lease."""
        return self.get_state(machine_id) is not None

    async def cancel(self, machine_id: str) -> bool:
        """Cancel and await any active keep-awake lease/heartbeat for ``machine_id``."""
        async with self._lock_for(machine_id):
            return await self._cancel_locked(machine_id)

    async def aclose(self) -> None:
        """Mark manager closed and cancel/await all active background heartbeat tasks."""
        self._closed = True
        machine_ids = list(set(self._leases) | set(self._locks))
        for machine_id in machine_ids:
            async with self._lock_for(machine_id):
                await self._cancel_locked(machine_id)
        self._locks.clear()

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


__all__ = ["KeepAwakeManager", "KeepAwakeState"]
