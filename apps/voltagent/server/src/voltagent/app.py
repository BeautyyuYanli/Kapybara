"""Application factory, Worker runtime assembly, and process entrypoint for apps/voltagent/server.

Supports all three deployment topologies defined in Design 01 §1 & Design 05 §1–3:
- ``VOLTAGENT_MODE=gateway``: Stateless HTTP ``/v3/*`` + ``WS /v3/stream`` gateway
  forwarding Machine operations over Redis RPC (``RedisMachineCommandDispatcher``).
- ``VOLTAGENT_MODE=worker``: Portless background runtime (``run_worker``) owning
  ``WorkerPool``, ``LeaderMaintenanceRunner``, and ``MachineRpcWorker`` with zero
  inbound TCP ports (``uvicorn`` is never imported in Worker mode).
- ``VOLTAGENT_MODE=all``: Single-process composition running Gateway routes and an
  in-process ``WorkerRuntime`` sharing ``LocalMachineCommandDispatcher`` directly
  without an idle Redis Machine RPC ``BLPOP`` loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import shlex
import signal
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI

from .config import VoltAgentSettings
from .egress.gate import EgressGate
from .egress.router import MessageRouter
from .gateway.deps import GatewayDependencies
from .gateway.machine_dispatch import (
    MachineCommandDispatcher,
    RedisMachineCommandDispatcher,
)
from .gateway.router import register_gateway
from .loop.oar_driver import OarTurnDriver
from .loop.pending_actions import PendingActionGate
from .loop.runner import ThreadLoopRunner
from .loop.tools import VoltAgentRuntimeToolExecutor
from .machine.keepalive import KeepAwakeManager
from .machine.registry import MachineBackendRegistry, create_default_registry
from .machine.snapshots import PortableSnapshotBackend
from .spi.loader import load_integration
from .spi.plumbing import AdmissionGuard, VoltAgentMetrics
from .spi.protocols import ArtifactStore, IntegrationAdapter
from .spi.standalone import LocalFsArtifactStore
from .storage.db import Database
from .storage.redis import RedisClient
from .worker.machine_rpc import LocalMachineCommandDispatcher, MachineRpcWorker
from .worker.maintenance import LeaderMaintenanceRunner
from .worker.pool import WorkerPool

logger = logging.getLogger(__name__)


async def _close_maybe_async(target: Any, *method_names: str) -> None:
    """Invoke the first present cleanup method on ``target``, awaiting if async."""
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
    """Unwrap a composed adapter's underlying ``LocalFsArtifactStore`` when exposed.

    Keeps ``_RuntimeInfra.integration.artifact_store`` and ``app.state.integration``
    intact for lifecycle cleanup and inspection, while giving runtime components that
    check ``isinstance(store, LocalFsArtifactStore)`` direct access to the local-FS
    implementation.
    """
    local_fs = getattr(store, "local_fs_store", None)
    if isinstance(local_fs, LocalFsArtifactStore):
        return local_fs
    return store


@dataclass
class _RuntimeInfra:
    """Shared process-level infrastructure owned by Gateway, Worker, or All-in-One."""

    settings: VoltAgentSettings
    database: Database
    redis: RedisClient
    integration: IntegrationAdapter
    metrics: VoltAgentMetrics
    owns_database: bool = True
    owns_redis: bool = True
    owns_integration: bool = True
    _closed: bool = False

    async def aclose(self) -> None:
        """Idempotently close all owned SPI clients, Redis, and Database pools."""
        if self._closed:
            return
        self._closed = True

        if self.owns_integration:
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
    settings: VoltAgentSettings,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: VoltAgentMetrics | None = None,
) -> _RuntimeInfra:
    """Construct ``_RuntimeInfra`` sharing a single ``VoltAgentMetrics`` registry."""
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
            existing_metrics
            if isinstance(existing_metrics, VoltAgentMetrics)
            else VoltAgentMetrics()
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


@dataclass
class WorkerRuntime:
    """Owns Worker-side execution, maintenance, and machine components.

    Infrastructure ownership contract:
    - When assembled by ``run_worker()`` or ``create_app()`` (passing shared
      ``infra=...``), ``_owned_infra`` is ``None`` and ``Database`` / ``RedisClient``
      / ``IntegrationAdapter`` remain owned by the caller's ``_RuntimeInfra``.
    - When assembled standalone via ``create_worker_runtime(infra=None)``,
      ``_owned_infra`` retains the internally created ``_RuntimeInfra`` and
      ``stop()`` closes any non-injected pools/clients automatically.
    """

    settings: VoltAgentSettings
    registry: MachineBackendRegistry
    keep_awake_manager: KeepAwakeManager
    snapshot_backend: PortableSnapshotBackend
    message_router: MessageRouter
    egress_gate: EgressGate
    pending_action_gate: PendingActionGate
    admission_guard: AdmissionGuard
    machine_dispatcher: LocalMachineCommandDispatcher
    tool_executor: VoltAgentRuntimeToolExecutor
    oar_driver: OarTurnDriver
    runner: ThreadLoopRunner
    pool: WorkerPool
    maintenance: LeaderMaintenanceRunner
    machine_rpc_worker: MachineRpcWorker | None = None
    _owned_infra: _RuntimeInfra | None = None
    _started: bool = False
    _stopped: bool = False

    @property
    def is_stopped(self) -> bool:
        """Return ``True`` after ``stop()`` has been invoked."""
        return self._stopped

    async def start(self) -> None:
        """Start background Worker claim, maintenance, and optional Machine RPC loops."""
        if self._started:
            return
        self._started = True
        self._stopped = False
        if self.machine_rpc_worker is not None:
            self.machine_rpc_worker.start()
        self.maintenance.start()
        self.pool.start()

    async def stop(self) -> None:
        """Gracefully drain active turns and close all Worker-owned resources."""
        if self._stopped:
            return
        self._stopped = True

        # 1. Drain active turns first so checkpoint/lease release still has working tools/backends.
        try:
            await self.pool.drain()
        except Exception:
            logger.warning("WorkerPool drain raised during shutdown", exc_info=True)

        # 2. Stop background RPC and leader maintenance loops.
        if self.machine_rpc_worker is not None:
            try:
                await self.machine_rpc_worker.stop()
            except Exception:
                logger.warning("MachineRpcWorker stop raised during shutdown", exc_info=True)

        try:
            await self.maintenance.stop()
        except Exception:
            logger.warning("LeaderMaintenanceRunner stop raised during shutdown", exc_info=True)

        # 3. Close Worker-owned HTTP proxy pools, keep-awake tasks, and Machine backends.
        for label, closer in (
            ("OarTurnDriver", self.oar_driver.aclose),
            ("VoltAgentRuntimeToolExecutor", self.tool_executor.aclose),
            ("PortableSnapshotBackend", self.snapshot_backend.aclose),
            ("KeepAwakeManager", self.keep_awake_manager.aclose),
            ("MachineBackendRegistry", self.registry.aclose),
        ):
            try:
                await closer()
            except Exception:
                logger.warning("%s aclose raised during shutdown", label, exc_info=True)

        # 4. Close internally created _RuntimeInfra when constructed standalone (infra=None).
        if self._owned_infra is not None:
            await self._owned_infra.aclose()


def create_worker_runtime(
    settings: VoltAgentSettings | None = None,
    *,
    infra: _RuntimeInfra | None = None,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: VoltAgentMetrics | None = None,
    registry: MachineBackendRegistry | None = None,
    enable_machine_rpc: bool = True,
) -> WorkerRuntime:
    """Assemble a ``WorkerRuntime`` against a caller-supplied or newly created ``_RuntimeInfra``.

    Ownership semantics:
    - If ``infra`` is provided, the caller owns ``infra.aclose()``.
    - If ``infra is None``, this factory constructs an internal ``_RuntimeInfra``
      (closing ONLY resources it allocated, never caller-injected ``database``,
      ``redis``, or ``integration``) and binds it to ``WorkerRuntime._owned_infra``
      so ``await runtime.stop()`` cleans it up without leaks.
    """
    resolved = settings or (infra.settings if infra is not None else VoltAgentSettings())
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

    resolved_registry = (
        registry
        if registry is not None
        else create_default_registry(
            local_root=resolved.machine_local_root,
            oar_sessions_root=resolved.machine_oar_sessions_root,
            transportd_binary=resolved.transportd_binary,
            transportd_args=tuple(shlex.split(resolved.transportd_args)),
        )
    )
    keep_awake_manager = KeepAwakeManager(
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )
    effective_artifact_store = _resolve_effective_artifact_store(
        resolved_infra.integration.artifact_store
    )
    snapshot_backend = PortableSnapshotBackend(effective_artifact_store)

    message_router = MessageRouter(resolved_infra.redis)
    egress_gate = EgressGate(router=message_router, redis=resolved_infra.redis)
    pending_action_gate = PendingActionGate(
        database=resolved_infra.database,
        router=message_router,
    )
    admission_guard = AdmissionGuard(resolved_infra.integration.admission)

    machine_dispatcher = LocalMachineCommandDispatcher(
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        artifact_store=effective_artifact_store,
        database=resolved_infra.database,
    )
    tool_executor = VoltAgentRuntimeToolExecutor(
        database=resolved_infra.database,
        egress_gate=egress_gate,
        pending_action_gate=pending_action_gate,
        machine_dispatcher=machine_dispatcher,
        artifact_store=effective_artifact_store,
        telemetry=resolved_infra.integration.telemetry,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )
    oar_driver = OarTurnDriver(
        database=resolved_infra.database,
        registry=resolved_registry,
        tool_executor=tool_executor,
        artifact_store=effective_artifact_store,
        redis=resolved_infra.redis,
        telemetry=resolved_infra.integration.telemetry,
        host_asgi_app=resolved_infra.integration.host_asgi_app,
    )
    runner = ThreadLoopRunner(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        admission_guard=admission_guard,
        model_gateway=resolved_infra.integration.model_gateway,
        egress_gate=egress_gate,
        tool_executor=tool_executor,
        pending_action_gate=pending_action_gate,
        telemetry=resolved_infra.integration.telemetry,
        actor_callbacks=resolved_infra.integration.actor_callbacks,
        oar_driver=oar_driver,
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
    maintenance = LeaderMaintenanceRunner(
        database=resolved_infra.database,
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        redis=resolved_infra.redis,
        artifact_store=effective_artifact_store,
        metrics=resolved_infra.metrics,
        requeue_reaped_threads=resolved.worker_requeue_reaped_threads,
        idle_stop_ttl_seconds=resolved.machine_idle_stop_ttl_seconds,
    )
    machine_rpc_worker = (
        MachineRpcWorker(
            redis=resolved_infra.redis,
            dispatcher=machine_dispatcher,
            max_concurrency=resolved.worker_concurrency,
        )
        if enable_machine_rpc
        else None
    )

    return WorkerRuntime(
        settings=resolved,
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        message_router=message_router,
        egress_gate=egress_gate,
        pending_action_gate=pending_action_gate,
        admission_guard=admission_guard,
        machine_dispatcher=machine_dispatcher,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
        runner=runner,
        pool=pool,
        maintenance=maintenance,
        machine_rpc_worker=machine_rpc_worker,
        _owned_infra=owned_infra,
    )


async def run_worker(
    settings: VoltAgentSettings | None = None,
    *,
    stop_event: asyncio.Event | None = None,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    registry: MachineBackendRegistry | None = None,
    install_signal_handlers: bool = True,
) -> None:
    """Run the portless VoltAgent Worker process until ``stop_event`` or ``SIGTERM``/``SIGINT``.

    Binds zero inbound TCP ports and never imports ``uvicorn``.

    Parameters & ownership:
    - ``stop_event``: external shutdown trigger (useful for embedding/tests).
    - ``install_signal_handlers``: when ``True`` (default), binds ``SIGTERM`` and
      ``SIGINT`` on the running event loop to set ``stop_event`` and removes those
      handlers in ``finally``.
    - Caller-injected ``database``, ``redis``, and ``integration`` are NOT closed
      on exit; internally constructed infrastructure and ``WorkerRuntime`` resources
      are closed in ``finally``.
    """
    resolved = settings or VoltAgentSettings()
    infra = _create_runtime_infra(
        resolved,
        database=database,
        redis=redis,
        integration=integration,
    )
    runtime = create_worker_runtime(
        resolved,
        infra=infra,
        registry=registry,
        enable_machine_rpc=True,
    )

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
    settings: VoltAgentSettings | None = None,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    registry: MachineBackendRegistry | None = None,
) -> FastAPI:
    """Create the VoltAgent FastAPI application (API v3) for ``gateway`` or ``all`` mode.

    Rejects ``mode == "worker"`` with ``ValueError`` so Worker processes never
    bind inbound HTTP ports accidentally.

    Populated ``app.state`` attributes:
    - ``app.state.settings``: resolved ``VoltAgentSettings``.
    - ``app.state.integration``: active ``IntegrationAdapter``.
    - ``app.state.metrics``: shared ``VoltAgentMetrics``.
    - ``app.state.worker_runtime``: in-process ``WorkerRuntime`` in ``mode="all"``,
      or ``None`` in ``mode="gateway"``.
    - ``app.state.stream_registry``: WebSocket stream registry closed gracefully
      during FastAPI lifespan shutdown.

    Ownership: caller-injected ``database``, ``redis``, and ``integration`` are NOT
    closed on lifespan exit; internally created resources are closed automatically.
    """
    resolved = settings or VoltAgentSettings()
    if resolved.mode == "worker":
        raise ValueError(
            "create_app() does not support VOLTAGENT_MODE='worker'; "
            "run the portless Worker with run_worker() instead."
        )

    infra = _create_runtime_infra(
        resolved,
        database=database,
        redis=redis,
        integration=integration,
    )

    worker_runtime: WorkerRuntime | None = None
    machine_dispatcher: MachineCommandDispatcher
    message_router: MessageRouter

    if resolved.mode == "all":
        worker_runtime = create_worker_runtime(
            resolved,
            infra=infra,
            registry=registry,
            enable_machine_rpc=False,
        )
        machine_dispatcher = worker_runtime.machine_dispatcher
        message_router = worker_runtime.message_router
    else:
        machine_dispatcher = RedisMachineCommandDispatcher(infra.redis)
        message_router = MessageRouter(infra.redis)

    api_token = (
        resolved.api_token.get_secret_value() if resolved.api_token is not None else None
    )
    effective_artifact_store = _resolve_effective_artifact_store(infra.integration.artifact_store)
    deps = GatewayDependencies(
        infra.database,
        infra.redis,
        message_router=message_router,
        machine_dispatcher=machine_dispatcher,
        artifact_store=effective_artifact_store,
        metrics=infra.metrics,
        api_token=api_token,
        mode=resolved.mode,
        integration=resolved.integration,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncGenerator[None]:
        if worker_runtime is not None:
            await worker_runtime.start()
        try:
            yield
        finally:
            stream_reg = getattr(app_instance.state, "stream_registry", None)
            if stream_reg is not None:
                try:
                    await stream_reg.close_all_going_away()
                except Exception:
                    logger.warning("WS stream shutdown raised", exc_info=True)
            if worker_runtime is not None:
                await worker_runtime.stop()
            await infra.aclose()

    app = FastAPI(title="VoltAgent Runtime (API v3)", version="3.0.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.integration = infra.integration
    app.state.metrics = infra.metrics
    app.state.worker_runtime = worker_runtime
    app.state.stream_registry = register_gateway(app, deps)
    return app


def main() -> None:
    """Run VoltAgent in the configured ``VOLTAGENT_MODE`` (``gateway``, ``worker``, or ``all``)."""
    settings = VoltAgentSettings()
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
