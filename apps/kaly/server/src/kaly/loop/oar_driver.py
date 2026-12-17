"""Worker-side OAR Machine-Hosted Agent Loop driver over Reverse-H2 Transport.

Implements Design 06 §2–3 and Proposal §3.4:
- Owns one Worker-scoped ``TransportRouter`` (holding shared ``LlmProxyApp``,
  ``RuntimeMcpApp``, ``ExternalMcpProxyApp``, ``ArtifactsProxyApp``, and
  optional ``host_asgi_app``) so upstream HTTP connection pools are reused
  across turns and closed once via ``aclose()`` during Worker shutdown.
- Wraps the ``RuntimeToolExecutor`` passed to ``RuntimeMcpApp`` with fenced
  two-phase ``ToolEffect`` persistence (``started`` committed before tool
  invocation -> ``completed`` / ``failed`` after) plus ``tool_call`` /
  ``tool_result`` ``ThreadEvent`` emission.
- Per OAR turn:
  1. Verifies an active mounted ``is_execution_host=True``, ``permissions="rw"``
     Machine on ``thread_id``.
  2. Acquires ``ControlEndpoint`` via ``MachineBackend.get_control_endpoint``
     (handling ``MachineLostError`` honestly by invalidating the
     ``machine_local`` checkpoint and emitting ``machine_lost``).
  3. Allocates a per-Thread ``TransportTunnel`` via ``POST /v1/tunnels``, starts
     a turn-scoped ``ReverseH2TunnelClient`` binding the shared
     ``TransportRouter`` + turn-scoped ``TunnelContext``, and opens/resumes an
     isolated OAR session via ``POST /v1/oar/sessions``.
  4. Streams OAR events through ``TurnStreamFilter`` -> ``EgressGate`` while
     concurrently handling ``steer`` (consuming pending ``InboxDelivery`` rows
     and advancing ``last_consumed_channel_seq``), ``interrupt``, ``compact``,
     ``revocation_check`` (renewing admission), ``cancel``, and ``drain_event``.
  5. Persists ``locality="machine_local"`` ``ThreadCheckpoint`` columns
     directly via ``repositories.save_checkpoint``, aborting uncommitted drafts
     on cancel / drain / interrupt / revocation / runner crash.
  6. In ``finally``, unconditionally tears down ONLY this Thread's
     ``ReverseH2TunnelClient``, clears its ``RuntimeMcpApp`` sessions, deletes
     its OAR process (with ``cleanup=False`` to preserve ``session_dir``),
     deletes its tunnel (``DELETE /v1/tunnels/{tunnel_id}``), and closes
     ``MachineDaemonClient``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import sqlalchemy as sa
import websockets.exceptions as ws_exceptions
from sqlmodel import col

from kaly.egress.gate import EgressGate, TurnStreamFilter
from kaly.egress.router import ActorRef
from kaly.machine.backend import (
    ControlEndpoint,
    MachineDaemonError,
    MachineError,
    MachineHandle,
    MachineLease,
    MachineLostError,
    MachineUnavailableError,
)
from kaly.machine.daemon_client import MachineDaemonClient, OarEvent
from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.protocols import AdmissionResult, ArtifactStore, TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.ids import new_id
from kaly.storage.models import Machine, Thread, ThreadCheckpoint, ThreadMachine
from kaly.storage.redis import RedisClient
from kaly.transport.artifacts_proxy import ArtifactsProxyApp
from kaly.transport.context import (
    ExternalMcpServerConfig,
    ToolPolicyDecision,
    TunnelContext,
)
from kaly.transport.ext_mcp import ExternalMcpProxyApp
from kaly.transport.llm_proxy import LlmProxyApp
from kaly.transport.reverse_h2 import ASGIApp, ReverseH2TunnelClient, TunnelDialConfig
from kaly.transport.router import TransportRouter
from kaly.transport.runtime_mcp import (
    RuntimeMcpApp,
    RuntimeToolExecutor,
    is_tool_error_result,
)

from ._stream import (
    DeltaCoalescer,
    emit_execution_step_committed,
    finalize_turn_stream_filter,
    publish_thinking_delta,
    report_machine_lost,
    touch_machine_last_used,
)
from .checkpoint import (
    format_inbound_channel_message,
    get_thread_channel_role,
    is_message_visible_to_thread,
    list_pending_inbox_deliveries,
    load_channel_messages_by_ids,
    machine_handle_from_row,
    record_tool_effect_finished,
    record_tool_effect_started,
)

logger = logging.getLogger(__name__)

ControlClientFactory = Callable[[ControlEndpoint], MachineDaemonClient]
TunnelClientFactory = Callable[[TunnelDialConfig, ASGIApp, TunnelContext], ReverseH2TunnelClient]
SteerConsumerFn = Callable[[], Awaitable[tuple[list[str], int]]]
RenewAdmissionFn = Callable[[], Awaitable[bool]]


def _default_tunnel_client_factory(
    dial_config: TunnelDialConfig,
    asgi_app: ASGIApp,
    tunnel_context: TunnelContext,
) -> ReverseH2TunnelClient:
    return ReverseH2TunnelClient(
        dial_config,
        asgi_app=asgi_app,
        tunnel_context=tunnel_context,
    )


def parse_external_mcp_servers(
    runtime_config: Mapping[str, Any] | None,
) -> dict[str, ExternalMcpServerConfig]:
    """Parse ``runtime_config["mcp_servers"]`` into ``ExternalMcpServerConfig`` objects."""
    if not isinstance(runtime_config, Mapping):
        return {}
    raw = runtime_config.get("mcp_servers")
    if not isinstance(raw, Mapping):
        return {}
    servers: dict[str, ExternalMcpServerConfig] = {}
    for server_id, entry in raw.items():
        if not isinstance(server_id, str) or not server_id or not isinstance(entry, Mapping):
            continue
        url = entry.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        raw_headers = entry.get("headers")
        headers = (
            {str(k): v for k, v in raw_headers.items() if isinstance(v, str)}
            if isinstance(raw_headers, Mapping)
            else {}
        )
        cred_key_raw = entry.get("credential_key")
        cred_key = (
            cred_key_raw.strip()
            if isinstance(cred_key_raw, str) and cred_key_raw.strip()
            else None
        )
        timeout_raw = entry.get("timeout_seconds", 60.0)
        try:
            timeout = float(timeout_raw)
        except (TypeError, ValueError):
            timeout = 60.0
        servers[server_id] = ExternalMcpServerConfig(
            server_id=server_id,
            url=url.strip(),
            headers=headers,
            credential_key=cred_key,
            timeout_seconds=timeout,
        )
    return servers


@dataclass(frozen=True)
class _ActiveTunnelTurnMeta:
    channel_id: str
    egress_gate: EgressGate
    causation_message_id: str | None


class _ToolEffectRecordingExecutor:
    """Decorator around ``RuntimeToolExecutor`` persisting two-phase ``ToolEffect`` for MCP calls.

    Ensures every OAR ``/mcp/runtime`` ``tools/call`` invocation commits
    ``ToolEffect(status="started")`` BEFORE running the underlying tool and
    commits ``completed`` / ``failed`` plus ``tool_call`` / ``tool_result``
    ``ThreadEvent`` rows afterwards (Design 06 §2.3 & §3.4).
    """

    def __init__(
        self,
        *,
        database: Database,
        inner: RuntimeToolExecutor,
        active_turns: Mapping[str, _ActiveTunnelTurnMeta],
    ) -> None:
        self._database = database
        self._inner = inner
        self._active_turns = active_turns

    def extra_tool_definitions(self) -> list[dict[str, Any]]:
        extra_fn = getattr(self._inner, "extra_tool_definitions", None)
        if callable(extra_fn):
            return list(extra_fn())
        return []

    async def request_approval(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        return await self._inner.request_approval(ctx, tool_name, arguments)

    async def call_tool(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        meta = self._active_turns.get(ctx.tunnel_id)
        tool_call_id = new_id("mcp_tc")
        turn_id = ctx.turn_id or new_id("turn")

        # Phase 1: commit ToolEffect(status="started") BEFORE executing side effects.
        start_step = None
        async with self._database.session() as session:
            await record_tool_effect_started(
                session,
                thread_id=ctx.thread_id,
                expected_token=ctx.fencing_token,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                turn_id=turn_id,
            )
            if meta is not None:
                start_step = await meta.egress_gate.emit_execution_step(
                    session,
                    channel_id=meta.channel_id,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    turn_id=turn_id,
                    event_type="tool_call",
                    payload={
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "source": "runtime_mcp",
                    },
                    causation_message_id=meta.causation_message_id,
                    auto_commit=False,
                )
            await session.commit()
        if meta is not None and start_step is not None:
            await meta.egress_gate.publish(start_step)

        try:
            result = await self._inner.call_tool(ctx, tool_name, arguments)
        except Exception as exc:
            await self._finish_effect(
                ctx=ctx,
                meta=meta,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                turn_id=turn_id,
                status="failed",
                summary={"ok": False, "error": str(exc)},
            )
            raise

        is_err = is_tool_error_result(result)
        await self._finish_effect(
            ctx=ctx,
            meta=meta,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            turn_id=turn_id,
            status="failed" if is_err else "completed",
            summary=(
                {"ok": False, "error": str(result.get("error"))}
                if is_err and isinstance(result, Mapping)
                else {"ok": not is_err}
            ),
        )
        return result

    async def _finish_effect(
        self,
        *,
        ctx: TunnelContext,
        meta: _ActiveTunnelTurnMeta | None,
        tool_call_id: str,
        tool_name: str,
        turn_id: str,
        status: Literal["completed", "failed"],
        summary: Mapping[str, Any],
    ) -> None:
        end_step = None
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                await record_tool_effect_finished(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    status=status,
                    turn_id=turn_id,
                    result_summary=summary,
                )
                if meta is not None:
                    with contextlib.suppress(ConflictError):
                        end_step = await meta.egress_gate.emit_execution_step(
                            session,
                            channel_id=meta.channel_id,
                            thread_id=ctx.thread_id,
                            expected_token=ctx.fencing_token,
                            turn_id=turn_id,
                            event_type="tool_result",
                            payload={
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "status": status,
                                "source": "runtime_mcp",
                            },
                            causation_message_id=meta.causation_message_id,
                            auto_commit=False,
                        )
                await session.commit()
        if meta is not None and end_step is not None:
            await meta.egress_gate.publish(end_step)


@dataclass(frozen=True)
class OarTurnOutcome:
    """Structured result of executing one leased turn through ``OarTurnDriver``."""

    status: Literal["completed", "cancelled", "interrupted", "failed", "admission_denied"]
    reason: str | None = None
    harness_session_id: str | None = None
    host_machine_id: str | None = None
    session_dir: str | None = None
    checkpoint_id: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    committed_message_id: str | None = None
    last_consumed_channel_seq: int = 0
    cancel_mode: Literal["cooperative", "force"] | None = None


@dataclass
class _OarRunState:
    """Mutable per-turn state tracked across OAR event consumption and control handling."""

    cancel_mode: str | None = None
    cancel_reason: str | None = None
    interrupted_by_input: bool = False
    revocation_denied: bool = False
    runner_crashed: bool = False
    finalized: bool = False
    failed_reason: str | None = None
    egress_retries: int = 0
    committed_message_id: str | None = None
    observed_harness_session_id: str | None = None
    last_channel_seq: int = 0
    usage_totals: dict[str, int] = field(
        default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )


class OarTurnDriver:
    """Drives Machine-hosted OAR sessions over Forward Control Plane + Reverse-H2 Transport.

    Holds one Worker-scoped ``TransportRouter`` and its proxy apps so HTTP
    connection pools are reused across turns and closed once via ``aclose()``.
    Per-turn metadata is isolated by ``tunnel_id`` so concurrent OAR Threads
    sharing one Worker and one host Machine never interfere with each other.
    """

    def __init__(
        self,
        *,
        database: Database,
        registry: MachineBackendRegistry,
        tool_executor: RuntimeToolExecutor,
        artifact_store: ArtifactStore,
        redis: RedisClient | None = None,
        telemetry: TelemetrySink | None = None,
        host_asgi_app: ASGIApp | None = None,
        control_client_factory: ControlClientFactory | None = None,
        tunnel_client_factory: TunnelClientFactory | None = None,
        max_egress_retries: int = 2,
        delta_flush_interval_seconds: float = 0.08,
        delta_flush_max_chars: int = 4096,
        db_control_poll_interval_seconds: float = 0.25,
    ) -> None:
        self._database = database
        self._registry = registry
        self._redis = redis
        self._telemetry = telemetry
        self._max_egress_retries = max(0, max_egress_retries)
        self._delta_flush_interval = max(0.01, delta_flush_interval_seconds)
        self._delta_flush_max_chars = max(1, delta_flush_max_chars)
        self._db_control_poll_interval = max(0.05, db_control_poll_interval_seconds)

        self._active_turns: dict[str, _ActiveTunnelTurnMeta] = {}
        self._recording_executor = _ToolEffectRecordingExecutor(
            database=database,
            inner=tool_executor,
            active_turns=self._active_turns,
        )
        self._llm_app = LlmProxyApp()
        self._runtime_mcp_app = RuntimeMcpApp(executor=self._recording_executor)
        self._ext_mcp_app = ExternalMcpProxyApp()
        self._artifacts_app = ArtifactsProxyApp(artifact_store)
        self._transport_router = TransportRouter(
            llm_app=self._llm_app,
            runtime_mcp_app=self._runtime_mcp_app,
            ext_mcp_app=self._ext_mcp_app,
            artifacts_app=self._artifacts_app,
            host_asgi_app=host_asgi_app,
        )
        self._control_client_factory: ControlClientFactory = (
            control_client_factory or MachineDaemonClient
        )
        self._tunnel_client_factory: TunnelClientFactory = (
            tunnel_client_factory or _default_tunnel_client_factory
        )

    @property
    def transport_router(self) -> TransportRouter:
        """Worker-scoped shared ``TransportRouter``."""
        return self._transport_router

    @property
    def runtime_mcp_app(self) -> RuntimeMcpApp:
        """Worker-scoped shared ``RuntimeMcpApp``."""
        return self._runtime_mcp_app

    def evict_credentials(
        self,
        *,
        profile_id: str | None = None,
        credential_fingerprint: str | None = None,
        resource_group_ids: Sequence[str] | None = None,
        machine_ids: Sequence[str] | None = None,
        namespace: str | None = None,
        preserve_gc_profiles: bool = False,
    ) -> int:
        """Evict pooled credentials from the underlying ``MachineBackendRegistry``."""
        return self._registry.evict_credentials(
            profile_id=profile_id,
            credential_fingerprint=credential_fingerprint,
            resource_group_ids=resource_group_ids,
            machine_ids=machine_ids,
            namespace=namespace,
            preserve_gc_profiles=preserve_gc_profiles,
        )

    async def aclose(self) -> None:
        """Close all shared proxy HTTP connection pools once on Worker shutdown."""
        await self._llm_app.aclose()
        await self._ext_mcp_app.aclose()
        await self._artifacts_app.aclose()

    async def _invalidate_lost_machine_checkpoints(
        self,
        *,
        thread_id: str,
        machine_id: str,
    ) -> None:
        ts = datetime.now(UTC)
        async with self._database.session() as session:
            await session.execute(
                sa.update(ThreadCheckpoint)
                .where(
                    col(ThreadCheckpoint.thread_id) == thread_id,
                    col(ThreadCheckpoint.locality) == "machine_local",
                    col(ThreadCheckpoint.host_machine_id) == machine_id,
                )
                .values(
                    state="invalidated",
                    invalidated_reason="host_machine_lost",
                    host_machine_id=None,
                    updated_at=ts,
                )
            )
            await session.commit()

    async def _resolve_execution_host(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        egress_gate: EgressGate,
        causation_message_id: str | None,
    ) -> (
        tuple[ThreadMachine, Machine, MachineHandle, ControlEndpoint, MachineLease | None]
        | OarTurnOutcome
    ):
        """Verify an active ``rw`` execution host and acquire its ``ControlEndpoint``."""
        async with self._database.session() as session:
            mounts = await repositories.list_thread_machines(session, thread.thread_id)
            exec_mounts = [m for m in mounts if m.is_execution_host and m.permissions == "rw"]
            if not exec_mounts:
                await egress_gate.emit_execution_step(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={"reason": "missing_execution_host"},
                    causation_message_id=causation_message_id,
                    auto_commit=True,
                )
                return OarTurnOutcome(status="failed", reason="missing_execution_host")

            exec_mount = exec_mounts[0]
            machine = await repositories.get_machine(session, exec_mount.machine_id)
            if machine is None or machine.status != "active":
                await egress_gate.emit_execution_step(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={
                        "reason": "execution_host_unavailable",
                        "machine_id": exec_mount.machine_id,
                    },
                    causation_message_id=causation_message_id,
                    auto_commit=True,
                )
                return OarTurnOutcome(status="failed", reason="execution_host_unavailable")

        handle = machine_handle_from_row(machine)
        backend = self._registry.get(machine.backend_type)
        lease: MachineLease | None = None
        acquire_fn = getattr(backend, "acquire", None)
        handed_off = False

        try:
            if callable(acquire_fn):
                lease = await acquire_fn(handle, enable_keepalive=True)
            endpoint = await backend.get_control_endpoint(handle)
            handed_off = True
        except MachineLostError as exc:
            await self._invalidate_lost_machine_checkpoints(
                thread_id=thread.thread_id,
                machine_id=machine.machine_id,
            )
            await report_machine_lost(
                database=self._database,
                egress_gate=egress_gate,
                telemetry=self._telemetry,
                thread_id=thread.thread_id,
                channel_id=thread.channel_id,
                resource_group_id=thread.resource_group_id,
                namespace=thread.namespace,
                fencing_token=fencing_token,
                turn_id=turn_id,
                machine=machine,
                alias=exec_mount.alias,
                exc=exc,
                causation_message_id=causation_message_id,
            )
            return OarTurnOutcome(
                status="failed",
                reason="machine_lost",
                host_machine_id=machine.machine_id,
            )
        except MachineError as exc:
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": exc.code, "message": str(exc)},
                causation_message_id=causation_message_id,
                suppress_errors=True,
            )
            return OarTurnOutcome(
                status="failed",
                reason=exc.code,
                host_machine_id=machine.machine_id,
            )
        finally:
            if not handed_off and lease is not None:
                with contextlib.suppress(Exception):
                    await lease.release()

        return exec_mount, machine, handle, endpoint, lease

    async def _default_consume_steer(
        self,
        *,
        thread: Thread,
        fencing_token: int,
    ) -> tuple[list[str], int]:
        """Fallback DB steer consumer when ``execute_turn`` is called directly without runner."""
        async with self._database.session() as session:
            pending = await list_pending_inbox_deliveries(session, thread.thread_id)
            now_ids = [
                d.delivery_id
                for d in pending
                if d.delivery_kind == "message" and d.when == "now"
            ]
            if not now_ids:
                return [], 0
            consumed = await repositories.consume_inbox_deliveries(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                delivery_ids=now_ids,
            )
            role = await get_thread_channel_role(
                session, channel_id=thread.channel_id, thread_id=thread.thread_id
            )
            msg_ids = [d.channel_message_id for d in consumed if d.channel_message_id]
            blocks: list[str] = []
            highest_seq = 0
            if msg_ids:
                msgs = await load_channel_messages_by_ids(session, msg_ids)
                for msg in msgs:
                    if not is_message_visible_to_thread(
                        msg, thread_id=thread.thread_id, thread_role=role
                    ):
                        continue
                    highest_seq = max(highest_seq, msg.seq)
                    blocks.append(format_inbound_channel_message(msg))
            await session.commit()
            return blocks, highest_seq

    async def _run_control_loop(
        self,
        *,
        td: MachineDaemonClient,
        oar_session_id: str,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        control_queue: asyncio.Queue[dict[str, Any]],
        drain_event: asyncio.Event | None,
        supports_mid_turn_steer: bool,
        supports_compact: bool,
        steer_consumer: SteerConsumerFn,
        renew_admission: RenewAdmissionFn | None,
        state: _OarRunState,
    ) -> None:
        """Forward Redis/DB control signals and drain events to the running OAR session."""
        drain_wait_task: asyncio.Task[bool] | None = (
            asyncio.create_task(drain_event.wait()) if drain_event is not None else None
        )
        try:
            while True:
                get_task = asyncio.create_task(control_queue.get())
                wait_set: set[asyncio.Task[Any]] = {get_task}
                if drain_wait_task is not None:
                    wait_set.add(drain_wait_task)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=self._db_control_poll_interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if drain_wait_task is not None and drain_wait_task in done:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    state.cancel_mode = "force"
                    state.cancel_reason = "worker_draining"
                    with contextlib.suppress(Exception):
                        await td.oar_abort(oar_session_id)
                    return

                pending_controls: list[dict[str, Any]] = []
                if get_task in done:
                    pending_controls.append(get_task.result())
                else:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    # Periodic DB ControlSignal fallback poll.
                    with contextlib.suppress(Exception):
                        async with self._database.session() as session:
                            sigs = await repositories.consume_control_signals(
                                session,
                                thread_id=thread.thread_id,
                                expected_token=fencing_token,
                                kinds=("cancel", "revocation_check", "compact"),
                            )
                            await session.commit()
                        for sig in sigs:
                            payload = dict(sig.payload_json or {})
                            if sig.kind == "cancel":
                                pending_controls.append(
                                    {
                                        "type": "cancel",
                                        "mode": str(payload.get("mode") or "cooperative"),
                                        "reason": payload.get("reason"),
                                    }
                                )
                            elif sig.kind == "revocation_check":
                                pending_controls.append({"type": "revocation_check"})
                            elif sig.kind == "compact":
                                pending_controls.append({"type": "compact", **payload})

                for ctrl in pending_controls:
                    ctype = str(ctrl.get("type") or "")
                    if ctype == "cancel":
                        state.cancel_mode = str(ctrl.get("mode") or "cooperative")
                        state.cancel_reason = str(ctrl.get("reason") or "cancelled")
                        with contextlib.suppress(Exception):
                            await td.oar_abort(oar_session_id)
                        if state.cancel_mode == "force":
                            return
                    elif ctype == "steer":
                        if supports_mid_turn_steer:
                            blocks, new_seq = await steer_consumer()
                            if new_seq > state.last_channel_seq:
                                state.last_channel_seq = new_seq
                            steer_text = "\n\n".join(blocks) if blocks else str(
                                ctrl.get("text") or ""
                            )
                            if steer_text:
                                with contextlib.suppress(Exception):
                                    await td.oar_steer(
                                        oar_session_id,
                                        {
                                            "text": steer_text,
                                            "turn_id": turn_id,
                                            "thread_id": thread.thread_id,
                                        },
                                    )
                    elif ctype == "interrupt":
                        state.interrupted_by_input = True
                        with contextlib.suppress(Exception):
                            await td.oar_abort(oar_session_id)
                        return
                    elif ctype == "compact" and supports_compact:
                        with contextlib.suppress(Exception):
                            await td.oar_compact(oar_session_id, ctrl)
                    elif ctype == "revocation_check" and renew_admission is not None:
                        admitted = await renew_admission()
                        if not admitted:
                            state.revocation_denied = True
                            state.failed_reason = "admission_denied"
                            with contextlib.suppress(Exception):
                                await td.oar_abort(oar_session_id)
                            return
        finally:
            if drain_wait_task is not None and not drain_wait_task.done():
                drain_wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await drain_wait_task

    async def _handle_oar_tool_event(
        self,
        *,
        ev: OarEvent,
        data_map: Mapping[str, Any],
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        egress_gate: EgressGate,
        causation_message_id: str | None,
    ) -> None:
        if ev.event_type == "tool_call":
            call_id = str(data_map.get("tool_call_id") or data_map.get("id") or new_id("oar_tc"))
            tool_name = str(
                data_map.get("tool_name") or data_map.get("name") or "oar_local_tool"
            )
            async with self._database.session() as session:
                await record_tool_effect_started(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    turn_id=turn_id,
                )
                step = await egress_gate.emit_execution_step(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="tool_call",
                    payload={
                        "tool_call_id": call_id,
                        "tool_name": tool_name,
                        "source": "oar_local",
                    },
                    causation_message_id=causation_message_id,
                    auto_commit=False,
                )
                await session.commit()
            await egress_gate.publish(step)
            return

        call_id = str(data_map.get("tool_call_id") or data_map.get("id") or "")
        tool_name = str(data_map.get("tool_name") or data_map.get("name") or "oar_local_tool")
        is_err = bool(data_map.get("is_error") or data_map.get("error"))
        eff_status: Literal["completed", "failed"] = "failed" if is_err else "completed"
        async with self._database.session() as session:
            if call_id:
                await record_tool_effect_finished(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    status=eff_status,
                    turn_id=turn_id,
                    result_summary={"ok": not is_err},
                )
            step = await egress_gate.emit_execution_step(
                session,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="tool_result",
                payload={
                    "tool_call_id": call_id,
                    "tool_name": tool_name,
                    "status": eff_status,
                    "source": "oar_local",
                },
                causation_message_id=causation_message_id,
                auto_commit=False,
            )
            await session.commit()
        await egress_gate.publish(step)

    async def execute_turn(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        admission: AdmissionResult,
        tool_policies: Mapping[str, ToolPolicyDecision],
        inbound_prompt: str,
        checkpoint: ThreadCheckpoint | None,
        rebuilt_context_text: str | None,
        egress_gate: EgressGate,
        authorized_targets: Sequence[ActorRef | str] | Mapping[str, ActorRef],
        default_target: ActorRef | None,
        implicit_default_eligible: bool,
        control_queue: asyncio.Queue[dict[str, Any]],
        drain_event: asyncio.Event | None = None,
        causation_message_id: str | None = None,
        last_channel_seq: int = 0,
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
        want_compact: bool = False,
        steer_consumer: SteerConsumerFn | None = None,
        renew_admission: RenewAdmissionFn | None = None,
    ) -> OarTurnOutcome:
        """Execute one leased OAR turn with strict per-Thread tunnel isolation and cleanup.

        Parameters & contracts:
        - ``thread.harness_config``: supports ``oar_runtime`` (str), ``cwd`` (str),
          ``env`` (``Mapping[str, str]``), and ``capabilities`` (``supports_mid_turn_steer``,
          ``supports_compact`` — both default ``True``).
        - ``rebuilt_context_text``: when non-empty, disables hot session resumption
          (``harness_session_id=""``) and prepends the Channel Replay Projection to
          the first prompt so a fresh OAR session seeds rebuilt history.
        - ``control_queue``: accepts ``{"type": "cancel"|"steer"|"interrupt"|"compact"|
          "revocation_check", ...}`` dictionaries pushed by the Worker's Redis listener;
          DB ``ControlSignal`` rows are also polled periodically as fallback.
        - ``want_compact``: when ``True`` and ``supports_compact`` is enabled, issues
          ``td.oar_compact(...)`` before prompting (or standalone when ``inbound_prompt``
          is empty).
        """
        resolved = await self._resolve_execution_host(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            egress_gate=egress_gate,
            causation_message_id=causation_message_id,
        )
        if isinstance(resolved, OarTurnOutcome):
            return resolved
        _exec_mount, machine, handle, endpoint, lease = resolved

        td: MachineDaemonClient | None = None
        tunnel_id: str | None = None
        h2_client: ReverseH2TunnelClient | None = None
        oar_session_id: str | None = None
        oar_session_dir: str | None = None
        control_task: asyncio.Task[None] | None = None
        touch_last_used = False
        state = _OarRunState(last_channel_seq=last_channel_seq)

        try:
            harness_cfg = (
                thread.harness_config if isinstance(thread.harness_config, Mapping) else {}
            )
            oar_runtime = str(
                harness_cfg.get("oar_runtime")
                or admission.runtime_config.get("oar_runtime")
                or "default"
            )
            caps_cfg = harness_cfg.get("capabilities")
            oar_caps: Mapping[str, Any] = caps_cfg if isinstance(caps_cfg, Mapping) else {}
            supports_mid_turn_steer = bool(oar_caps.get("supports_mid_turn_steer", True))
            supports_compact = bool(oar_caps.get("supports_compact", True))

            resume_session_id = ""
            if (
                rebuilt_context_text is None
                and checkpoint is not None
                and checkpoint.locality == "machine_local"
                and checkpoint.state != "invalidated"
                and checkpoint.host_machine_id == machine.machine_id
                and (checkpoint.oar_runtime or "default") == oar_runtime
                and checkpoint.harness_session_id
            ):
                resume_session_id = checkpoint.harness_session_id

            state.observed_harness_session_id = resume_session_id or None

            # Idle turn with no prompt and no supported compact command: no-op cleanly
            # without spawning a session, sending an empty prompt, or overwriting checkpoint.
            if not inbound_prompt.strip() and not (want_compact and supports_compact):
                return OarTurnOutcome(
                    status="completed",
                    reason="compact_not_supported" if want_compact else "no_prompt",
                    harness_session_id=state.observed_harness_session_id,
                    host_machine_id=machine.machine_id,
                    session_dir=checkpoint.session_dir if checkpoint is not None else None,
                    checkpoint_id=checkpoint.checkpoint_id if checkpoint is not None else None,
                    last_consumed_channel_seq=last_channel_seq,
                )

            td = self._control_client_factory(endpoint)
            touch_last_used = True

            # Verify guest daemon advertises OAR enabled before opening tunnel/session.
            daemon_caps = await td.get_capabilities()
            if not daemon_caps.oar_enabled:
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=egress_gate,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={
                        "reason": "oar_disabled",
                        "machine_id": machine.machine_id,
                    },
                    causation_message_id=causation_message_id,
                    suppress_errors=True,
                )
                return OarTurnOutcome(
                    status="failed",
                    reason="oar_disabled",
                    host_machine_id=machine.machine_id,
                    last_consumed_channel_seq=state.last_channel_seq,
                )

            tunnel_desc = await td.create_tunnel(
                thread_id=thread.thread_id,
                machine_id=machine.machine_id,
            )
            tunnel_id = tunnel_desc.tunnel_id
            self._active_turns[tunnel_id] = _ActiveTunnelTurnMeta(
                channel_id=thread.channel_id,
                egress_gate=egress_gate,
                causation_message_id=causation_message_id,
            )

            tunnel_ctx = TunnelContext(
                tunnel_id=tunnel_id,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                machine_id=machine.machine_id,
                turn_id=turn_id,
                fencing_token=fencing_token,
                runtime_config=admission.runtime_config,
                ephemeral_credentials=admission.ephemeral_credentials,
                tool_policies=dict(tool_policies),
                mcp_servers=parse_external_mcp_servers(admission.runtime_config),
                capabilities=dict(oar_caps),
            )
            ws_url = endpoint.tunnel_stream_ws_url(tunnel_id)
            ssl_context: ssl.SSLContext | None = None
            if endpoint.tls_ca and ws_url.startswith("wss://"):
                try:
                    ssl_context = ssl.create_default_context(cadata=endpoint.tls_ca)
                except (ssl.SSLError, ValueError, TypeError) as exc:
                    raise MachineUnavailableError(
                        f"Invalid TLS CA bundle for OAR tunnel '{tunnel_id}': {exc}",
                        code="oar_tls_error",
                        details={"machine_id": machine.machine_id, "tunnel_id": tunnel_id},
                    ) from exc
            dial_cfg = TunnelDialConfig(
                ws_url=ws_url,
                control_token=endpoint.control_token,
                host_override=endpoint.host_override,
                extra_headers=endpoint.extra_headers,
                ssl_context=ssl_context,
            )
            h2_client = self._tunnel_client_factory(dial_cfg, self._transport_router, tunnel_ctx)
            await h2_client.start()

            cwd = (
                handle.local_layout.get("workspace_dir", "")
                if isinstance(handle.local_layout, Mapping)
                else str(harness_cfg.get("cwd") or "")
            )
            runner_env: dict[str, str] = {}
            if isinstance(harness_cfg.get("env"), Mapping):
                for k, v in harness_cfg["env"].items():
                    if isinstance(k, str) and isinstance(v, str):
                        runner_env[k] = v

            oar_sess = await td.create_oar_session(
                thread_id=thread.thread_id,
                tunnel_id=tunnel_id,
                oar_runtime=oar_runtime,
                harness_session_id=resume_session_id,
                cwd=cwd,
                env=runner_env or None,
            )
            oar_session_id = oar_sess.session_id
            oar_session_dir = oar_sess.session_dir
            if not state.observed_harness_session_id:
                state.observed_harness_session_id = oar_sess.session_id

            effective_steer = steer_consumer or (
                lambda: self._default_consume_steer(thread=thread, fencing_token=fencing_token)
            )
            control_task = asyncio.create_task(
                self._run_control_loop(
                    td=td,
                    oar_session_id=oar_session_id,
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    control_queue=control_queue,
                    drain_event=drain_event,
                    supports_mid_turn_steer=supports_mid_turn_steer,
                    supports_compact=supports_compact,
                    steer_consumer=effective_steer,
                    renew_admission=renew_admission,
                    state=state,
                ),
                name=f"kaly-oar-ctrl-{thread.thread_id}",
            )

            if want_compact and supports_compact:
                await td.oar_compact(oar_session_id, {"reason": "requested"})
                if not inbound_prompt.strip():
                    await self._await_oar_compact_completion(
                        td=td,
                        oar_session_id=oar_session_id,
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        egress_gate=egress_gate,
                        causation_message_id=causation_message_id,
                        state=state,
                    )
                    draining = drain_event is not None and drain_event.is_set()
                    if (
                        state.cancel_mode is None
                        and not state.interrupted_by_input
                        and not state.revocation_denied
                        and not state.runner_crashed
                        and not draining
                    ):
                        await emit_execution_step_committed(
                            database=self._database,
                            egress_gate=egress_gate,
                            channel_id=thread.channel_id,
                            thread_id=thread.thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            event_type="context_compacted",
                            payload={"harness_type": "oar", "session_id": oar_session_id},
                            causation_message_id=causation_message_id,
                            suppress_errors=True,
                        )
                    # Standalone compact sends no prompt: preserve prior digest/mounts.
                    prev_digest = (
                        checkpoint.last_machine_state_digest if checkpoint is not None else None
                    )
                    prev_mounts = (
                        checkpoint.snapshot_payload.get("mounted_machines")
                        if checkpoint is not None
                        and isinstance(checkpoint.snapshot_payload, Mapping)
                        and isinstance(checkpoint.snapshot_payload.get("mounted_machines"), list)
                        else None
                    )
                    return await self._persist_checkpoint_and_build_outcome(
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        admission=admission,
                        machine_id=machine.machine_id,
                        oar_runtime=oar_runtime,
                        oar_session_dir=oar_session_dir,
                        egress_gate=egress_gate,
                        drain_event=drain_event,
                        state=state,
                        last_machine_state_digest=prev_digest,
                        mounted_machines=prev_mounts,
                    )
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=egress_gate,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="context_compacted",
                    payload={"harness_type": "oar", "session_id": oar_session_id},
                    causation_message_id=causation_message_id,
                    suppress_errors=True,
                )

            full_prompt = (
                f"{rebuilt_context_text}\n\n{inbound_prompt}"
                if rebuilt_context_text
                else inbound_prompt
            )
            await td.oar_prompt(
                oar_session_id,
                {"text": full_prompt, "turn_id": turn_id, "thread_id": thread.thread_id},
            )

            await self._consume_oar_event_stream(
                td=td,
                oar_session_id=oar_session_id,
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                egress_gate=egress_gate,
                authorized_targets=authorized_targets,
                default_target=default_target,
                implicit_default_eligible=implicit_default_eligible,
                causation_message_id=causation_message_id,
                drain_event=drain_event,
                state=state,
            )

            return await self._persist_checkpoint_and_build_outcome(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                admission=admission,
                machine_id=machine.machine_id,
                oar_runtime=oar_runtime,
                oar_session_dir=oar_session_dir,
                egress_gate=egress_gate,
                drain_event=drain_event,
                state=state,
                last_machine_state_digest=last_machine_state_digest,
                mounted_machines=mounted_machines,
            )
        except (
            MachineDaemonError,
            MachineError,
            httpx.HTTPError,
            TimeoutError,
            ws_exceptions.WebSocketException,
            ssl.SSLError,
            ConnectionError,
        ) as exc:
            if isinstance(exc, (MachineDaemonError, MachineError)):
                reason = exc.code
            elif isinstance(exc, ssl.SSLError):
                reason = "oar_tls_error"
            elif isinstance(exc, TimeoutError):
                reason = "oar_transport_timeout"
            elif isinstance(exc, ws_exceptions.WebSocketException):
                reason = "oar_tunnel_error"
            else:
                reason = "oar_transport_error"
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": reason, "message": str(exc)},
                causation_message_id=causation_message_id,
                suppress_errors=True,
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(
                    thread.channel_id, thread.thread_id, turn_id, reason=reason
                )
            return OarTurnOutcome(
                status="failed",
                reason=reason,
                harness_session_id=state.observed_harness_session_id,
                host_machine_id=machine.machine_id,
                session_dir=oar_session_dir,
                usage=state.usage_totals,
                last_consumed_channel_seq=state.last_channel_seq,
            )
        finally:
            if control_task is not None and not control_task.done():
                control_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await control_task
            if h2_client is not None:
                with contextlib.suppress(Exception):
                    await h2_client.aclose()
            if tunnel_id is not None:
                self._active_turns.pop(tunnel_id, None)
                self._runtime_mcp_app.clear_tunnel_sessions(tunnel_id)
            if td is not None and oar_session_id is not None:
                with contextlib.suppress(Exception):
                    await td.delete_oar_session(oar_session_id, cleanup=False)
            if td is not None and tunnel_id is not None:
                with contextlib.suppress(Exception):
                    await td.delete_tunnel(tunnel_id)
            if td is not None:
                with contextlib.suppress(Exception):
                    await td.aclose()
            if lease is not None:
                with contextlib.suppress(Exception):
                    await lease.release()
            if touch_last_used:
                with contextlib.suppress(Exception):
                    await touch_machine_last_used(self._database, machine.machine_id)

    async def _await_oar_compact_completion(
        self,
        *,
        td: MachineDaemonClient,
        oar_session_id: str,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        egress_gate: EgressGate,
        causation_message_id: str | None,
        state: _OarRunState,
    ) -> None:
        """Consume OAR SSE events until async standalone ``/compact`` completes or exits."""
        async for ev in td.stream_oar_events(oar_session_id):
            data_map: Mapping[str, Any] = ev.data if isinstance(ev.data, Mapping) else {}
            raw_hs_id = data_map.get("harness_session_id")
            if isinstance(raw_hs_id, str) and raw_hs_id:
                state.observed_harness_session_id = raw_hs_id
            if ev.event_type == "usage":
                state.usage_totals["input_tokens"] += int(data_map.get("input_tokens") or 0)
                state.usage_totals["output_tokens"] += int(data_map.get("output_tokens") or 0)
                state.usage_totals["total_tokens"] += int(data_map.get("total_tokens") or 0)
            elif ev.event_type in ("context_compacted", "turn_ended", "turn_complete", "aborted"):
                break
            elif ev.event_type == "session_closed":
                exit_code = data_map.get("exit_code")
                sig = data_map.get("signal")
                crashed = (exit_code is not None and exit_code != 0) or (
                    bool(sig) and str(sig).strip() != ""
                )
                if (
                    crashed
                    and state.cancel_mode is None
                    and not state.interrupted_by_input
                    and not state.revocation_denied
                ):
                    state.runner_crashed = True
                    state.failed_reason = "oar_runner_crashed"
                    await emit_execution_step_committed(
                        database=self._database,
                        egress_gate=egress_gate,
                        channel_id=thread.channel_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        event_type="turn_failed",
                        payload={
                            "reason": state.failed_reason,
                            "exit_code": exit_code,
                            "signal": sig,
                        },
                        causation_message_id=causation_message_id,
                        suppress_errors=True,
                    )
                break

    async def _consume_oar_event_stream(
        self,
        *,
        td: MachineDaemonClient,
        oar_session_id: str,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        egress_gate: EgressGate,
        authorized_targets: Sequence[ActorRef | str] | Mapping[str, ActorRef],
        default_target: ActorRef | None,
        implicit_default_eligible: bool,
        causation_message_id: str | None,
        drain_event: asyncio.Event | None,
        state: _OarRunState,
    ) -> None:
        def _make_filter() -> TurnStreamFilter:
            return TurnStreamFilter(
                turn_id=turn_id,
                authorized_targets=authorized_targets,
                addressing_mode=thread.addressing_mode,  # type: ignore[arg-type]
                default_target=default_target,
                implicit_default_eligible=implicit_default_eligible,
            )

        stream_filter = _make_filter()
        coalescer = DeltaCoalescer(
            egress_gate=egress_gate,
            channel_id=thread.channel_id,
            thread_id=thread.thread_id,
            turn_id=turn_id,
            flush_interval_seconds=self._delta_flush_interval,
            flush_max_chars=self._delta_flush_max_chars,
        )

        async def _finalize_filter(*, allow_recovery: bool = True) -> bool:
            nonlocal stream_filter
            fin = await finalize_turn_stream_filter(
                database=self._database,
                egress_gate=egress_gate,
                stream_filter=stream_filter,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                default_target=default_target,
                causation_message_id=causation_message_id,
                coalescer=coalescer,
            )
            if fin.action == "committed":
                state.committed_message_id = fin.committed_message_id
                state.finalized = True
                return True
            if fin.action == "suppressed":
                state.finalized = True
                return True

            if allow_recovery and state.egress_retries < self._max_egress_retries:
                state.egress_retries += 1
                stream_filter = _make_filter()
                await td.oar_prompt(
                    oar_session_id,
                    {
                        "text": fin.recovery_prompt or "",
                        "turn_id": turn_id,
                        "recovery_attempt": state.egress_retries,
                    },
                )
                return False

            state.failed_reason = "egress_protocol_violation"
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": state.failed_reason},
                causation_message_id=causation_message_id,
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(
                    thread.channel_id, thread.thread_id, turn_id, reason=state.failed_reason
                )
            state.finalized = True
            return True

        async for ev in td.stream_oar_events(oar_session_id):
            data_map: Mapping[str, Any] = ev.data if isinstance(ev.data, Mapping) else {}
            raw_hs_id = data_map.get("harness_session_id")
            if isinstance(raw_hs_id, str) and raw_hs_id:
                state.observed_harness_session_id = raw_hs_id

            if ev.event_type == "text_delta":
                chunk = str(data_map.get("text") or data_map.get("delta") or "")
                authorized = stream_filter.feed(chunk)
                if authorized:
                    await coalescer.append(authorized)
            elif ev.event_type == "thinking_delta":
                thinking = str(data_map.get("text") or data_map.get("delta") or "")
                await publish_thinking_delta(
                    self._redis, thread_id=thread.thread_id, turn_id=turn_id, text=thinking
                )
            elif ev.event_type in ("tool_call", "tool_result"):
                await self._handle_oar_tool_event(
                    ev=ev,
                    data_map=data_map,
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    egress_gate=egress_gate,
                    causation_message_id=causation_message_id,
                )
            elif ev.event_type == "usage":
                state.usage_totals["input_tokens"] += int(data_map.get("input_tokens") or 0)
                state.usage_totals["output_tokens"] += int(data_map.get("output_tokens") or 0)
                state.usage_totals["total_tokens"] += int(data_map.get("total_tokens") or 0)
            elif ev.event_type == "turn_ended":
                if await _finalize_filter(allow_recovery=True):
                    break
            elif ev.event_type == "aborted":
                coalescer.discard_buffered()
                break
            elif ev.event_type == "session_closed":
                exit_code = data_map.get("exit_code")
                sig = data_map.get("signal")
                crashed = (exit_code is not None and exit_code != 0) or (
                    bool(sig) and str(sig).strip() != ""
                )
                if (
                    crashed
                    and state.cancel_mode is None
                    and not state.interrupted_by_input
                    and not state.revocation_denied
                ):
                    state.runner_crashed = True
                    state.failed_reason = "oar_runner_crashed"
                    coalescer.discard_buffered()
                    await emit_execution_step_committed(
                        database=self._database,
                        egress_gate=egress_gate,
                        channel_id=thread.channel_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        event_type="turn_failed",
                        payload={
                            "reason": state.failed_reason,
                            "exit_code": exit_code,
                            "signal": sig,
                        },
                        causation_message_id=causation_message_id,
                        suppress_errors=True,
                    )
                elif (
                    not state.finalized
                    and state.cancel_mode is None
                    and not state.interrupted_by_input
                    and not state.revocation_denied
                ):
                    await _finalize_filter(allow_recovery=False)
                else:
                    coalescer.discard_buffered()
                break

        # If the OAR stream ended while awaiting egress recovery, fail closed.
        draining = drain_event is not None and drain_event.is_set()
        if (
            not state.finalized
            and state.cancel_mode is None
            and not state.interrupted_by_input
            and not state.revocation_denied
            and not state.runner_crashed
            and not draining
            and state.egress_retries > 0
        ):
            state.failed_reason = "egress_protocol_violation"
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": state.failed_reason},
                causation_message_id=causation_message_id,
                suppress_errors=True,
            )

    async def _persist_checkpoint_and_build_outcome(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        admission: AdmissionResult,
        machine_id: str,
        oar_runtime: str,
        oar_session_dir: str | None,
        egress_gate: EgressGate,
        drain_event: asyncio.Event | None,
        state: _OarRunState,
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
    ) -> OarTurnOutcome:
        draining = drain_event is not None and drain_event.is_set()
        is_aborted_turn = (
            state.cancel_mode is not None
            or draining
            or state.interrupted_by_input
            or state.revocation_denied
            or state.runner_crashed
            or state.failed_reason is not None
        )
        if is_aborted_turn:
            abort_reason = (
                state.cancel_reason
                or ("worker_draining" if draining else None)
                or ("interrupted_by_input" if state.interrupted_by_input else None)
                or state.failed_reason
                or "oar_aborted"
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(
                    thread.channel_id, thread.thread_id, turn_id, reason=abort_reason
                )

        is_interrupted = (
            state.cancel_mode == "force"
            or draining
            or state.interrupted_by_input
            or state.runner_crashed
        )
        chk_state: Literal["complete", "interrupted"] = (
            "interrupted" if is_interrupted else "complete"
        )
        metadata_payload = (
            {"mounted_machines": [dict(m) for m in mounted_machines]}
            if mounted_machines is not None
            else None
        )
        checkpoint_id: str | None = None
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                saved_chk = await repositories.save_checkpoint(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    locality="machine_local",
                    harness_type="oar",
                    state=chk_state,
                    config_hash=admission.config_hash,
                    last_consumed_channel_seq=state.last_channel_seq,
                    snapshot_payload=metadata_payload,
                    oar_runtime=oar_runtime,
                    harness_session_id=state.observed_harness_session_id,
                    host_machine_id=machine_id,
                    session_dir=oar_session_dir,
                    last_machine_state_digest=last_machine_state_digest,
                )
                await session.commit()
                checkpoint_id = saved_chk.checkpoint_id

        common_kwargs: dict[str, Any] = {
            "harness_session_id": state.observed_harness_session_id,
            "host_machine_id": machine_id,
            "session_dir": oar_session_dir,
            "checkpoint_id": checkpoint_id,
            "usage": state.usage_totals,
            "last_consumed_channel_seq": state.last_channel_seq,
        }

        if state.revocation_denied:
            return OarTurnOutcome(
                status="admission_denied",
                reason="admission_denied",
                **common_kwargs,
            )
        if state.interrupted_by_input:
            return OarTurnOutcome(
                status="interrupted",
                reason="interrupted_by_input",
                **common_kwargs,
            )
        if state.cancel_mode is not None or draining:
            final_status: Literal["cancelled", "interrupted"] = (
                "interrupted" if draining else "cancelled"
            )
            c_mode: Literal["cooperative", "force"] | None = (
                None
                if draining
                else ("force" if state.cancel_mode == "force" else "cooperative")
            )
            return OarTurnOutcome(
                status=final_status,
                reason=state.cancel_reason or ("worker_draining" if draining else "cancelled"),
                cancel_mode=c_mode,
                **common_kwargs,
            )
        if state.failed_reason is not None:
            return OarTurnOutcome(
                status="failed",
                reason=state.failed_reason,
                **common_kwargs,
            )
        return OarTurnOutcome(
            status="completed",
            committed_message_id=state.committed_message_id,
            **common_kwargs,
        )


__all__ = [
    "ControlClientFactory",
    "OarTurnDriver",
    "OarTurnOutcome",
    "RenewAdmissionFn",
    "SteerConsumerFn",
    "TunnelClientFactory",
    "parse_external_mcp_servers",
]
