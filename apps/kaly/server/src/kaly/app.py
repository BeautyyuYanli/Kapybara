"""Application factory, Worker runtime assembly, and process entrypoint for apps/kaly/server.

Supports all three deployment topologies defined in Design 01 §1 & Design 05 §1–5:
- ``KALY_MODE=gateway``: Stateless HTTP Control Plane (``/v3/*``), Member Plane
  (``/v3/member/*``), multiplexed ``WS /v3/stream``, and full-duplex
  ``WS /v3/member/stream`` gateway forwarding Machine operations over Redis RPC
  (``RedisMachineCommandDispatcher``); never starts ``MemberCallbackWorker``.
- ``KALY_MODE=worker``: Portless background runtime (``run_worker``) owning
  ``WorkerPool``, ``LeaderMaintenanceRunner``, ``MachineRpcWorker``, and
  ``MemberCallbackWorker`` with zero inbound TCP ports (``uvicorn`` is never
  imported in Worker mode).
- ``KALY_MODE=all``: Single-process composition running Gateway routes and an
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
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI

from .channel_switchboard import build_switchboard_channel_stack
from .config import KalySettings
from .egress.router import MessageRouter
from .gateway.deps import GatewayDependencies
from .gateway.machine_dispatch import (
    MachineCommandDispatcher,
    RedisMachineCommandDispatcher,
)
from .gateway.router import register_gateway
from .loop.oar_driver import OarTurnDriver
from .loop.runner import ThreadLoopRunner
from .loop.tools import KalyRuntimeToolExecutor
from .loop.wake_hook import ThreadWakeHook
from .machine.keepalive import KeepAwakeManager
from .machine.registry import MachineBackendRegistry, create_default_registry
from .machine.snapshots import PortableSnapshotBackend
from .member.service import ChannelMemberService
from .spi.loader import load_integration
from .spi.plumbing import AdmissionGuard, KalyMetrics
from .spi.protocols import ArtifactStore, IntegrationAdapter
from .spi.standalone import LocalFsArtifactStore
from .storage import repositories
from .storage.db import Database
from .storage.redis import MACHINE_REVOCATIONS_CHANNEL, RedisClient
from .switchboard.egress import SwitchboardEgressGate
from .switchboard.service import SwitchboardService
from .worker.machine_rpc import (
    LocalMachineCommandDispatcher,
    MachineRpcWorker,
    apply_machine_revocation_event,
)
from .worker.maintenance import LeaderMaintenanceRunner
from .worker.member_callbacks import MemberCallbackWorker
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
    settings: KalySettings,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: KalyMetrics | None = None,
) -> _RuntimeInfra:
    """Construct ``_RuntimeInfra`` sharing a single ``KalyMetrics`` registry."""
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
            if isinstance(existing_metrics, KalyMetrics)
            else KalyMetrics()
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

    settings: KalySettings
    registry: MachineBackendRegistry
    keep_awake_manager: KeepAwakeManager
    snapshot_backend: PortableSnapshotBackend
    switchboard: SwitchboardService
    message_router: MessageRouter
    member_service: ChannelMemberService
    egress_gate: SwitchboardEgressGate
    admission_guard: AdmissionGuard
    machine_dispatcher: LocalMachineCommandDispatcher
    tool_executor: KalyRuntimeToolExecutor
    oar_driver: OarTurnDriver
    runner: ThreadLoopRunner
    pool: WorkerPool
    maintenance: LeaderMaintenanceRunner
    member_callback_worker: MemberCallbackWorker
    machine_rpc_worker: MachineRpcWorker | None = None
    _redis: RedisClient | None = None
    _owned_infra: _RuntimeInfra | None = None
    _started: bool = False
    _stopped: bool = False
    _revocation_stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    _revocation_task: asyncio.Task[None] | None = None

    @property
    def is_stopped(self) -> bool:
        """Return ``True`` after ``stop()`` has been invoked."""
        return self._stopped

    async def start(self) -> None:
        """Start background Worker claim, callback, maintenance, revocation, and RPC loops."""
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
        if self.machine_rpc_worker is not None:
            self.machine_rpc_worker.start()
        self.member_callback_worker.start()
        self.maintenance.start()
        self.pool.start()

    async def _run_revocation_listener(self) -> None:
        assert self._redis is not None
        while not self._revocation_stop_event.is_set():
            try:
                async for _, payload in self._redis.subscribe_json(MACHINE_REVOCATIONS_CHANNEL):
                    await apply_machine_revocation_event(
                        registry=self.registry,
                        keep_awake_manager=self.keep_awake_manager,
                        payload=payload,
                    )
                    if self._revocation_stop_event.is_set():
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "Worker revocation listener reconnecting after transient error",
                    exc_info=True,
                )
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        """Gracefully drain active turns and close all Worker-owned resources."""
        if self._stopped:
            return
        self._stopped = True
        self._revocation_stop_event.set()

        # 1. Drain active turns first so checkpoint/lease release still has working tools/backends.
        try:
            await self.pool.drain()
        except Exception:
            logger.warning("WorkerPool drain raised during shutdown", exc_info=True)

        # 2. Stop background RPC, MemberCallbackWorker, revocation listener, and maintenance loops.
        if self._revocation_task is not None and not self._revocation_task.done():
            self._revocation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._revocation_task
        self._revocation_task = None

        if self.machine_rpc_worker is not None:
            try:
                await self.machine_rpc_worker.stop()
            except Exception:
                logger.warning("MachineRpcWorker stop raised during shutdown", exc_info=True)

        try:
            await self.member_callback_worker.stop()
        except Exception:
            logger.warning("MemberCallbackWorker stop raised during shutdown", exc_info=True)

        try:
            await self.maintenance.stop()
        except Exception:
            logger.warning("LeaderMaintenanceRunner stop raised during shutdown", exc_info=True)

        # 3. Close Worker-owned HTTP proxy pools, keep-awake tasks, and Machine backends.
        for label, closer in (
            ("OarTurnDriver", self.oar_driver.aclose),
            ("KalyRuntimeToolExecutor", self.tool_executor.aclose),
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
    settings: KalySettings | None = None,
    *,
    infra: _RuntimeInfra | None = None,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    metrics: KalyMetrics | None = None,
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
    snapshot_backend = PortableSnapshotBackend(effective_artifact_store)
    resolved_registry = (
        registry
        if registry is not None
        else create_default_registry(
            snapshot_backend=snapshot_backend,
            artifact_store=effective_artifact_store,
            local_root=resolved.machine_local_root,
            oar_sessions_root=resolved.machine_oar_sessions_root,
            daemon_binary=resolved.machine_daemon_binary,
            daemon_args=tuple(shlex.split(resolved.machine_daemon_args)),
        )
    )
    if resolved_registry.opensol_runtime is not None:

        async def _touch_machine_on_lease_heartbeat(machine_id: str) -> None:
            async with resolved_infra.database.session() as session:
                machine = await repositories.get_machine(session, machine_id)
                if machine is None or machine.status != "active":
                    return
                now = datetime.now(UTC)
                machine.last_used_at = now
                machine.updated_at = now
                await session.commit()

        resolved_registry.opensol_runtime.set_lease_heartbeat_callback(
            _touch_machine_on_lease_heartbeat
        )

    keep_awake_manager = KeepAwakeManager(
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )

    stack = build_switchboard_channel_stack(
        redis=resolved_infra.redis,
        wake_hook=ThreadWakeHook(),
        max_wake_hops=resolved.max_wake_hops,
        auto_wake_idle_reset_seconds=resolved.auto_wake_idle_reset_seconds,
        callback_allowed_hosts=resolved.member_callback_allowed_hosts,
        actor_callbacks=resolved_infra.integration.actor_callbacks,
    )
    switchboard = stack.switchboard
    message_router = stack.router
    member_service = stack.member_service
    egress_gate = stack.egress_gate
    admission_guard = AdmissionGuard(resolved_infra.integration.admission)

    machine_dispatcher = LocalMachineCommandDispatcher(
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        artifact_store=effective_artifact_store,
        database=resolved_infra.database,
    )
    tool_executor = KalyRuntimeToolExecutor(
        database=resolved_infra.database,
        switchboard=switchboard,
        egress_gate=egress_gate,
        machine_dispatcher=machine_dispatcher,
        artifact_store=effective_artifact_store,
        telemetry=resolved_infra.integration.telemetry,
        redis=resolved_infra.redis,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
    )
    oar_driver = OarTurnDriver(
        database=resolved_infra.database,
        switchboard=switchboard,
        registry=resolved_registry,
        tool_executor=tool_executor,
        artifact_store=effective_artifact_store,
        redis=resolved_infra.redis,
        telemetry=resolved_infra.integration.telemetry,
        host_asgi_app=resolved_infra.integration.host_asgi_app,
        trajectory_inline_max_bytes=resolved.trajectory_inline_max_bytes,
    )
    runner = ThreadLoopRunner(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        switchboard=switchboard,
        admission_guard=admission_guard,
        model_gateway=resolved_infra.integration.model_gateway,
        egress_gate=egress_gate,
        tool_executor=tool_executor,
        artifact_store=effective_artifact_store,
        telemetry=resolved_infra.integration.telemetry,
        actor_callbacks=resolved_infra.integration.actor_callbacks,
        oar_driver=oar_driver,
        machine_registry=resolved_registry,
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
    member_callback_worker = MemberCallbackWorker(
        database=resolved_infra.database,
        redis=resolved_infra.redis,
        webhook_secret=resolved.member_webhook_secret,
        worker_id=f"{resolved.worker_id}-cbk" if resolved.worker_id else None,
        concurrency=resolved.worker_concurrency,
        lease_ttl_seconds=resolved.lease_ttl_seconds,
        poll_interval_seconds=resolved.worker_poll_interval_seconds,
    )
    machine_rpc_worker = (
        MachineRpcWorker(
            redis=resolved_infra.redis,
            dispatcher=machine_dispatcher,
            registry=resolved_registry,
            keep_awake_manager=keep_awake_manager,
            max_concurrency=resolved.worker_concurrency,
            enable_revocation_listener=False,
        )
        if enable_machine_rpc
        else None
    )

    return WorkerRuntime(
        settings=resolved,
        registry=resolved_registry,
        keep_awake_manager=keep_awake_manager,
        snapshot_backend=snapshot_backend,
        switchboard=switchboard,
        message_router=message_router,
        member_service=member_service,
        egress_gate=egress_gate,
        admission_guard=admission_guard,
        machine_dispatcher=machine_dispatcher,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
        runner=runner,
        pool=pool,
        maintenance=maintenance,
        member_callback_worker=member_callback_worker,
        machine_rpc_worker=machine_rpc_worker,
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
    """Run the portless Kaly Worker process until ``stop_event`` or ``SIGTERM``/``SIGINT``.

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
    resolved = settings or KalySettings()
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
    settings: KalySettings | None = None,
    *,
    database: Database | None = None,
    redis: RedisClient | None = None,
    integration: IntegrationAdapter | None = None,
    registry: MachineBackendRegistry | None = None,
) -> FastAPI:
    """Create the Kaly FastAPI application (API v3) for ``gateway`` or ``all`` mode.

    Rejects ``mode == "worker"`` with ``ValueError`` so Worker processes never
    bind inbound HTTP ports accidentally.

    Populated ``app.state`` attributes:
    - ``app.state.settings``: resolved ``KalySettings``.
    - ``app.state.integration``: active ``IntegrationAdapter``.
    - ``app.state.metrics``: shared ``KalyMetrics``.
    - ``app.state.worker_runtime``: in-process ``WorkerRuntime`` in ``mode="all"``,
      or ``None`` in ``mode="gateway"``.
    - ``app.state.stream_registry``: WebSocket stream registry closed gracefully
      during FastAPI lifespan shutdown.

    Ownership: caller-injected ``database``, ``redis``, and ``integration`` are NOT
    closed on lifespan exit; internally created resources are closed automatically.
    """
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

    worker_runtime: WorkerRuntime | None = None
    machine_dispatcher: MachineCommandDispatcher
    switchboard: SwitchboardService
    message_router: MessageRouter
    member_service: ChannelMemberService

    if resolved.mode == "all":
        worker_runtime = create_worker_runtime(
            resolved,
            infra=infra,
            registry=registry,
            enable_machine_rpc=False,
        )
        machine_dispatcher = worker_runtime.machine_dispatcher
        switchboard = worker_runtime.switchboard
        message_router = worker_runtime.message_router
        member_service = worker_runtime.member_service
    else:
        machine_dispatcher = RedisMachineCommandDispatcher(infra.redis)
        stack = build_switchboard_channel_stack(
            redis=infra.redis,
            wake_hook=ThreadWakeHook(),
            max_wake_hops=resolved.max_wake_hops,
            auto_wake_idle_reset_seconds=resolved.auto_wake_idle_reset_seconds,
            callback_allowed_hosts=resolved.member_callback_allowed_hosts,
        )
        switchboard = stack.switchboard
        message_router = stack.router
        member_service = stack.member_service

    api_token = (
        resolved.api_token.get_secret_value() if resolved.api_token is not None else None
    )
    member_signing_secret = resolved.member_signing_secret
    effective_artifact_store = _resolve_effective_artifact_store(infra.integration.artifact_store)
    async def _on_revocation(payload: Mapping[str, Any]) -> None:
        if worker_runtime is not None:
            await apply_machine_revocation_event(
                registry=worker_runtime.registry,
                keep_awake_manager=worker_runtime.keep_awake_manager,
                payload=payload,
            )

    deps = GatewayDependencies(
        infra.database,
        infra.redis,
        switchboard=switchboard,
        message_router=message_router,
        member_service=member_service,
        machine_dispatcher=machine_dispatcher,
        artifact_store=effective_artifact_store,
        metrics=infra.metrics,
        api_token=api_token,
        member_signing_secret=member_signing_secret,
        member_token_max_ttl_seconds=resolved.member_token_max_ttl_seconds,
        member_callback_allowed_hosts=resolved.member_callback_allowed_hosts,
        member_ws_writable_cache_ttl_seconds=resolved.member_ws_writable_cache_ttl_seconds,
        mode=resolved.mode,
        integration=resolved.integration,
        max_keep_awake_seconds=resolved.max_keep_awake_seconds,
        on_revocation=_on_revocation if worker_runtime is not None else None,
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

    app = FastAPI(title="Kaly Runtime (API v3)", version="3.0.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.integration = infra.integration
    app.state.metrics = infra.metrics
    app.state.worker_runtime = worker_runtime
    app.state.stream_registry = register_gateway(app, deps)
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
