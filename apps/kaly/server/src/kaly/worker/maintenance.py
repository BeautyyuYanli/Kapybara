"""Leader-elected Worker maintenance: Lease Reaper, Stage 2/3 GC, Idle Stopper, and queue depth.

Implements Design 01 §2.3, §4.1, Design 07 §2.3, and Proposal §4.3:
- Uses a dedicated PostgreSQL session connection executing
  ``SELECT pg_try_advisory_lock(:lock_id)`` with a fixed 64-bit Kaly lock
  key so exactly one active Worker replica runs maintenance sweeps at any time
  (releasing via ``pg_advisory_unlock`` on shutdown or automatically on crash).
- Exposes both a background loop (``start`` / ``stop``) and deterministic
  single-pass methods for direct testing:
  1. ``run_lease_reaper_once``: reaps expired leases into ``interrupted`` via
     ``repositories.reap_expired_leases`` and publishes wake nudges when
     ``requeue_reaped_threads=True``.
  2. ``run_machine_and_tombstone_gc_once``: Stage 2 retired Machine physical
     destruction (with exponential backoff on transient failures) and Stage 3
     Tombstone purging (destroying remaining Machines first and retaining the
     Tombstone unpurged if any physical destroy or artifact purge fails).
  3. ``run_idle_stopper_once``: Generalized Worker Idle Stopper for registered
     backends with ``sleep_behavior == "ephemeral"`` and
     ``supports_native_set_timeout is False``, preserving logical
     ``status="active"``, paginating past watermarked rows, and respecting
     per-profile ``idle_stop_ttl_seconds``.
  4. ``update_queue_depth_metric_once``: updates
     ``kaly_pending_work_queue_depth`` from PostgreSQL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlmodel import col, select

from kaly.loop.checkpoint import machine_handle_from_row
from kaly.machine.backend import MachineLostError
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.plumbing import KalyMetrics, compute_backoff_seconds
from kaly.spi.protocols import ArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.models import Machine, Thread, Tombstone
from kaly.storage.redis import RedisClient

logger = logging.getLogger(__name__)

# Fixed signed 64-bit PostgreSQL advisory lock key for Kaly Worker maintenance.
KALY_MAINTENANCE_LOCK_KEY: int = 0x564F4C544147454E


@dataclass(frozen=True)
class GcSweepResult:
    """Summary of one Stage 2 Machine GC + Stage 3 Tombstone purge sweep."""

    destroyed_machine_ids: tuple[str, ...] = ()
    failed_machine_ids: tuple[str, ...] = ()
    purged_tombstones: tuple[tuple[str, str], ...] = ()
    deferred_tombstones: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MaintenanceSweepResult:
    """Combined summary of one complete Leader maintenance sweep."""

    reaped_thread_ids: tuple[str, ...] = ()
    gc: GcSweepResult = field(default_factory=GcSweepResult)
    idle_stopped_machine_ids: tuple[str, ...] = ()
    pending_work_queue_depth: int = 0


class LeaderMaintenanceRunner:
    """PG-advisory-lock maintenance runner for Reaper, GC, Idle Stopper, and queue metrics."""

    def __init__(
        self,
        *,
        database: Database,
        registry: MachineBackendRegistry,
        keep_awake_manager: KeepAwakeManager,
        redis: RedisClient | None = None,
        artifact_store: ArtifactStore | None = None,
        metrics: KalyMetrics | None = None,
        requeue_reaped_threads: bool = True,
        idle_stop_ttl_seconds: int = 900,
        sweep_interval_seconds: float = 10.0,
        lock_key: int = KALY_MAINTENANCE_LOCK_KEY,
    ) -> None:
        self._database = database
        self._registry = registry
        self._keep_awake_manager = keep_awake_manager
        self._redis = redis
        self._artifact_store = artifact_store
        self._metrics = metrics
        self._requeue_reaped_threads = requeue_reaped_threads
        self._idle_stop_ttl_seconds = max(1, idle_stop_ttl_seconds)
        self._sweep_interval_seconds = max(0.05, sweep_interval_seconds)
        self._lock_key = lock_key

        self._leader_conn: AsyncConnection | None = None
        self._is_leader = False
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Tracks machine_id -> last_used_at watermark already stopped to avoid redundant stops.
        self._stopped_watermarks: dict[str, datetime] = {}

    @property
    def is_leader(self) -> bool:
        """Return ``True`` while this runner holds the PostgreSQL advisory lock."""
        return self._is_leader

    async def try_acquire_leadership(self) -> bool:
        """Attempt to acquire (or verify liveness of) the session-level PG advisory lock."""
        if self._is_leader and self._leader_conn is not None and not self._leader_conn.closed:
            lock_hi = (self._lock_key >> 32) & 0xFFFFFFFF
            lock_lo = self._lock_key & 0xFFFFFFFF
            try:
                probe = await self._leader_conn.execute(
                    sa.text(
                        "SELECT 1 FROM pg_locks "
                        "WHERE locktype = 'advisory' "
                        "AND pid = pg_backend_pid() "
                        "AND granted "
                        "AND objsubid = 1 "
                        "AND classid::bigint = :hi "
                        "AND objid::bigint = :lo "
                        "LIMIT 1"
                    ),
                    {"hi": lock_hi, "lo": lock_lo},
                )
                still_held = probe.scalar_one_or_none() is not None
                await self._leader_conn.commit()
                if still_held:
                    return True
            except Exception:
                logger.warning(
                    "Leader advisory lock liveness probe failed; re-acquiring leadership",
                    exc_info=True,
                )
        await self.release_leadership()
        conn = await self._database.engine.connect()
        try:
            res = await conn.execute(
                sa.text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": self._lock_key},
            )
            acquired = bool(res.scalar_one())
            await conn.commit()
            if acquired:
                self._leader_conn = conn
                self._is_leader = True
                return True
            await conn.close()
            return False
        except Exception:
            with contextlib.suppress(Exception):
                await conn.close()
            raise

    async def release_leadership(self) -> None:
        """Explicitly unlock the advisory lock and close the dedicated leader connection."""
        conn = self._leader_conn
        was_leader = self._is_leader
        self._leader_conn = None
        self._is_leader = False
        if conn is not None:
            try:
                if was_leader and not conn.closed:
                    await conn.execute(
                        sa.text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": self._lock_key},
                    )
                    await conn.commit()
            except Exception:
                logger.debug("Error unlocking maintenance advisory lock", exc_info=True)
            finally:
                with contextlib.suppress(Exception):
                    await conn.close()

    def start(self) -> None:
        """Start the background leader-election and maintenance sweep loop."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="kaly-leader-maintenance")

    async def stop(self) -> None:
        """Stop the background loop and release the PostgreSQL advisory lock cleanly."""
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        await self.release_leadership()

    async def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    acquired = await self.try_acquire_leadership()
                    if acquired:
                        await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("LeaderMaintenanceRunner sweep error; releasing leadership")
                    await self.release_leadership()

                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._sweep_interval_seconds
                    )
        finally:
            await self.release_leadership()

    # ------------------------------------------------------------------
    # Deterministic Single-Pass Sweeps
    # ------------------------------------------------------------------

    async def run_once(self, *, now: datetime | None = None) -> MaintenanceSweepResult:
        """Execute all 4 maintenance passes once (Reaper, Stage 2/3 GC, Idle Stopper, Depth)."""
        reaped = await self.run_lease_reaper_once(now=now)
        gc_res = await self.run_machine_and_tombstone_gc_once(now=now)
        stopped = await self.run_idle_stopper_once(now=now)
        depth = await self.update_queue_depth_metric_once()
        return MaintenanceSweepResult(
            reaped_thread_ids=tuple(reaped),
            gc=gc_res,
            idle_stopped_machine_ids=tuple(stopped),
            pending_work_queue_depth=depth,
        )

    async def run_lease_reaper_once(
        self, *, batch_size: int = 50, now: datetime | None = None
    ) -> list[str]:
        """Reap expired running Thread leases into ``interrupted`` and optionally publish wakes."""
        async with self._database.session() as session:
            reaped = await repositories.reap_expired_leases(
                session,
                batch_size=batch_size,
                requeue=self._requeue_reaped_threads,
                now=now,
            )
            reaped_ids = [t.thread_id for t in reaped]
            await session.commit()

        if self._requeue_reaped_threads and self._redis is not None:
            for tid in reaped_ids:
                with contextlib.suppress(Exception):
                    await self._redis.publish_wake(tid)
        return reaped_ids

    async def _destroy_physical_machine(
        self,
        machine: Machine,
        *,
        ts: datetime,
    ) -> bool:
        """Idempotently destroy one physical Machine and update its DB status / GC backoff."""
        await self._keep_awake_manager.cancel(machine.machine_id)
        try:
            backend = self._registry.get(machine.backend_type)
            handle = machine_handle_from_row(machine)
            await backend.destroy(handle)
        except Exception as exc:
            backoff_seconds = compute_backoff_seconds(
                machine.gc_attempts + 1,
                base_seconds=10.0,
                max_seconds=3600.0,
            )
            next_gc = ts + timedelta(seconds=backoff_seconds)
            async with self._database.session() as session:
                await repositories.record_machine_gc_failure(
                    session,
                    machine.machine_id,
                    error=str(exc),
                    next_gc_at=next_gc,
                    now=ts,
                )
                await session.commit()
            return False

        async with self._database.session() as session:
            await repositories.mark_machine_destroyed(session, machine.machine_id, now=ts)
            await session.commit()
        self._stopped_watermarks.pop(machine.machine_id, None)
        return True

    async def run_machine_and_tombstone_gc_once(
        self, *, limit: int = 50, now: datetime | None = None
    ) -> GcSweepResult:
        """Execute Stage 2 retired Machine destruction and Stage 3 Tombstone physical purge."""
        ts = now if now is not None else datetime.now(UTC)
        destroyed_ids: list[str] = []
        failed_ids: list[str] = []
        purged_tombstones: list[tuple[str, str]] = []
        deferred_tombstones: list[tuple[str, str]] = []

        # Stage 2: Scan retired Machines due for physical destruction.
        async with self._database.session() as session:
            due_machines = await repositories.list_machines_due_for_gc(
                session, limit=limit, now=ts
            )

        for machine in due_machines:
            if await self._destroy_physical_machine(machine, ts=ts):
                destroyed_ids.append(machine.machine_id)
            else:
                failed_ids.append(machine.machine_id)

        # Stage 3: Scan unpurged Tombstones (`purged_at IS NULL`).
        async with self._database.session() as session:
            tombstones = list(
                (
                    await session.execute(
                        select(Tombstone)
                        .where(col(Tombstone.purged_at).is_(None))
                        .order_by(col(Tombstone.created_at).asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )

        for tomb in tombstones:
            # Find any remaining non-destroyed Machines in this tombstone's scope.
            async with self._database.session() as session:
                if tomb.scope_type == "resource_group":
                    scope_pred: Any = col(Machine.resource_group_id) == tomb.scope_id
                else:
                    scope_pred = col(Machine.namespace) == tomb.scope_id
                remaining_machines = list(
                    (
                        await session.execute(
                            select(Machine).where(
                                scope_pred,
                                col(Machine.status) != "destroyed",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )

            all_destroyed = True
            for machine in remaining_machines:
                if machine.ownership_mode == "attached":
                    # Never physically destroy attached external hosts; only detach local handles.
                    try:
                        backend = self._registry.get(machine.backend_type)
                        detach_fn = getattr(backend, "detach", None)
                        if callable(detach_fn):
                            await detach_fn(machine_handle_from_row(machine))
                    except Exception:
                        logger.debug(
                            "Best-effort detach of attached machine %s failed during purge",
                            machine.machine_id,
                            exc_info=True,
                        )
                    continue
                if await self._destroy_physical_machine(machine, ts=ts):
                    if machine.machine_id not in destroyed_ids:
                        destroyed_ids.append(machine.machine_id)
                else:
                    if machine.machine_id not in failed_ids:
                        failed_ids.append(machine.machine_id)
                    all_destroyed = False

            if not all_destroyed:
                # Retain tombstone unpurged when any physical Machine destroy failed transiently.
                deferred_tombstones.append((tomb.scope_type, tomb.scope_id))
                continue

            if self._artifact_store is not None:
                try:
                    await self._artifact_store.purge_scope(
                        scope_type=tomb.scope_type,  # type: ignore[arg-type]
                        scope_id=tomb.scope_id,
                    )
                except Exception:
                    logger.warning(
                        "ArtifactStore.purge_scope failed for tombstone %s:%s; deferring purge",
                        tomb.scope_type,
                        tomb.scope_id,
                        exc_info=True,
                    )
                    deferred_tombstones.append((tomb.scope_type, tomb.scope_id))
                    continue

            async with self._database.session() as session:
                await repositories.purge_tombstoned_scope(
                    session,
                    scope_type=tomb.scope_type,  # type: ignore[arg-type]
                    scope_id=tomb.scope_id,
                    now=ts,
                )
                await session.commit()
            purged_tombstones.append((tomb.scope_type, tomb.scope_id))

        return GcSweepResult(
            destroyed_machine_ids=tuple(destroyed_ids),
            failed_machine_ids=tuple(failed_ids),
            purged_tombstones=tuple(purged_tombstones),
            deferred_tombstones=tuple(deferred_tombstones),
        )

    def _resolve_idle_ttl_for_machine(
        self,
        machine: Machine,
        *,
        profile_id: str | None,
    ) -> int:
        """Resolve per-profile ``idle_stop_ttl_seconds`` via public runtime helper."""
        runtime = self._registry.opensol_runtime
        if runtime is not None:
            return runtime.resolve_idle_stop_ttl(
                machine.machine_id,
                machine.backend_type,
                profile_id=profile_id,
                default_ttl=self._idle_stop_ttl_seconds,
            )
        return self._idle_stop_ttl_seconds

    def _compute_min_eligible_ttl(self, eligible_types: list[str]) -> int:
        runtime = self._registry.opensol_runtime
        if runtime is not None:
            return runtime.min_idle_stop_ttl(
                eligible_types,
                default_ttl=self._idle_stop_ttl_seconds,
            )
        return max(1, self._idle_stop_ttl_seconds)

    async def run_idle_stopper_once(
        self, *, limit: int = 50, now: datetime | None = None
    ) -> list[str]:
        """Stop all idle ``managed`` ephemeral Machines while preserving logical ``active``."""
        caps_by_type = self._registry.list_capabilities(ownership_mode="managed")
        eligible_types = [
            btype
            for btype, caps in caps_by_type.items()
            if caps.sleep_behavior == "ephemeral" and not caps.supports_native_set_timeout
        ]
        if not eligible_types:
            return []

        ts = now if now is not None else datetime.now(UTC)
        min_ttl = self._compute_min_eligible_ttl(eligible_types)
        broad_cutoff = ts - timedelta(seconds=min_ttl)
        runtime = self._registry.opensol_runtime

        stopped_ids: list[str] = []
        processed_non_watermarked = 0
        cursor_ts: datetime | None = None
        cursor_mid: str | None = None

        # Paginate across keyset (last_used_at, machine_id) so watermarked rows never starve #51+.
        while processed_non_watermarked < limit:
            async with self._database.session() as session:
                batch = await repositories.list_idle_machines_for_stop(
                    session,
                    backend_types=eligible_types,
                    idle_before=broad_cutoff,
                    limit=limit,
                    now=ts,
                    after_last_used_at=cursor_ts,
                    after_machine_id=cursor_mid,
                )
            if not batch:
                break

            for machine in batch:
                cursor_ts = machine.last_used_at
                cursor_mid = machine.machine_id

                if self._stopped_watermarks.get(machine.machine_id) == machine.last_used_at:
                    continue

                handle = machine_handle_from_row(machine)
                effective_ttl = self._resolve_idle_ttl_for_machine(
                    machine, profile_id=handle.profile_id
                )
                if machine.last_used_at >= ts - timedelta(seconds=effective_ttl):
                    continue

                if runtime is not None and runtime.has_active_lease(machine.machine_id):
                    continue

                backend = self._registry.get(machine.backend_type)
                stop_status_fn = getattr(backend, "stop_idle_status", None)
                stop_fn = getattr(backend, "stop_idle", None)
                if not callable(stop_status_fn) and not callable(stop_fn):
                    continue

                processed_non_watermarked += 1
                try:
                    if callable(stop_status_fn):
                        status = await stop_status_fn(handle)
                    else:
                        assert callable(stop_fn)
                        status = "stopped" if await stop_fn(handle) else "already_stopped"
                except MachineLostError:
                    # Watermark so subsequent sweeps do not loop inspect() / inflate metrics.
                    self._stopped_watermarks[machine.machine_id] = machine.last_used_at
                    logger.warning(
                        "Idle stopper detected MachineLostError on %s (%s)",
                        machine.machine_id,
                        machine.backend_type,
                    )
                    if self._metrics is not None:
                        self._metrics.inc_machine_lost(
                            backend_type=machine.backend_type,
                            machine_owner_rg_id=machine.resource_group_id,
                        )
                    continue
                except Exception:
                    logger.warning(
                        "Idle stopper transiently failed on %s (%s)",
                        machine.machine_id,
                        machine.backend_type,
                        exc_info=True,
                    )
                    continue

                # Watermark ONLY stopped / already_stopped machines; never watermark "pending"
                # or "busy" sandboxes so they are re-evaluated once settled/idle.
                if status in ("stopped", "already_stopped"):
                    self._stopped_watermarks[machine.machine_id] = machine.last_used_at
                if status == "stopped":
                    stopped_ids.append(machine.machine_id)
                    if self._metrics is not None:
                        self._metrics.inc_machine_idle_stop(
                            backend_type=machine.backend_type,
                            machine_owner_rg_id=machine.resource_group_id,
                        )
                if processed_non_watermarked >= limit:
                    break

            if len(batch) < limit:
                break

        return stopped_ids

    async def update_queue_depth_metric_once(self) -> int:
        """Query ``COUNT(*) WHERE has_pending_work = true`` and update Prometheus gauge."""
        async with self._database.session() as session:
            depth = (
                await session.execute(
                    select(sa.func.count())
                    .select_from(Thread)
                    .where(col(Thread.has_pending_work).is_(True))
                )
            ).scalar_one()
        if self._metrics is not None:
            self._metrics.set_pending_work_queue_depth(depth)
        return depth


__all__ = [
    "KALY_MAINTENANCE_LOCK_KEY",
    "GcSweepResult",
    "LeaderMaintenanceRunner",
    "MaintenanceSweepResult",
]
