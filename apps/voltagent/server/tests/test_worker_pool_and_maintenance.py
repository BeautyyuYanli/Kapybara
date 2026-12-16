"""Integration tests for ``WorkerPool`` and ``LeaderMaintenanceRunner``.

Covers Required Test Coverage #6:
- Multi-replica ``WorkerPool`` ``SKIP LOCKED`` concurrent claiming with zero overlap.
- Redis ``WAKE_CHANNEL`` push wake-up (independent of fallback polling) and unhandled
  exception lease release safety.
- Lease heartbeat renewal and immediate turn cancellation on ``FencingError``.
- Graceful ``drain()`` (``SIGTERM`` path) transitioning slow active turns to
  ``interrupted(worker_draining)`` followed by immediate second-replica takeover.
- Atomic ``worker_health_file`` heartbeat writing on claim-loop ticks.
- Leader-elected ``LeaderMaintenanceRunner`` via PostgreSQL Advisory Lock
  (mutual exclusion, failover, and live ``pg_locks`` drop-recovery probe).
- Lease Reaper, Stage 2 ``next_gc_at`` backoff deferral, Stage 3 ``resource_group``
  and ``namespace`` Tombstone GC (retaining tombstones on machine destroy or artifact
  purge failure), Generalized Worker Idle Stopper (watermark dedup, non-ephemeral /
  ``native_idle_ttl=True`` exclusion, ``MachineLostError`` counter), and Prometheus
  sample assertions across all 4 metrics.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlmodel import col

from voltagent.egress.gate import EgressGate
from voltagent.egress.router import ActorRef, DeliverInput, MessageContent, MessageRouter
from voltagent.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from voltagent.loop.pending_actions import PendingActionGate
from voltagent.loop.runner import ThreadLoopRunner
from voltagent.loop.tools import VoltAgentRuntimeToolExecutor
from voltagent.machine.backend import (
    ControlEndpoint,
    ExecResult,
    MachineBackendCapabilities,
    MachineCreateSpec,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
    MachineUnavailableError,
    TransportDialMode,
)
from voltagent.machine.keepalive import KeepAwakeManager
from voltagent.machine.registry import MachineBackendRegistry
from voltagent.spi.plumbing import AdmissionGuard, VoltAgentMetrics
from voltagent.spi.protocols import AdmissionRequest, AdmissionResult, ModelStreamChunk
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.models import Thread
from voltagent.storage.redis import WAKE_CHANNEL, RedisClient
from voltagent.worker.maintenance import LeaderMaintenanceRunner
from voltagent.worker.pool import WorkerPool

# ---------------------------------------------------------------------------
# Helpers & Test Doubles
# ---------------------------------------------------------------------------


def _metric_sample(
    metrics: VoltAgentMetrics, name: str, labels: dict[str, str] | None = None
) -> float:
    val = metrics.registry.get_sample_value(name, labels=labels or {})
    assert val is not None, f"Metric sample {name}({labels}) not found"
    return float(val)


async def _wait_for_pubsub_subscriber(
    redis: RedisClient, channel: str, *, max_wait_seconds: float = 5.0
) -> None:
    deadline = asyncio.get_running_loop().time() + max_wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        counts = await redis.raw.pubsub_numsub(channel)
        if counts and counts[0][1] >= 1:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"No Redis pubsub subscriber registered on {channel} within {max_wait_seconds}s")


class FakeEphemeralBackend:
    """Ephemeral ``MachineBackend`` with ``native_idle_ttl=False`` for GC & Idle Stopper tests."""

    backend_type = "fake_docker"

    def __init__(
        self,
        *,
        backend_type: str = "fake_docker",
        sleep_behavior: str = "ephemeral",
        native_idle_ttl: bool = False,
    ) -> None:
        self.backend_type = backend_type
        self._sleep_behavior = sleep_behavior
        self._native_idle_ttl = native_idle_ttl
        self.destroyed: list[str] = []
        self.idle_stopped: list[str] = []
        self.fail_destroy_ids: set[str] = set()
        self.lost_on_idle_stop_ids: set[str] = set()

    def capabilities(self) -> MachineBackendCapabilities:
        return MachineBackendCapabilities(
            backend_type=self.backend_type,
            sleep_behavior=self._sleep_behavior,  # type: ignore[arg-type]
            supported_dial_modes=("none",),
            native_idle_ttl=self._native_idle_ttl,
        )

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type=self.backend_type,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            sandbox_id=f"container-{spec.machine_id}",
        )

    async def exec(
        self,
        handle: MachineHandle,
        command: Sequence[str] | str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes = b"",
        timeout_seconds: float | None = None,
        shell: bool = False,
        max_output_bytes: int = 1_048_576,
    ) -> ExecResult:
        return ExecResult(exit_code=0, stdout=b"", stderr=b"")

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        return MachineInspectResult(
            machine_id=handle.machine_id,
            backend_type=self.backend_type,
            state="running",
        )

    async def get_control_endpoint(
        self, handle: MachineHandle, *, dial_mode: TransportDialMode | None = None
    ) -> ControlEndpoint:
        raise MachineUnavailableError("not supported")

    async def keep_alive(self, handle: MachineHandle, *, ttl_seconds: int | None = None) -> None:
        return None

    async def stop_idle(self, handle: MachineHandle) -> bool:
        if handle.machine_id in self.lost_on_idle_stop_ids:
            raise MachineLostError(f"Container {handle.machine_id} gone")
        self.idle_stopped.append(handle.machine_id)
        return True

    async def destroy(self, handle: MachineHandle) -> None:
        if handle.machine_id in self.fail_destroy_ids:
            raise MachineUnavailableError(f"Transient destroy failure on {handle.machine_id}")
        self.destroyed.append(handle.machine_id)


class RecordingPurgeArtifactStore:
    """Minimal ``ArtifactStore`` recording ``purge_scope`` invocations with fault injection."""

    def __init__(self) -> None:
        self.purged_scopes: list[tuple[str, str]] = []
        self.fail_scopes: set[tuple[str, str]] = set()

    async def issue_upload_url(
        self, *, namespace: str, resource_group_id: str, filename: str, mime: str
    ) -> Mapping[str, str]:
        raise NotImplementedError

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        raise NotImplementedError

    async def purge_scope(self, *, scope_type: str, scope_id: str) -> None:
        if (scope_type, scope_id) in self.fail_scopes:
            raise RuntimeError(f"Simulated artifact purge failure for {scope_type}:{scope_id}")
        self.purged_scopes.append((scope_type, scope_id))


# ---------------------------------------------------------------------------
# 1. WorkerPool Concurrent SKIP LOCKED Claiming + Health File + Active Lease Gauge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_pool_skip_locked_concurrent_claiming_and_health_file(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_wk")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        thread_ids: list[str] = []
        for _ in range(6):
            th = await repositories.create_thread(
                session, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
            )
            th.has_pending_work = True
            thread_ids.append(th.thread_id)
        await session.commit()

    seen: list[tuple[str, str, int]] = []
    max_active_gauge = 0.0
    all_done = asyncio.Event()
    metrics_a = VoltAgentMetrics()

    def make_runner(replica: str) -> Any:
        class _Runner:
            async def run_turn(
                self,
                thread_id: str,
                fencing_token: int,
                *,
                drain_event: asyncio.Event | None = None,
            ) -> None:
                nonlocal max_active_gauge
                _ = drain_event
                if replica == "replica-a":
                    cur = _metric_sample(metrics_a, "voltagent_worker_active_leases")
                    max_active_gauge = max(max_active_gauge, cur)
                await asyncio.sleep(0.03)
                seen.append((replica, thread_id, fencing_token))
                async with pg_database.session() as s:
                    await repositories.release_lease(
                        s,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        status="idle",
                        has_pending_work=False,
                    )
                    await s.commit()
                if len(seen) >= len(thread_ids):
                    all_done.set()

        return _Runner()

    health_file = tmp_path / "worker.health"
    pool_a = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=make_runner("replica-a"),
        worker_id="wk-a",
        concurrency=3,
        lease_ttl_seconds=10,
        poll_interval_seconds=0.05,
        drain_grace_seconds=2.0,
        health_file=health_file,
        metrics=metrics_a,
    )
    pool_b = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=make_runner("replica-b"),
        worker_id="wk-b",
        concurrency=3,
        lease_ttl_seconds=10,
        poll_interval_seconds=0.05,
        drain_grace_seconds=2.0,
    )

    pool_a.start()
    pool_b.start()
    try:
        await asyncio.wait_for(all_done.wait(), timeout=5.0)
    finally:
        await asyncio.gather(pool_a.drain(), pool_b.drain())

    claimed_tids = [tid for _, tid, _ in seen]
    assert sorted(claimed_tids) == sorted(thread_ids)
    assert len(set(claimed_tids)) == len(thread_ids)
    assert max_active_gauge >= 1.0
    assert _metric_sample(metrics_a, "voltagent_worker_active_leases") == 0.0

    assert health_file.is_file()
    ts_text = health_file.read_text(encoding="ascii").strip()
    parsed_ts = datetime.fromisoformat(ts_text)
    assert parsed_ts.tzinfo is not None


# ---------------------------------------------------------------------------
# 2. Redis WAKE_CHANNEL Push Wakeup & Unhandled Exception Lease Release
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_pool_wake_channel_push_wakeup_and_unhandled_exception_release(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_push")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        th_push = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
        )
        th_crash = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
        )
        await session.commit()

    push_done = asyncio.Event()
    crash_raised = asyncio.Event()

    class _PushAndCrashRunner:
        async def run_turn(
            self,
            thread_id: str,
            fencing_token: int,
            *,
            drain_event: asyncio.Event | None = None,
        ) -> None:
            _ = drain_event
            if thread_id == th_crash.thread_id:
                crash_raised.set()
                raise RuntimeError("Simulated unhandled runner crash")
            async with pg_database.session() as s:
                await repositories.release_lease(
                    s,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    status="idle",
                    has_pending_work=False,
                )
                await s.commit()
            push_done.set()

    # Very long poll_interval (60s) proves claim happens strictly via Redis WAKE_CHANNEL push.
    pool = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=_PushAndCrashRunner(),
        worker_id="wk-push",
        concurrency=2,
        lease_ttl_seconds=30,
        poll_interval_seconds=60.0,
        drain_grace_seconds=1.0,
    )
    pool.start()
    try:
        await _wait_for_pubsub_subscriber(redis_client, WAKE_CHANNEL)
        # Allow the initial startup claim_once to complete before marking pending.
        await asyncio.sleep(0.05)

        async with pg_database.session() as session:
            t1 = await repositories.get_thread(session, th_push.thread_id)
            t2 = await repositories.get_thread(session, th_crash.thread_id)
            assert t1 is not None and t2 is not None
            t1.has_pending_work = True
            t2.has_pending_work = True
            await session.commit()

        await redis_client.publish_wake(th_push.thread_id)
        await asyncio.wait_for(push_done.wait(), timeout=3.0)
        await asyncio.wait_for(crash_raised.wait(), timeout=3.0)
        # Wait briefly for WorkerPool's exception handler to release th_crash's lease.
        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            async with pg_database.session() as session:
                refreshed = await repositories.get_thread(session, th_crash.thread_id)
                if refreshed is not None and refreshed.lease_owner is None:
                    break
            await asyncio.sleep(0.02)
    finally:
        await pool.drain()

    async with pg_database.session() as session:
        t_ok = await repositories.get_thread(session, th_push.thread_id)
        assert t_ok is not None and t_ok.status == "idle"
        t_err = await repositories.get_thread(session, th_crash.thread_id)
        assert t_err is not None
        assert t_err.status == "interrupted"
        assert t_err.lease_owner is None


# ---------------------------------------------------------------------------
# 3. Lease Heartbeat Fencing Loss Immediate Cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_pool_lease_heartbeat_fencing_loss_cancels_turn(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_fence")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        th = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
        )
        th.has_pending_work = True
        await session.commit()

    turn_started = asyncio.Event()
    turn_cancelled = asyncio.Event()

    class _SlowRunner:
        async def run_turn(
            self,
            thread_id: str,
            fencing_token: int,
            *,
            drain_event: asyncio.Event | None = None,
        ) -> None:
            _ = thread_id, fencing_token, drain_event
            turn_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                turn_cancelled.set()
                raise

    pool = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=_SlowRunner(),
        worker_id="wk-fenced",
        concurrency=1,
        lease_ttl_seconds=1,
        poll_interval_seconds=0.05,
        drain_grace_seconds=1.0,
    )
    pool.start()
    try:
        await asyncio.wait_for(turn_started.wait(), timeout=5.0)
        async with pg_database.session() as session:
            await session.execute(
                sa.update(Thread)
                .where(col(Thread.thread_id) == th.thread_id)
                .values(fencing_token=999, lease_owner="wk-other")
            )
            await session.commit()

        await asyncio.wait_for(turn_cancelled.wait(), timeout=5.0)
    finally:
        await pool.drain()


# ---------------------------------------------------------------------------
# 4. Graceful SIGTERM Drain -> interrupted(worker_draining) & Replica Takeover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_pool_graceful_drain_checkpoints_worker_draining_and_takeover(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_drain")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[("user", "user_1", "chat_user")],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="implicit_default_recipient",
        )
        await session.commit()

    stream_entered = asyncio.Event()

    class _SlowStreamGateway:
        def stream(self, **_kwargs: Any) -> Any:
            async def _gen() -> Any:
                stream_entered.set()
                yield ModelStreamChunk(kind="text_delta", text="Working ")
                await asyncio.sleep(30.0)
                yield ModelStreamChunk(kind="done", finish_reason="stop")

            return _gen()

        async def invoke(self, **_kwargs: Any) -> Mapping[str, Any]:
            raise NotImplementedError

    class _FastRecoveryGateway:
        def stream(self, **_kwargs: Any) -> Any:
            async def _gen() -> Any:
                yield ModelStreamChunk(kind="text_delta", text="Takeover completed cleanly!")
                yield ModelStreamChunk(kind="done", finish_reason="stop")

            return _gen()

        async def invoke(self, **_kwargs: Any) -> Mapping[str, Any]:
            raise NotImplementedError

    class _Admit:
        async def admit(self, request: AdmissionRequest) -> AdmissionResult:
            _ = request
            return AdmissionResult(
                config_hash="cfg_drain",
                runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
                ephemeral_credentials={"api_key": "sk-d"},
            )

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    tool_executor = VoltAgentRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        admission_guard=AdmissionGuard(_Admit()),
        model_gateway=_SlowStreamGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
    )

    pool = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=runner,
        worker_id="wk-draining",
        concurrency=1,
        lease_ttl_seconds=30,
        poll_interval_seconds=0.05,
        drain_grace_seconds=0.1,
    )

    async with pg_database.session() as session:
        dlv = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=th.thread_id),
                content=MessageContent(text="Long running turn"),
            ),
        )
        await session.commit()
    await router.publish_notifications(dlv)

    pool.start()
    await asyncio.wait_for(stream_entered.wait(), timeout=5.0)
    await pool.drain()

    async with pg_database.session() as session:
        refreshed = await repositories.get_thread(session, th.thread_id)
        assert refreshed is not None
        assert refreshed.status == "interrupted"
        assert refreshed.lease_owner is None
        assert refreshed.has_pending_work is True

        evs = await repositories.list_thread_events(session, th.thread_id, after_seq=0, limit=50)
        assert any(e.event_type == "worker_draining" for e in evs)

    # Second WorkerPool replica takes over immediately and completes the interrupted turn.
    runner_takeover = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        admission_guard=AdmissionGuard(_Admit()),
        model_gateway=_FastRecoveryGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
    )
    pool_takeover = WorkerPool(
        database=pg_database,
        redis=redis_client,
        runner=runner_takeover,
        worker_id="wk-takeover",
        concurrency=1,
        lease_ttl_seconds=30,
        poll_interval_seconds=0.05,
        drain_grace_seconds=1.0,
    )
    pool_takeover.start()
    try:
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            async with pg_database.session() as session:
                refreshed2 = await repositories.get_thread(session, th.thread_id)
                if refreshed2 is not None and refreshed2.status == "idle":
                    break
            await asyncio.sleep(0.03)
    finally:
        await pool_takeover.drain()
        await tool_executor.aclose()

    async with pg_database.session() as session:
        refreshed_final = await repositories.get_thread(session, th.thread_id)
        assert refreshed_final is not None
        assert refreshed_final.status == "idle"
        msgs = await repositories.list_channel_messages(session, ch.channel_id, after_seq=0)
        assert any(
            m.from_id == th.thread_id and m.body_text == "Takeover completed cleanly!" for m in msgs
        )


# ---------------------------------------------------------------------------
# 5. Leader Advisory Lock Election, Drop Recovery, Reaper, Stage 2/3 GC & Idle Stopper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_leader_election_reaper_stage2_stage3_gc_and_idle_stopper(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    backend = FakeEphemeralBackend(
        backend_type="fake_docker", sleep_behavior="ephemeral", native_idle_ttl=False
    )
    native_ttl_backend = FakeEphemeralBackend(
        backend_type="fake_native_ttl", sleep_behavior="ephemeral", native_idle_ttl=True
    )
    persistent_backend = FakeEphemeralBackend(
        backend_type="fake_persistent", sleep_behavior="never", native_idle_ttl=False
    )
    registry = MachineBackendRegistry()
    registry.register(backend)
    registry.register(native_ttl_backend)
    registry.register(persistent_backend)
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)
    artifact_store = RecordingPurgeArtifactStore()
    metrics = VoltAgentMetrics()

    lock_key = 0x564F4C54_0000_0001
    leader_1 = LeaderMaintenanceRunner(
        database=pg_database,
        registry=registry,
        keep_awake_manager=keep_awake,
        redis=redis_client,
        artifact_store=artifact_store,
        metrics=metrics,
        requeue_reaped_threads=True,
        idle_stop_ttl_seconds=60,
        lock_key=lock_key,
    )
    leader_2 = LeaderMaintenanceRunner(
        database=pg_database,
        registry=registry,
        keep_awake_manager=keep_awake,
        redis=redis_client,
        artifact_store=artifact_store,
        metrics=metrics,
        requeue_reaped_threads=True,
        idle_stop_ttl_seconds=60,
        lock_key=lock_key,
    )

    try:
        # 1. PG Advisory Lock Mutual Exclusion, Live Probe, Drop Recovery, & Failover.
        assert await leader_1.try_acquire_leadership() is True
        assert leader_1.is_leader
        # Re-checking liveness while healthy stays leader without losing lock.
        assert await leader_1.try_acquire_leadership() is True
        assert await leader_2.try_acquire_leadership() is False
        assert not leader_2.is_leader

        # Simulate dropped leader PG session by explicitly unlocking on the same connection
        # behind the runner's back; live pg_locks probe detects loss and re-acquires cleanly.
        assert leader_1._leader_conn is not None
        await leader_1._leader_conn.execute(
            sa.text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_key}
        )
        await leader_1._leader_conn.commit()
        assert await leader_2.try_acquire_leadership() is True
        # Now leader_1 probes, sees lock missing, fails to re-acquire while leader_2 holds it.
        assert await leader_1.try_acquire_leadership() is False
        assert not leader_1.is_leader
        assert leader_2.is_leader

        # 2. Lease Reaper test + pending_work_queue_depth gauge.
        async with pg_database.session() as session:
            rg = await repositories.create_resource_group(session, namespace="ns_m")
            ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
            th_exp = await repositories.create_thread(
                session, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
            )
            th_exp.has_pending_work = True
            await session.commit()

        async with pg_database.session() as session:
            claimed = await repositories.claim_pending_threads(
                session, worker_id="wk-dead", batch_size=1, lease_ttl_seconds=10
            )
            assert len(claimed) == 1
            await session.execute(
                sa.update(Thread)
                .where(col(Thread.thread_id) == th_exp.thread_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=60))
            )
            await session.commit()

        reaped = await leader_2.run_lease_reaper_once()
        assert reaped == [th_exp.thread_id]
        async with pg_database.session() as session:
            refreshed_th = await repositories.get_thread(session, th_exp.thread_id)
            assert refreshed_th is not None
            assert refreshed_th.status == "interrupted"
            assert refreshed_th.has_pending_work is True

        depth = await leader_2.update_queue_depth_metric_once()
        assert depth == 1
        assert _metric_sample(metrics, "voltagent_pending_work_queue_depth") == 1.0

        # 3. Stage 2 Machine GC (true next_gc_at backoff deferral) + Stage 3 RG & namespace GC.
        async with pg_database.session() as session:
            rg_del = await repositories.create_resource_group(session, namespace="ns_del")
            rg_ns_del = await repositories.create_resource_group(session, namespace="ns_tomb_purge")

            h_ret = await backend.create(
                MachineCreateSpec(
                    machine_id="mc_stage2",
                    namespace="ns_m",
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_docker",
                )
            )
            mc_ret = await repositories.create_machine(
                session,
                resource_group_id=rg.resource_group_id,
                backend_type="fake_docker",
                machine_ref=h_ret.to_machine_ref(),
                machine_id=h_ret.machine_id,
            )
            await repositories.retire_machine(session, mc_ret.machine_id)

            h_tomb = await backend.create(
                MachineCreateSpec(
                    machine_id="mc_stage3",
                    namespace="ns_del",
                    resource_group_id=rg_del.resource_group_id,
                    backend_type="fake_docker",
                )
            )
            await repositories.create_machine(
                session,
                resource_group_id=rg_del.resource_group_id,
                backend_type="fake_docker",
                machine_ref=h_tomb.to_machine_ref(),
                machine_id=h_tomb.machine_id,
            )
            await repositories.create_tombstone(
                session,
                scope_type="resource_group",
                scope_id=rg_del.resource_group_id,
            )

            h_ns = await backend.create(
                MachineCreateSpec(
                    machine_id="mc_ns_tomb",
                    namespace="ns_tomb_purge",
                    resource_group_id=rg_ns_del.resource_group_id,
                    backend_type="fake_docker",
                )
            )
            await repositories.create_machine(
                session,
                resource_group_id=rg_ns_del.resource_group_id,
                backend_type="fake_docker",
                machine_ref=h_ns.to_machine_ref(),
                machine_id=h_ns.machine_id,
            )
            await repositories.create_tombstone(
                session,
                scope_type="namespace",
                scope_id="ns_tomb_purge",
            )
            await session.commit()

        # Sweep 1: fail mc_stage2 (backoff), fail mc_stage3 (RG tombstone deferred),
        # fail artifact purge on ns_tomb_purge (namespace tombstone deferred).
        t0 = datetime.now(UTC) + timedelta(seconds=1)
        backend.fail_destroy_ids.update({"mc_stage2", "mc_stage3"})
        artifact_store.fail_scopes.add(("namespace", "ns_tomb_purge"))
        gc1 = await leader_2.run_machine_and_tombstone_gc_once(now=t0)
        assert "mc_stage2" in gc1.failed_machine_ids
        assert "mc_stage3" in gc1.failed_machine_ids
        assert "mc_ns_tomb" in gc1.destroyed_machine_ids
        assert ("resource_group", rg_del.resource_group_id) in gc1.deferred_tombstones
        assert ("namespace", "ns_tomb_purge") in gc1.deferred_tombstones
        assert gc1.purged_tombstones == ()

        async with pg_database.session() as session:
            mc_s2_backoff = await repositories.get_machine(session, "mc_stage2")
            assert mc_s2_backoff is not None
            assert mc_s2_backoff.status == "retired"
            assert mc_s2_backoff.gc_attempts == 1
            assert mc_s2_backoff.next_gc_at is not None and mc_s2_backoff.next_gc_at > t0

        # Sweep 2 immediately at t0 with failures cleared: mc_stage2 MUST be skipped by next_gc_at!
        backend.fail_destroy_ids.clear()
        artifact_store.fail_scopes.clear()
        gc2 = await leader_2.run_machine_and_tombstone_gc_once(now=t0)
        assert "mc_stage2" not in gc2.destroyed_machine_ids
        assert ("resource_group", rg_del.resource_group_id) in gc2.purged_tombstones
        assert ("namespace", "ns_tomb_purge") in gc2.purged_tombstones
        assert ("resource_group", rg_del.resource_group_id) in artifact_store.purged_scopes
        assert ("namespace", "ns_tomb_purge") in artifact_store.purged_scopes

        # Sweep 3 after advancing clock past next_gc_at: mc_stage2 now destroys cleanly.
        gc3 = await leader_2.run_machine_and_tombstone_gc_once(now=t0 + timedelta(seconds=60))
        assert "mc_stage2" in gc3.destroyed_machine_ids
        async with pg_database.session() as session:
            mc_s2 = await repositories.get_machine(session, "mc_stage2")
            assert mc_s2 is not None and mc_s2.status == "destroyed"
            assert await repositories.get_resource_group(session, rg_del.resource_group_id) is None
            assert (
                await repositories.get_resource_group(session, rg_ns_del.resource_group_id) is None
            )

        # 4. Generalized Worker Idle Stopper (watermark dedup, awake_until,
        # non-ephemeral / native_idle_ttl exclusion, & Prometheus counters).
        old_ts = datetime.now(UTC) - timedelta(seconds=300)
        future_awake = datetime.now(UTC) + timedelta(seconds=600)
        async with pg_database.session() as session:
            for mid, btype, b_inst, awake in (
                ("mc_idle_1", "fake_docker", backend, None),
                ("mc_awake_1", "fake_docker", backend, future_awake),
                ("mc_lost_1", "fake_docker", backend, None),
                ("mc_native_ttl_1", "fake_native_ttl", native_ttl_backend, None),
                ("mc_persistent_1", "fake_persistent", persistent_backend, None),
            ):
                h = await b_inst.create(
                    MachineCreateSpec(
                        machine_id=mid,
                        namespace="ns_m",
                        resource_group_id=rg.resource_group_id,
                        backend_type=btype,
                    )
                )
                row = await repositories.create_machine(
                    session,
                    resource_group_id=rg.resource_group_id,
                    backend_type=btype,
                    machine_ref=h.to_machine_ref(),
                    machine_id=h.machine_id,
                )
                row.last_used_at = old_ts
                row.awake_until = awake
            await session.commit()

        backend.lost_on_idle_stop_ids.add("mc_lost_1")

        stopped1 = await leader_2.run_idle_stopper_once()
        assert stopped1 == ["mc_idle_1"]
        assert backend.idle_stopped == ["mc_idle_1"]
        assert native_ttl_backend.idle_stopped == []
        assert persistent_backend.idle_stopped == []

        async with pg_database.session() as session:
            m_check = await repositories.get_machine(session, "mc_idle_1")
            assert m_check is not None and m_check.status == "active"

        stopped2 = await leader_2.run_idle_stopper_once()
        assert stopped2 == []
        assert backend.idle_stopped == ["mc_idle_1"]

        async with pg_database.session() as session:
            m_upd = await repositories.get_machine(session, "mc_idle_1")
            assert m_upd is not None
            m_upd.last_used_at = old_ts + timedelta(seconds=10)
            await session.commit()
        stopped3 = await leader_2.run_idle_stopper_once()
        assert stopped3 == ["mc_idle_1"]
        assert backend.idle_stopped == ["mc_idle_1", "mc_idle_1"]

        # Verify exact Prometheus metric sample values.
        idle_labels = {"backend_type": "fake_docker", "machine_owner_rg_id": rg.resource_group_id}
        assert _metric_sample(metrics, "voltagent_machine_idle_stops_total", idle_labels) == 2.0
        # mc_lost_1 triggered MachineLostError on each of the 3 idle stopper sweeps.
        assert _metric_sample(metrics, "voltagent_machine_lost_total", idle_labels) == 3.0
    finally:
        await leader_1.stop()
        await leader_2.stop()
        await keep_awake.aclose()
