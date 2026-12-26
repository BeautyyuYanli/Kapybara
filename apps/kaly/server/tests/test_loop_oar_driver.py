"""Integration and real Go ``kapy daemon`` E2E tests for ``OarTurnDriver``.

Covers Required Test Coverage #5 and Rework P1 #2/#3/#7:
- True concurrent per-Thread tunnel isolation on a single shared ``OarTurnDriver``
  (barrier-synchronized simultaneous turns proving tearing down Thread A's tunnel
  never affects Thread B's active tunnel or MCP sessions).
- Hot session resumption (``harness_session_id``), ``machine_local`` checkpoint columns,
  coarse ``ToolEffect`` events, and ``finally`` teardown on both success and failure.
- Two-phase ``ToolEffect`` persistence + ``tool_call`` / ``tool_result`` events on
  OAR ``/mcp/runtime`` ``tools/call``, policy ``deny`` enforcement via MCP, and 2-mount
  ``remote_machine_exec`` policy exposure.
- Concurrent mid-turn ``steer`` (consuming ``SwitchboardInboxItem`` & advancing
  ``ChannelMember.last_consumed_seq``), ``supports_mid_turn_steer=False``, pre-turn & mid-turn
  ``compact``, ``cancel(force)`` + ``input_dropped`` + ``egress_gate.abort_turn``,
  ``drain_event`` (``worker_draining``), ``interrupt`` (no partial commit + pending work
  preserved), runner crash (``exit_code=1`` on ``session_closed``), ``revocation_check ->
  admission_denied``, ``missing_execution_host``, and ``VIOLATION_HOLD`` recovery/exhaustion.
- Host ``MachineLostError`` PG checkpoint invalidation (``state="invalidated"``,
  ``host_machine_id=None``) + replacement ``rw`` host ``harness_session_rebuilt`` +
  ``rebuilt_context_text``, idle ``rebuild_context`` seeding next OAR turn, and
  harness switch ``oar -> pydantic_ai``.
- Real compiled Go ``kapy daemon`` ``/v1/oar/sessions/*`` + Reverse-H2 tunnel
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
from sqlmodel import col, select

from kaly.egress.router import ActorRef, DeliverInput, MessageContent
from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from kaly.loop.checkpoint import claim_and_record_next_batch
from kaly.loop.oar_driver import OarTurnDriver
from kaly.loop.runner import ThreadLoopRunner
from kaly.loop.tools import KalyRuntimeToolExecutor
from kaly.machine.backend import (
    ControlEndpoint,
    DaemonDialConfig,
    DaemonDialMode,
    ExecResult,
    MachineBackendProfile,
    MachineCapabilities,
    MachineCreateSpec,
    MachineHandle,
    MachineInspectResult,
    MachineLostError,
)
from kaly.machine.daemon_client import (
    DaemonCapabilities,
    MachineDaemonClient,
    OarEvent,
    OarSessionDescriptor,
    TunnelDescriptor,
)
from kaly.machine.opensol_runtime import OpenSolMachineRuntime
from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.plumbing import AdmissionGuard
from kaly.spi.protocols import AdmissionDeniedError, AdmissionRequest, AdmissionResult
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.models import SwitchboardInboxItem
from kaly.storage.redis import RedisClient, channel_stream_key, thread_control_key
from kaly.transport.context import TUNNEL_SCOPE_KEY, TunnelContext
from kaly.transport.reverse_h2 import ASGIApp, TunnelDialConfig

from .conftest import make_switchboard_stack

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

    def capabilities(
        self,
        *,
        profile: MachineBackendProfile | None = None,
        ownership_mode: Any = None,
    ) -> MachineCapabilities:
        del profile, ownership_mode
        return MachineCapabilities(
            ownership_mode="managed",
            sleep_behavior="never",
            supports_keep_awake=False,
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
        self, handle: MachineHandle, *, dial_mode: DaemonDialMode | None = None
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
    """Fake ``MachineDaemonClient`` recording lifecycle and scripted OAR events."""

    def __init__(
        self,
        *,
        events_by_thread: Mapping[str, list[OarEvent]] | None = None,
        default_events: Sequence[OarEvent] = (),
        fail_after_prompt: bool = False,
        hold_until_abort: bool = False,
        hold_events_by_thread: Mapping[str, tuple[asyncio.Event, asyncio.Event]] | None = None,
        prompt_gate: tuple[asyncio.Event, asyncio.Event] | None = None,
        follow_up_events: Sequence[OarEvent] = (),
        shared_state: dict[str, Any],
        oar_enabled: bool = True,
    ) -> None:
        self._events_by_thread = dict(events_by_thread or {})
        self._default_events = list(default_events)
        self._fail_after_prompt = fail_after_prompt
        self._hold_until_abort = hold_until_abort
        self._hold_events_by_thread = dict(hold_events_by_thread or {})
        self._prompt_gate = prompt_gate
        self._follow_up_events = list(follow_up_events)
        self._state = shared_state
        self._oar_enabled = oar_enabled
        self._session_to_thread: dict[str, str] = {}
        self._abort_events: dict[str, asyncio.Event] = {}
        self._prompt_count: dict[str, int] = {}
        self._prompt_received: dict[str, asyncio.Event] = {}

    async def get_capabilities(self) -> DaemonCapabilities:
        self._state.setdefault("capabilities_checks", 0)
        self._state["capabilities_checks"] += 1
        return DaemonCapabilities(
            app_name="kapy-daemon",
            tunnel_enabled=True,
            proxy_uds_enabled=True,
            files_enabled=True,
            files_mode="rw",
            oar_enabled=self._oar_enabled,
        )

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
            session_dir=f"/var/lib/kaly/harness-sessions/{thread_id}",
            pid=4242,
            pgid=4242,
            status="running",
        )

    async def oar_prompt(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        self._state.setdefault("command_log", []).append("prompt")
        self._state.setdefault("prompts", []).append((session_id, dict(payload)))
        self._prompt_count[session_id] = self._prompt_count.get(session_id, 0) + 1
        if self._prompt_gate is not None:
            entered, release = self._prompt_gate
            entered.set()
            await release.wait()
        if session_id in self._prompt_received:
            self._prompt_received[session_id].set()
        return True

    async def oar_steer(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        self._state.setdefault("command_log", []).append("steer")
        self._state.setdefault("steers", []).append((session_id, dict(payload)))
        steer_ev = self._state.get("on_steer_event")
        if isinstance(steer_ev, asyncio.Event):
            steer_ev.set()
        return True

    async def oar_compact(self, session_id: str, payload: Mapping[str, Any] | None = None) -> bool:
        self._state.setdefault("command_log", []).append("compact")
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
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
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
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        th_b = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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
    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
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
        switchboard=sb.switchboard,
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
        switchboard=sb.switchboard,
        admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
        model_gateway=_DummyModelGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
    )

    try:
        async with pg_database.session() as session:
            for tid, msg in ((th_a.thread_id, "Run A"), (th_b.thread_id, "Run B")):
                await router.deliver(
                    session,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{tid}",),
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
            assert ckpt.session_dir == f"/var/lib/kaly/harness-sessions/{th_a.thread_id}"

            effects = await repositories.list_tool_effects(session, th_a.thread_id)
            assert len(effects) == 1 and effects[0].status == "completed"

        # Hot session resumption on Thread A: second turn passes harness_session_id="hs_claude_42".
        release_a.set()
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th_a.thread_id}",),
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
            switchboard=sb.switchboard,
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
            switchboard=sb.switchboard,
            admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
            model_gateway=_DummyModelGateway(),
            egress_gate=egress,
            tool_executor=tool_executor,
            oar_driver=oar_driver_err,
        )
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th_b.thread_id}",),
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
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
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
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
            harness_config={"type": "oar", "oar_runtime": "claude-code"},
        )
        await session.commit()

    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
    )

    def _make_oar_runner(
        client_factory: Any,
        *,
        admit: _SimpleAdmission | None = None,
        max_egress_retries: int = 2,
        db_control_poll_interval_seconds: float = 1.0,
    ) -> tuple[ThreadLoopRunner, OarTurnDriver]:
        h2_log: list[tuple[str, str]] = []
        drv = OarTurnDriver(
            database=pg_database,
            switchboard=sb.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=artifact_store,
            redis=redis_client,
            db_control_poll_interval_seconds=db_control_poll_interval_seconds,
            control_client_factory=client_factory,
            tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
                cfg, app, ctx, h2_log
            ),
            max_egress_retries=max_egress_retries,
        )
        rnr = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            switchboard=sb.switchboard,
            admission_guard=AdmissionGuard(admit or _SimpleAdmission({"harness_type": "oar"})),
            model_gateway=_DummyModelGateway(),
            egress_gate=egress,
            tool_executor=tool_executor,
            oar_driver=drv,
        )
        return rnr, drv

    async def _deliver_and_claim_tid(tid: str, text: str) -> int:
        async with pg_database.session() as s:
            dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{tid}",),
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

        # B. Mid-turn steer + compact + force cancel (+ abort delta, input_dropped, no commit).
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

            # High-priority mid-turn steer message -> consumed & forwarded to oar_steer!
            async with pg_database.session() as s:
                steer_dlv = await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="OAR_STEER_MESSAGE_BODY"),
                        priority_hint="high",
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

            # Enqueue a pending message that must be dropped on force cancel!
            async with pg_database.session() as s:
                await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="Will be dropped on force cancel"),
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
            and f.get("stream_id") == out_b.turn_id
            and isinstance(f.get("delta"), dict)
            and f["delta"].get("kind") == "abort"
            for f in ch_frames_b
        )
        async with pg_database.session() as s:
            th_after = await repositories.get_thread(s, th.thread_id)
            assert th_after is not None
            assert th_after.status == "interrupted"
            cms = await repositories.list_thread_channels(s, th.thread_id)
            cm_after = next((m for m in cms if m.channel_id == ch.channel_id), None)
            assert cm_after is not None and cm_after.last_consumed_seq >= steer_seq
            msgs = await repositories.list_channel_messages(s, ch.channel_id, after_seq=0)
            assert not any("Partial uncommitted" in m.body_text for m in msgs)
            evs = await repositories.list_thread_events(s, th.thread_id, after_seq=0, limit=100)
            assert any(e.event_type == "input_dropped" and e.turn_id == out_b.turn_id for e in evs)
        await drv_ctrl.aclose()

        # B2. Cooperative cancel on OAR preserves queued inbox work -> idle + complete!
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="PRESERVED_AFTER_TURN_ON_COOP"),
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
            await sb.switchboard.drop_pending_items(
                s, f"thread:{th.thread_id}", drop_reason="test_cleanup"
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

        # D. Mid-turn steer in OAR propagates BOTH hop_count and user trigger sink_context
        #    into final SwitchboardEgressGate commit.
        async with pg_database.session() as s:
            await repositories.upsert_channel_member(
                s,
                channel_id=ch.channel_id,
                actor_kind="bot",
                actor_id="oar_peer_bot",
                role="member",
                auto_wake=True,
            )
            await repositories.upsert_channel_member(
                s,
                channel_id=ch.channel_id,
                actor_kind="thread",
                actor_id=th.thread_id,
                role="member",
                wake_priority="high",
            )
            await s.commit()

        steer_entered = asyncio.Event()
        steer_release = asyncio.Event()
        st_steer: dict[str, Any] = {
            "on_steer_event": asyncio.Event(),
        }
        rnr_steer, drv_steer = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nOAR steered final reply"},
                        raw_data="{}",
                    ),
                    OarEvent(
                        seq=2,
                        event_type="turn_ended",
                        data={"usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4}},
                        raw_data="{}",
                    ),
                ],
                hold_events_by_thread={th.thread_id: (steer_entered, steer_release)},
                shared_state=st_steer,
            )
        )
        # D1: Plain-text commit after mid-turn steer (bot hop=5 + user follow-up) ->
        # verifies BOTH min_hop_count=6 AND steered user trigger_messages_by_channel!
        async with pg_database.session() as s:
            init_oar_dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Initial OAR bot wake"),
                    min_hop_count=1,
                ),
            )
            await s.commit()
        await router.publish_notifications(init_oar_dlv)
        async with pg_database.session() as s:
            c_oar_st = await repositories.claim_pending_threads(
                s, worker_id="wk_oar_steer", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        task_steer = asyncio.create_task(
            rnr_steer.run_turn(th.thread_id, c_oar_st[0].fencing_token)
        )
        await asyncio.wait_for(steer_entered.wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)

        async with pg_database.session() as s:
            bot_steer_dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="High-hop OAR bot steer"),
                    min_hop_count=5,
                ),
            )
            user_steer_dlv = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="User steer follow-up"),
                ),
            )
            await s.commit()
        await router.publish_notifications(bot_steer_dlv)
        await router.publish_notifications(user_steer_dlv)
        await asyncio.wait_for(st_steer["on_steer_event"].wait(), timeout=5.0)

        _, active_meta_d1 = next(iter(drv_steer._active_turns.items()))
        assert any(
            x.get("hop_count") == 5 for x in active_meta_d1.state.all_sink_contexts
        )
        steer_release.set()
        out_steer = await asyncio.wait_for(task_steer, timeout=5.0)
        assert out_steer.status == "completed"
        assert out_steer.committed_message_id is not None
        async with pg_database.session() as s:
            committed_oar = await repositories.get_channel_message(
                s, out_steer.committed_message_id
            )
            assert committed_oar is not None
            assert committed_oar.body_text == "OAR steered final reply"
            assert committed_oar.hop_count == 6
            assert committed_oar.reply_to == user_steer_dlv.message.message_id

        # D2: Live /mcp/runtime `reply` tool call mid-turn after steer receives updated
        # `min_hop_count=6` via `_ToolEffectRecordingExecutor`!
        steer_entered.clear()
        steer_release.clear()
        st_steer["on_steer_event"].clear()
        async with pg_database.session() as s:
            init_d2 = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Second OAR bot wake"),
                    min_hop_count=1,
                ),
            )
            await s.commit()
        await router.publish_notifications(init_d2)
        async with pg_database.session() as s:
            c_d2 = await repositories.claim_pending_threads(
                s, worker_id="wk_oar_steer2", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        task_d2 = asyncio.create_task(rnr_steer.run_turn(th.thread_id, c_d2[0].fencing_token))
        await asyncio.wait_for(steer_entered.wait(), timeout=5.0)
        await _wait_for_control_sub(redis_client, th.thread_id)
        async with pg_database.session() as s:
            steer_d2 = await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Escalated steer for MCP reply"),
                    min_hop_count=5,
                ),
            )
            await s.commit()
        await router.publish_notifications(steer_d2)
        await asyncio.wait_for(st_steer["on_steer_event"].wait(), timeout=5.0)

        active_tid, active_meta = next(iter(drv_steer._active_turns.items()))
        assert any(
            x.get("hop_count") == 5 for x in active_meta.state.all_sink_contexts
        )
        mcp_reply = await drv_steer._recording_executor.call_tool(
            TunnelContext(
                tunnel_id=active_tid,
                namespace=rg.namespace,
                resource_group_id=rg.resource_group_id,
                thread_id=th.thread_id,
                machine_id=mc.machine_id,
                turn_id="turn_oar_d2_mcp",
                fencing_token=c_d2[0].fencing_token,
            ),
            "reply",
            {"source_id": f"channel:{ch.channel_id}", "content": "OAR MCP reply after steer"},
        )
        assert mcp_reply["delivered"] is True
        async with pg_database.session() as s:
            mcp_msg = await repositories.get_channel_message(
                s, str(mcp_reply["external_message_id"])
            )
            assert mcp_msg is not None and mcp_msg.hop_count == 6
        steer_release.set()
        out_d2 = await asyncio.wait_for(task_d2, timeout=5.0)
        assert out_d2.status == "completed"
        await drv_steer.aclose()

        # D3: DB fallback mid-run steer when redis=None (no Redis Pub/Sub nudge at all!).
        steer_entered.clear()
        steer_release.clear()
        st_db_steer: dict[str, Any] = {"on_steer_event": asyncio.Event()}
        h2_log_nr: list[tuple[str, str]] = []
        stack_no_redis = make_switchboard_stack(None)
        tool_exec_nr = KalyRuntimeToolExecutor(
            database=pg_database,
            switchboard=stack_no_redis.switchboard,
            egress_gate=stack_no_redis.egress_gate,
            machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
            artifact_store=artifact_store,
            redis=None,
        )
        drv_nr = OarTurnDriver(
            database=pg_database,
            switchboard=stack_no_redis.switchboard,
            registry=registry,
            tool_executor=tool_exec_nr,
            artifact_store=artifact_store,
            redis=None,
            db_control_poll_interval_seconds=0.02,
            control_client_factory=lambda _ep: FakeControlClient(  # type: ignore[arg-type,return-value]
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nDB-fallback steered reply"},
                        raw_data="{}",
                    ),
                    OarEvent(
                        seq=2,
                        event_type="turn_ended",
                        data={"usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}},
                        raw_data="{}",
                    ),
                ],
                hold_events_by_thread={th.thread_id: (steer_entered, steer_release)},
                shared_state=st_db_steer,
            ),
            tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
                cfg, app, ctx, h2_log_nr
            ),
        )
        rnr_nr = ThreadLoopRunner(
            database=pg_database,
            redis=None,
            switchboard=stack_no_redis.switchboard,
            admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
            model_gateway=_DummyModelGateway(),
            egress_gate=stack_no_redis.egress_gate,
            tool_executor=tool_exec_nr,
            oar_driver=drv_nr,
        )
        try:
            async with pg_database.session() as s:
                await stack_no_redis.router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="Start OAR without Redis"),
                        min_hop_count=1,
                    ),
                )
                await s.commit()
            async with pg_database.session() as s:
                c_d3 = await repositories.claim_pending_threads(
                    s, worker_id="wk_oar_steer_nr", batch_size=1, lease_ttl_seconds=30
                )
                await s.commit()
            task_d3 = asyncio.create_task(rnr_nr.run_turn(th.thread_id, c_d3[0].fencing_token))
            await asyncio.wait_for(steer_entered.wait(), timeout=5.0)

            # Enqueue high-priority steer purely in PostgreSQL (zero Redis publish!).
            async with pg_database.session() as s:
                user_nr_steer = await stack_no_redis.router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="DB fallback mid-run steer!"),
                        priority_hint="high",
                    ),
                )
                await s.commit()

            await asyncio.wait_for(st_db_steer["on_steer_event"].wait(), timeout=5.0)
            assert any("DB fallback mid-run steer!" in str(x) for x in st_db_steer["steers"])
            steer_release.set()
            out_d3 = await asyncio.wait_for(task_d3, timeout=5.0)
            assert out_d3.status == "completed"
            assert out_d3.committed_message_id is not None
            async with pg_database.session() as s:
                msg_d3 = await repositories.get_channel_message(s, out_d3.committed_message_id)
                assert msg_d3 is not None
                assert msg_d3.reply_to == user_nr_steer.message.message_id
        finally:
            await drv_nr.aclose()
            await tool_exec_nr.aclose()

        # D4: Startup-race `high` item pending BEFORE td.oar_prompt completes must be steered
        # strictly AFTER oar_prompt (recorded daemon command order == ["prompt", "steer"]).
        prompt_entered_d4 = asyncio.Event()
        prompt_release_d4 = asyncio.Event()
        stream_entered_d4 = asyncio.Event()
        stream_release_d4 = asyncio.Event()
        st_d4: dict[str, Any] = {"on_steer_event": asyncio.Event()}
        rnr_d4, drv_d4 = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": f"@to: channel:{ch.channel_id}\nPrompt-ordered reply"},
                        raw_data="{}",
                    ),
                    OarEvent(
                        seq=2,
                        event_type="turn_ended",
                        data={"usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}},
                        raw_data="{}",
                    ),
                ],
                prompt_gate=(prompt_entered_d4, prompt_release_d4),
                hold_events_by_thread={th.thread_id: (stream_entered_d4, stream_release_d4)},
                shared_state=st_d4,
            ),
            db_control_poll_interval_seconds=0.02,
        )
        try:
            async with pg_database.session() as s:
                await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="bot", id="oar_peer_bot"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="Initial wake before prompt gate"),
                        min_hop_count=1,
                    ),
                )
                await s.commit()
            async with pg_database.session() as s:
                c_d4 = await repositories.claim_pending_threads(
                    s, worker_id="wk_oar_d4", batch_size=1, lease_ttl_seconds=30
                )
                await s.commit()
            task_d4 = asyncio.create_task(rnr_d4.run_turn(th.thread_id, c_d4[0].fencing_token))
            await asyncio.wait_for(prompt_entered_d4.wait(), timeout=5.0)
            await _wait_for_control_sub(redis_client, th.thread_id)

            # Enqueue a `high` steer item + Redis steer nudge WHILE td.oar_prompt is in flight!
            async with pg_database.session() as s:
                race_dlv = await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="STARTUP_RACE_HIGH_STEER"),
                        priority_hint="high",
                    ),
                )
                race_inb_id = race_dlv.deliveries[0].inbox_id
                await s.commit()
            await router.publish_notifications(race_dlv)

            # Let multiple DB poll ticks pass while oar_prompt has not yet completed:
            # zero oar_steer calls may fire before oar_prompt completes!
            await asyncio.sleep(0.06)
            assert st_d4["command_log"] == ["prompt"]
            assert "steers" not in st_d4
            async with pg_database.session() as s:
                inb_before = await s.get(SwitchboardInboxItem, race_inb_id)
                assert inb_before is not None and inb_before.status == "pending"

            # Completing oar_prompt arms prompt_dispatched -> startup-race steer fires immediately!
            prompt_release_d4.set()
            await asyncio.wait_for(st_d4["on_steer_event"].wait(), timeout=5.0)
            assert st_d4["command_log"] == ["prompt", "steer"]
            steers_d4 = st_d4.get("steers") or []
            assert any("STARTUP_RACE_HIGH_STEER" in str(x) for x in steers_d4)

            stream_release_d4.set()
            out_d4 = await asyncio.wait_for(task_d4, timeout=5.0)
            assert out_d4.status == "completed"
        finally:
            await drv_d4.aclose()

        # Reset wake_priority back to normal for subsequent sections.
        async with pg_database.session() as s:
            await repositories.upsert_channel_member(
                s,
                channel_id=ch.channel_id,
                actor_kind="thread",
                actor_id=th.thread_id,
                role="member",
                wake_priority="normal",
            )
            await s.commit()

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
        # non-vacuous supports_mid_turn_steer=False (pending SwitchboardInboxItem stays pending).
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

        # G3. supports_mid_turn_steer=False with a real high-priority SwitchboardInboxItem:
        # neither oar_steer is called nor is the pending SwitchboardInboxItem consumed!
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="MUST_REMAIN_PENDING_NO_STEER"),
                    priority_hint="high",
                ),
            )
            ns_dlv_id = ns_dlv.deliveries[0].inbox_id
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
            still_pending = (
                (
                    await s.execute(
                        select(SwitchboardInboxItem).where(
                            col(SwitchboardInboxItem.endpoint_id) == f"thread:{th.thread_id}",
                            col(SwitchboardInboxItem.status) == "pending",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert any(d.inbox_id == ns_dlv_id and d.status == "pending" for d in still_pending)
            await sb.switchboard.drop_pending_items(
                s, f"thread:{th.thread_id}", drop_reason="test_cleanup"
            )
            th_ns = await repositories.get_thread(s, th.thread_id)
            assert th_ns is not None
            th_ns.has_pending_work = False
            await s.commit()
        await drv_ns.aclose()

        # G4. Standalone compact with supports_mid_turn_steer=True & supports_compact=True:
        # a `high` inbox item arriving during standalone compact MUST NOT be consumed or steered,
        # must emit zero `input_ingested` events for the compact turn, and must leave
        # `has_pending_work=True` on lease release so the next full turn handles it!
        async with pg_database.session() as s:
            await repositories.update_thread(
                s,
                th.thread_id,
                harness_config={
                    "type": "oar",
                    "oar_runtime": "claude-code",
                    "capabilities": {"supports_mid_turn_steer": True, "supports_compact": True},
                },
            )
            await repositories.create_control_signal(
                s, thread_id=th.thread_id, kind="compact", wake_thread=True
            )
            await s.commit()
        compact_entered_g4 = asyncio.Event()
        compact_release_g4 = asyncio.Event()
        st_g4: dict[str, Any] = {}
        rnr_g4, drv_g4 = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="context_compacted",
                        data={"harness_session_id": "hs_compacted_g4"},
                        raw_data="{}",
                    )
                ],
                hold_events_by_thread={th.thread_id: (compact_entered_g4, compact_release_g4)},
                shared_state=st_g4,
            ),
            db_control_poll_interval_seconds=0.02,
        )
        try:
            async with pg_database.session() as s:
                claimed_g4 = await repositories.claim_pending_threads(
                    s, worker_id="wk_g4_cmp", batch_size=1, lease_ttl_seconds=30
                )
                await s.commit()
            assert [t.thread_id for t in claimed_g4] == [th.thread_id]
            task_g4 = asyncio.create_task(
                rnr_g4.run_turn(th.thread_id, claimed_g4[0].fencing_token)
            )
            await asyncio.wait_for(compact_entered_g4.wait(), timeout=5.0)
            await _wait_for_control_sub(redis_client, th.thread_id)

            # Deliver a `high` inbox item + Redis steer nudge during standalone compact!
            async with pg_database.session() as s:
                g4_dlv = await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text="HIGH_DURING_STANDALONE_COMPACT"),
                        priority_hint="high",
                    ),
                )
                g4_inb_id = g4_dlv.deliveries[0].inbox_id
                await s.commit()
            await router.publish_notifications(g4_dlv)
            await redis_client.publish_thread_control(
                th.thread_id, {"type": "steer", "text": "IGNORED_DURING_STANDALONE_COMPACT"}
            )
            # Wait across multiple DB fallback poll ticks before completing compaction.
            await asyncio.sleep(0.06)
            compact_release_g4.set()

            out_g4 = await asyncio.wait_for(task_g4, timeout=5.0)
            assert out_g4.status == "completed"
            assert st_g4["command_log"] == ["compact"]
            assert st_g4.get("steers") is None
            assert st_g4.get("prompts") is None

            async with pg_database.session() as s:
                inb_g4 = await s.get(SwitchboardInboxItem, g4_inb_id)
                assert inb_g4 is not None and inb_g4.status == "pending"
                evs_g4 = await repositories.list_thread_events(
                    s, th.thread_id, after_seq=0, limit=200
                )
                assert not any(
                    e.event_type == "input_ingested" and e.turn_id == out_g4.turn_id
                    for e in evs_g4
                )
                th_g4 = await repositories.get_thread(s, th.thread_id)
                assert th_g4 is not None
                assert th_g4.status == "idle"
                assert th_g4.has_pending_work is True

                # Clean up pending item for section H.
                await sb.switchboard.drop_pending_items(
                    s, f"thread:{th.thread_id}", drop_reason="test_cleanup"
                )
                th_g4.has_pending_work = False
                await s.commit()
        finally:
            await drv_g4.aclose()

        # H. VIOLATION_HOLD recovery (unauthorized @to target -> second prompt -> DONE) & exhaust.
        st_v1: dict[str, Any] = {}
        rnr_v1, drv_v1 = _make_oar_runner(
            lambda _ep: FakeControlClient(
                default_events=[
                    OarEvent(
                        seq=1,
                        event_type="text_delta",
                        data={"text": "@to: channel:ch_unauthorized\nUnauthorized text"},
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
                        data={"text": "@to: channel:ch_unauthorized\nStill unauthorized"},
                        raw_data="{}",
                    ),
                    OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
                ],
                follow_up_events=[
                    OarEvent(
                        seq=3,
                        event_type="text_delta",
                        data={"text": "@to: channel:ch_unauthorized\nBad again"},
                        raw_data="{}",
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
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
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
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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

    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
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
        switchboard=sb.switchboard,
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
        "tool_policies": {"create_machine": "deny"},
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
        switchboard=sb.switchboard,
        admission_guard=AdmissionGuard(_DynamicAdmission()),
        model_gateway=dummy_gw,
        egress_gate=egress,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
    )

    try:
        # 1. Seed initial OAR machine_local checkpoint on mc_host_1.
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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
        #    with single-copy triggering message cleanly!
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="First turn after idle rebuild"),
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

        # Follow-up turn consumes a subsequent message once without duplicating earlier turn!
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="OAR_FOLLOWUP_TURN_MSG"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c5_def = await repositories.claim_pending_threads(
                s, worker_id="wk_r5_def", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert len(c5_def) == 1
        out_def = await runner.run_turn(th.thread_id, c5_def[0].fencing_token)
        assert out_def.status == "completed"
        def_prompt = shared_state["prompts"][-1][1]["text"]
        assert def_prompt.count("OAR_FOLLOWUP_TURN_MSG") == 1
        assert "First turn after idle rebuild" not in def_prompt

        # 5. Live /mcp/runtime verification inside an active FakeTunnelClient turn (no private
        #    _active_turns injection): verifies ToolEffect, tool_call/tool_result ThreadEvents
        #    with origin="runtime_mcp", binary deny policy, and 2-mount remote_machine_exec.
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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

                # Tool call #2: policy="deny" returns policy_denied cleanly.
                r_deny = await client.post(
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
                assert r_deny.status_code == 200
                deny_res = r_deny.json()["result"]
                assert deny_res["isError"] is True
                assert json.loads(deny_res["content"][0]["text"])["error"] == "policy_denied"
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
                and e.payload_json.get("origin") == "runtime_mcp"
                and e.payload_json.get("tool_name") == "remote_machine_exec"
                for e in evs_mcp
            )
            assert any(
                e.event_type == "tool_result"
                and e.turn_id == out_mcp.turn_id
                and e.payload_json.get("tool_name") == "remote_machine_exec"
                and e.payload_json.get("status") == "completed"
                for e in evs_mcp
            )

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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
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
# 4. Real Go kapy daemon + Reverse-H2 + OarTurnDriver E2E Test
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
def built_daemon_binary() -> Iterator[Path]:
    """Compile the real Go ``kapy`` binary (embedding kaly-machine) once for OAR E2E tests."""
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
async def test_real_go_daemon_oar_driver_end_to_end_with_reverse_h2_mcp(
    pg_database: Database,
    redis_client: RedisClient,
    built_daemon_binary: Path,
) -> None:
    """Real Go kapy daemon OAR session calling Python /mcp/runtime over Reverse-H2."""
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
    url = os.environ["KALY_MCP_RUNTIME_URL"]
    token = open(os.environ["KALY_TUNNEL_TOKEN_FILE"], encoding="utf-8").read().strip()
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
        sources_res, _ = call_runtime_mcp(
            "tools/call",
            {"name": "list_sources", "arguments": {}},
            2,
            session_id=mcp_sid,
        )
        sources_payload = sources_res.get("result", {}).get("content", [{}])[0].get("text", "")
        machines_res, _ = call_runtime_mcp(
            "tools/call",
            {"name": "list_attached_machines", "arguments": {}},
            3,
            session_id=mcp_sid,
        )
        machines_payload = machines_res.get("result", {}).get("content", [{}])[0].get("text", "")
        emit(
            {
                "type": "text_delta",
                "text": f"MCP_OK:{sources_payload}|{machines_payload}",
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
            ownership_mode="managed",
            daemon_dial=DaemonDialConfig(
                mode="local_uds",
                port=0,
                daemon_binary=str(built_daemon_binary),
                daemon_args=("daemon",),
                oar_sessions_root=str(root / "harness-sessions"),
                oar_runner_cmd=str(runner_script),
            ),
            local_root=str(root / "machines"),
            readiness_timeout_seconds=15.0,
        )
        runtime = OpenSolMachineRuntime(profiles={"local": profile})
        backend = runtime.backend_view("local")
        registry = MachineBackendRegistry(opensol_runtime=runtime)
        artifact_store = LocalFsArtifactStore(data_dir=root / "artifacts")

        handle: MachineHandle | None = None
        oar_driver: OarTurnDriver | None = None
        tool_executor: KalyRuntimeToolExecutor | None = None

        try:
            async with pg_database.session() as session:
                rg = await repositories.create_resource_group(session, namespace="ns_go_oar")
                ch = await repositories.create_channel(
                    session,
                    resource_group_id=rg.resource_group_id,
                    initial_members=[
                        repositories.MemberSpec(
                            actor_kind="user", actor_id="user_go", role="member"
                        )
                    ],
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
                    channel_memberships=[
                        repositories.ChannelMembershipSpec(channel_id=ch.channel_id)
                    ],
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

            sb = make_switchboard_stack(redis_client)
            router = sb.router
            egress = sb.egress_gate
            tool_executor = KalyRuntimeToolExecutor(
                database=pg_database,
                switchboard=sb.switchboard,
                egress_gate=egress,
                machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
                artifact_store=artifact_store,
            )
            oar_driver = OarTurnDriver(
                database=pg_database,
                switchboard=sb.switchboard,
                registry=registry,
                tool_executor=tool_executor,
                artifact_store=artifact_store,
                redis=redis_client,
            )
            runner = ThreadLoopRunner(
                database=pg_database,
                redis=redis_client,
                switchboard=sb.switchboard,
                admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
                model_gateway=_DummyModelGateway(),
                egress_gate=egress,
                tool_executor=tool_executor,
                oar_driver=oar_driver,
            )

            async with pg_database.session() as session:
                dlv = await router.deliver(
                    session,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="user_go"),
                        to=(f"thread:{th.thread_id}",),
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
                assert f"channel:{ch.channel_id}" in replies[0].body_text
                assert mc.machine_id in replies[0].body_text

                ckpt = await repositories.get_latest_checkpoint(session, th.thread_id)
                assert ckpt is not None
                assert ckpt.locality == "machine_local"
                assert ckpt.harness_session_id == "real_go_hs_1"
                assert ckpt.host_machine_id == mc.machine_id

                # Verify real Reverse-H2 /mcp/runtime call persisted two-phase ToolEffect AND
                # tool_call / tool_result ThreadEvents with origin="runtime_mcp"!
                effects = await repositories.list_tool_effects(session, th.thread_id)
                assert any(
                    e.tool_name == "list_sources" and e.status == "completed"
                    for e in effects
                )
                go_evs = await repositories.list_thread_events(
                    session, th.thread_id, after_seq=0, limit=100
                )
                assert any(
                    e.event_type == "tool_call"
                    and e.payload_json.get("origin") == "runtime_mcp"
                    and e.payload_json.get("tool_name") == "list_sources"
                    for e in go_evs
                )
                assert any(
                    e.event_type == "tool_result"
                    and e.payload_json.get("tool_name") == "list_sources"
                    and e.payload_json.get("status") == "completed"
                    for e in go_evs
                )

            endpoint = await backend.get_control_endpoint(handle)
            async with MachineDaemonClient(endpoint) as td:
                assert await td.healthz() is True
        finally:
            if oar_driver is not None:
                await oar_driver.aclose()
            if tool_executor is not None:
                await tool_executor.aclose()
            if handle is not None:
                await backend.destroy(handle)
            await runtime.aclose()


@pytest.mark.asyncio
async def test_oar_disabled_capabilities_fail_closed_tool_effect_compact_and_host_switch_isolation(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Verify P1-7 (oar_disabled), P1-8 (ToolEffect), P1-13 (compact), P2-7 (host switch/fork)."""
    shared_state: dict[str, Any] = {}
    h2_log: list[tuple[str, str]] = []
    oar_enabled_flag = {"value": False}

    fake_backend = FakeOarBackend()
    registry = MachineBackendRegistry()
    registry.register(fake_backend)
    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "oar_edge_art")

    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
    )

    on_turn_mcp_call = {"triggered": False}

    mcp_entered = asyncio.Event()
    mcp_done = asyncio.Event()
    hold_thread_ids: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}

    def _on_tunnel_start(client_obj: FakeTunnelClient) -> None:
        if not on_turn_mcp_call["triggered"]:
            return
        on_turn_mcp_call["triggered"] = False

        async def _mcp_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
            scope = dict(scope)
            scope[TUNNEL_SCOPE_KEY] = client_obj.tunnel_context
            await client_obj.asgi_app(scope, receive, send)

        async def _call_fail_closed_mcp() -> None:
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=_mcp_asgi),  # type: ignore[arg-type]
                    base_url="http://tunnel.local",
                ) as http:
                    r_init = await http.post(
                        "/mcp/runtime",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26"},
                        },
                        headers={"Accept": "application/json"},
                    )
                    sid = r_init.headers["mcp-session-id"]
                    r_call = await http.post(
                        "/mcp/runtime",
                        headers={"Mcp-Session-Id": sid, "Accept": "application/json"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "machine_files_write",
                                "arguments": {
                                    "machine": "ro_aux",
                                    "path": "x.txt",
                                    "content": "deny",
                                },
                            },
                        },
                    )
                    shared_state["mcp_error_resp"] = r_call.json()
            finally:
                mcp_done.set()

        asyncio.get_running_loop().create_task(_call_fail_closed_mcp())

    default_events = [
        OarEvent(
            seq=1,
            event_type="session_started",
            data={"harness_session_id": "hs_edge_1"},
            raw_data=json.dumps({"harness_session_id": "hs_edge_1"}),
        ),
        OarEvent(
            seq=2,
            event_type="agent_message",
            data={"text": "oar-edge-done"},
            raw_data=json.dumps({"text": "oar-edge-done"}),
        ),
        OarEvent(
            seq=3,
            event_type="turn_completed",
            data={"harness_session_id": "hs_edge_1"},
            raw_data=json.dumps({"harness_session_id": "hs_edge_1"}),
        ),
    ]

    def _control_factory(_ep: ControlEndpoint) -> FakeControlClient:
        return FakeControlClient(
            default_events=default_events,
            hold_events_by_thread=dict(hold_thread_ids),
            shared_state=shared_state,
            oar_enabled=oar_enabled_flag["value"],
        )

    def _tunnel_factory(
        dial_cfg: TunnelDialConfig, asgi_app: ASGIApp, tunnel_ctx: TunnelContext
    ) -> FakeTunnelClient:
        return FakeTunnelClient(
            dial_cfg, asgi_app, tunnel_ctx, h2_log, on_start=_on_tunnel_start
        )

    oar_driver = OarTurnDriver(
        database=pg_database,
        switchboard=sb.switchboard,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=artifact_store,
        redis=redis_client,
        control_client_factory=_control_factory,  # type: ignore[arg-type]
        tunnel_client_factory=_tunnel_factory,  # type: ignore[arg-type]
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=sb.switchboard,
        admission_guard=AdmissionGuard(
            _SimpleAdmission(
                {
                    "harness_type": "oar",
                    "tool_policies": {"machine_files_write": "allow"},
                }
            )
        ),
        model_gateway=_DummyModelGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
    )

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_oar_edge")
            ch = await repositories.create_channel(
                s,
                resource_group_id=rg.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            h1 = await fake_backend.create(
                MachineCreateSpec(
                    machine_id="mc_oar_h1",
                    namespace="ns_oar_edge",
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_oar",
                )
            )
            h2 = await fake_backend.create(
                MachineCreateSpec(
                    machine_id="mc_oar_h2",
                    namespace="ns_oar_edge",
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_oar",
                )
            )
            h_ro = await fake_backend.create(
                MachineCreateSpec(
                    machine_id="mc_oar_ro",
                    namespace="ns_oar_edge",
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_oar",
                )
            )
            for h in (h1, h2, h_ro):
                await repositories.create_machine(
                    s,
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_oar",
                    machine_ref=h.to_machine_ref(),
                    machine_id=h.machine_id,
                )
            th_a = await repositories.create_thread(
                s,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
                harness_config={"type": "oar", "oar_runtime": "fake"},
            )
            await repositories.mount_machine(
                s,
                thread_id=th_a.thread_id,
                machine_id="mc_oar_h1",
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
            await repositories.mount_machine(
                s,
                thread_id=th_a.thread_id,
                machine_id="mc_oar_ro",
                alias="ro_aux",
                permissions="ro",
            )
            await s.commit()

        # 1. P1-7: oar.enabled=False -> clean turn_failed(reason="oar_disabled") & lease released!
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_a.thread_id}",),
                    content=MessageContent(text="try with disabled oar"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_dis = await repositories.claim_pending_threads(
                s, worker_id="wk_dis", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_dis = await runner.run_turn(th_a.thread_id, c_dis[0].fencing_token)
        assert out_dis.status == "failed"
        assert out_dis.reason == "oar_disabled"
        assert shared_state.get("created_sessions", []) == []
        async with pg_database.session() as s:
            th_row = await repositories.get_thread(s, th_a.thread_id)
            assert th_row is not None and th_row.lease_owner is None

        # 2. P1-8: Enable OAR + fail-closed /mcp/runtime -> isError=True & ToolEffect(failed)!
        oar_enabled_flag["value"] = True
        on_turn_mcp_call["triggered"] = True
        hold_thread_ids[th_a.thread_id] = (mcp_entered, mcp_done)
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_a.thread_id}",),
                    content=MessageContent(text="run with enabled oar"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_ok = await repositories.claim_pending_threads(
                s, worker_id="wk_ok", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_ok = await runner.run_turn(th_a.thread_id, c_ok[0].fencing_token)
        hold_thread_ids.clear()
        assert out_ok.status == "completed"
        await asyncio.wait_for(mcp_done.wait(), timeout=5.0)
        assert shared_state["mcp_error_resp"]["result"]["isError"] is True
        async with pg_database.session() as s:
            effects = await repositories.list_tool_effects(s, th_a.thread_id)
            assert any(
                e.tool_name == "machine_files_write" and e.status == "failed" for e in effects
            )

        # 3. P1-13: Unmount ro_aux + run standalone OAR compact -> digest MUST NOT advance so next
        #    normal prompt still receives Removed since last turn for ro_aux!
        async with pg_database.session() as s:
            await repositories.unmount_machine(s, thread_id=th_a.thread_id, machine_id="mc_oar_ro")
            await repositories.create_control_signal(
                s, thread_id=th_a.thread_id, kind="compact", wake_thread=True
            )
            await s.commit()
        async with pg_database.session() as s:
            c_cmp = await repositories.claim_pending_threads(
                s, worker_id="wk_cmp", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_cmp = await runner.run_turn(th_a.thread_id, c_cmp[0].fencing_token)
        assert out_cmp.status == "completed"

        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_a.thread_id}",),
                    content=MessageContent(text="post-compact turn"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_after = await repositories.claim_pending_threads(
                s, worker_id="wk_after", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_after = await runner.run_turn(th_a.thread_id, c_after[0].fencing_token)
        assert out_after.status == "completed"
        prompt_after_compact = shared_state["prompts"][-1][1]["text"]
        assert "Removed since last turn:" in prompt_after_compact
        assert 'alias="ro_aux"' in prompt_after_compact

        # 4. P2-7: Switch execution host mc_oar_h1 -> mc_oar_h2 -> host_machine_changed rebuild!
        async with pg_database.session() as s:
            await repositories.unmount_machine(s, thread_id=th_a.thread_id, machine_id="mc_oar_h1")
            await repositories.mount_machine(
                s,
                thread_id=th_a.thread_id,
                machine_id="mc_oar_h2",
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_a.thread_id}",),
                    content=MessageContent(text="switched execution host"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_sw = await repositories.claim_pending_threads(
                s, worker_id="wk_sw", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_sw = await runner.run_turn(th_a.thread_id, c_sw[0].fencing_token)
        assert out_sw.status == "completed"
        assert shared_state["created_sessions"][-1]["harness_session_id"] == ""
        async with pg_database.session() as s:
            evs_sw = await repositories.list_thread_events(
                s, th_a.thread_id, after_seq=0, limit=200
            )
            assert any(e.event_type == "harness_session_rebuilt" for e in evs_sw)

        # 5. P2-7: Forked child mounted on Thread B starts fresh OAR session (never inherits A)!
        async with pg_database.session() as s:
            h_fork = await fake_backend.create(
                MachineCreateSpec(
                    machine_id="mc_oar_fork_child",
                    namespace="ns_oar_edge",
                    resource_group_id=rg.resource_group_id,
                    backend_type="fake_oar",
                )
            )
            await repositories.create_machine(
                s,
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
                machine_ref=h_fork.to_machine_ref(),
                machine_id=h_fork.machine_id,
                parent_machine_id="mc_oar_h2",
            )
            th_b = await repositories.create_thread(
                s,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
                harness_config={"type": "oar", "oar_runtime": "fake"},
            )
            await repositories.mount_machine(
                s,
                thread_id=th_b.thread_id,
                machine_id=h_fork.machine_id,
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_b.thread_id}",),
                    content=MessageContent(text="hello forked child"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            c_b = await repositories.claim_pending_threads(
                s, worker_id="wk_b", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out_b = await runner.run_turn(th_b.thread_id, c_b[0].fencing_token)
        assert out_b.status == "completed"
        assert shared_state["created_sessions"][-1]["thread_id"] == th_b.thread_id
        assert shared_state["created_sessions"][-1]["harness_session_id"] == ""
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()


@pytest.mark.asyncio
async def test_oar_driver_opensol_runtime_lease_tls_transport_errors_and_zero_delta(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P1-9: Real OpenSolMachineRuntime acquire/release, tls_ca ssl_context, errors & zero-delta."""
    import ssl
    from datetime import UTC, datetime, timedelta

    import websockets.exceptions as ws_exceptions
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from kaly.machine.backend import MachineUnavailableError

    # Generate a valid self-signed PEM CA cert to verify ControlEndpoint.tls_ca -> SSLContext.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "kaly-test-ca")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(days=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    ca_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    # Lightweight OpenSOL runtime backed by real local profile (daemon_dial=none, overridden ep).
    local_root = tmp_path / "oar_p19_local"
    local_prof = MachineBackendProfile(
        profile_id="prof_oar_p19",
        backend="local",
        ownership_mode="managed",
        opensol_config={},
        local_root=str(local_root),
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"local": local_prof},
        default_local_root=str(local_root),
    )

    endpoint_behavior: dict[str, Any] = {
        "mode": "ok",
        "tls_ca": ca_pem,
    }
    observed_dial_cfgs: list[TunnelDialConfig] = []
    lease_active_during_turn: list[bool] = []
    aborted_turns: list[tuple[str, str]] = []

    async def _custom_get_control_endpoint(
        handle: MachineHandle, *, dial_mode: DaemonDialMode | None = None
    ) -> ControlEndpoint:
        del dial_mode
        mode = endpoint_behavior["mode"]
        if mode == "lost":
            raise MachineLostError(f"lost {handle.machine_id}")
        if mode == "unavailable":
            raise MachineUnavailableError(f"unavail {handle.machine_id}")
        if mode == "cancel":
            raise asyncio.CancelledError()
        if mode == "boom":
            raise RuntimeError("unexpected get_control_endpoint failure")
        return ControlEndpoint(
            control_url=str(endpoint_behavior.get("control_url") or "https://127.0.0.1:8780"),
            control_token="tok_p19",
            dial_mode="direct_http",
            tls_ca=endpoint_behavior.get("tls_ca"),
        )

    runtime.get_control_endpoint = _custom_get_control_endpoint  # type: ignore[method-assign]
    registry = MachineBackendRegistry(opensol_runtime=runtime)

    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    orig_abort_turn = egress.abort_turn

    turn_failed_seen_before_abort: list[tuple[str, str, bool]] = []

    async def _spy_abort_turn(
        endpoint_id: str,
        stream_id: str,
        reason: str = "aborted",
    ) -> Any:
        # P2-7: Verify turn_failed ThreadEvent is ALREADY committed in PG BEFORE abort_turn runs!
        thread_id = endpoint_id.removeprefix("thread:")
        async with pg_database.session() as spy_s:
            spy_events = await repositories.list_thread_events(spy_s, thread_id, limit=200)
        has_committed_failed = any(
            ev.event_type == "turn_failed"
            and ev.turn_id == stream_id
            and ev.payload_json.get("reason") == reason
            for ev in spy_events
        )
        turn_failed_seen_before_abort.append((stream_id, reason, has_committed_failed))
        aborted_turns.append((stream_id, reason))
        return await orig_abort_turn(endpoint_id, stream_id, reason=reason)

    egress.abort_turn = _spy_abort_turn  # type: ignore[method-assign]
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "art_p19")
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=art_store,
    )

    shared_state: dict[str, Any] = {}
    client_mode: dict[str, Any] = {"oar_enabled": True, "stream_error": None, "h2_error": None}

    class _P19ControlClient:
        def __init__(self, _ep: ControlEndpoint) -> None:
            self._sid = "oar_p19_sess"

        async def aclose(self) -> None:
            return None

        async def get_capabilities(self) -> DaemonCapabilities:
            return DaemonCapabilities(
                app_name="kaly-machine",
                tunnel_enabled=True,
                proxy_uds_enabled=False,
                files_enabled=True,
                files_mode="rw",
                oar_enabled=bool(client_mode["oar_enabled"]),
            )

        async def create_tunnel(self, *, thread_id: str, machine_id: str) -> TunnelDescriptor:
            return TunnelDescriptor(
                tunnel_id=f"tun_{thread_id}",
                token_file="/tmp/tok",
                proxy_url="http://127.0.0.1:9999",
                proxy_uds="",
                created_at="2026-12-17T00:00:00Z",
            )

        async def delete_tunnel(self, tunnel_id: str) -> None:
            del tunnel_id

        async def create_oar_session(
            self,
            *,
            thread_id: str,
            tunnel_id: str,
            oar_runtime: str,
            harness_session_id: str = "",
            cwd: str = "",
            env: Mapping[str, str] | None = None,
        ) -> OarSessionDescriptor:
            del oar_runtime, harness_session_id, cwd, env
            return OarSessionDescriptor(
                session_id=self._sid,
                thread_id=thread_id,
                tunnel_id=tunnel_id,
                session_dir="/tmp/oar_p19",
                pid=101,
                pgid=101,
                status="running",
            )

        async def delete_oar_session(self, session_id: str, *, cleanup: bool = False) -> None:
            del session_id, cleanup

        async def oar_prompt(self, session_id: str, payload: Mapping[str, Any]) -> None:
            shared_state.setdefault("prompts", []).append((session_id, dict(payload)))

        async def oar_abort(self, session_id: str) -> None:
            del session_id

        async def stream_oar_events(self, session_id: str) -> AsyncIterator[OarEvent]:
            del session_id
            # Record whether OpenSolMachineRuntime holds an active lease during the OAR turn!
            lease_active_during_turn.append(runtime.has_active_lease(host_handle.machine_id))
            err = client_mode.get("stream_error")
            if err is not None:
                if err == "cancel":
                    raise asyncio.CancelledError()
                raise err
            yield OarEvent(
                seq=1,
                event_type="text_delta",
                data={"text": "ok-p19", "harness_session_id": "hs_p19"},
                raw_data="{}",
            )
            yield OarEvent(
                seq=2,
                event_type="turn_ended",
                data={"harness_session_id": "hs_p19"},
                raw_data="{}",
            )

    class _P19TunnelClient:
        def __init__(
            self, dial_cfg: TunnelDialConfig, _app: ASGIApp, _ctx: TunnelContext
        ) -> None:
            observed_dial_cfgs.append(dial_cfg)

        async def start(self) -> None:
            err = client_mode.get("h2_error")
            if err is not None:
                raise err

        async def aclose(self) -> None:
            return None

    oar_driver = OarTurnDriver(
        database=pg_database,
        switchboard=sb.switchboard,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=art_store,
        redis=redis_client,
        control_client_factory=_P19ControlClient,  # type: ignore[arg-type]
        tunnel_client_factory=_P19TunnelClient,  # type: ignore[arg-type]
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=sb.switchboard,
        admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
        model_gateway=None,  # type: ignore[arg-type]
        egress_gate=egress,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
    )

    host_handle = await runtime.create(
        MachineCreateSpec(
            machine_id="mc_oar_p19",
            namespace="ns_p19",
            resource_group_id="rg_p19",
            backend_type="local",
        )
    )

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(
                s, namespace="ns_p19", resource_group_id="rg_p19"
            )
            ch = await repositories.create_channel(
                s,
                resource_group_id=rg.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th = await repositories.create_thread(
                s,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
                harness_config={"type": "oar", "oar_runtime": "fake"},
            )
            await repositories.create_machine(
                s,
                resource_group_id=rg.resource_group_id,
                backend_type="local",
                machine_ref=host_handle.to_machine_ref(),
                machine_id=host_handle.machine_id,
            )
            await repositories.mount_machine(
                s,
                thread_id=th.thread_id,
                machine_id=host_handle.machine_id,
                alias="host",
                permissions="rw",
                is_execution_host=True,
            )
            await s.commit()

        async def _deliver_and_run(text: str) -> Any:
            async with pg_database.session() as s:
                await router.deliver(
                    s,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=ActorRef(kind="user", id="u1"),
                        to=(f"thread:{th.thread_id}",),
                        content=MessageContent(text=text),
                    ),
                )
                await s.commit()
            async with pg_database.session() as s:
                claimed = await repositories.claim_pending_threads(
                    s, worker_id="wk_p19", batch_size=1, lease_ttl_seconds=30
                )
                await s.commit()
            return await runner.run_turn(th.thread_id, claimed[0].fencing_token)

        # 1. Normal completion: lease active during turn, released after, tls_ca -> SSLContext!
        out1 = await _deliver_and_run("turn-1")
        assert out1.status == "completed"
        assert lease_active_during_turn[-1] is True
        assert runtime.has_active_lease(host_handle.machine_id) is False
        assert observed_dial_cfgs[-1].ssl_context is not None
        assert isinstance(observed_dial_cfgs[-1].ssl_context, ssl.SSLContext)
        prompt_t1 = shared_state["prompts"][-1][1]["text"]
        assert '<machine_state_update reason="initial_mounts">' in prompt_t1

        # 2. Zero-delta unchanged turn on OAR: NO <machine_state_update> re-injected!
        out2 = await _deliver_and_run("turn-2-unchanged")
        assert out2.status == "completed"
        assert "<machine_state_update" not in shared_state["prompts"][-1][1]["text"]
        assert runtime.has_active_lease(host_handle.machine_id) is False

        # 3. oar_disabled -> failed & lease released cleanly!
        client_mode["oar_enabled"] = False
        out_dis = await _deliver_and_run("turn-oar-disabled")
        assert out_dis.status == "failed" and out_dis.reason == "oar_disabled"
        assert runtime.has_active_lease(host_handle.machine_id) is False
        client_mode["oar_enabled"] = True

        # 4. Transient httpx/Timeout/WS/MachineDaemonError/SSL errors -> failed, abort_turn,
        #    turn_failed committed BEFORE abort_turn, and membership last_consumed_seq preserved!
        from kaly.machine.backend import MachineDaemonError

        async with pg_database.session() as s:
            cms_before = await repositories.list_thread_channels(s, th.thread_id)
            cm_before_errs = next((m for m in cms_before if m.channel_id == ch.channel_id), None)
            assert cm_before_errs is not None
            seq_before_errs = cm_before_errs.last_consumed_seq

        for err_kind, exc_obj, expected_reason in (
            ("stream_error", httpx.ConnectError("conn refused"), "oar_transport_error"),
            ("stream_error", TimeoutError("sse timeout"), "oar_transport_timeout"),
            (
                "stream_error",
                MachineDaemonError("daemon overloaded", status_code=503, code="daemon_busy"),
                "daemon_busy",
            ),
            (
                "h2_error",
                ws_exceptions.InvalidStatus(httpx.Response(502)),  # type: ignore[arg-type]
                "oar_tunnel_error",
            ),
            (
                "h2_error",
                ssl.SSLError("[SSL: WRONG_VERSION_NUMBER] wrong version number"),
                "oar_tls_error",
            ),
        ):
            client_mode["stream_error"] = None
            client_mode["h2_error"] = None
            client_mode[err_kind] = exc_obj
            aborts_before = len(aborted_turns)
            out_err = await _deliver_and_run(f"turn-{expected_reason}")
            assert out_err.status == "failed"
            assert out_err.reason == expected_reason
            assert len(aborted_turns) == aborts_before + 1
            assert turn_failed_seen_before_abort[-1][1] == expected_reason
            assert turn_failed_seen_before_abort[-1][2] is True
            assert runtime.has_active_lease(host_handle.machine_id) is False
        client_mode["stream_error"] = None
        client_mode["h2_error"] = None

        # Verify persisted turn_failed ThreadEvents & preserved member.last_consumed_seq!
        async with pg_database.session() as s:
            events = await repositories.list_thread_events(s, th.thread_id, limit=200)
            cms_after = await repositories.list_thread_channels(s, th.thread_id)
            cm_after_errs = next((m for m in cms_after if m.channel_id == ch.channel_id), None)
            assert cm_after_errs is not None
            assert cm_after_errs.last_consumed_seq >= seq_before_errs + 5
        failed_reasons = [
            e.payload_json.get("reason") for e in events if e.event_type == "turn_failed"
        ]
        assert "daemon_busy" in failed_reasons
        assert "oar_transport_error" in failed_reasons
        assert "oar_tls_error" in failed_reasons

        # 4b. P2-4 & P3-1: ws:// endpoint with tls_ca MUST NOT attach ssl_context (avoids
        #     ValueError); invalid & non-ASCII tls_ca on wss:// fail cleanly with oar_tls_error!
        endpoint_behavior["control_url"] = "http://127.0.0.1:8780"
        out_ws = await _deliver_and_run("turn-ws-no-ssl")
        assert out_ws.status == "completed"
        assert observed_dial_cfgs[-1].ws_url.startswith("ws://")
        assert observed_dial_cfgs[-1].ssl_context is None

        endpoint_behavior["control_url"] = "https://127.0.0.1:8780"
        prev_ca = endpoint_behavior["tls_ca"]
        for bad_ca in ("NOT-A-VALID-PEM", "非ASCII证书内容"):
            endpoint_behavior["tls_ca"] = bad_ca
            aborts_before_tls = len(aborted_turns)
            out_bad_tls = await _deliver_and_run(f"turn-bad-tls-{len(bad_ca)}")
            assert out_bad_tls.status == "failed"
            assert out_bad_tls.reason == "oar_tls_error"
            assert len(aborted_turns) == aborts_before_tls + 1
            assert turn_failed_seen_before_abort[-1][1] == "oar_tls_error"
            assert turn_failed_seen_before_abort[-1][2] is True
            assert runtime.has_active_lease(host_handle.machine_id) is False
        endpoint_behavior["tls_ca"] = prev_ca

        # 5. CancelledError mid-stream releases lease cleanly!
        client_mode["stream_error"] = "cancel"
        async with pg_database.session() as s:
            th_row = await repositories.get_thread(s, th.thread_id)
            assert th_row is not None
        with pytest.raises(asyncio.CancelledError):
            await oar_driver.execute_turn(
                thread=th_row,
                fencing_token=99,
                turn_id="turn_cancel_mid",
                admission=AdmissionResult(config_hash="cfg", runtime_config={}),
                tool_policies={},
                inbound_prompt="cancel mid stream",
                checkpoint=None,
                rebuilt_context_text=None,
                egress_gate=egress,
                sources_by_id={},
                authorized_source_ids=(),
                default_source_id=None,
                control_queue=asyncio.Queue(),
            )
        assert runtime.has_active_lease(host_handle.machine_id) is False
        client_mode["stream_error"] = None

        # 6. get_control_endpoint failures (MachineError, MachineLostError, CancelledError, boom)
        #    NEVER leak an acquired lease!
        for mode, expected_exc in (
            ("unavailable", None),
            ("lost", None),
            ("cancel", asyncio.CancelledError),
            ("boom", RuntimeError),
        ):
            endpoint_behavior["mode"] = mode
            if expected_exc is not None:
                with pytest.raises(expected_exc):
                    await oar_driver.execute_turn(
                        thread=th_row,
                        fencing_token=99,
                        turn_id=f"turn_ep_{mode}",
                        admission=AdmissionResult(config_hash="cfg", runtime_config={}),
                        tool_policies={},
                        inbound_prompt="test ep err",
                        checkpoint=None,
                        rebuilt_context_text=None,
                        egress_gate=egress,
                        sources_by_id={},
                        authorized_source_ids=(),
                        default_source_id=None,
                        control_queue=asyncio.Queue(),
                    )
            else:
                res_ep = await oar_driver.execute_turn(
                    thread=th_row,
                    fencing_token=99,
                    turn_id=f"turn_ep_{mode}",
                    admission=AdmissionResult(config_hash="cfg", runtime_config={}),
                    tool_policies={},
                    inbound_prompt="test ep err",
                    checkpoint=None,
                    rebuilt_context_text=None,
                    egress_gate=egress,
                    sources_by_id={},
                    authorized_source_ids=(),
                    default_source_id=None,
                    control_queue=asyncio.Queue(),
                )
                assert res_ep.status == "failed"
            assert runtime.has_active_lease(host_handle.machine_id) is False
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()
        await runtime.destroy(host_handle)
        await registry.aclose()


@pytest.mark.asyncio
async def test_reverse_h2_tunnel_client_real_self_signed_wss_tls_ca(tmp_path: Path) -> None:
    """P2-10: ReverseH2TunnelClient dials real self-signed wss:// with tls_ca and rejects none."""
    import contextlib
    import ipaddress
    import ssl
    from datetime import UTC, datetime, timedelta

    import websockets
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from kaly.transport.reverse_h2 import ReverseH2TunnelClient, TunnelDialConfig

    # Generate an ephemeral self-signed certificate for 127.0.0.1.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    cert_file = tmp_path / "server.crt"
    key_file = tmp_path / "server.key"
    cert_file.write_bytes(cert_pem)
    key_file.write_bytes(key_pem)

    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    connected_ev = asyncio.Event()

    async def _ws_handler(websocket: Any) -> None:
        connected_ev.set()
        with contextlib.suppress(Exception):
            await websocket.wait_closed()

    async def _noop_asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        del scope, receive, send

    dummy_ctx = TunnelContext(
        tunnel_id="tun_wss",
        namespace="ns_wss",
        resource_group_id="rg_wss",
        thread_id="th_wss",
        machine_id="mc_wss",
        fencing_token=1,
    )

    async with websockets.serve(_ws_handler, "127.0.0.1", 0, ssl=server_ssl) as ws_srv:
        port = ws_srv.sockets[0].getsockname()[1]
        wss_url = f"wss://127.0.0.1:{port}/v1/tunnels/tun_wss/stream"

        # 1. Without tls_ca: self-signed cert MUST fail TLS verification!
        bad_client = ReverseH2TunnelClient(
            TunnelDialConfig(
                ws_url=wss_url,
                control_token="tok_wss",
                ssl_context=None,
            ),
            asgi_app=_noop_asgi,
            tunnel_context=dummy_ctx,
        )
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                await bad_client.start(connect_timeout=3.0)
            assert not connected_ev.is_set()
        finally:
            await bad_client.aclose()

        # 2. With tls_ca -> ssl.create_default_context(cadata=...): handshake succeeds cleanly!
        client_ssl = ssl.create_default_context(cadata=cert_pem.decode("ascii"))
        good_client = ReverseH2TunnelClient(
            TunnelDialConfig(
                ws_url=wss_url,
                control_token="tok_wss",
                ssl_context=client_ssl,
            ),
            asgi_app=_noop_asgi,
            tunnel_context=dummy_ctx,
        )
        await good_client.start(connect_timeout=3.0)
        try:
            await asyncio.wait_for(connected_ev.wait(), timeout=3.0)
        finally:
            await good_client.aclose()


@pytest.mark.asyncio
async def test_oar_missing_checkpoint_crash_recovery_and_unfolded_transcript_catchup(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Verify OAR missing_checkpoint crash recovery (non-noop) & unfolded transcript folding."""
    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    fake_backend = FakeOarBackend()
    registry = MachineBackendRegistry()
    registry.register(fake_backend)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_oar_unfold")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
        handle = await fake_backend.create(
            MachineCreateSpec(
                machine_id="mc_oar_unfold",
                namespace="ns_oar_unfold",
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
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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
        await session.commit()

    sb = make_switchboard_stack(redis_client)
    router = sb.router
    egress = sb.egress_gate
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=sb.switchboard,
        egress_gate=egress,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
    )
    shared_state: dict[str, Any] = {}
    h2_log: list[tuple[str, str]] = []
    oar_driver = OarTurnDriver(
        database=pg_database,
        switchboard=sb.switchboard,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=artifact_store,
        redis=redis_client,
        control_client_factory=lambda _ep: FakeControlClient(  # type: ignore[arg-type,return-value]
            default_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={"text": f"@to: channel:{ch.channel_id}\nOAR acknowledged!"},
                    raw_data="{}",
                ),
                OarEvent(
                    seq=2,
                    event_type="turn_completed",
                    data={"usage": {"input_tokens": 5, "output_tokens": 3}},
                    raw_data="{}",
                ),
            ],
            shared_state=shared_state,
        ),
        tunnel_client_factory=lambda cfg, app, ctx: FakeTunnelClient(  # type: ignore[arg-type,return-value]
            cfg, app, ctx, h2_log
        ),
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=sb.switchboard,
        admission_guard=AdmissionGuard(_SimpleAdmission({"harness_type": "oar"})),
        model_gateway=_DummyModelGateway(),
        egress_gate=egress,
        tool_executor=tool_executor,
        oar_driver=oar_driver,
    )

    try:
        # 1. Simulate OAR first-turn crash right after claim_and_record_next_batch (pre-checkpoint):
        #    thread.last_seq > 0, checkpoint is None, zero pending deliveries remain.
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="OAR_FIRST_TURN_CRASH_INPUT"),
                ),
            )
            await session.commit()
        async with pg_database.session() as session:
            claimed1 = await repositories.claim_pending_threads(
                session, worker_id="wk_oar_dead", batch_size=5, lease_ttl_seconds=30
            )
            tok1 = next(t.fencing_token for t in claimed1 if t.thread_id == th.thread_id)
            await claim_and_record_next_batch(
                session,
                switchboard=sb.switchboard,
                thread_id=th.thread_id,
                expected_token=tok1,
                turn_id="turn_oar_crashed",
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=tok1,
                event_type="worker_lease_expired",
                payload_json={"previous_owner": "wk_oar_dead"},
            )
            await repositories.release_lease(
                session,
                thread_id=th.thread_id,
                expected_token=tok1,
                status="interrupted",
                has_pending_work=True,
            )
            await session.commit()

        async with pg_database.session() as session:
            claimed2 = await repositories.claim_pending_threads(
                session, worker_id="wk_oar_rec", batch_size=5, lease_ttl_seconds=30
            )
            await session.commit()
            tok2 = next(t.fencing_token for t in claimed2 if t.thread_id == th.thread_id)

        out1 = await runner.run_turn(th.thread_id, tok2)
        assert out1.status == "completed"
        assert len(shared_state["prompts"]) == 1
        assert "OAR_FIRST_TURN_CRASH_INPUT" in shared_state["prompts"][0][1]["text"]

        async with pg_database.session() as session:
            evs1 = await repositories.list_thread_events(session, th.thread_id, after_seq=0)
            assert any(
                e.event_type == "context_rebuilt"
                and e.payload_json.get("reason") == "missing_checkpoint"
                for e in evs1
            )
            ckpt1 = await repositories.get_latest_checkpoint(session, th.thread_id)
            assert ckpt1 is not None
            assert ckpt1.locality == "machine_local"
            assert ckpt1.state == "complete"
            assert ckpt1.harness_session_id

            # 2. Append post-checkpoint higher-seq input_ingested & reply_committed!
            th_after1 = await repositories.get_thread(session, th.thread_id)
            assert th_after1 is not None
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=th_after1.fencing_token,
                event_type="input_ingested",
                payload_json={
                    "source_id": f"channel:{ch.channel_id}",
                    "rendered_text": (
                        f"[source: channel:{ch.channel_id} | from: user:user_1]\n"
                        "OAR_UNFOLDED_INPUT_MARKER"
                    ),
                    "items": [],
                },
            )
            ev_unf_out = await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=th_after1.fencing_token,
                event_type="reply_committed",
                payload_json={
                    "source_id": f"channel:{ch.channel_id}",
                    "text": "OAR_UNFOLDED_OUTPUT_MARKER",
                    "attachments": [],
                },
            )
            assert ev_unf_out.seq > ckpt1.last_folded_event_seq
            await session.commit()

        # Turn 2 folds post-checkpoint trajectory events ONCE into OAR prompt & advances watermark.
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="OAR_TURN_2_FOLLOWUP"),
                ),
            )
            await session.commit()
        async with pg_database.session() as session:
            claimed3 = await repositories.claim_pending_threads(
                session, worker_id="wk_oar_t2", batch_size=5, lease_ttl_seconds=30
            )
            await session.commit()
            tok3 = next(t.fencing_token for t in claimed3 if t.thread_id == th.thread_id)

        out2 = await runner.run_turn(th.thread_id, tok3)
        assert out2.status == "completed"
        assert len(shared_state["prompts"]) == 2
        prompt2 = shared_state["prompts"][1][1]["text"]
        assert "OAR_UNFOLDED_INPUT_MARKER" in prompt2
        assert "OAR_UNFOLDED_OUTPUT_MARKER" in prompt2
        assert "OAR_TURN_2_FOLLOWUP" in prompt2

        async with pg_database.session() as session:
            ckpt2 = await repositories.get_latest_checkpoint(session, th.thread_id)
            assert ckpt2 is not None
            assert ckpt2.last_folded_event_seq >= ev_unf_out.seq

        # Turn 3 MUST NOT re-inject the already-folded events!
        async with pg_database.session() as session:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="user_1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="OAR_TURN_3_CLEAN"),
                ),
            )
            await session.commit()
        async with pg_database.session() as session:
            claimed4 = await repositories.claim_pending_threads(
                session, worker_id="wk_oar_t3", batch_size=5, lease_ttl_seconds=30
            )
            await session.commit()
            tok4 = next(t.fencing_token for t in claimed4 if t.thread_id == th.thread_id)

        out3 = await runner.run_turn(th.thread_id, tok4)
        assert out3.status == "completed"
        assert len(shared_state["prompts"]) == 3
        prompt3 = shared_state["prompts"][2][1]["text"]
        assert "OAR_UNFOLDED_INPUT_MARKER" not in prompt3
        assert "OAR_UNFOLDED_OUTPUT_MARKER" not in prompt3
        assert "OAR_TURN_3_CLEAN" in prompt3
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()
