"""Worker-side OAR Machine-Hosted Agent Loop driver over Reverse-H2 Transport.

Implements Design 06 §2–3 and Sub-Proposal 2 faithful trajectory recording:
- Owns one Worker-scoped ``TransportRouter`` (holding shared ``LlmProxyApp``,
  ``RuntimeMcpApp``, ``ExternalMcpProxyApp``, ``ArtifactsProxyApp``, and
  optional ``host_asgi_app``) so upstream HTTP connection pools are reused
  across turns and closed once via ``aclose()`` during Worker shutdown.
- Persists the complete, faithful OAR trajectory into PostgreSQL
  ``kaly_thread_events`` (surviving host ``Machine`` retirement or loss):
  - Accumulates per-step ``thinking_delta``, intermediate/final ``text_delta``,
    ``thought_signature``, and ``usage`` and flushes durable ``assistant_step``
    events under ``step_flush_lock`` at tool-call boundaries and on
    ``turn_ended`` / ``aborted`` / ``session_closed``.
  - Unifies two-phase ``ToolEffect`` persistence and symmetrically deduplicated
    ``(turn_id, tool_call_id)`` ``tool_call`` / ``tool_result`` recording across
    ``/mcp/runtime`` (``origin="runtime_mcp"``), ``/mcp/ext/*``
    (``origin="ext_mcp"``), and OAR SSE (``origin="oar_native"``), including
    fail-closed ``policy_denied`` denials and lossless ``ArtifactStore`` spill
    above ``trajectory_inline_max_bytes``.
  - Resets ``SourceStreamFilter`` / ``DeltaCoalescer`` (and active drafts via
    ``reset_draft(..., reason="tool_call_superseded")``) across every tool-call
    boundary (MCP or SSE) and records ``egress_held``,
    ``context_injected(kind="egress_recovery_prompt")``, ``reply_committed``,
    and ``turn_silent_done``.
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
  4. Streams OAR events through ``SourceStreamFilter`` ->
     ``SwitchboardEgressGate`` while concurrently handling ``steer`` (claiming
     pending ``high`` items via ``Switchboard v1`` with Law 2 causal prefix
     promotion, recording ``input_ingested`` events, and merging opaque
     ``sink_context`` envelopes), ``compact``, ``revocation_check`` (renewing
     admission), ``cancel``, and ``drain_event``.
  5. Persists ``locality="machine_local"`` ``ThreadCheckpoint`` columns
     (recording ``last_folded_event_seq``) directly via
     ``repositories.save_checkpoint``, aborting uncommitted drafts on cancel /
     drain / revocation / runner crash.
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
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import sqlalchemy as sa
import websockets.exceptions as ws_exceptions
from sqlmodel import col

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
from kaly.spi.plumbing import ManagedAsyncClient
from kaly.spi.protocols import AdmissionResult, ArtifactStore, TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    Machine,
    SwitchboardSource,
    Thread,
    ThreadCheckpoint,
    ThreadMachine,
)
from kaly.storage.redis import RedisClient, publish_notifications_best_effort
from kaly.switchboard.egress import SourceStreamFilter, SwitchboardEgressGate
from kaly.switchboard.service import SwitchboardService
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
    append_and_build_execution_step,
    drain_mid_run_steer,
    emit_execution_step_committed,
    finalize_source_stream_filter,
    publish_thinking_delta,
    report_machine_lost,
    touch_machine_last_used,
)
from ._trajectory import (
    DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
    ToolCallOrigin,
    ToolResultStatus,
    ToolResultTrajectoryPayload,
    build_assistant_step_payload,
    build_context_injected_payload,
    build_tool_call_payload,
    build_tool_result_payload,
    parse_tool_arguments,
    prepare_tool_result_output,
)
from .checkpoint import (
    machine_handle_from_row,
    record_tool_effect_finished,
    record_tool_effect_started,
    resolve_provider_family,
)
from .tools import KalyRuntimeToolExecutor

logger = logging.getLogger(__name__)

ControlClientFactory = Callable[[ControlEndpoint], MachineDaemonClient]
TunnelClientFactory = Callable[[TunnelDialConfig, ASGIApp, TunnelContext], ReverseH2TunnelClient]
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


def _parse_oar_tool_args(data_map: Mapping[str, Any]) -> dict[str, Any]:
    raw_args = (
        data_map.get("args")
        if "args" in data_map
        else data_map.get("arguments")
        if "arguments" in data_map
        else data_map.get("input")
    )
    return parse_tool_arguments(raw_args)


def _resolve_oar_model(runtime_config: Mapping[str, Any], oar_runtime: str) -> str | None:
    provider = runtime_config.get("provider")
    if isinstance(provider, Mapping) and provider.get("model"):
        return str(provider["model"])
    if runtime_config.get("model"):
        return str(runtime_config["model"])
    return oar_runtime or None


@dataclass(frozen=True)
class _ActiveTunnelTurnMeta:
    endpoint_id: str
    origin_source: SwitchboardSource | None
    egress_gate: SwitchboardEgressGate
    causation_message_id: str | None
    state: _OarRunState


async def _flush_oar_assistant_step_unlocked(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    endpoint_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    state: _OarRunState,
    origin_source: SwitchboardSource | None,
    causation_message_id: str | None,
    pending_tool_calls: Sequence[Mapping[str, Any]] = (),
    finish_reason: str | None = None,
    suppress_errors: bool = False,
) -> int | None:
    """Flush buffered OAR ``thinking``/``text``/``usage`` while caller holds ``step_flush_lock``."""
    if not state.has_pending_step_content():
        return None
    state.step_counter += 1
    step_num = state.step_counter
    thinking = "".join(state.step_thinking_chunks)
    text = "".join(state.step_text_chunks)
    thought_sig = state.step_thought_signature
    usage = dict(state.step_usage)
    state.clear_step_buffers()

    payload = build_assistant_step_payload(
        turn_id=turn_id,
        step=step_num,
        harness_type="oar",
        provider_family=state.provider_family,
        model=state.model,
        thinking=thinking or None,
        thought_signature=thought_sig,
        text=text or None,
        tool_calls=pending_tool_calls,
        finish_reason=finish_reason,
        usage=usage,
    )
    await emit_execution_step_committed(
        database=database,
        egress_gate=egress_gate,
        endpoint_id=endpoint_id,
        thread_id=thread_id,
        fencing_token=fencing_token,
        turn_id=turn_id,
        event_type="assistant_step",
        payload=payload,
        origin_source=origin_source,
        causation_message_id=causation_message_id,
        suppress_errors=suppress_errors,
    )
    return step_num


async def _flush_oar_assistant_step(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    endpoint_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    state: _OarRunState,
    origin_source: SwitchboardSource | None,
    causation_message_id: str | None,
    pending_tool_calls: Sequence[Mapping[str, Any]] = (),
    finish_reason: str | None = None,
    suppress_errors: bool = False,
) -> int | None:
    """Acquire ``step_flush_lock`` and commit buffered ``assistant_step`` before releasing."""
    async with state.step_flush_lock:
        return await _flush_oar_assistant_step_unlocked(
            database=database,
            egress_gate=egress_gate,
            endpoint_id=endpoint_id,
            thread_id=thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            state=state,
            origin_source=origin_source,
            causation_message_id=causation_message_id,
            pending_tool_calls=pending_tool_calls,
            finish_reason=finish_reason,
            suppress_errors=suppress_errors,
        )


class _OarToolTrajectoryRecorder:
    """Unified OAR two-phase ``ToolEffect`` and ``tool_call`` / ``tool_result`` recorder.

    Shared across ``/mcp/runtime`` (``origin="runtime_mcp"``), ``/mcp/ext/*``
    (``origin="ext_mcp"``), and OAR SSE (``origin="oar_native"``) so all three
    paths enforce symmetric ``(turn_id, tool_call_id)`` deduplication, atomic
    ``assistant_step`` sequencing under ``step_flush_lock``, tool-boundary stream
    reset notifications, and pooled HTTP artifact spills.
    """

    def __init__(
        self,
        *,
        database: Database,
        artifact_store: ArtifactStore | None = None,
        trajectory_inline_max_bytes: int = DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._database = database
        self._artifact_store = artifact_store
        self._trajectory_inline_max_bytes = max(1, trajectory_inline_max_bytes)
        self._http = ManagedAsyncClient(
            client=http_client,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    async def aclose(self) -> None:
        """Close the owned spill HTTP client pool (never closes caller-injected clients)."""
        await self._http.aclose()

    async def record_start(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        origin: ToolCallOrigin,
        thought_signature: str | None = None,
        state: _OarRunState | None = None,
        egress_gate: SwitchboardEgressGate | None = None,
        endpoint_id: str | None = None,
        origin_source: SwitchboardSource | None = None,
        causation_message_id: str | None = None,
        suppress_errors: bool = False,
    ) -> tuple[bool, int | None]:
        """Atomically flush ``assistant_step`` and commit ``ToolEffect(started)`` + ``tool_call``.

        Returns ``(recorded_now, effective_step)``. When ``tool_call_id`` was
        already recorded during this turn by another origin (e.g. SSE before MCP
        or MCP before SSE), skips duplicate ``assistant_step`` flush, duplicate
        ``ToolEffect``, and duplicate ``tool_call`` event.
        """
        args_dict = dict(args)
        lock = state.step_flush_lock if state is not None else contextlib.nullcontext()
        async with lock:
            if state is not None and tool_call_id in state.recorded_tool_call_ids:
                return False, state.recorded_tool_call_steps.get(tool_call_id)

            effective_step: int | None = None
            if state is not None:
                state.tool_boundary_seq += 1
                if egress_gate is not None and endpoint_id is not None:
                    flushed_step = await _flush_oar_assistant_step_unlocked(
                        database=self._database,
                        egress_gate=egress_gate,
                        endpoint_id=endpoint_id,
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        state=state,
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                        pending_tool_calls=[
                            {
                                "tool_call_id": tool_call_id,
                                "tool_name": tool_name,
                                "args": args_dict,
                                "thought_signature": thought_signature,
                            }
                        ],
                        finish_reason="tool_calls",
                        suppress_errors=suppress_errors,
                    )
                    effective_step = flushed_step or (state.step_counter or None)
                state.recorded_tool_call_ids.add(tool_call_id)
                if effective_step is not None:
                    state.recorded_tool_call_steps[tool_call_id] = effective_step

            start_notes: tuple[Any, ...] = ()
            cm = (
                contextlib.suppress(FencingError, ConflictError)
                if suppress_errors
                else contextlib.nullcontext()
            )
            with cm:
                async with self._database.session() as session:
                    await record_tool_effect_started(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        turn_id=turn_id,
                    )
                    if egress_gate is not None and endpoint_id is not None:
                        _ev, start_notes = await append_and_build_execution_step(
                            session,
                            egress_gate=egress_gate,
                            endpoint_id=endpoint_id,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            turn_id=turn_id,
                            event_type="tool_call",
                            payload=build_tool_call_payload(
                                turn_id=turn_id,
                                step=effective_step,
                                tool_call_id=tool_call_id,
                                tool_name=tool_name,
                                args=args_dict,
                                origin=origin,
                            ),
                            origin_source=origin_source,
                            causation_message_id=causation_message_id,
                        )
                    await session.commit()
            if egress_gate is not None and start_notes:
                await publish_notifications_best_effort(egress_gate.redis, start_notes)
            return True, effective_step

    async def record_denied(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        origin: ToolCallOrigin,
        state: _OarRunState,
        egress_gate: SwitchboardEgressGate,
        endpoint_id: str,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
    ) -> None:
        """Record a ``policy_denied`` call and close any pre-existing started ``ToolEffect``."""
        args_dict = dict(args)
        async with state.step_flush_lock:
            if tool_call_id in state.recorded_tool_result_ids:
                return
            already_started = tool_call_id in state.recorded_tool_call_ids
            effective_step: int | None
            if not already_started:
                state.tool_boundary_seq += 1
                flushed_step = await _flush_oar_assistant_step_unlocked(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    state=state,
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    pending_tool_calls=[
                        {
                            "tool_call_id": tool_call_id,
                            "tool_name": tool_name,
                            "args": args_dict,
                            "thought_signature": None,
                        }
                    ],
                    finish_reason="tool_calls",
                    suppress_errors=True,
                )
                effective_step = flushed_step or (state.step_counter or None)
                state.recorded_tool_call_ids.add(tool_call_id)
                if effective_step is not None:
                    state.recorded_tool_call_steps[tool_call_id] = effective_step
            else:
                effective_step = state.recorded_tool_call_steps.get(tool_call_id) or (
                    state.step_counter or None
                )
            state.recorded_tool_result_ids.add(tool_call_id)

            notes: list[Any] = []
            with contextlib.suppress(FencingError, ConflictError):
                async with self._database.session() as session:
                    if already_started:
                        # Close any SSE-created ToolEffect(status="started") so no dangling
                        # started row triggers false [system:recovery] on the next turn.
                        await record_tool_effect_finished(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            status="failed",
                            turn_id=turn_id,
                            result_summary={"ok": False, "error": "policy_denied"},
                        )
                    else:
                        _ev1, n1 = await append_and_build_execution_step(
                            session,
                            egress_gate=egress_gate,
                            endpoint_id=endpoint_id,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            turn_id=turn_id,
                            event_type="tool_call",
                            payload=build_tool_call_payload(
                                turn_id=turn_id,
                                step=effective_step,
                                tool_call_id=tool_call_id,
                                tool_name=tool_name,
                                args=args_dict,
                                origin=origin,
                            ),
                            origin_source=origin_source,
                            causation_message_id=causation_message_id,
                        )
                        notes.extend(n1)
                    _ev2, n2 = await append_and_build_execution_step(
                        session,
                        egress_gate=egress_gate,
                        endpoint_id=endpoint_id,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        turn_id=turn_id,
                        event_type="tool_result",
                        payload=build_tool_result_payload(
                            turn_id=turn_id,
                            step=effective_step,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            status="policy_denied",
                            result_payload=ToolResultTrajectoryPayload(
                                output={"error": "policy_denied", "tool_name": tool_name}
                            ),
                        ),
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                    )
                    notes.extend(n2)
                    await session.commit()
            if notes:
                await publish_notifications_best_effort(egress_gate.redis, notes)

    async def record_finish(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        status: ToolResultStatus,
        output: Any,
        summary: Mapping[str, Any] | None = None,
        step: int | None = None,
        state: _OarRunState | None = None,
        egress_gate: SwitchboardEgressGate | None = None,
        endpoint_id: str | None = None,
        origin_source: SwitchboardSource | None = None,
        causation_message_id: str | None = None,
        suppress_errors: bool = True,
    ) -> None:
        """Persist ``ToolEffect`` completion and bounded ``tool_result`` with symmetric dedup."""
        if state is not None and tool_call_id:
            if tool_call_id in state.recorded_tool_result_ids:
                return
            state.recorded_tool_result_ids.add(tool_call_id)

        effective_step = (
            step
            if step is not None
            else (
                state.recorded_tool_call_steps.get(tool_call_id)
                if state is not None and tool_call_id
                else (state.step_counter or None if state is not None else None)
            )
        )
        prepared = await prepare_tool_result_output(
            output,
            inline_max_bytes=self._trajectory_inline_max_bytes,
            artifact_store=self._artifact_store,
            namespace=namespace,
            resource_group_id=resource_group_id,
            tool_call_id=tool_call_id or tool_name,
            http_client=self._http.get() if self._artifact_store is not None else None,
        )
        eff_summary = (
            dict(summary)
            if summary is not None
            else (
                {"ok": False, "status": status}
                if status in ("cancelled", "policy_denied")
                else {"ok": status == "completed"}
            )
        )
        eff_status: Literal["completed", "failed", "interrupted"]
        if status == "completed":
            eff_status = "completed"
        elif status == "interrupted":
            eff_status = "interrupted"
        else:
            eff_status = "failed"
        end_notes: tuple[Any, ...] = ()
        cm = (
            contextlib.suppress(FencingError, ConflictError)
            if suppress_errors
            else contextlib.nullcontext()
        )
        with cm:
            async with self._database.session() as session:
                if tool_call_id:
                    await record_tool_effect_finished(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        status=eff_status,
                        turn_id=turn_id,
                        result_summary=eff_summary,
                    )
                if egress_gate is not None and endpoint_id is not None:
                    _ev, end_notes = await append_and_build_execution_step(
                        session,
                        egress_gate=egress_gate,
                        endpoint_id=endpoint_id,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        turn_id=turn_id,
                        event_type="tool_result",
                        payload=build_tool_result_payload(
                            turn_id=turn_id,
                            step=effective_step,
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            status=status,
                            result_payload=prepared,
                        ),
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                    )
                await session.commit()
        if egress_gate is not None and end_notes:
            await publish_notifications_best_effort(egress_gate.redis, end_notes)


class _ToolEffectRecordingExecutor:
    """``TrajectoryAwareRuntimeToolExecutor`` delegating to ``_OarToolTrajectoryRecorder``."""

    def __init__(
        self,
        *,
        inner: RuntimeToolExecutor,
        active_turns: Mapping[str, _ActiveTunnelTurnMeta],
        recorder: _OarToolTrajectoryRecorder,
    ) -> None:
        self._inner = inner
        self._active_turns = active_turns
        self._recorder = recorder

    def extra_tool_definitions(self) -> list[dict[str, Any]]:
        extra_fn = getattr(self._inner, "extra_tool_definitions", None)
        if callable(extra_fn):
            return list(extra_fn())
        return []

    async def record_policy_denied(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        tool_call_id: str | None = None,
    ) -> None:
        meta = self._active_turns.get(ctx.tunnel_id)
        if meta is None:
            return
        await self._recorder.record_denied(
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id or new_id("turn"),
            tool_call_id=tool_call_id or new_id("mcp_tc"),
            tool_name=tool_name,
            args=arguments,
            origin="runtime_mcp",
            state=meta.state,
            egress_gate=meta.egress_gate,
            endpoint_id=meta.endpoint_id,
            origin_source=meta.origin_source,
            causation_message_id=meta.causation_message_id,
        )

    async def call_tool(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        return await self.call_tool_with_id(ctx, tool_name, arguments, tool_call_id=None)

    async def call_tool_with_id(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        tool_call_id: str | None = None,
    ) -> Any:
        meta = self._active_turns.get(ctx.tunnel_id)
        tc_id = tool_call_id or new_id("mcp_tc")
        turn_id = ctx.turn_id or new_id("turn")
        _, effective_step = await self._recorder.record_start(
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=turn_id,
            tool_call_id=tc_id,
            tool_name=tool_name,
            args=arguments,
            origin="runtime_mcp",
            state=meta.state if meta is not None else None,
            egress_gate=meta.egress_gate if meta is not None else None,
            endpoint_id=meta.endpoint_id if meta is not None else None,
            origin_source=meta.origin_source if meta is not None else None,
            causation_message_id=meta.causation_message_id if meta is not None else None,
            suppress_errors=False,
        )

        effective_ctx = (
            replace(
                ctx,
                sink_contexts_by_source={
                    sid: tuple(items)
                    for sid, items in meta.state.sink_contexts_by_source.items()
                },
                all_sink_contexts=tuple(meta.state.all_sink_contexts),
            )
            if meta is not None
            else ctx
        )
        try:
            result = await self._inner.call_tool(effective_ctx, tool_name, arguments)
        except Exception as exc:
            await self._recorder.record_finish(
                namespace=ctx.namespace,
                resource_group_id=ctx.resource_group_id,
                thread_id=ctx.thread_id,
                fencing_token=ctx.fencing_token,
                turn_id=turn_id,
                tool_call_id=tc_id,
                tool_name=tool_name,
                status="failed",
                output={
                    "error": "tool_execution_error",
                    "tool_name": tool_name,
                    "message": str(exc),
                },
                summary={"ok": False, "error": str(exc)},
                step=effective_step,
                state=meta.state if meta is not None else None,
                egress_gate=meta.egress_gate if meta is not None else None,
                endpoint_id=meta.endpoint_id if meta is not None else None,
                origin_source=meta.origin_source if meta is not None else None,
                causation_message_id=meta.causation_message_id if meta is not None else None,
                suppress_errors=True,
            )
            raise

        is_err = is_tool_error_result(result)
        await self._recorder.record_finish(
            namespace=ctx.namespace,
            resource_group_id=ctx.resource_group_id,
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=turn_id,
            tool_call_id=tc_id,
            tool_name=tool_name,
            status="failed" if is_err else "completed",
            output=result,
            summary=(
                {"ok": False, "error": str(result.get("error"))}
                if is_err and isinstance(result, Mapping)
                else {"ok": not is_err}
            ),
            step=effective_step,
            state=meta.state if meta is not None else None,
            egress_gate=meta.egress_gate if meta is not None else None,
            endpoint_id=meta.endpoint_id if meta is not None else None,
            origin_source=meta.origin_source if meta is not None else None,
            causation_message_id=meta.causation_message_id if meta is not None else None,
            suppress_errors=True,
        )
        return result


class _ExternalMcpTrajectoryObserver:
    """``ExternalMcpObserver`` adapter delegating recording to ``_OarToolTrajectoryRecorder``."""

    def __init__(
        self,
        *,
        active_turns: Mapping[str, _ActiveTunnelTurnMeta],
        recorder: _OarToolTrajectoryRecorder,
    ) -> None:
        self._active_turns = active_turns
        self._recorder = recorder

    async def on_tool_denied(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        tool_call_id: str,
    ) -> None:
        meta = self._active_turns.get(ctx.tunnel_id)
        if meta is None:
            return
        await self._recorder.record_denied(
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id or new_id("turn"),
            tool_call_id=tool_call_id,
            tool_name=f"{server_id}:{tool_name}",
            args=arguments,
            origin="ext_mcp",
            state=meta.state,
            egress_gate=meta.egress_gate,
            endpoint_id=meta.endpoint_id,
            origin_source=meta.origin_source,
            causation_message_id=meta.causation_message_id,
        )

    async def on_tool_start(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        tool_call_id: str,
    ) -> None:
        meta = self._active_turns.get(ctx.tunnel_id)
        if meta is None:
            return
        await self._recorder.record_start(
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id or new_id("turn"),
            tool_call_id=tool_call_id,
            tool_name=f"{server_id}:{tool_name}",
            args=arguments,
            origin="ext_mcp",
            state=meta.state,
            egress_gate=meta.egress_gate,
            endpoint_id=meta.endpoint_id,
            origin_source=meta.origin_source,
            causation_message_id=meta.causation_message_id,
            suppress_errors=True,
        )

    async def on_tool_finish(
        self,
        ctx: TunnelContext,
        *,
        server_id: str,
        tool_name: str,
        tool_call_id: str,
        status: Literal["completed", "failed"],
        output: Any,
    ) -> None:
        meta = self._active_turns.get(ctx.tunnel_id)
        if meta is None:
            return
        await self._recorder.record_finish(
            namespace=ctx.namespace,
            resource_group_id=ctx.resource_group_id,
            thread_id=ctx.thread_id,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id or new_id("turn"),
            tool_call_id=tool_call_id,
            tool_name=f"{server_id}:{tool_name}",
            status=status,
            output=output,
            state=meta.state,
            egress_gate=meta.egress_gate,
            endpoint_id=meta.endpoint_id,
            origin_source=meta.origin_source,
            causation_message_id=meta.causation_message_id,
            suppress_errors=True,
        )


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
    last_folded_event_seq: int = 0
    cancel_mode: Literal["cooperative", "force"] | None = None


@dataclass
class _OarRunState:
    """Mutable per-turn state tracked across OAR event consumption and control handling."""

    cancel_mode: str | None = None
    cancel_reason: str | None = None
    revocation_denied: bool = False
    runner_crashed: bool = False
    finalized: bool = False
    failed_reason: str | None = None
    egress_retries: int = 0
    committed_message_id: str | None = None
    observed_harness_session_id: str | None = None
    sink_contexts_by_source: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    all_sink_contexts: list[dict[str, Any]] = field(default_factory=list)
    usage_totals: dict[str, int] = field(
        default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )
    provider_family: str | None = None
    model: str | None = None
    step_counter: int = 0
    step_thinking_chunks: list[str] = field(default_factory=list)
    step_text_chunks: list[str] = field(default_factory=list)
    step_thought_signature: str | None = None
    step_usage: dict[str, int] = field(
        default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )
    step_has_usage: bool = False
    step_flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tool_boundary_seq: int = 0
    recorded_tool_call_ids: set[str] = field(default_factory=set)
    recorded_tool_result_ids: set[str] = field(default_factory=set)
    recorded_tool_call_steps: dict[str, int] = field(default_factory=dict)

    def has_pending_step_content(self) -> bool:
        """Return ``True`` when thinking, text, or usage awaits ``assistant_step`` flush."""
        return bool(self.step_thinking_chunks or self.step_text_chunks or self.step_has_usage)

    def clear_step_buffers(self) -> None:
        self.step_thinking_chunks.clear()
        self.step_text_chunks.clear()
        self.step_thought_signature = None
        self.step_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.step_has_usage = False

    def build_sink_context(self, namespace: str, source_id: str) -> dict[str, Any]:
        return {
            "namespace": namespace,
            "source_items": [dict(x) for x in self.sink_contexts_by_source.get(source_id, ())],
            "all_items": [dict(x) for x in self.all_sink_contexts],
        }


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
        switchboard: SwitchboardService,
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
        trajectory_inline_max_bytes: int = DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
    ) -> None:
        self._database = database
        self._switchboard = switchboard
        self._registry = registry
        self._artifact_store = artifact_store
        self._redis = redis
        self._telemetry = telemetry
        self._max_egress_retries = max(0, max_egress_retries)
        self._delta_flush_interval = max(0.01, delta_flush_interval_seconds)
        self._delta_flush_max_chars = max(1, delta_flush_max_chars)
        self._db_control_poll_interval = max(0.05, db_control_poll_interval_seconds)
        self._trajectory_inline_max_bytes = max(1, trajectory_inline_max_bytes)

        self._active_turns: dict[str, _ActiveTunnelTurnMeta] = {}
        shared_spill_client = (
            tool_executor.http_client
            if isinstance(tool_executor, KalyRuntimeToolExecutor)
            else None
        )
        self._tool_recorder = _OarToolTrajectoryRecorder(
            database=database,
            artifact_store=artifact_store,
            trajectory_inline_max_bytes=self._trajectory_inline_max_bytes,
            http_client=shared_spill_client,
        )
        self._recording_executor = _ToolEffectRecordingExecutor(
            inner=tool_executor,
            active_turns=self._active_turns,
            recorder=self._tool_recorder,
        )
        self._ext_mcp_observer = _ExternalMcpTrajectoryObserver(
            active_turns=self._active_turns,
            recorder=self._tool_recorder,
        )
        self._llm_app = LlmProxyApp()
        self._runtime_mcp_app = RuntimeMcpApp(executor=self._recording_executor)
        self._ext_mcp_app = ExternalMcpProxyApp(observer=self._ext_mcp_observer)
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
        await self._tool_recorder.aclose()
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
        egress_gate: SwitchboardEgressGate,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
    ) -> (
        tuple[ThreadMachine, Machine, MachineHandle, ControlEndpoint, MachineLease | None]
        | OarTurnOutcome
    ):
        """Verify an active ``rw`` execution host and acquire its ``ControlEndpoint``."""
        endpoint_id = f"thread:{thread.thread_id}"
        async with self._database.session() as session:
            mounts = await repositories.list_thread_machines(session, thread.thread_id)
            exec_mounts = [m for m in mounts if m.is_execution_host and m.permissions == "rw"]
            if not exec_mounts:
                _ev, notes = await append_and_build_execution_step(
                    session,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={"reason": "missing_execution_host"},
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                await session.commit()
                await publish_notifications_best_effort(egress_gate.redis, notes)
                return OarTurnOutcome(status="failed", reason="missing_execution_host")

            exec_mount = exec_mounts[0]
            machine = await repositories.get_machine(session, exec_mount.machine_id)
            if machine is None or machine.status != "active":
                _ev, notes = await append_and_build_execution_step(
                    session,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={
                        "reason": "execution_host_unavailable",
                        "machine_id": exec_mount.machine_id,
                    },
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                await session.commit()
                await publish_notifications_best_effort(egress_gate.redis, notes)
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
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                resource_group_id=thread.resource_group_id,
                namespace=thread.namespace,
                fencing_token=fencing_token,
                turn_id=turn_id,
                machine=machine,
                alias=exec_mount.alias,
                exc=exc,
                origin_source=origin_source,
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
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": exc.code, "message": str(exc)},
                origin_source=origin_source,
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

    async def _drain_and_forward_mid_run_steer(
        self,
        *,
        td: MachineDaemonClient,
        oar_session_id: str,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        state: _OarRunState,
        fallback_text: str = "",
    ) -> None:
        """Drain pending mid-run ``high`` Switchboard steer items and forward to OAR."""
        steered_batches = await drain_mid_run_steer(
            database=self._database,
            redis=self._redis,
            switchboard=self._switchboard,
            thread_id=thread.thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
        )
        blocks: list[str] = []
        for res in steered_batches:
            blocks.append(res.batch.rendered_text)
            for item in res.batch.items:
                if item.sink_context:
                    sc = dict(item.sink_context)
                    state.sink_contexts_by_source.setdefault(item.source_id, []).append(sc)
                    state.all_sink_contexts.append(sc)
        steer_text = "\n\n".join(blocks) if blocks else fallback_text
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
        renew_admission: RenewAdmissionFn | None,
        state: _OarRunState,
        prompt_dispatched: asyncio.Event | None = None,
    ) -> None:
        """Forward Redis/DB control signals and drain events to the running OAR session.

        Mid-turn ``high`` Switchboard steering is armed strictly AFTER
        ``prompt_dispatched`` is set (i.e. after ``td.oar_prompt`` completes on
        prompted turns), and is disabled altogether during standalone compact
        turns (``supports_mid_turn_steer=False``) so ``high`` items remain
        ``pending`` for a subsequent full turn instead of being lost.
        ``cancel``, ``drain_event``, ``revocation_check``, and ``compact``
        remain active from loop entry.
        """
        drain_wait_task: asyncio.Task[bool] | None = (
            asyncio.create_task(drain_event.wait()) if drain_event is not None else None
        )
        steer_armed = supports_mid_turn_steer and (
            prompt_dispatched is None or prompt_dispatched.is_set()
        )
        prompt_wait_task: asyncio.Task[bool] | None = (
            asyncio.create_task(prompt_dispatched.wait())
            if (supports_mid_turn_steer and not steer_armed and prompt_dispatched is not None)
            else None
        )
        buffered_steer_fallback: list[str] = []
        try:
            # If steering is already armed at entry, close startup races immediately.
            if steer_armed:
                with contextlib.suppress(Exception):
                    await self._drain_and_forward_mid_run_steer(
                        td=td,
                        oar_session_id=oar_session_id,
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        state=state,
                    )

            while True:
                get_task = asyncio.create_task(control_queue.get())
                wait_set: set[asyncio.Task[Any]] = {get_task}
                if drain_wait_task is not None:
                    wait_set.add(drain_wait_task)
                if prompt_wait_task is not None:
                    wait_set.add(prompt_wait_task)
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

                prompt_just_armed = False
                if prompt_wait_task is not None and prompt_wait_task in done:
                    steer_armed = True
                    prompt_wait_task = None
                    prompt_just_armed = True

                timed_out = not done
                if timed_out:
                    # Periodic DB ControlSignal fallback poll (always active before & after prompt).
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

                drained_steer_this_iter = False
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
                        ctrl_text = str(ctrl.get("text") or "")
                        if steer_armed:
                            if ctrl_text:
                                buffered_steer_fallback.append(ctrl_text)
                            fallback_text = "\n\n".join(buffered_steer_fallback)
                            buffered_steer_fallback.clear()
                            await self._drain_and_forward_mid_run_steer(
                                td=td,
                                oar_session_id=oar_session_id,
                                thread=thread,
                                fencing_token=fencing_token,
                                turn_id=turn_id,
                                state=state,
                                fallback_text=fallback_text,
                            )
                            drained_steer_this_iter = True
                        elif supports_mid_turn_steer and ctrl_text:
                            # Defer forwarding until td.oar_prompt completes.
                            buffered_steer_fallback.append(ctrl_text)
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

                # Drain pending DB `high` steer items strictly after prompt_dispatched is armed
                # (immediately on arm transition to close startup races, and on periodic DB ticks).
                if (
                    steer_armed
                    and not drained_steer_this_iter
                    and (prompt_just_armed or timed_out)
                    and state.cancel_mode is None
                    and not state.revocation_denied
                ):
                    fallback_text = "\n\n".join(buffered_steer_fallback)
                    buffered_steer_fallback.clear()
                    with contextlib.suppress(Exception):
                        await self._drain_and_forward_mid_run_steer(
                            td=td,
                            oar_session_id=oar_session_id,
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            state=state,
                            fallback_text=fallback_text,
                        )
        finally:
            for wait_task in (drain_wait_task, prompt_wait_task):
                if wait_task is not None and not wait_task.done():
                    wait_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wait_task

    async def _handle_oar_tool_event(
        self,
        *,
        ev: OarEvent,
        data_map: Mapping[str, Any],
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        egress_gate: SwitchboardEgressGate,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        state: _OarRunState,
    ) -> None:
        endpoint_id = f"thread:{thread.thread_id}"
        if ev.event_type == "tool_call":
            call_id = str(data_map.get("tool_call_id") or data_map.get("id") or new_id("oar_tc"))
            tool_name = str(
                data_map.get("tool_name") or data_map.get("name") or "oar_local_tool"
            )
            parsed_args = _parse_oar_tool_args(data_map)
            thought_sig = (
                str(data_map["thought_signature"])
                if data_map.get("thought_signature")
                else None
            )
            await self._tool_recorder.record_start(
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                tool_call_id=call_id,
                tool_name=tool_name,
                args=parsed_args,
                origin="oar_native",
                thought_signature=thought_sig,
                state=state,
                egress_gate=egress_gate,
                endpoint_id=endpoint_id,
                origin_source=origin_source,
                causation_message_id=causation_message_id,
                suppress_errors=False,
            )
            return

        call_id = str(data_map.get("tool_call_id") or data_map.get("id") or "")
        tool_name = str(data_map.get("tool_name") or data_map.get("name") or "oar_local_tool")
        raw_status = data_map.get("status")
        is_err = bool(data_map.get("is_error") or data_map.get("error"))
        res_status: ToolResultStatus
        if raw_status in ("completed", "failed", "policy_denied", "cancelled", "interrupted"):
            res_status = raw_status  # type: ignore[assignment]
        else:
            res_status = "failed" if is_err else "completed"

        if "output" in data_map:
            raw_output: Any = data_map["output"]
        elif "result" in data_map:
            raw_output = data_map["result"]
        elif "content" in data_map:
            raw_output = data_map["content"]
        elif "error" in data_map:
            raw_output = data_map["error"]
        else:
            raw_output = None

        await self._tool_recorder.record_finish(
            namespace=thread.namespace,
            resource_group_id=thread.resource_group_id,
            thread_id=thread.thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            tool_call_id=call_id,
            tool_name=tool_name,
            status=res_status,
            output=raw_output,
            state=state,
            egress_gate=egress_gate,
            endpoint_id=endpoint_id,
            origin_source=origin_source,
            causation_message_id=causation_message_id,
            suppress_errors=False,
        )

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
        egress_gate: SwitchboardEgressGate,
        sources_by_id: Mapping[str, SwitchboardSource],
        authorized_source_ids: Collection[str],
        default_source_id: str | None,
        control_queue: asyncio.Queue[dict[str, Any]],
        origin_source: SwitchboardSource | None = None,
        drain_event: asyncio.Event | None = None,
        causation_message_id: str | None = None,
        sink_contexts_by_source: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        all_sink_contexts: Sequence[Mapping[str, Any]] = (),
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
        want_compact: bool = False,
        renew_admission: RenewAdmissionFn | None = None,
    ) -> OarTurnOutcome:
        """Execute one leased OAR turn with strict per-Thread tunnel isolation and cleanup."""
        endpoint_id = f"thread:{thread.thread_id}"
        resolved = await self._resolve_execution_host(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            egress_gate=egress_gate,
            origin_source=origin_source,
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
        state = _OarRunState(
            sink_contexts_by_source={
                sid: [dict(x) for x in items]
                for sid, items in (sink_contexts_by_source or {}).items()
            },
            all_sink_contexts=[dict(x) for x in all_sink_contexts],
        )
        prior_folded_seq = (
            checkpoint.last_folded_event_seq if checkpoint is not None else 0
        )

        try:
            harness_cfg = (
                thread.harness_config if isinstance(thread.harness_config, Mapping) else {}
            )
            oar_runtime = str(
                harness_cfg.get("oar_runtime")
                or admission.runtime_config.get("oar_runtime")
                or "default"
            )
            state.provider_family = resolve_provider_family(admission.runtime_config)
            state.model = _resolve_oar_model(admission.runtime_config, oar_runtime)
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
                    last_folded_event_seq=prior_folded_seq,
                )

            td = self._control_client_factory(endpoint)
            touch_last_used = True

            # Verify guest daemon advertises OAR enabled before opening tunnel/session.
            daemon_caps = await td.get_capabilities()
            if not daemon_caps.oar_enabled:
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={
                        "reason": "oar_disabled",
                        "machine_id": machine.machine_id,
                    },
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    suppress_errors=True,
                )
                return OarTurnOutcome(
                    status="failed",
                    reason="oar_disabled",
                    host_machine_id=machine.machine_id,
                    last_folded_event_seq=prior_folded_seq,
                )

            tunnel_desc = await td.create_tunnel(
                thread_id=thread.thread_id,
                machine_id=machine.machine_id,
            )
            tunnel_id = tunnel_desc.tunnel_id
            self._active_turns[tunnel_id] = _ActiveTunnelTurnMeta(
                endpoint_id=endpoint_id,
                origin_source=origin_source,
                egress_gate=egress_gate,
                causation_message_id=causation_message_id,
                state=state,
            )

            tunnel_ctx = TunnelContext(
                tunnel_id=tunnel_id,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                machine_id=machine.machine_id,
                turn_id=turn_id,
                fencing_token=fencing_token,
                sink_contexts_by_source={
                    sid: tuple(items) for sid, items in state.sink_contexts_by_source.items()
                },
                all_sink_contexts=tuple(state.all_sink_contexts),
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

            # Never arm mid-turn steer during standalone compact (no prompt executed),
            # and on prompted turns gate all steer draining strictly after td.oar_prompt.
            is_prompted_turn = bool(inbound_prompt.strip())
            prompt_dispatched = asyncio.Event()
            control_task = asyncio.create_task(
                self._run_control_loop(
                    td=td,
                    oar_session_id=oar_session_id,
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    control_queue=control_queue,
                    drain_event=drain_event,
                    supports_mid_turn_steer=supports_mid_turn_steer and is_prompted_turn,
                    supports_compact=supports_compact,
                    renew_admission=renew_admission,
                    state=state,
                    prompt_dispatched=prompt_dispatched,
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
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                        state=state,
                    )
                    draining = drain_event is not None and drain_event.is_set()
                    if (
                        state.cancel_mode is None
                        and not state.revocation_denied
                        and not state.runner_crashed
                        and not draining
                    ):
                        await emit_execution_step_committed(
                            database=self._database,
                            egress_gate=egress_gate,
                            endpoint_id=endpoint_id,
                            thread_id=thread.thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            event_type="context_compacted",
                            payload={"harness_type": "oar", "session_id": oar_session_id},
                            origin_source=origin_source,
                            causation_message_id=causation_message_id,
                            suppress_errors=True,
                        )
                    # Standalone compact sends no prompt: preserve prior watermark/mounts.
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
                        preserved_folded_seq=prior_folded_seq,
                        last_machine_state_digest=prev_digest,
                        mounted_machines=prev_mounts,
                    )
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="context_compacted",
                    payload={"harness_type": "oar", "session_id": oar_session_id},
                    origin_source=origin_source,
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
            prompt_dispatched.set()

            await self._consume_oar_event_stream(
                td=td,
                oar_session_id=oar_session_id,
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                egress_gate=egress_gate,
                sources_by_id=sources_by_id,
                authorized_source_ids=authorized_source_ids,
                default_source_id=default_source_id,
                origin_source=origin_source,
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
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": reason, "message": str(exc)},
                origin_source=origin_source,
                causation_message_id=causation_message_id,
                suppress_errors=True,
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(endpoint_id, turn_id, reason=reason)
            return OarTurnOutcome(
                status="failed",
                reason=reason,
                harness_session_id=state.observed_harness_session_id,
                host_machine_id=machine.machine_id,
                session_dir=oar_session_dir,
                usage=state.usage_totals,
                last_folded_event_seq=prior_folded_seq,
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
        egress_gate: SwitchboardEgressGate,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        state: _OarRunState,
    ) -> None:
        """Consume OAR SSE events until async standalone ``/compact`` completes or exits."""
        endpoint_id = f"thread:{thread.thread_id}"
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
                    and not state.revocation_denied
                ):
                    state.runner_crashed = True
                    state.failed_reason = "oar_runner_crashed"
                    await emit_execution_step_committed(
                        database=self._database,
                        egress_gate=egress_gate,
                        endpoint_id=endpoint_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        event_type="turn_failed",
                        payload={
                            "reason": state.failed_reason,
                            "exit_code": exit_code,
                            "signal": sig,
                        },
                        origin_source=origin_source,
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
        egress_gate: SwitchboardEgressGate,
        sources_by_id: Mapping[str, SwitchboardSource],
        authorized_source_ids: Collection[str],
        default_source_id: str | None,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        drain_event: asyncio.Event | None,
        state: _OarRunState,
    ) -> None:
        endpoint_id = f"thread:{thread.thread_id}"
        auth_list = list(authorized_source_ids)

        def _make_filter() -> SourceStreamFilter:
            return SourceStreamFilter(
                turn_id=turn_id,
                authorized_source_ids=auth_list,
                default_source_id=default_source_id,
            )

        stream_filter = _make_filter()

        def _make_coalescer() -> DeltaCoalescer:
            return DeltaCoalescer(
                egress_gate=egress_gate,
                endpoint_id=endpoint_id,
                source_resolver=lambda: (
                    sources_by_id.get(stream_filter.target_source_id)
                    if stream_filter.target_source_id is not None
                    else None
                ),
                stream_id=turn_id,
                flush_interval_seconds=self._delta_flush_interval,
                flush_max_chars=self._delta_flush_max_chars,
            )

        coalescer = _make_coalescer()
        filter_has_input = False
        last_seen_tool_boundary_seq = state.tool_boundary_seq

        async def _reset_filter_if_tool_boundary_advanced() -> None:
            nonlocal stream_filter, coalescer, filter_has_input, last_seen_tool_boundary_seq
            if state.tool_boundary_seq == last_seen_tool_boundary_seq:
                return
            last_seen_tool_boundary_seq = state.tool_boundary_seq
            if filter_has_input or coalescer.emitted_any:
                coalescer.discard_buffered()
                if coalescer.emitted_any:
                    with contextlib.suppress(ConflictError):
                        await egress_gate.reset_draft(
                            endpoint_id, turn_id, reason="tool_call_superseded"
                        )
                stream_filter = _make_filter()
                coalescer = _make_coalescer()
                filter_has_input = False

        async def _finalize_filter(*, allow_recovery: bool = True) -> bool:
            nonlocal stream_filter, coalescer, filter_has_input, last_seen_tool_boundary_seq
            await _reset_filter_if_tool_boundary_advanced()
            fin = await finalize_source_stream_filter(
                database=self._database,
                egress_gate=egress_gate,
                stream_filter=stream_filter,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                sources_by_id=sources_by_id,
                sink_context_builder=lambda sid: state.build_sink_context(thread.namespace, sid),
                coalescer=coalescer,
                authorized_source_ids=auth_list,
                step=state.step_counter or 1,
                origin_source=origin_source,
                causation_message_id=causation_message_id,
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
                recovery_text = fin.recovery_prompt or ""
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="context_injected",
                    payload=build_context_injected_payload(
                        turn_id=turn_id,
                        kind="egress_recovery_prompt",
                        text=recovery_text,
                        details={
                            "draft_id": fin.staged_draft_id,
                            "reason": fin.violation_reason,
                            "retry_attempt": state.egress_retries,
                        },
                    ),
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                stream_filter = _make_filter()
                coalescer = _make_coalescer()
                filter_has_input = False
                last_seen_tool_boundary_seq = state.tool_boundary_seq
                await td.oar_prompt(
                    oar_session_id,
                    {
                        "text": recovery_text,
                        "turn_id": turn_id,
                        "recovery_attempt": state.egress_retries,
                    },
                )
                return False

            state.failed_reason = "egress_protocol_violation"
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": state.failed_reason},
                origin_source=origin_source,
                causation_message_id=causation_message_id,
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(
                    endpoint_id, turn_id, reason=state.failed_reason
                )
            state.finalized = True
            return True

        async for ev in td.stream_oar_events(oar_session_id):
            data_map: Mapping[str, Any] = ev.data if isinstance(ev.data, Mapping) else {}
            raw_hs_id = data_map.get("harness_session_id")
            if isinstance(raw_hs_id, str) and raw_hs_id:
                state.observed_harness_session_id = raw_hs_id

            if ev.event_type == "text_delta":
                await _reset_filter_if_tool_boundary_advanced()
                chunk = str(data_map.get("text") or data_map.get("delta") or "")
                if chunk:
                    state.step_text_chunks.append(chunk)
                    filter_has_input = True
                if data_map.get("thought_signature"):
                    state.step_thought_signature = str(data_map["thought_signature"])
                authorized = stream_filter.feed(chunk)
                if authorized:
                    await coalescer.append(authorized)
            elif ev.event_type == "thinking_delta":
                thinking = str(data_map.get("text") or data_map.get("delta") or "")
                if thinking:
                    state.step_thinking_chunks.append(thinking)
                if data_map.get("thought_signature"):
                    state.step_thought_signature = str(data_map["thought_signature"])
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
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    state=state,
                )
                if ev.event_type == "tool_call":
                    await _reset_filter_if_tool_boundary_advanced()
            elif ev.event_type == "usage":
                in_tok = int(data_map.get("input_tokens") or 0)
                out_tok = int(data_map.get("output_tokens") or 0)
                tot_tok = int(data_map.get("total_tokens") or (in_tok + out_tok))
                state.usage_totals["input_tokens"] += in_tok
                state.usage_totals["output_tokens"] += out_tok
                state.usage_totals["total_tokens"] += tot_tok
                state.step_usage["input_tokens"] += in_tok
                state.step_usage["output_tokens"] += out_tok
                state.step_usage["total_tokens"] += tot_tok
                state.step_has_usage = True
            elif ev.event_type == "turn_ended":
                await _flush_oar_assistant_step(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    state=state,
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    finish_reason=str(data_map.get("finish_reason") or "stop"),
                )
                if await _finalize_filter(allow_recovery=True):
                    break
            elif ev.event_type == "aborted":
                await _flush_oar_assistant_step(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    state=state,
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    finish_reason="aborted",
                    suppress_errors=True,
                )
                coalescer.discard_buffered()
                break
            elif ev.event_type == "session_closed":
                await _flush_oar_assistant_step(
                    database=self._database,
                    egress_gate=egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    state=state,
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    finish_reason="session_closed",
                    suppress_errors=True,
                )
                exit_code = data_map.get("exit_code")
                sig = data_map.get("signal")
                crashed = (exit_code is not None and exit_code != 0) or (
                    bool(sig) and str(sig).strip() != ""
                )
                if (
                    crashed
                    and state.cancel_mode is None
                    and not state.revocation_denied
                ):
                    state.runner_crashed = True
                    state.failed_reason = "oar_runner_crashed"
                    coalescer.discard_buffered()
                    await emit_execution_step_committed(
                        database=self._database,
                        egress_gate=egress_gate,
                        endpoint_id=endpoint_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        event_type="turn_failed",
                        payload={
                            "reason": state.failed_reason,
                            "exit_code": exit_code,
                            "signal": sig,
                        },
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                        suppress_errors=True,
                    )
                elif (
                    not state.finalized
                    and state.cancel_mode is None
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
            and not state.revocation_denied
            and not state.runner_crashed
            and not draining
            and state.egress_retries > 0
        ):
            state.failed_reason = "egress_protocol_violation"
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_failed",
                payload={"reason": state.failed_reason},
                origin_source=origin_source,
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
        egress_gate: SwitchboardEgressGate,
        drain_event: asyncio.Event | None,
        state: _OarRunState,
        preserved_folded_seq: int | None = None,
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
    ) -> OarTurnOutcome:
        endpoint_id = f"thread:{thread.thread_id}"
        draining = drain_event is not None and drain_event.is_set()
        is_aborted_turn = (
            state.cancel_mode is not None
            or draining
            or state.revocation_denied
            or state.runner_crashed
            or state.failed_reason is not None
        )
        if is_aborted_turn:
            abort_reason = (
                state.cancel_reason
                or ("worker_draining" if draining else None)
                or state.failed_reason
                or "oar_aborted"
            )
            with contextlib.suppress(ConflictError):
                await egress_gate.abort_turn(endpoint_id, turn_id, reason=abort_reason)

        is_interrupted = (
            state.cancel_mode == "force"
            or draining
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
        saved_folded_seq = preserved_folded_seq or 0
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
                    last_folded_event_seq=preserved_folded_seq,
                    snapshot_payload=metadata_payload,
                    oar_runtime=oar_runtime,
                    harness_session_id=state.observed_harness_session_id,
                    host_machine_id=machine_id,
                    session_dir=oar_session_dir,
                    last_machine_state_digest=last_machine_state_digest,
                )
                await session.commit()
                checkpoint_id = saved_chk.checkpoint_id
                saved_folded_seq = saved_chk.last_folded_event_seq

        common_kwargs: dict[str, Any] = {
            "harness_session_id": state.observed_harness_session_id,
            "host_machine_id": machine_id,
            "session_dir": oar_session_dir,
            "checkpoint_id": checkpoint_id,
            "usage": state.usage_totals,
            "last_folded_event_seq": saved_folded_seq,
        }

        if state.revocation_denied:
            return OarTurnOutcome(
                status="admission_denied",
                reason="admission_denied",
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
    "TunnelClientFactory",
    "parse_external_mcp_servers",
]
