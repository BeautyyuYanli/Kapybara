"""Integration and real Go ``voltagent-transportd`` E2E tests for ``OarTurnDriver``.

Covers Required Test Coverage #5 and Rework P1 #2/#3/#7:
- True concurrent per-Thread tunnel isolation on a single shared ``OarTurnDriver``
  (barrier-synchronized simultaneous turns proving tearing down Thread A's tunnel
  never affects Thread B's active tunnel or MCP sessions).
- Hot session resumption (``harness_session_id``), ``machine_local`` checkpoint columns,
  coarse ``ToolEffect`` events, and ``finally`` teardown on both success and failure.
- Two-phase ``ToolEffect`` persistence + ``tool_call`` / ``tool_result`` events on
  OAR ``/mcp/runtime`` ``tools/call``, ``request_approval`` via MCP, and 2-mount
  ``remote_machine_exec`` policy exposure.
- Concurrent mid-turn ``steer`` (consuming ``InboxDelivery`` & advancing
  ``last_consumed_channel_seq``), ``supports_mid_turn_steer=False``, pre-turn & mid-turn
  ``compact``, ``cancel(force)`` + ``input_dropped`` + ``egress_gate.abort_turn``,
  ``drain_event`` (``worker_draining``), ``interrupt`` (no partial commit + pending work
  preserved), runner crash (``exit_code=1`` on ``session_closed``), ``revocation_check ->
  admission_denied``, ``missing_execution_host``, and ``VIOLATION_HOLD`` recovery/exhaustion.
- Host ``MachineLostError`` PG checkpoint invalidation (``state="invalidated"``,
  ``host_machine_id=None``) + replacement ``rw`` host ``harness_session_rebuilt`` +
  ``rebuilt_context_text``, idle ``rebuild_context`` seeding next OAR turn, and
  harness switch ``oar -> pydantic_ai``.
- Real compiled Go ``voltagent-transportd`` ``/v1/oar/sessions/*`` + Reverse-H2 tunnel
  E2E verifying ``/mcp/runtime`` ``tools/call`` persists two-phase ``ToolEffect`` in PG.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from voltagent.egress.gate import EgressGate
from voltagent.egress.router import ActorRef, DeliverInput, MessageContent, MessageRouter
from voltagent.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from voltagent.loop.oar_driver import OarTurnDriver
from voltagent.loop.pending_actions import PendingActionGate
from voltagent.loop.runner import ThreadLoopRunner
from voltagent.loop.tools import VoltAgentRuntimeToolExecutor
from voltagent.machine.backend import (
    ControlEndpoint,
    ExecResult,
    MachineBackendCapabilities,
    MachineBackendProfile,
    MachineCreateSpec,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
    TransportDialMode,
)
from voltagent.machine.opensol_backend import OpenSolMachineBackend
from voltagent.machine.registry import MachineBackendRegistry
from voltagent.machine.transportd_client import (
    OarEvent,
    OarSessionDescriptor,
    TransportdControlClient,
    TunnelDescriptor,
)
from voltagent.spi.plumbing import AdmissionGuard
from voltagent.spi.protocols import AdmissionDeniedError, AdmissionRequest, AdmissionResult
from voltagent.spi.standalone import LocalFsArtifactStore
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.redis import RedisClient, channel_stream_key, thread_control_key
from voltagent.transport.context import TUNNEL_SCOPE_KEY, TunnelContext
from voltagent.transport.reverse_h2 import ASGIApp, TunnelDialConfig

KAPY_DAEMON_GO_DIR = Path(__file__).resolve().parents[3] / "kapy" / "daemon"


# ---------------------------------------------------------------------------
# Minimal Mock Backend, Control Client, and H2 Tunnel Doubles
# ---------------------------------------------------------------------------


async def _wait_for_control_sub(
    redis: RedisClient, thread_id: str, max_wait_seconds: float = 5.0
) -> None:
    topic = thread_control_key(thread_id)
    deadline = asyncio.get_running_loop().time() + max_wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        counts = await redis.raw.pubsub_numsub(topic)
        if counts and counts[0][1] >= 1:
            return
        await asyncio.sleep(0.02)
    pytest.fail(
        f"Control listener for {thread_id} did not subscribe within {max_wait_seconds}s"
    )


class FakeOarBackend:
    """In-memory ``MachineBackend`` exposing a mock endpoint or raising ``MachineLostError``."""

    backend_type = "fake_oar"

    def __init__(self, *, lost_ids: set[str] | None = None) -> None:
        self.lost_ids: set[str] = set(lost_ids or ())

    def capabilities(self) -> MachineBackendCapabilities:
        return MachineBackendCapabilities(
            backend_type=self.backend_type,
            sleep_behavior="never",
            supported_dial_modes=("local_uds",),
            native_idle_ttl=False,
        )

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type=self.backend_type,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            sandbox_id=f"fake-{spec.machine_id}",
            local_layout={"workspace_dir": "/tmp"},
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
            state="lost" if handle.machine_id in self.lost_ids else "running",
        )

    async def get_control_endpoint(
        self, handle: MachineHandle, *, dial_mode: TransportDialMode | None = None
    ) -> ControlEndpoint:
        if handle.machine_id in self.lost_ids:
            raise MachineLostError(
                f"Host machine '{handle.machine_id}' disappeared",
                details={"machine_id": handle.machine_id},
            )
        return ControlEndpoint(
            control_url="http://127.0.0.1:19999",
            control_token="mock-ctrl-token",
            dial_mode="local_uds",
        )

    async def keep_alive(self, handle: MachineHandle, *, ttl_seconds: int | None = None) -> None:
        return None

    async def stop_idle(self, handle: MachineHandle) -> None:
        return None

    async def destroy(self, handle: MachineHandle) -> None:
        return None


class FakeTunnelClient:
    """Fake ``ReverseH2TunnelClient`` tracking start/close lifecycle per turn."""

    def __init__(
        self,
        dial_config: TunnelDialConfig,
        asgi_app: ASGIApp,
        tunnel_context: TunnelContext,
        log: list[tuple[str, str]],
        *,
        on_start: Any = None,
    ) -> None:
        self.dial_config = dial_config
        self.asgi_app = asgi_app
        self.tunnel_context = tunnel_context
        self._log = log
        self._on_start = on_start

    async def start(self) -> None:
        self._log.append(("h2_start", self.tunnel_context.tunnel_id))
        if self._on_start is not None:
            self._on_start(self)

    async def aclose(self) -> None:
        self._log.append(("h2_close", self.tunnel_context.tunnel_id))


class FakeControlClient:
    """Fake ``TransportdControlClient`` recording lifecycle and scripted OAR events."""

    def __init__(
        self,
        *,
        events_by_thread: Mapping[str, list[OarEvent]] | None = None,
        default_events: Sequence[OarEvent] = (),
        fail_after_prompt: bool = False,
        hold_until_abort: bool = False,
        hold_events_by_thread: Mapping[str, tuple[asyncio.Event, asyncio.Event]] | None = None,
        follow_up_events: Sequence[OarEvent] = (),
        shared_state: dict[str, Any],
    ) -> None:
        self._events_by_thread = dict(events_by_thread or {})
        self._default_events = list(default_events)
        self._fail_after_prompt = fail_after_prompt
        self._hold_until_abort = hold_until_abort
        self._hold_events_by_thread = dict(hold_events_by_thread or {})
        self._follow_up_events = list(follow_up_events)
        self._state = shared_state
        self._session_to_thread: dict[str, str] = {}
        self._abort_events: dict[str, asyncio.Event] = {}
        self._prompt_count: dict[str, int] = {}
        self._prompt_received: dict[str, asyncio.Event] = {}

    async def create_tunnel(self, *, thread_id: str, machine_id: str) -> TunnelDescriptor:
        idx = self._state.setdefault("tunnel_seq", 0) + 1
        self._state["tunnel_seq"] = idx
        tid = f"tun_{thread_id}_{idx}"
        self._state.setdefault("active_tunnels", set()).add(tid)
        self._state.setdefault("created_tunnels", []).append((thread_id, tid))
        return TunnelDescriptor(
            tunnel_id=tid,
            token_file=f"/tmp/{tid}.token",
            proxy_url="http://127.0.0.1:19998",
            proxy_uds=f"/tmp/{tid}.sock",
            created_at="2026-12-17T00:00:00Z",
        )

    async def delete_tunnel(self, tunnel_id: str) -> bool:
        self._state.setdefault("deleted_tunnels", []).append(tunnel_id)
        self._state.setdefault("active_tunnels", set()).discard(tunnel_id)
        return True

    async def create_oar_session(
        self,
        *,
        thread_id: str,
        tunnel_id: str,
        oar_runtime: str = "",
        harness_session_id: str = "",
        cwd: str = "",
        env: Mapping[str, str] | None = None,
    ) -> OarSessionDescriptor:
        sid = harness_session_id or f"oar_sess_{thread_id}"
        self._session_to_thread[sid] = thread_id
        self._abort_events[sid] = asyncio.Event()
        self._prompt_received[sid] = asyncio.Event()
        self._state.setdefault("created_sessions", []).append(
            {
                "thread_id": thread_id,
                "tunnel_id": tunnel_id,
                "oar_runtime": oar_runtime,
                "harness_session_id": harness_session_id,
            }
        )
        return OarSessionDescriptor(
            session_id=sid,
            thread_id=thread_id,
            tunnel_id=tunnel_id,
            session_dir=f"/var/lib/voltagent/harness-sessions/{thread_id}",
            pid=4242,
            pgid=4242,
            status="running",
        )

    async def oar_prompt(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        self._state.setdefault("prompts", []).append((session_id, dict(payload)))
        self._prompt_count[session_id] = self._prompt_count.get(session_id, 0) + 1
        if session_id in self._prompt_received:
            self._prompt_received[session_id].set()
        return True

    async def oar_steer(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        self._state.setdefault("steers", []).append((session_id, dict(payload)))
        steer_ev = self._state.get("on_steer_event")
        if isinstance(steer_ev, asyncio.Event):
            steer_ev.set()
        return True

    async def oar_compact(self, session_id: str, payload: Mapping[str, Any] | None = None) -> bool:
        self._state.setdefault("compacts", []).append((session_id, dict(payload or {})))
        compact_ev = self._state.get("on_compact_event")
        if isinstance(compact_ev, asyncio.Event):
            compact_ev.set()
        return True

    async def oar_abort(self, session_id: str) -> bool:
        self._state.setdefault("aborts", []).append(session_id)
        if session_id in self._abort_events:
            self._abort_events[session_id].set()
        return True

    async def stream_oar_events(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | None = None,
    ) -> AsyncIterator[OarEvent]:
        _ = after_seq, last_event_id
        thread_id = self._session_to_thread.get(session_id, "")
        ev_list = self._events_by_thread.get(thread_id, self._default_events)

        if thread_id in self._hold_events_by_thread:
            entered, release = self._hold_events_by_thread[thread_id]
            entered.set()
            await release.wait()

        for ev in ev_list:
            await asyncio.sleep(0)
            if ev.event_type == "context_compacted":
                self._state.setdefault("lifecycle_log", []).append("compact_event_yielded")
            yield ev

        if self._hold_until_abort:
            ready_ev = self._state.get("stream_ready_event")
            if isinstance(ready_ev, asyncio.Event):
                ready_ev.set()
            await self._abort_events[session_id].wait()
            yield OarEvent(
                seq=99,
                event_type="session_closed",
                data={"exit_code": 0, "signal": "SIGTERM"},
                raw_data="{}",
            )
            return

        if self._follow_up_events:
            # Wait for recovery oar_prompt call (prompt #2), then emit follow-up events.
            while self._prompt_count.get(session_id, 0) < 2:
                self._prompt_received[session_id].clear()
                if self._prompt_count.get(session_id, 0) >= 2:
                    break
                await asyncio.wait_for(self._prompt_received[session_id].wait(), timeout=5.0)
            for fev in self._follow_up_events:
                await asyncio.sleep(0)
                yield fev

        if self._fail_after_prompt:
            raise RuntimeError("Simulated OAR SSE disconnect")

    async def delete_oar_session(self, session_id: str, *, cleanup: bool = False) -> bool:
        self._state.setdefault("lifecycle_log", []).append("delete_session")
        self._state.setdefault("deleted_sessions", []).append((session_id, cleanup))
        return True

    async def aclose(self) -> None:
        self._state["client_closed"] = self._state.get("client_closed", 0) + 1


class _SimpleAdmission:
    def __init__(
        self,
        runtime_config: Mapping[str, Any],
        config_hash: str = "cfg_oar_1",
        *,
        deny_on_renew: bool = False,
    ) -> None:
        self._cfg = dict(runtime_config)
        self._hash = config_hash
        self.deny_on_renew = deny_on_renew
        self.purposes: list[str] = []

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        self.purposes.append(request.purpose)
        if request.purpose == "renew" and self.deny_on_renew:
            raise AdmissionDeniedError(403, "oar_revoked")
        return AdmissionResult(
            config_hash=self._hash,
            runtime_config=self._cfg,
            ephemeral_credentials={"api_key": "sk-oar"},
        )


class _DummyModelGateway:
    def __init__(self, reply_text: str = "Switched back to pydantic_ai cleanly!") -> None:
        self._reply_text = reply_text
        self.calls: list[dict[str, Any]] = []

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        self.calls.append(dict(payload))
        return {
            "content": self._reply_text,
            "tool_calls": [],
            "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
            "finish_reason": "stop",
        }


# ---------------------------------------------------------------------------
# 1. True Concurrent Per-Thread Tunnel Isolation, Hot Resumption, & Teardown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oar_concurrent_tunnel_isolation_hot_resume_and_error_cleanup(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    fake_backend = FakeOarBackend()
    registry = MachineBackendRegistry()
    registry.register(fake_backend)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_oar")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        handle = await fake_backend.create(
            MachineCreateSpec(
                machine_id="mc_shared_oar",
                namespace="ns_oar",
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
            )
        )
        mc = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="fake_oar",
            machine_ref=handle.to_machine_ref(),
            machine_id=handle.machine_id,
        )
        th_a = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="implicit_default_recipient",
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        th_b = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="implicit_default_recipient",
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        for tid in (th_a.thread_id, th_b.thread_id):
            await repositories.mount_machine(
                session,
                thread_id=tid,
                machine_id=mc.machine_id,
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
        await session.commit()

    shared_state: dict[str, Any] = {}
    h2_log: list[tuple[str, str]] = []
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    tool_executor = VoltAgentRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
    )

    entered_a, release_a = asyncio.Event(), asyncio.Event()
    entered_b, release_b = asyncio.Event(), asyncio.Event()

    events_by_thread = {
        th_a.thread_id: [
            OarEvent(
                seq=1,
                event_type="tool_call",
                data={"tool_call_id": "oar_tc_a", "tool_name": "bash"},
                raw_data="{}",
            ),
            OarEvent(
                seq=2,
                event_type="tool_result",
                data={"tool_call_id": "oar_tc_a", "tool_name": "bash", "is_error": False},
                raw_data="{}",
            ),
            OarEvent(
                seq=3,
                event_type="text_delta",
                data={
                    "text": f"@to: channel:{ch.channel_id}\nOAR Thread A complete!",
                    "harness_session_id": "hs_claude_42",
                },
                raw_data="{}",
            ),
            OarEvent(
                seq=4,
                event_type="usage",
                data={"input_tokens": 25, "output_tokens": 15, "total_tokens": 40},
                raw_data="{}",
            ),
            OarEvent(seq=5, event_type="turn_ended", data={}, raw_data="{}"),
        ],
        th_b.thread_id: [
            OarEvent(
                seq=1,
                event_type="text_delta",
                data={
                    "text": f"@to: channel:{ch.channel_id}\nOAR Thread B complete!",
                    "harness_session_id": "hs_claude_99",
                },
                raw_data="{}",
            ),
            OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
        ],
    }

    oar_driver = OarTurnDriver(
        database=pg_database,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=artifact_store,
        redis=redis_client,
        control_client_factory=lambda _ep: FakeControlClient(  # type: ignore[arg-type,return-value]
            events_by_thread=events_by_thread,
            hold_events_by_thread={
                th_a.thread_id: (entered_a, release_a),
                th_b.thread_id: (entered_b, release_b),
            },
            shared_state=shared_state,
        ),
        tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
            cfg, app, ctx, h2_log
        ),
    )

    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
        model_gateway=_DummyModelGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
        oar_driver=oar_driver,
    )

    try:
        async with pg_database.session() as session:
            for tid, msg in ((th_a.thread_id, "Run A"), (th_b.thread_id, "Run B")):
                await router.deliver(
                    session,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="external_actor", id="user_1"),
                        to_actor=ActorRef(kind="thread", id=tid),
                        content=MessageContent(text=msg),
                    ),
                )
            await session.commit()

        async with pg_database.session() as session:
            claimed = await repositories.claim_pending_threads(
                session, worker_id="wk_oar", batch_size=2, lease_ttl_seconds=30
            )
            await session.commit()
            assert len(claimed) == 2
            tokens = {t.thread_id: t.fencing_token for t in claimed}

        # Run BOTH threads concurrently on the SAME OarTurnDriver!
        task_a = asyncio.create_task(runner.run_turn(th_a.thread_id, tokens[th_a.thread_id]))
        task_b = asyncio.create_task(runner.run_turn(th_b.thread_id, tokens[th_b.thread_id]))
        await asyncio.wait_for(asyncio.gather(entered_a.wait(), entered_b.wait()), timeout=5.0)

        # Both tunnels are simultaneously live!
        assert len(shared_state["active_tunnels"]) == 2
        tunnels_by_thread = {tid: tun for tid, tun in shared_state["created_tunnels"]}
        tun_a = tunnels_by_thread[th_a.thread_id]
        tun_b = tunnels_by_thread[th_b.thread_id]
        assert tun_a != tun_b

        # Release Thread A first: its tunnel closes while Thread B's tunnel remains live!
        release_a.set()
        out_a = await asyncio.wait_for(task_a, timeout=5.0)
        assert out_a.status == "completed"
        assert tun_a in shared_state["deleted_tunnels"]
        assert tun_a not in shared_state["active_tunnels"]
        assert tun_b in shared_state["active_tunnels"]
        assert ("h2_close", tun_a) in h2_log
        assert ("h2_close", tun_b) not in h2_log

        # Now release Thread B: it completes cleanly and tears down its own tunnel.
        release_b.set()
        out_b = await asyncio.wait_for(task_b, timeout=5.0)
        assert out_b.status == "completed"
        assert shared_state["active_tunnels"] == set()
        assert ("h2_close", tun_b) in h2_log

        async with pg_database.session() as session:
            ckpt = await repositories.get_latest_checkpoint(session, th_a.thread_id)
            assert ckpt is not None
            assert ckpt.locality == "machine_local"
            assert ckpt.harness_type == "oar"
            assert ckpt.oar_runtime == "claude-code"
            assert ckpt.harness_session_id == "hs_claude_42"
            assert ckpt.host_machine_id == mc.machine_id
            assert ckpt.session_dir == f"/var/lib/voltagent/harness-sessions/{th_a.thread_id}"

            effects = await repositories.list_tool_effects(session, th_a.thread_id)
            assert len(effects) == 1 and effects[0].status == "completed"

        # Hot session resumption on Thread A: second turn passes harness_session_id="hs_claude_42".
        release_a.set()
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th_a.thread_id),
                    content=MessageContent(text="Follow-up on warm OAR session"),
                ),
            )
            await session.commit()
        async with pg_database.session() as session:
            claimed_hot = await repositories.claim_pending_threads(
                session, worker_id="wk_hot", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
        out_hot = await runner.run_turn(th_a.thread_id, claimed_hot[0].fencing_token)
        assert out_hot.status == "completed"
        last_session_spec = shared_state["created_sessions"][-1]
        assert last_session_spec["harness_session_id"] == "hs_claude_42"

        # Cleanup still runs in finally even when OAR stream raises mid-turn!
        oar_driver_err = OarTurnDriver(
            database=pg_database,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=artifact_store,
            redis=redis_client,
            control_client_factory=lambda _ep: FakeControlClient(  # type: ignore[arg-type,return-value]
                default_events=[], fail_after_prompt=True, shared_state=shared_state
            ),
            tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
                cfg, app, ctx, h2_log
            ),
        )
        runner_err = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
            model_gateway=_DummyModelGateway(),
            egress_gate=egress,
            tool_executor=tool_executor,
            pending_action_gate=pending_gate,
            oar_driver=oar_driver_err,
        )
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th_b.thread_id),
                    content=MessageContent(text="Trigger stream error"),
                ),
            )
            await session.commit()
        async with pg_database.session() as session:
            claimed_err = await repositories.claim_pending_threads(
                session, worker_id="wk_err", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
        with pytest.raises(RuntimeError, match="Simulated OAR SSE disconnect"):
            await runner_err.run_turn(th_b.thread_id, claimed_err[0].fencing_token)
        assert shared_state["active_tunnels"] == set()
        await oar_driver_err.aclose()
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 2. OAR Controls: Steer, Compact, Cancel(force), Drain, Interrupt, Crash, Revoke, Violation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oar_controls_steer_compact_cancel_drain_interrupt_crash_revoke_and_violation(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    fake_backend = FakeOarBackend()
    registry = MachineBackendRegistry()
    registry.register(fake_backend)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_oar_ctrl")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[("user", "user_1", "chat_user")],
        )
        handle = await fake_backend.create(
            MachineCreateSpec(
                machine_id="mc_oar_ctrl",
                namespace="ns_oar_ctrl",
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
            )
        )
        mc = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="fake_oar",
            machine_ref=handle.to_machine_ref(),
            machine_id=handle.machine_id,
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="strict_addressed",
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        await repositories.mount_machine(
            session,
            thread_id=th.thread_id,
            machine_id=mc.machine_id,
            alias="host",
            permissions="rw",
            is_execution_host=True,
        )
        th_no_host = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="strict_addressed",
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        await session.commit()

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    tool_executor = VoltAgentRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
    )

    def _make_oar_runner(
        client_factory: Any,
        *,
        admit: _SimpleAdmission | None = None,
        max_egress_retries: int = 2,
    ) -> tuple[ThreadLoopRunner, OarTurnDriver]:
        h2_log: list[tuple[str, str]] = []
        drv = OarTurnDriver(
            database=pg_database,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=artifact_store,
            redis=redis_client,
            control_client_factory=client_factory,
            tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
                cfg, app, ctx, h2_log
            ),
            max_egress_retries=max_egress_retries,
        )
        rnr = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            admission_guard=AdmissionGuard(admit or _SimpleAdmission({"harness_type": "oar"})),
            model_gateway=_DummyModelGateway(),
            egress_gate=egress,
            tool_executor=tool_executor,
            pending_action_gate=pending_gate,
            oar_driver=drv,
        )
        return rnr, drv

    async def _deliver_and_claim_tid(tid: str, text: str) -> int:
        async with pg_database.session() as s:
            dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=tid),
                    content=MessageContent(text=text),
                ),
            )
            await s.commit()
        await router.publish_notifications(dlv)
        async with pg_database.session() as s:
            claimed = await repositories.claim_pending_threads(
                s, worker_id="wk_ctrl", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
            assert len(claimed) == 1 and claimed[0].thread_id == tid
            return claimed[0].fencing_token

    try:
        # A. missing_execution_host fails honestly without creating tunnels.
        st_nh: dict[str, Any] = {}
        rnr_nh, drv_nh = _make_oar_runner(
            lambda _ep: FakeControlClient(default_events=[], shared_state=st_nh)
        )
        tok_nh = await _deliver_and_claim_tid(th_no_host.thread_id, "No host mounted")
        out_nh = await rnr_nh.run_turn(th_no_host.thread_id, tok_nh)
        assert out_nh.status == "failed" and out_nh.reason == "missing_execution_host"
        assert st_nh.get("created_tunnels") is None
        await drv_nh.aclose()

        # B. Mid-turn steer + compact + force cancel (+ turn_aborted, input_dropped, no commit).
        st_ctrl: dict[str, Any] = {
            "stream_ready_event": asyncio.Event(),
            "on_steer_event": asyncio.Event(),
            "on_compact_event": asyncio.Event(),
        }
        rnr_ctrl, drv_ctrl = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nPartial uncommitted"},
                        raw_data="{}",
                    )
                ],
                hold_until_abort=True,
                shared_state=st_ctrl,
            )
        )
        ch_frames_b: list[dict[str, Any]] = []
        ch_sub_ready = asyncio.Event()

        async def _collect_ch_b() -> None:
            pubsub = redis_client.raw.pubsub()
            await pubsub.subscribe(channel_stream_key(ch.channel_id))
            ch_sub_ready.set()
            try:
                async for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        ch_frames_b.append(json.loads(str(msg["data"])))
            finally:
                await pubsub.unsubscribe()
                await pubsub.aclose()

        ch_sub_task = asyncio.create_task(_collect_ch_b())
        await ch_sub_ready.wait()
        try:
            tok_b = await _deliver_and_claim_tid(th.thread_id, "Start long OAR work")
            task_b = asyncio.create_task(rnr_ctrl.run_turn(th.thread_id, tok_b))
            await asyncio.wait_for(st_ctrl["stream_ready_event"].wait(), timeout=5.0)
            await _wait_for_control_sub(redis_client, th.thread_id)

            # Mid-turn steer message -> InboxDelivery consumed & forwarded to oar_steer!
            async with pg_database.session() as s:
                steer_dlv = await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="external_actor", id="user_1"),
                        to_actor=ActorRef(kind="thread", id=th.thread_id),
                        content=MessageContent(text="OAR_STEER_MESSAGE_BODY"),
                        when="now",
                    ),
                )
                steer_seq = steer_dlv.message.seq
                await s.commit()
            await router.publish_notifications(steer_dlv)
            await asyncio.wait_for(st_ctrl["on_steer_event"].wait(), timeout=5.0)
            assert any("OAR_STEER_MESSAGE_BODY" in p["text"] for _, p in st_ctrl["steers"])

            # Mid-turn compact control signal -> oar_compact called!
            await redis_client.publish_thread_control(th.thread_id, {"type": "compact"})
            await asyncio.wait_for(st_ctrl["on_compact_event"].wait(), timeout=5.0)
            assert len(st_ctrl["compacts"]) == 1

            # Enqueue an after_turn message that must be dropped on force cancel!
            async with pg_database.session() as s:
                await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="external_actor", id="user_1"),
                        to_actor=ActorRef(kind="thread", id=th.thread_id),
                        content=MessageContent(text="Will be dropped on force cancel"),
                        when="after_turn",
                    ),
                )
                await s.commit()

            await redis_client.publish_thread_control(
                th.thread_id, {"type": "cancel", "mode": "force", "reason": "user_force_stop"}
            )
            out_b = await asyncio.wait_for(task_b, timeout=5.0)
            await asyncio.sleep(0.05)
        finally:
            ch_sub_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ch_sub_task

        assert out_b.status == "cancelled" and out_b.reason == "user_force_stop"
        assert out_b.committed_message_id is None
        assert any(
            f.get("type") == "ephemeral_delta"
            and f.get("turn_id") == out_b.turn_id
            and isinstance(f.get("delta"), dict)
            and f["delta"].get("kind") == "turn_aborted"
            for f in ch_frames_b
        )
        async with pg_database.session() as s:
            th_after = await repositories.get_thread(s, th.thread_id)
            assert th_after is not None
            assert th_after.status == "interrupted"
            assert th_after.last_consumed_channel_seq >= steer_seq
            msgs = await repositories.list_channel_messages(s, ch.channel_id, after_seq=0)
            assert not any("Partial uncommitted" in m.body_text for m in msgs)
            evs = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=100)
            assert any(e.event_type == "input_dropped" and e.turn_id == out_b.turn_id for e in evs)
        await drv_ctrl.aclose()

        # B2. Cooperative cancel on OAR preserves queued after_turn work -> idle + complete!
        st_coop: dict[str, Any] = {"stream_ready_event": asyncio.Event()}
        rnr_coop, drv_coop = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nCoop partial"},
                        raw_data="{}",
                    )
                ],
                hold_until_abort=True,
                shared_state=st_coop,
            )
        )
        tok_coop = await _deliver_and_claim_tid(th.thread_id, "Run OAR coop cancel")
        task_coop = asyncio.create_task(rnr_coop.run_turn(th.thread_id, tok_coop))
        await asyncio.wait_for(st_coop["stream_ready_event"].wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="PRESERVED_AFTER_TURN_ON_COOP"),
                    when="after_turn",
                ),
            )
            await s.commit()
        await redis_client.publish_thread_control(
            th.thread_id, {"type": "cancel", "mode": "cooperative", "reason": "user_coop_stop"}
        )
        out_coop = await asyncio.wait_for(task_coop, timeout=5.0)
        assert out_coop.status == "cancelled" and out_coop.reason == "user_coop_stop"
        assert out_coop.committed_message_id is None
        async with pg_database.session() as s:
            th_cp = await repositories.get_thread(s, th.thread_id)
            assert (
                th_cp is not None
                and th_cp.status == "idle"
                and th_cp.has_pending_work is True
            )
            ckpt_cp = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_cp is not None and ckpt_cp.state == "complete"
            evs_cp = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=150)
            assert not any(
                e.event_type == "input_dropped" and e.turn_id == out_coop.turn_id for e in evs_cp
            )
            await repositories.drop_pending_deliveries(
                s, thread_id=th.thread_id, drop_reason="test_cleanup"
            )
            th_cp.has_pending_work = False
            await s.commit()
        await drv_coop.aclose()

        # C. drain_event -> worker_draining preserving pending work & no partial commit.
        st_dr: dict[str, Any] = {"stream_ready_event": asyncio.Event()}
        rnr_dr, drv_dr = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nDrained partial"},
                        raw_data="{}",
                    )
                ],
                hold_until_abort=True,
                shared_state=st_dr,
            )
        )
        drain_ev = asyncio.Event()
        tok_dr = await _deliver_and_claim_tid(th.thread_id, "Run until drain")
        task_dr = asyncio.create_task(rnr_dr.run_turn(th.thread_id, tok_dr, drain_event=drain_ev))
        await asyncio.wait_for(st_dr["stream_ready_event"].wait(), timeout=5.0)
        drain_ev.set()
        out_dr = await asyncio.wait_for(task_dr, timeout=5.0)
        assert out_dr.status == "interrupted" and out_dr.reason == "worker_draining"
        assert out_dr.committed_message_id is None
        async with pg_database.session() as s:
            th_d = await repositories.get_thread(s, th.thread_id)
            assert (
                th_d is not None and th_d.status == "interrupted" and th_d.has_pending_work is True
            )
            th_d.has_pending_work = False
            await s.commit()
        await drv_dr.aclose()

        # D. interrupt -> aborts OAR without partial commit, preserves pending work.
        st_int: dict[str, Any] = {"stream_ready_event": asyncio.Event()}
        rnr_int, drv_int = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nInterrupted partial"},
                        raw_data="{}",
                    )
                ],
                hold_until_abort=True,
                shared_state=st_int,
            )
        )
        tok_int = await _deliver_and_claim_tid(th.thread_id, "Interrupt me")
        task_int = asyncio.create_task(rnr_int.run_turn(th.thread_id, tok_int))
        await asyncio.wait_for(st_int["stream_ready_event"].wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)
        async with pg_database.session() as s:
            int_dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="URGENT_OAR_INTERRUPT"),
                    when="interrupt",
                ),
            )
            await s.commit()
        await router.publish_notifications(int_dlv)
        out_int = await asyncio.wait_for(task_int, timeout=5.0)
        assert out_int.status == "interrupted" and out_int.reason == "interrupted_by_input"
        assert out_int.committed_message_id is None
        async with pg_database.session() as s:
            th_i = await repositories.get_thread(s, th.thread_id)
            assert th_i is not None and th_i.has_pending_work is True
            msgs = await repositories.list_channel_messages(s, ch.channel_id, after_seq=0)
            assert not any("Interrupted partial" in m.body_text for m in msgs)
            # Clear pending interrupt delivery cleanly before next sub-case.
            await repositories.drop_pending_deliveries(
                s, thread_id=th.thread_id, drop_reason="test_cleanup"
            )
            th_i.has_pending_work = False
            await s.commit()
        await drv_int.aclose()

        # E. Runner crash (session_closed with exit_code=1) -> failed, no partial commit!
        st_cr: dict[str, Any] = {}
        rnr_cr, drv_cr = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nCrashed partial"},
                        raw_data="{}",
                    ),
                    OarEvent(
                        seq=2,
                        event_type="session_closed",
                        data={"exit_code": 1, "signal": ""},
                        raw_data="{}",
                    ),
                ],
                shared_state=st_cr,
            )
        )
        tok_cr = await _deliver_and_claim_tid(th.thread_id, "Crash runner")
        out_cr = await rnr_cr.run_turn(th.thread_id, tok_cr)
        assert out_cr.status == "failed" and out_cr.reason == "oar_runner_crashed"
        assert out_cr.committed_message_id is None
        async with pg_database.session() as s:
            msgs = await repositories.list_channel_messages(s, ch.channel_id, after_seq=0)
            assert not any("Crashed partial" in m.body_text for m in msgs)
        await drv_cr.aclose()

        # F. revocation_check -> renew admission denied -> aborts OAR & admission_denied!
        st_rev: dict[str, Any] = {"stream_ready_event": asyncio.Event()}
        admit_rev = _SimpleAdmission({"harness_type": "oar"}, deny_on_renew=True)
        rnr_rev, drv_rev = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[], hold_until_abort=True, shared_state=st_rev
            ),
            admit=admit_rev,
        )
        tok_rev = await _deliver_and_claim_tid(th.thread_id, "Revoke mid-turn")
        task_rev = asyncio.create_task(rnr_rev.run_turn(th.thread_id, tok_rev))
        await asyncio.wait_for(st_rev["stream_ready_event"].wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)
        await redis_client.publish_thread_control(th.thread_id, {"type": "revocation_check"})
        out_rev = await asyncio.wait_for(task_rev, timeout=5.0)
        assert out_rev.status == "admission_denied"
        assert "renew" in admit_rev.purposes
        await drv_rev.aclose()

        # G. Standalone pre-turn compact (supports_compact=True awaits SSE before delete;
        # supports_compact=False returns cleanly with zero prompt/compact calls) AND
        # non-vacuous supports_mid_turn_steer=False (pending InboxDelivery remains pending).
        async with pg_database.session() as s:
            await repositories.update_thread(
                s,
                th.thread_id,
                harness_config={
                    "type": "oar",
                    "oar_runtime": "claude-code",
                    "capabilities": {"supports_mid_turn_steer": False, "supports_compact": True},
                },
            )
            await repositories.create_control_signal(
                s, thread_id=th.thread_id, kind="compact", wake_thread=True
            )
            await s.commit()
        st_cmp: dict[str, Any] = {}
        rnr_cmp, drv_cmp = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="context_compacted",
                        data={"harness_session_id": "hs_compacted_1"},
                        raw_data="{}",
                    )
                ],
                shared_state=st_cmp,
            )
        )
        async with pg_database.session() as s:
            claimed_cmp = await repositories.claim_pending_threads(
                s, worker_id="wk_cmp", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_cmp = await rnr_cmp.run_turn(th.thread_id, claimed_cmp[0].fencing_token)
        assert out_cmp.status == "completed"
        assert len(st_cmp["compacts"]) == 1
        assert st_cmp.get("prompts") is None  # Standalone compact did not prompt!
        assert st_cmp["lifecycle_log"] == ["compact_event_yielded", "delete_session"]
        async with pg_database.session() as s:
            ckpt_cmp = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_cmp is not None and ckpt_cmp.harness_session_id == "hs_compacted_1"
            evs_cmp = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=150)
            assert any(
                e.event_type == "context_compacted" and e.turn_id == out_cmp.turn_id
                for e in evs_cmp
            )
        await drv_cmp.aclose()

        # G2. supports_compact=False standalone idle compact -> clean early return, zero prompts.
        async with pg_database.session() as s:
            await repositories.update_thread(
                s,
                th.thread_id,
                harness_config={
                    "type": "oar",
                    "oar_runtime": "claude-code",
                    "capabilities": {"supports_mid_turn_steer": False, "supports_compact": False},
                },
            )
            await repositories.create_control_signal(
                s, thread_id=th.thread_id, kind="compact", wake_thread=True
            )
            await s.commit()
        st_nc: dict[str, Any] = {}
        rnr_nc, drv_nc = _make_oar_runner(
            lambda _ep: FakeControlClient(default_events=[], shared_state=st_nc)
        )
        async with pg_database.session() as s:
            claimed_nc = await repositories.claim_pending_threads(
                s, worker_id="wk_nc", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_nc = await rnr_nc.run_turn(th.thread_id, claimed_nc[0].fencing_token)
        assert out_nc.status == "completed" and out_nc.reason == "compact_not_supported"
        assert st_nc.get("created_sessions") is None
        assert st_nc.get("compacts") is None
        assert st_nc.get("prompts") is None
        await drv_nc.aclose()

        # G3. supports_mid_turn_steer=False with a real when="now" InboxDelivery + text payload:
        # neither oar_steer is called nor is the pending InboxDelivery consumed!
        st_ns: dict[str, Any] = {"stream_ready_event": asyncio.Event()}
        rnr_ns, drv_ns = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[], hold_until_abort=True, shared_state=st_ns
            )
        )
        tok_ns = await _deliver_and_claim_tid(th.thread_id, "No steer allowed")
        task_ns = asyncio.create_task(rnr_ns.run_turn(th.thread_id, tok_ns))
        await asyncio.wait_for(st_ns["stream_ready_event"].wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)
        async with pg_database.session() as s:
            ns_dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="MUST_REMAIN_PENDING_NO_STEER"),
                    when="now",
                ),
            )
            ns_dlv_id = ns_dlv.deliveries[0].delivery_id
            await s.commit()
        await router.publish_notifications(ns_dlv)
        await redis_client.publish_thread_control(
            th.thread_id, {"type": "steer", "text": "DIRECT_TEXT_IGNORED"}
        )
        # Follow with cooperative cancel (FIFO behind steer in control_queue) so the control
        # loop definitely processes steer before exiting while preserving pending deliveries!
        await redis_client.publish_thread_control(
            th.thread_id, {"type": "cancel", "mode": "cooperative"}
        )
        await asyncio.wait_for(task_ns, timeout=5.0)
        assert st_ns.get("steers") is None
        async with pg_database.session() as s:
            from voltagent.loop.checkpoint import list_pending_inbox_deliveries

            still_pending = await list_pending_inbox_deliveries(s, th.thread_id)
            assert any(d.delivery_id == ns_dlv_id and d.status == "pending" for d in still_pending)
            await repositories.drop_pending_deliveries(
                s, thread_id=th.thread_id, drop_reason="test_cleanup"
            )
            th_ns = await repositories.get_thread(s, th.thread_id)
            assert th_ns is not None
            th_ns.has_pending_work = False
            await s.commit()
        await drv_ns.aclose()

        # H. VIOLATION_HOLD recovery (second prompt -> DONE) and exhaustion.
        st_v1: dict[str, Any] = {}
        rnr_v1, drv_v1 = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": "Unaddressed text"},
                        raw_data="{}",
                    ),
                    OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
                ],
                follow_up_events=[
                    OarEvent(seq=3, event_type="text_delta", data={"text": "DONE"}, raw_data="{}"),
                    OarEvent(seq=4, event_type="turn_ended", data={}, raw_data="{}"),
                ],
                shared_state=st_v1,
            )
        )
        tok_v1 = await _deliver_and_claim_tid(th.thread_id, "Recover violation")
        out_v1 = await rnr_v1.run_turn(th.thread_id, tok_v1)
        assert out_v1.status == "completed"
        assert len(st_v1["prompts"]) == 2
        assert "[system:egress_recovery]" in st_v1["prompts"][1][1]["text"]
        await drv_v1.aclose()

        st_v2: dict[str, Any] = {}
        rnr_v2, drv_v2 = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": "Still unaddressed"},
                        raw_data="{}",
                    ),
                    OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
                ],
                follow_up_events=[
                    OarEvent(
                        seq=3, event_type="text_delta", data={"text": "Bad again"}, raw_data="{}"
                    ),
                    OarEvent(seq=4, event_type="turn_ended", data={}, raw_data="{}"),
                ],
                shared_state=st_v2,
            ),
            max_egress_retries=1,
        )
        tok_v2 = await _deliver_and_claim_tid(th.thread_id, "Exhaust violation")
        out_v2 = await rnr_v2.run_turn(th.thread_id, tok_v2)
        assert out_v2.status == "failed" and out_v2.reason == "egress_protocol_violation"
        await drv_v2.aclose()
    finally:
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 3. Host MachineLost Invalidation, Replacement Host Rebuild, Idle Rebuild, & MCP ToolEffect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oar_machine_lost_rebuild_idle_rebuild_and_mcp_tool_effect_and_remote_tools(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    fake_backend = FakeOarBackend()
    registry = MachineBackendRegistry()
    registry.register(fake_backend)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_oar_rec")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[("user", "user_1", "chat_user")],
        )
        h1 = await fake_backend.create(
            MachineCreateSpec(
                machine_id="mc_host_1",
                namespace="ns_oar_rec",
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
            )
        )
        mc1 = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="fake_oar",
            machine_ref=h1.to_machine_ref(),
            machine_id=h1.machine_id,
        )
        h2 = await fake_backend.create(
            MachineCreateSpec(
                machine_id="mc_host_2",
                namespace="ns_oar_rec",
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
            )
        )
        mc2 = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="fake_oar",
            machine_ref=h2.to_machine_ref(),
            machine_id=h2.machine_id,
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            addressing_mode="implicit_default_recipient",
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        await repositories.mount_machine(
            session,
            thread_id=th.thread_id,
            machine_id=mc1.machine_id,
            alias="host",
            permissions="rw",
            is_execution_host=True,
        )
        await session.commit()

    class _RemoteExecDispatcher(UnconfiguredMachineCommandDispatcher):
        async def exec_machine(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "exit_code": 0,
                "stdout": f"ran:{kwargs['cmd']}",
                "stderr": "",
                "timed_out": False,
                "truncated": False,
            }

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    tool_executor = VoltAgentRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=_RemoteExecDispatcher(),
        artifact_store=artifact_store,
    )

    shared_state: dict[str, Any] = {}
    h2_log: list[tuple[str, str]] = []
    live_tunnels: list[FakeTunnelClient] = []
    mcp_stream_entered = asyncio.Event()
    mcp_stream_release = asyncio.Event()
    use_paused_mcp_turn = False

    def _control_factory(_ep: ControlEndpoint) -> FakeControlClient:
        hold_map = (
            {th.thread_id: (mcp_stream_entered, mcp_stream_release)}
            if use_paused_mcp_turn
            else None
        )
        return FakeControlClient(
            default_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={
                        "text": f"@to: channel:{ch.channel_id}\nOAR ok",
                        "harness_session_id": "hs_orig_1",
                    },
                    raw_data="{}",
                ),
                OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            hold_events_by_thread=hold_map,
            shared_state=shared_state,
        )

    oar_driver = OarTurnDriver(
        database=pg_database,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=artifact_store,
        redis=redis_client,
        control_client_factory=_control_factory,  # type: ignore[arg-type]
        tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
            cfg, app, ctx, h2_log, on_start=live_tunnels.append
        ),
    )
    admit_cfg: dict[str, Any] = {
        "harness_type": "oar",
        "tool_policies": {"create_machine": "require_approval"},
    }
    admit_hash = "cfg_oar_rec_1"

    class _DynamicAdmission:
        async def admit(self, request: AdmissionRequest) -> AdmissionResult:
            del request
            return AdmissionResult(
                config_hash=admit_hash,
                runtime_config=dict(admit_cfg),
                ephemeral_credentials={"api_key": "sk-oar"},
            )

    dummy_gw = _DummyModelGateway("Switched back to pydantic_ai cleanly!")
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        admission_guard=AdmissionGuard(_DynamicAdmission()),
        model_gateway=dummy_gw,
        egress_gate=egress,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
        oar_driver=oar_driver,
    )

    try:
        # 1. Seed initial OAR machine_local checkpoint on mc_host_1.
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="Initial OAR context message"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c1 = await repositories.claim_pending_threads(
                s, worker_id="wk_r1", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out1 = await runner.run_turn(th.thread_id, c1[0].fencing_token)
        assert out1.status == "completed"

        # 2. mc_host_1 vanishes -> MachineLostError invalidates PG checkpoint.
        fake_backend.lost_ids.add(mc1.machine_id)
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="Trigger machine_lost"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c2 = await repositories.claim_pending_threads(
                s, worker_id="wk_r2", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_lost = await runner.run_turn(th.thread_id, c2[0].fencing_token)
        assert out_lost.status == "failed" and out_lost.reason == "machine_lost"

        async with pg_database.session() as s:
            ckpt_inv = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_inv is not None
            assert ckpt_inv.state == "invalidated"
            assert ckpt_inv.host_machine_id is None

            # Mount replacement rw host mc_host_2 (and keep mc_host_1 unmounted).
            await repositories.unmount_machine(s, thread_id=th.thread_id, machine_id=mc1.machine_id)
            await repositories.mount_machine(
                s,
                thread_id=th.thread_id,
                machine_id=mc2.machine_id,
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="Continue on replacement host"),
                ),
            )
            await s.commit()

        # 3. Replacement host triggers harness_session_rebuilt + single-copy rebuilt_context_text.
        async with pg_database.session() as s:
            c3 = await repositories.claim_pending_threads(
                s, worker_id="wk_r3", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_reb = await runner.run_turn(th.thread_id, c3[0].fencing_token)
        assert out_reb.status == "completed"
        assert shared_state["created_sessions"][-1]["harness_session_id"] == ""
        rebuilt_prompt = shared_state["prompts"][-1][1]["text"]
        assert "Initial OAR context message" in rebuilt_prompt
        # Finding #4: triggering message MUST appear strictly once on OAR active rebuild.
        assert rebuilt_prompt.count("Continue on replacement host") == 1
        async with pg_database.session() as s:
            evs = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=100)
            assert any(e.event_type == "harness_session_rebuilt" for e in evs)

        # 4. Idle rebuild_context on OAR leaves checkpoint invalidated so next turn seeds replay
        #    with single-copy triggering message and zero deferred when_idle leak!
        async with pg_database.session() as s:
            await repositories.create_control_signal(
                s, thread_id=th.thread_id, kind="rebuild_context", wake_thread=True
            )
            await s.commit()
        async with pg_database.session() as s:
            c4 = await repositories.claim_pending_threads(
                s, worker_id="wk_r4", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_idle_reb = await runner.run_turn(th.thread_id, c4[0].fencing_token)
        assert out_idle_reb.status == "noop"
        async with pg_database.session() as s:
            ckpt_after_idle = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_after_idle is not None
            assert ckpt_after_idle.state == "invalidated"
            assert ckpt_after_idle.harness_session_id is None
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="OAR_DEFERRED_IDLE_MSG"),
                    when="when_idle",
                ),
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="First turn after idle rebuild"),
                    when="now",
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c5 = await repositories.claim_pending_threads(
                s, worker_id="wk_r5", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_after_idle = await runner.run_turn(th.thread_id, c5[0].fencing_token)
        assert out_after_idle.status == "completed"
        assert shared_state["created_sessions"][-1]["harness_session_id"] == ""
        after_idle_prompt = shared_state["prompts"][-1][1]["text"]
        assert "Continue on replacement host" in after_idle_prompt
        assert after_idle_prompt.count("First turn after idle rebuild") == 1
        assert "OAR_DEFERRED_IDLE_MSG" not in after_idle_prompt

        # Follow-up turn consumes the deferred when_idle message cleanly once!
        async with pg_database.session() as s:
            c5_def = await repositories.claim_pending_threads(
                s, worker_id="wk_r5_def", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert len(c5_def) == 1
        out_def = await runner.run_turn(th.thread_id, c5_def[0].fencing_token)
        assert out_def.status == "completed"
        def_prompt = shared_state["prompts"][-1][1]["text"]
        assert def_prompt.count("OAR_DEFERRED_IDLE_MSG") == 1
        assert "First turn after idle rebuild" not in def_prompt

        # 5. Live /mcp/runtime verification inside an active FakeTunnelClient turn (no private
        #    _active_turns injection): verifies ToolEffect, tool_call/tool_result ThreadEvents
        #    with source="runtime_mcp", PendingAction approval, and 2-mount remote_machine_exec.
        async with pg_database.session() as s:
            await repositories.mount_machine(
                s,
                thread_id=th.thread_id,
                machine_id=mc1.machine_id,
                alias="secondary",
                permissions="rw",
                is_execution_host=False,
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="Exercise live /mcp/runtime tunnel"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_mcp = await repositories.claim_pending_threads(
                s, worker_id="wk_mcp", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()

        use_paused_mcp_turn = True
        live_tunnels.clear()
        mcp_turn_task = asyncio.create_task(runner.run_turn(th.thread_id, c_mcp[0].fencing_token))
        try:
            await asyncio.wait_for(mcp_stream_entered.wait(), timeout=5.0)
            assert len(live_tunnels) == 1
            active_tun = live_tunnels[0]
            assert active_tun.tunnel_context.tool_policies["remote_machine_exec"] == "allow"

            async def _mcp_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
                scope = dict(scope)
                scope[TUNNEL_SCOPE_KEY] = active_tun.tunnel_context
                await active_tun.asgi_app(scope, receive, send)

            transport = httpx.ASGITransport(app=_mcp_asgi)  # type: ignore[arg-type]
            async with httpx.AsyncClient(
                transport=transport, base_url="http://mcp.local"
            ) as client:
                r_init = await client.post(
                    "/mcp/runtime",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    },
                    headers={"Accept": "application/json"},
                )
                assert r_init.status_code == 200
                sid = r_init.headers["Mcp-Session-Id"]

                # Tool call #1: 2-mount remote_machine_exec -> ToolEffect + runtime_mcp events.
                r_rm = await client.post(
                    "/mcp/runtime",
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "remote_machine_exec",
                            "arguments": {"machine": "secondary", "cmd": "uname"},
                        },
                    },
                    headers={"Accept": "application/json", "Mcp-Session-Id": sid},
                )
                assert r_rm.status_code == 200
                assert "ran:uname" in r_rm.text

                # Tool call #2: require_approval creates PendingAction + action_card.
                r_ap = await client.post(
                    "/mcp/runtime",
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "create_machine",
                            "arguments": {"backend_type": "local"},
                        },
                    },
                    headers={"Accept": "application/json", "Mcp-Session-Id": sid},
                )
                assert r_ap.status_code == 200
                assert "pending_approval" in r_ap.text
        finally:
            use_paused_mcp_turn = False
            mcp_stream_release.set()

        out_mcp = await asyncio.wait_for(mcp_turn_task, timeout=5.0)
        assert out_mcp.status == "completed"

        async with pg_database.session() as s:
            effs = await repositories.list_tool_effects(s, th.thread_id)
            assert any(
                e.tool_name == "remote_machine_exec" and e.status == "completed" for e in effs
            )
            evs_mcp = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=200)
            assert any(
                e.event_type == "tool_call"
                and e.turn_id == out_mcp.turn_id
                and e.payload_json.get("source") == "runtime_mcp"
                and e.payload_json.get("tool_name") == "remote_machine_exec"
                for e in evs_mcp
            )
            assert any(
                e.event_type == "tool_result"
                and e.turn_id == out_mcp.turn_id
                and e.payload_json.get("source") == "runtime_mcp"
                and e.payload_json.get("tool_name") == "remote_machine_exec"
                and e.payload_json.get("status") == "completed"
                for e in evs_mcp
            )
            p_acts = await repositories.list_pending_actions(s, th.thread_id, status="pending")
            assert any(a.tool_name == "create_machine" for a in p_acts)

        # 6. End-to-end Harness Switch: oar -> pydantic_ai AND pydantic_ai -> oar!
        admit_cfg.clear()
        admit_cfg.update(
            {
                "harness_type": "pydantic_ai",
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
            }
        )
        admit_hash = "cfg_switched_builtin"
        async with pg_database.session() as s:
            await repositories.update_thread(
                s, th.thread_id, harness_config={"type": "pydantic_ai"}
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="SWITCH_TO_BUILTIN_TRIGGER"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_sw1 = await repositories.claim_pending_threads(
                s, worker_id="wk_sw1", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_sw1 = await runner.run_turn(th.thread_id, c_sw1[0].fencing_token)
        assert out_sw1.status == "completed" and out_sw1.harness_type == "pydantic_ai"
        assert len(dummy_gw.calls) == 1
        sw1_payload = json.dumps(dummy_gw.calls[-1])
        assert "Initial OAR context message" in sw1_payload
        assert sw1_payload.count("SWITCH_TO_BUILTIN_TRIGGER") == 1
        async with pg_database.session() as s:
            ckpt_sw1 = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_sw1 is not None
            assert ckpt_sw1.locality == "control_plane"
            assert ckpt_sw1.harness_type == "pydantic_ai"
            evs_sw1 = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=250)
            assert any(
                e.event_type == "harness_switched"
                and e.payload_json.get("harness_type") == "pydantic_ai"
                for e in evs_sw1
            )

        # Now switch back pydantic_ai -> oar!
        admit_cfg.clear()
        admit_cfg.update({"harness_type": "oar"})
        admit_hash = "cfg_switched_back_oar"
        async with pg_database.session() as s:
            await repositories.update_thread(
                s, th.thread_id, harness_config={"type": "oar", "oar_runtime": "claude-code"}
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="user_1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text="SWITCH_BACK_TO_OAR_TRIGGER"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_sw2 = await repositories.claim_pending_threads(
                s, worker_id="wk_sw2", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_sw2 = await runner.run_turn(th.thread_id, c_sw2[0].fencing_token)
        assert out_sw2.status == "completed" and out_sw2.harness_type == "oar"
        sw2_prompt = shared_state["prompts"][-1][1]["text"]
        assert "Switched back to pydantic_ai cleanly!" in sw2_prompt
        assert sw2_prompt.count("SWITCH_BACK_TO_OAR_TRIGGER") == 1
        async with pg_database.session() as s:
            ckpt_sw2 = await repositories.get_latest_checkpoint(s, th.thread_id)
            assert ckpt_sw2 is not None
            assert ckpt_sw2.locality == "machine_local"
            assert ckpt_sw2.harness_type == "oar"
            evs_sw2 = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=300)
            assert any(
                e.event_type == "harness_switched"
                and e.payload_json.get("harness_type") == "oar"
                for e in evs_sw2
            )
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 4. Real Go voltagent-transportd + Reverse-H2 + OarTurnDriver E2E Test
# ---------------------------------------------------------------------------


def _is_under_home(path: Path) -> bool:
    raw_home = os.environ.get("HOME", "").strip()
    if not raw_home:
        return False
    return path.resolve().is_relative_to(Path(raw_home).resolve())


def _create_dir_outside_home(prefix: str) -> tempfile.TemporaryDirectory[str]:
    for base in (Path("/tmp"), Path("/var/tmp")):
        if base.is_dir() and not _is_under_home(base):
            return tempfile.TemporaryDirectory(prefix=prefix, dir=str(base))
    return tempfile.TemporaryDirectory(prefix=prefix)


@pytest.fixture(scope="module")
def built_transportd_binary() -> Iterator[Path]:
    """Compile the real Go ``kapy`` binary (embedding transportd) once for OAR E2E tests."""
    go_bin = shutil.which("go")
    if go_bin is None:
        pytest.skip("Go toolchain not found on PATH")
    if not (KAPY_DAEMON_GO_DIR / "go.mod").is_file():
        pytest.skip(f"Go kapy daemon directory missing at {KAPY_DAEMON_GO_DIR}")
    with _create_dir_outside_home("va-oar-bin-") as tmp:
        out_path = Path(tmp) / "kapy"
        proc = subprocess.run(
            [go_bin, "build", "-o", str(out_path), "./cmd/kapy"],
            cwd=str(KAPY_DAEMON_GO_DIR),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(f"Failed to compile kapy daemon binary:\n{proc.stderr}")
        yield out_path


@pytest.mark.asyncio
async def test_real_go_transportd_oar_driver_end_to_end_with_reverse_h2_mcp(
    pg_database: Database,
    redis_client: RedisClient,
    built_transportd_binary: Path,
) -> None:
    """Real Go transportd OAR session calling Python /mcp/runtime over Reverse-H2."""
    with _create_dir_outside_home("va-oar-e2e-") as raw_root:
        root = Path(raw_root)
        runner_script = root / "e2e-oar-runner.py"
        runner_script.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys
import urllib.request

def emit(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
    sys.stdout.flush()

def call_runtime_mcp(method, params, req_id, session_id=None):
    url = os.environ["VOLTAGENT_MCP_RUNTIME_URL"]
    token = open(os.environ["VOLTAGENT_TUNNEL_TOKEN_FILE"], encoding="utf-8").read().strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    body = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        sid = resp.headers.get("Mcp-Session-Id")
        data = json.loads(resp.read().decode("utf-8"))
        return data, sid

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") == "prompt":
        _init_res, mcp_sid = call_runtime_mcp(
            "initialize",
            {"protocolVersion": "2025-03-26", "clientInfo": {"name": "e2e-oar", "version": "1"}},
            1,
        )
        tool_res, _ = call_runtime_mcp(
            "tools/call",
            {"name": "list_channel_members", "arguments": {}},
            2,
            session_id=mcp_sid,
        )
        member_payload = tool_res.get("result", {}).get("content", [{}])[0].get("text", "")
        emit(
            {
                "type": "text_delta",
                "text": f"MCP_OK:{member_payload}",
                "harness_session_id": "real_go_hs_1",
            }
        )
        emit({"type": "turn_ended"})
        sys.exit(0)
""",
            encoding="utf-8",
        )
        runner_script.chmod(runner_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)

        profile = MachineBackendProfile(
            profile_id="local-oar-real",
            backend="local",
            transport_dial_mode="local_uds",
            control_port=0,
            local_root=str(root / "machines"),
            oar_sessions_root=str(root / "harness-sessions"),
            transportd_binary=str(built_transportd_binary),
            transportd_args=("daemon",),
            oar_runner_cmd=str(runner_script),
            oar_landlock=False,
            readiness_timeout_seconds=15.0,
        )
        backend = OpenSolMachineBackend("local", default_profile=profile, prefer_opensol=False)
        registry = MachineBackendRegistry()
        registry.register(backend)
        artifact_store = LocalFsArtifactStore(data_dir=root / "artifacts")

        handle: MachineHandle | None = None
        oar_driver: OarTurnDriver | None = None
        tool_executor: VoltAgentRuntimeToolExecutor | None = None

        try:
            async with pg_database.session() as session:
                rg = await repositories.create_resource_group(session, namespace="ns_go_oar")
                ch = await repositories.create_channel(
                    session,
                    resource_group_id=rg.resource_group_id,
                    initial_members=[("user", "user_go", "chat_user")],
                )
                handle = await backend.create(
                    MachineCreateSpec(
                        machine_id="mc_go_oar_1",
                        namespace="ns_go_oar",
                        resource_group_id=rg.resource_group_id,
                        backend_type="local",
                    )
                )
                mc = await repositories.create_machine(
                    session,
                    resource_group_id=rg.resource_group_id,
                    backend_type="local",
                    machine_ref=handle.to_machine_ref(),
                    machine_id=handle.machine_id,
                )
                th = await repositories.create_thread(
                    session,
                    resource_group_id=rg.resource_group_id,
                    channel_id=ch.channel_id,
                    addressing_mode="implicit_default_recipient",
                    harness_config={"type": "oar", "oar_runtime": "e2e-py"},
                )
                await repositories.mount_machine(
                    session,
                    thread_id=th.thread_id,
                    machine_id=mc.machine_id,
                    alias="host",
                    permissions="rw",
                    is_execution_host=True,
                )
                await session.commit()

            router = MessageRouter(redis_client)
            egress = EgressGate(router=router, redis=redis_client)
            pending_gate = PendingActionGate(database=pg_database, router=router)
            tool_executor = VoltAgentRuntimeToolExecutor(
                database=pg_database,
                egress_gate=egress,
                pending_action_gate=pending_gate,
                machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
                artifact_store=artifact_store,
            )
            oar_driver = OarTurnDriver(
                database=pg_database,
                registry=registry,
                tool_executor=tool_executor,
                artifact_store=artifact_store,
                redis=redis_client,
            )
            runner = ThreadLoopRunner(
                database=pg_database,
                redis=redis_client,
                admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
                model_gateway=_DummyModelGateway(),
                egress_gate=egress,
                tool_executor=tool_executor,
                pending_action_gate=pending_gate,
                oar_driver=oar_driver,
            )

            async with pg_database.session() as session:
                dlv = await router.deliver(
                    session,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="external_actor", id="user_go"),
                        to_actor=ActorRef(kind="thread", id=th.thread_id),
                        content=MessageContent(text="Inspect channel members over Reverse-H2!"),
                    ),
                )
                await session.commit()
            await router.publish_notifications(dlv)

            async with pg_database.session() as session:
                claimed = await repositories.claim_pending_threads(
                    session, worker_id="wk_go_oar", batch_size=1, lease_ttl_seconds=30
                )
                await session.commit()

            outcome = await asyncio.wait_for(
                runner.run_turn(th.thread_id, claimed[0].fencing_token),
                timeout=20.0,
            )
            assert outcome.status == "completed"
            assert outcome.committed_message_id is not None

            async with pg_database.session() as session:
                msgs = await repositories.list_channel_messages(
                    session, ch.channel_id, after_seq=0, limit=20
                )
                replies = [m for m in msgs if m.from_id == th.thread_id]
                assert len(replies) == 1
                assert replies[0].body_text.startswith("MCP_OK:")
                assert th.thread_id in replies[0].body_text

                ckpt = await repositories.get_latest_checkpoint(session, th.thread_id)
                assert ckpt is not None
                assert ckpt.locality == "machine_local"
                assert ckpt.harness_session_id == "real_go_hs_1"
                assert ckpt.host_machine_id == mc.machine_id

                # Verify real Reverse-H2 /mcp/runtime call persisted two-phase ToolEffect AND
                # tool_call / tool_result ThreadEvents with source="runtime_mcp"!
                effects = await repositories.list_tool_effects(session, th.thread_id)
                assert any(
                    e.tool_name == "list_channel_members" and e.status == "completed"
                    for e in effects
                )
                go_evs = await repositories.list_thread_events(
                    session, th.thread_id, after_seq=0, limit=100
                )
                assert any(
                    e.event_type == "tool_call"
                    and e.payload_json.get("source") == "runtime_mcp"
                    and e.payload_json.get("tool_name") == "list_channel_members"
                    for e in go_evs
                )
                assert any(
                    e.event_type == "tool_result"
                    and e.payload_json.get("source") == "runtime_mcp"
                    and e.payload_json.get("tool_name") == "list_channel_members"
                    and e.payload_json.get("status") == "completed"
                    for e in go_evs
                )

            endpoint = await backend.get_control_endpoint(handle)
            async with TransportdControlClient(endpoint) as td:
                assert await td.healthz() is True
        finally:
            if oar_driver is not None:
                await oar_driver.aclose()
            if tool_executor is not None:
                await tool_executor.aclose()
            if handle is not None:
                await backend.destroy(handle)
            await backend.aclose()
