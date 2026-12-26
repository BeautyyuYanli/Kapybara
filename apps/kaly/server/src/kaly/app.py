"""Application factory, Worker runtime assembly, and process entrypoint for ``apps/kaly/server``.

Supports all three deployment topologies defined in Design 01 §1 & Design 05:
- ``KALY_MODE=gateway``: Stateless HTTP Control Plane (``/v3/*``) + Standard SSE
  (``GET /v3/threads/{id}/stream``) + direct Tier-1 OpenSOL ``MachineService``
  (zero Redis RPC).
- ``KALY_MODE=worker``: Portless background runtime (``run_worker``) owning
  ``WorkerPool``, ``OutboundCallbackWorker``, ``LeaderMaintenanceRunner``, and
  direct Tier-1 OpenSOL ``MachineService`` (zero inbound TCP ports; ``uvicorn``
  is never imported).
- ``KALY_MODE=all``: Single-process composition running Gateway routes and an
  in-process ``WorkerRuntime`` sharing one ``MachineService``, ``Database``,
  ``RedisClient``, ``IntegrationAdapter``, and ``KalyMetrics``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import signal
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI

from .config import KalySettings
from .gateway.deps import GatewayDependencies
from .gateway.router import register_gateway
from .loop.runner import ThreadLoopRunner
from .loop.tools import KalyRuntimeToolExecutor
from .machine.keepalive import KeepAwakeManager
from .machine.registry import MachineBackendRegistry, create_default_registry
from .machine.service import MachineService
from .machine.snapshots import PortableSnapshotBackend
from .spi.loader import load_integration
from .spi.plumbing import AdmissionGuard, KalyMetrics
from .spi.protocols import ArtifactStore, IntegrationAdapter
from .spi.standalone import LocalFsArtifactStore
from .storage import repositories
from .storage.db import Database
from .storage.redis import MACHINE_REVOCATIONS_CHANNEL, RedisClient
from .switchboard.service import SwitchboardService
from .worker.maintenance import LeaderMaintenanceRunner
from .worker.outbound_callbacks import OutboundCallbackWorker
from .worker.pool import WorkerPool

logger = logging.getLogger(__name__)


async def _close_maybe_async(target: Any, *method_names: str) -> None:
    for name in method_names:
        fn = getattr(target, name, None)
        if callable(fn):
            try:
                res = fn()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.warning(
                    "Cleanup %s.%s() raised during shutdown",
                    type(target).__name__,
                    name,
                    exc_info=True,
                )
            return


def _resolve_effective_artifact_store(store: ArtifactStore) -> ArtifactStore:
    local_fs = getattr(store, "local_fs_store", None)
    if isinstance(local_fs, LocalFsArtifactStore):
        return local_fs
    return store


@dataclass
class _RuntimeInfra:
    """Shared process-level infrastructure owned by Gateway, Worker, or All-in-One."""

    settings: KalySettings
    database: Database
    redis: RedisClient
    integration: IntegrationAdapter
    metrics: KalyMetrics
    owns_database: bool = True
    owns_redis: bool = True
    owns_integration: bool = True
    _closed: bool = False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True

        if self.owns_integration:
            await _close_maybe_async(self.integration.admission, "close", "aclose")
            await _close_maybe_async(self.integration.model_gateway, "close", "aclose")
            await _close_maybe_async(self.integration.artifact_store, "close", "aclose")
            await _close_maybe_async(self.integration.actor_callbacks, "close", "aclose")
            await _close_maybe_async(self.integration.telemetry, "shutdown", "close", "aclose")

        if self.owns_redis:
            try:
                await self.redis.close()
            except Exception:
                logger.warning("Redis close raised during shutdown", exc_info=True)

        if self.owns_database:
            try:
                await self.database.dispose()
            except Exception:
                logger.warning("Database dispose raised during shutdown", exc_info=True)


def _create_runtime_infra(
    settings: KalySettings,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: KalyMetrics | None = None,
) -> _RuntimeInfra:
    resolved_integration = (
        integration if integration is not None else load_integration(settings.integration)
    )
    resolved_db = database if database is not None else Database(settings)
    resolved_redis = redis if redis is not None else RedisClient(settings.redis_url)

    if metrics is not None:
        resolved_metrics = metrics
    else:
        existing_metrics = getattr(resolved_integration.telemetry, "metrics", None)
        resolved_metrics = (
            existing_metrics if isinstance(existing_metrics, KalyMetrics) else KalyMetrics()
        )

    return _RuntimeInfra(
        settings=settings,
        database=resolved_db,
        redis=resolved_redis,
        integration=resolved_integration,
        metrics=resolved_metrics,
        owns_database=database is None,
        owns_redis=redis is None,
        owns_integration=integration is None,
    )


def _build_machine_stack(
    settings: KalySettings,
    *,
    database: Database,
    artifact_store: ArtifactStore,
    registry: MachineBackendRegistry | None = None,
) -> tuple[MachineBackendRegistry, KeepAwakeManager, PortableSnapshotBackend, MachineService]:
    snapshot_backend = PortableSnapshotBackend(artifact_store)
    resolved_registry = (
        registry
        if registry is not None
        else create_default_registry(
            snapshot_backend=snapshot_backend,
            artifact_store=artifact_store,
            local_root=settings.machine_local_root,
        )
    )
    if resolved_registry.opensol_runtime is not None:

        async def _touch_machine_on_lease_heartbeat(machine_id: str) -> None:
            async with database.session() as session:
                await repositories.touch_machine_last_used(
                    session, machine_id, now=datetime.now(UTC)
                )
                await session.commit()

        resolved_registry.opensol_runtime.set_lease_heartbeat_callback(
            _touch_machine_on_lease_heartbeat
        )

    keep_awake_manager = KeepAwakeManager(
        max_keep_awake_seconds=settings.max_keep_awake_seconds
    )
    machine_service = MachineService(
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        artifact_store=artifact_store,
        max_keep_awake_seconds=settings.max_keep_awake_seconds,
    )
    return resolved_registry, keep_awake_manager, snapshot_backend, machine_service


@dataclass
class WorkerRuntime:
    """Owns Worker-side execution, outbox callback dispatch, maintenance, and Machine components."""

    settings: KalySettings
    registry: MachineBackendRegistry
    keep_awake_manager: KeepAwakeManager
    snapshot_backend: PortableSnapshotBackend
    machine_service: MachineService
    switchboard: SwitchboardService
    admission_guard: AdmissionGuard
    tool_executor: KalyRuntimeToolExecutor
    runner: ThreadLoopRunner
    pool: WorkerPool
    outbound_callback_worker: OutboundCallbackWorker
    maintenance: LeaderMaintenanceRunner
    _redis: RedisClient | None = None
    _owned_infra: _RuntimeInfra | None = None
    _started: bool = False
    _stopped: bool = False
    _revocation_stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    _revocation_task: asyncio.Task[None] | None = None

    @property
    def is_stopped(self) -> bool:
        return self._stopped

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stopped = False
        self._revocation_stop_event.clear()
        if self._redis is not None and (
            self._revocation_task is None or self._revocation_task.done()
        ):
            self._revocation_task = asyncio.create_task(
                self._run_revocation_listener(),
                name="kaly-worker-revocations",
            )
        self.outbound_callback_worker.start()
        self.maintenance.start()
        self.pool.start()

    async def _run_revocation_listener(self) -> None:
        assert self._redis is not None
        while not self._revocation_stop_event.is_set():
            try:
                async for _, payload in self._redis.subscribe_json(MACHINE_REVOCATIONS_CHANNEL):
                    await self.machine_service.apply_revocation(payload)
                    if self._revocation_stop_event.is_set():
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Worker revocation listener reconnecting", exc_info=True)
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._revocation_stop_event.set()

        try:
            await self.pool.drain()
        except Exception:
            logger.warning("WorkerPool drain raised during shutdown", exc_info=True)

        if self._revocation_task is not None and not self._revocation_task.done():
            self._revocation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._revocation_task
        self._revocation_task = None

        for label, closer in (
            ("OutboundCallbackWorker", self.outbound_callback_worker.stop),
            ("LeaderMaintenanceRunner", self.maintenance.stop),
            ("KalyRuntimeToolExecutor", self.tool_executor.aclose),
            ("PortableSnapshotBackend", self.snapshot_backend.aclose),
            ("KeepAwakeManager", self.keep_awake_manager.aclose),
            ("MachineBackendRegistry", self.registry.aclose),
        ):
            try:
                await closer()
            except Exception:
                logger.warning("%s close raised during shutdown", label, exc_info=True)

        if self._owned_infra is not None:
            await self._owned_infra.aclose()


def create_worker_runtime(
    settings: KalySettings | None = None,
    *,
    infra: _RuntimeInfra | None = None,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: KalyMetrics | None = None,
    registry: MachineBackendRegistry | None = None,
) -> WorkerRuntime:
    """Assemble a ``WorkerRuntime`` against a caller-supplied or newly created ``_RuntimeInfra``."""
    resolved = settings or (infra.settings if infra is not None else KalySettings())
    owned_infra: _RuntimeInfra | None = None
    if infra is not None:
        resolved_infra = infra
    else:
        resolved_infra = _create_runtime_infra(
            resolved,
            database=database,
            redis=redis,
            integration=integration,
            metrics=metrics,
        )
        owned_infra = resolved_infra

    effective_artifact_store = _resolve_effective_artifact_store(
        resolved_infra.integration.artifact_store
    )
    resolved_registry, keep_awake_manager, snapshot_backend, machine_service = (
        _build_machine_stack(
            resolved,
            database=resolved_infra.database,
            artifact_store=effective_artifact_store,
            registry=registry,
        )
    )

    switchboard = SwitchboardService(redis=resolved_infra.redis)
    admission_guard = AdmissionGuard(resolved_infra.integration.admission)
    callback_secret = (
        resolved.callback_secret.get_secret_value()
        if resolved.callback_secret is not None
        else None
    )
    callbacks_enabled = bool(
        resolved.callback_url
        or resolved_infra.integration.actor_callbacks is not None
    )

    tool_executor = KalyRuntimeToolExecutor(
        database=resolved_infra.database,
        switchboard=switchboard,
        machine_service=machine_service,
        artifact_store=effective_artifact_store,
        telemetry=resolved_infra.integration.telemetry,
        redis=resolved_infra.redis,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )
    runner = ThreadLoopRunner(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        switchboard=switchboard,
        admission_guard=admission_guard,
        model_gateway=resolved_infra.integration.model_gateway,
        tool_executor=tool_executor,
        artifact_store=effective_artifact_store,
        telemetry=resolved_infra.integration.telemetry,
        enqueue_callbacks=callbacks_enabled,
        max_contiguous_runs_per_lease=resolved.max_contiguous_runs_per_lease,
        lease_ttl_seconds=resolved.lease_ttl_seconds,
        trajectory_inline_max_bytes=resolved.trajectory_inline_max_bytes,
    )
    pool = WorkerPool(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        runner=runner,
        worker_id=resolved.worker_id,
        concurrency=resolved.worker_concurrency,
        lease_ttl_seconds=resolved.lease_ttl_seconds,
        poll_interval_seconds=resolved.worker_poll_interval_seconds,
        drain_grace_seconds=resolved.worker_drain_grace_seconds,
        health_file=resolved.worker_health_file,
        metrics=resolved_infra.metrics,
    )
    outbound_callback_worker = OutboundCallbackWorker(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        callback_url=resolved.callback_url,
        callback_secret=callback_secret,
        allowed_hosts=resolved.callback_allowed_hosts,
        actor_callbacks=resolved_infra.integration.actor_callbacks,
        worker_id=f"{resolved.worker_id}-cbk" if resolved.worker_id else None,
        max_attempts=resolved.outbound_callback_max_attempts,
        poll_interval_seconds=resolved.outbound_callback_poll_interval_seconds,
        timeout_seconds=resolved.callback_timeout_seconds,
    )
    maintenance = LeaderMaintenanceRunner(
        database=resolved_infra.database,
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        redis=resolved_infra.redis,
        artifact_store=effective_artifact_store,
        metrics=resolved_infra.metrics,
        requeue_reaped_threads=resolved.worker_requeue_reaped_threads,
        idle_stop_ttl_seconds=resolved.machine_idle_stop_ttl_seconds,
        checkpoint_cold_ttl_hours=resolved.checkpoint_cold_ttl_hours,
    )

    return WorkerRuntime(
        settings=resolved,
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        machine_service=machine_service,
        switchboard=switchboard,
        admission_guard=admission_guard,
        tool_executor=tool_executor,
        runner=runner,
        pool=pool,
        outbound_callback_worker=outbound_callback_worker,
        maintenance=maintenance,
        _redis=resolved_infra.redis,
        _owned_infra=owned_infra,
    )


async def run_worker(
    settings: KalySettings | None = None,
    *,
    stop_event: asyncio.Event | None = None,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    registry: MachineBackendRegistry | None = None,
    install_signal_handlers: bool = True,
) -> None:
    """Run the portless Kaly Worker process until ``stop_event`` or ``SIGTERM``/``SIGINT``."""
    resolved = settings or KalySettings()
    infra = _create_runtime_infra(
        resolved,
        database=database,
        redis=redis,
        integration=integration,
    )
    runtime = create_worker_runtime(resolved, infra=infra, registry=registry)
    effective_stop = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []

    if install_signal_handlers:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, effective_stop.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    try:
        await runtime.start()
        await effective_stop.wait()
    finally:
        for sig in installed_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
        await runtime.stop()
        await infra.aclose()


def create_app(
    settings: KalySettings | None = None,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    registry: MachineBackendRegistry | None = None,
) -> FastAPI:
    """Create the Kaly FastAPI application (API v3) for ``gateway`` or ``all`` mode."""
    resolved = settings or KalySettings()
    if resolved.mode == "worker":
        raise ValueError(
            "create_app() does not support KALY_MODE='worker'; "
            "run the portless Worker with run_worker() instead."
        )

    infra = _create_runtime_infra(
        resolved,
        database=database,
        redis=redis,
        integration=integration,
    )
    effective_artifact_store = _resolve_effective_artifact_store(infra.integration.artifact_store)

    worker_runtime: WorkerRuntime | None = None
    gateway_registry: MachineBackendRegistry | None = None
    gateway_keep_awake: KeepAwakeManager | None = None
    gateway_snapshot_backend: PortableSnapshotBackend | None = None
    machine_service: MachineService
    switchboard: SwitchboardService

    if resolved.mode == "all":
        worker_runtime = create_worker_runtime(resolved, infra=infra, registry=registry)
        machine_service = worker_runtime.machine_service
        switchboard = worker_runtime.switchboard
    else:
        # Gateway connects directly to Tier-1 OpenSOL backends (zero Redis RPC, D5).
        (
            gateway_registry,
            gateway_keep_awake,
            gateway_snapshot_backend,
            machine_service,
        ) = _build_machine_stack(
            resolved,
            database=infra.database,
            artifact_store=effective_artifact_store,
            registry=registry,
        )
        switchboard = SwitchboardService(redis=infra.redis)

    api_token = (
        resolved.api_token.get_secret_value() if resolved.api_token is not None else None
    )
    callbacks_enabled = bool(
        resolved.callback_url or infra.integration.actor_callbacks is not None
    )

    async def _on_revocation(payload: Mapping[str, Any]) -> None:
        await machine_service.apply_revocation(payload)

    deps = GatewayDependencies(
        infra.database,
        infra.redis,
        switchboard=switchboard,
        machine_service=machine_service,
        artifact_store=effective_artifact_store,
        metrics=infra.metrics,
        api_token=api_token,
        mode=resolved.mode,
        integration=resolved.integration,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
        sse_keepalive_seconds=resolved.sse_keepalive_seconds,
        sse_queue_size=resolved.sse_queue_size,
        enqueue_callbacks=callbacks_enabled,
        on_revocation=_on_revocation,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncGenerator[None]:
        if worker_runtime is not None:
            await worker_runtime.start()
        try:
            yield
        finally:
            sse_reg = getattr(app_instance.state, "sse_registry", None)
            if sse_reg is not None:
                try:
                    await sse_reg.close_all_going_away()
                except Exception:
                    logger.warning("SSE shutdown raised", exc_info=True)
            if worker_runtime is not None:
                await worker_runtime.stop()
            else:
                for label, closer in (
                    (
                        "PortableSnapshotBackend",
                        gateway_snapshot_backend.aclose if gateway_snapshot_backend else None,
                    ),
                    (
                        "KeepAwakeManager",
                        gateway_keep_awake.aclose if gateway_keep_awake else None,
                    ),
                    (
                        "MachineBackendRegistry",
                        gateway_registry.aclose if gateway_registry else None,
                    ),
                ):
                    if closer is not None:
                        try:
                            await closer()
                        except Exception:
                            logger.warning("%s close raised", label, exc_info=True)
            await infra.aclose()

    app = FastAPI(title="Kaly Runtime (API v3)", version="3.0.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.integration = infra.integration
    app.state.metrics = infra.metrics
    app.state.worker_runtime = worker_runtime
    app.state.sse_registry = register_gateway(app, deps)
    return app


def main() -> None:
    """Run Kaly in the configured ``KALY_MODE`` (``gateway``, ``worker``, or ``all``)."""
    settings = KalySettings()
    if settings.mode == "worker":
        asyncio.run(run_worker(settings))
        return

    import uvicorn

    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


__all__ = [
    "WorkerRuntime",
    "create_app",
    "create_worker_runtime",
    "main",
    "run_worker",
]
