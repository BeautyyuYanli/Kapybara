"""Single-Thread persistent Agent Loop execution engine (``ThreadLoopRunner``).

Implements Design 02 (all sections), Design 03 §1–3, Design 06 §3, and
``Switchboard v1`` Priority × Timeline decoupling (ZERO imports of ``Channel``,
``ChannelMember``, ``ChannelMessage``, ``ChannelMemberService``,
``MessageRouter``, or ``kaly.egress``):

1. Control & Switchboard schedule preview with pre-turn cancel handling.
2. Admission & strict intra-turn config lock (``AdmissionGuard``):
   - ``denied`` -> ``admission_denied`` + ``switchboard.drop_pending_items`` +
     ``input_dropped`` events + clear credentials + release to ``idle``.
   - ``transient_error`` -> per-thread exponential backoff via ``next_wake_at``
     preserving ``has_pending_work=True``.
   - ``admitted`` -> lock ``(config_hash, runtime_config, ephemeral_credentials)``,
     compute normalized ``effective_tool_policies`` once, record ``config_changed``.
3. Checkpoint load, best-effort ``rebuild_context_from_thread`` over the
   faithful ``kaly_thread_events`` trajectory ledger (on ``rebuild_context``,
   missing/invalidated/corrupted checkpoint, harness switch, or OAR host-machine
   loss), interruption repair (``repair_interrupted_history`` and unresolved
   ``ToolEffect`` closure emitting ``tool_result(status="interrupted")`` and
   ``context_injected(kind="recovery_notice")``), post-checkpoint trajectory
   tail catch-up, machine-change ``context_injected(kind="machine_state_update")``
   notices, cross-provider history sanitization
   (``sanitize_history_for_provider_switch``), and pre-turn / mid-turn ``compact``
   control signal handling.
4. ``Switchboard v1`` single-source batch claiming
   (``claim_and_record_next_batch``) recording ``input_ingested`` events and
   intra-lease continuation loop (bounded by ``max_contiguous_runs_per_lease``)
   that drains ``Tier A`` due work and post-run ``Tier B`` ``low`` work within
   one lease while renewing lease TTL between runs.
5. Active Redis ``thread_control_key`` listener + step-boundary DB fallback for
   dual-mode ``cooperative`` & ``force`` cancel, mid-run ``high`` steer
   (Law 2 causal prefix promotion via ``drain_mid_run_steer``), ``compact``,
   ``revocation_check``, and ``worker_draining``.
6. Dual-harness execution & faithful trajectory persistence:
   - ``pydantic_ai`` bounded multi-step streaming loop persisting
     ``assistant_step`` (full ``thinking``, ``thought_signature``, intermediate
     & final ``text``, ``tool_calls``, ``usage``), ``tool_call`` / bounded
     ``tool_result`` (with lossless ``ArtifactStore`` spill above
     ``trajectory_inline_max_bytes``, plus ``policy_denied`` and ``cancelled``
     outcomes), ``egress_held``, ``context_injected(kind="egress_recovery_prompt")``,
     ``reply_committed``, and ``turn_silent_done``, with ``SourceStreamFilter``,
     dynamic target ``DeltaCoalescer``, draft resets on tool calls, two-phase
     ``ToolEffect``, ``deliver_draft`` private recovery, and guardrails
     (``request_limit``, ``turn_timeout_seconds``, repeated-tool loop detection).
   - ``oar`` delegation to ``OarTurnDriver`` over Reverse-H2 Transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlmodel import col, select

from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.plumbing import (
    AdmissionGuard,
    sanitize_history_for_provider_switch,
)
from kaly.spi.protocols import (
    ActorCallbackSink,
    AdmissionRequest,
    AdmissionResult,
    ArtifactStore,
    ModelGateway,
    ModelStreamChunk,
    StreamingModelGateway,
    TelemetrySink,
)
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    ControlSignal,
    HarnessType,
    Machine,
    SwitchboardSource,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ToolEffect,
)
from kaly.storage.redis import (
    WAKE_CHANNEL,
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
    thread_control_key,
)
from kaly.switchboard.egress import SourceStreamFilter, SwitchboardEgressGate
from kaly.switchboard.service import SwitchboardService
from kaly.transport.context import ToolPolicyDecision, TunnelContext
from kaly.transport.runtime_mcp import resolve_effective_tool_policy

from ._stream import (
    DeltaCoalescer,
    append_and_build_execution_step,
    drain_mid_run_steer,
    emit_execution_step_committed,
    finalize_source_stream_filter,
    publish_thinking_delta,
)
from ._trajectory import (
    DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
    ToolResultStatus,
    ToolResultTrajectoryPayload,
    build_assistant_step_payload,
    build_context_injected_payload,
    build_tool_call_payload,
    build_tool_result_payload,
    parse_tool_arguments,
    prepare_tool_result_output,
    stringify_or_compact_json,
)
from .checkpoint import (
    CompactionResult,
    ContinuableSnapshot,
    TieredCompaction,
    build_machine_state_entries,
    build_thread_live_notification,
    claim_and_record_next_batch,
    close_unresolved_tool_effects_interrupted,
    compact_json,
    compute_machine_state_digest,
    format_machine_state_update,
    format_recovery_notice,
    load_trajectory_events,
    make_text_message,
    make_tool_call_part,
    make_tool_return_part,
    normalize_message_alternation,
    normalize_provider_family,
    project_trajectory_events,
    rebuild_context_from_thread,
    record_tool_effect_finished,
    record_tool_effect_started,
    render_replay_prompt_text,
    repair_interrupted_history,
    resolve_provider_family,
)
from .oar_driver import OarTurnDriver, OarTurnOutcome
from .tools import (
    KalyRuntimeToolExecutor,
    build_effective_tool_policies,
    build_provider_tools,
    get_active_tool_definitions,
)

logger = logging.getLogger(__name__)

_WAKE_CONTROL_KINDS: tuple[str, ...] = ("rebuild_context", "compact")


@dataclass(frozen=True)
class TurnOutcome:
    """Summary of one leased ``ThreadLoopRunner.run_turn`` execution."""

    thread_id: str
    turn_id: str
    status: Literal[
        "completed",
        "cancelled",
        "interrupted",
        "failed",
        "admission_denied",
        "transient_backoff",
        "noop",
    ]
    reason: str | None = None
    harness_type: HarnessType = "pydantic_ai"
    committed_message_id: str | None = None
    steps_executed: int = 0
    runs_executed: int = 1
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class _TurnControlState:
    """In-turn mutable coordination state shared between Redis control listener and loop."""

    force_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cooperative_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    revocation_event: asyncio.Event = field(default_factory=asyncio.Event)
    compact_event: asyncio.Event = field(default_factory=asyncio.Event)
    stream_abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_reason: str | None = None
    oar_queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)

    def trigger_cancel(self, mode: str, reason: str | None = None) -> None:
        if reason:
            self.cancel_reason = reason
        if mode == "force":
            self.force_cancel_event.set()
            self.stream_abort_event.set()
        else:
            self.cooperative_cancel_event.set()
            self.stream_abort_event.set()

    def apply_signal(self, sig: ControlSignal) -> None:
        payload = sig.payload_json or {}
        if sig.kind == "cancel":
            mode = str(payload.get("mode") or "cooperative")
            reason = str(payload.get("reason")) if payload.get("reason") else None
            self.trigger_cancel(mode, reason)
            self.oar_queue.put_nowait({"type": "cancel", "mode": mode, "reason": reason})
        elif sig.kind == "revocation_check":
            self.revocation_event.set()
            self.oar_queue.put_nowait({"type": "revocation_check"})
        elif sig.kind == "compact":
            self.compact_event.set()
            self.oar_queue.put_nowait({"type": "compact"})


@dataclass
class _LlmStepOutput:
    text: str = ""
    thinking: str = ""
    thought_signature: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str | None = None
    aborted: bool = False
    emitted_text_delta: bool = False


@dataclass
class _ToolBatchOutcome:
    tool_return_parts: list[dict[str, Any]]
    degraded_to_force: str | None
    cancelled_cooperatively: bool
    revoked_outcome: TurnOutcome | None = None


def _resolve_harness_type(
    thread: Thread,
    runtime_config: Mapping[str, Any],
) -> HarnessType:
    hcfg = thread.harness_config if isinstance(thread.harness_config, Mapping) else {}
    raw = hcfg.get("type") or runtime_config.get("harness_type")
    if isinstance(raw, str) and raw.strip().lower() == "oar":
        return "oar"
    if isinstance(runtime_config.get("harness"), Mapping):
        nested = runtime_config["harness"].get("type")
        if isinstance(nested, str) and nested.strip().lower() == "oar":
            return "oar"
    return "pydantic_ai"


def _resolve_provider_config(runtime_config: Mapping[str, Any]) -> dict[str, Any]:
    raw = runtime_config.get("provider")
    cfg = dict(raw) if isinstance(raw, Mapping) else {}
    if "type" not in cfg and "provider" not in cfg:
        cfg["type"] = str(cfg.get("kind") or runtime_config.get("provider_type") or "openai")
    if "model" not in cfg and runtime_config.get("model"):
        cfg["model"] = str(runtime_config["model"])
    return cfg


def _build_system_prompt(
    runtime_config: Mapping[str, Any],
    *,
    authorized_source_ids: Collection[str],
    default_source_id: str | None,
) -> str:
    sections: list[str] = []
    custom = runtime_config.get("system_prompt")
    if isinstance(custom, str) and custom.strip():
        sections.append(custom.strip())
    targets_preview = ", ".join(sorted(authorized_source_ids)[:10])
    if default_source_id is not None:
        sections.append(
            f"Addressing rules: Direct replies default to {default_source_id}; "
            "you may also start with '@to: <source_id>', call "
            "reply(source_id, content, attachments=...), or output DONE alone to finish silently."
        )
    else:
        sections.append(
            "Addressing rules: Start every direct reply with '@to: <source_id>' on the "
            "first line, use reply(source_id, content, attachments=...), or output DONE alone "
            f"to end silently. Authorized targets include: {targets_preview or '(none)'}."
        )
    sections.append(
        "Anti-loop rule: When receiving a polite acknowledgment, pure confirmation, or message "
        "from a non-human sender requiring no substantive follow-up, "
        "output DONE alone and terminate silently."
    )
    return "\n\n".join(sections)


def _build_provider_payload(
    *,
    provider_family: str | None,
    provider_config: Mapping[str, Any],
    system_prompt: str,
    messages: Sequence[Mapping[str, Any]],
    tool_definitions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Translate canonical messages & tool schemas to OpenAI/Anthropic/Gemini wire payload."""
    family = normalize_provider_family(provider_family) or "openai"
    provider_tools = build_provider_tools(tool_definitions, family)

    if family == "anthropic":
        anth_messages: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role") or "user")
            if role == "system":
                continue
            blocks: list[dict[str, Any]] = []
            for part in msg.get("parts", []):
                if not isinstance(part, Mapping):
                    continue
                kind = part.get("part_kind")
                if kind == "text":
                    txt = str(part.get("content") or "")
                    if txt:
                        blocks.append({"type": "text", "text": txt})
                elif kind == "thinking":
                    txt = str(part.get("content") or "")
                    raw_sig = part.get("thought_signature")
                    sig = raw_sig.strip() if isinstance(raw_sig, str) else ""
                    # Anthropic Messages API rejects unsigned thinking blocks (HTTP 400).
                    if txt and sig:
                        blocks.append({"type": "thinking", "thinking": txt, "signature": sig})
                elif kind == "tool-call":
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(part["tool_call_id"]),
                            "name": str(part["tool_name"]),
                            "input": dict(part.get("args") or {}),
                        }
                    )
                elif kind == "tool-return":
                    blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": str(part["tool_call_id"]),
                            "content": stringify_or_compact_json(part.get("content")),
                        }
                    )
            if blocks:
                anth_messages.append({"role": role, "content": blocks})
        payload: dict[str, Any] = {
            "messages": anth_messages,
            "max_tokens": int(provider_config.get("max_tokens", 4096)),
        }
        if system_prompt:
            payload["system"] = system_prompt
        if provider_config.get("model"):
            payload["model"] = provider_config["model"]
        if provider_tools:
            payload["tools"] = provider_tools
        return payload

    if family == "google":
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role") or "user")
            if role == "system":
                continue
            g_role = "model" if role == "assistant" else "user"
            g_parts: list[dict[str, Any]] = []
            for part in msg.get("parts", []):
                if not isinstance(part, Mapping):
                    continue
                kind = part.get("part_kind")
                if kind == "text":
                    txt = str(part.get("content") or "")
                    if txt:
                        g_parts.append({"text": txt})
                elif kind == "tool-call":
                    fc_body: dict[str, Any] = {
                        "name": str(part["tool_name"]),
                        "args": dict(part.get("args") or {}),
                    }
                    if part.get("tool_call_id"):
                        fc_body["id"] = str(part["tool_call_id"])
                    # Gemini 3 models require `thoughtSignature` on replayed model
                    # functionCall parts; fall back to Gemini's documented bypass
                    # sentinel for migrated or synthesized calls lacking a signature.
                    thought_sig = (
                        str(part["thought_signature"])
                        if part.get("thought_signature")
                        else "skip_thought_signature_validator"
                    )
                    g_parts.append(
                        {
                            "functionCall": fc_body,
                            "thoughtSignature": thought_sig,
                        }
                    )
                elif kind == "tool-return":
                    val = part.get("content")
                    resp_obj = dict(val) if isinstance(val, Mapping) else {"result": val}
                    fr_body: dict[str, Any] = {
                        "name": str(part.get("tool_name") or "tool"),
                        "response": resp_obj,
                    }
                    if part.get("tool_call_id"):
                        fr_body["id"] = str(part["tool_call_id"])
                    g_parts.append({"functionResponse": fr_body})
            if g_parts:
                contents.append({"role": g_role, "parts": g_parts})
        payload = {"contents": contents}
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if provider_tools:
            payload["tools"] = provider_tools
        return payload

    # OpenAI / openai_compatible chat completions payload.
    oai_messages: list[dict[str, Any]] = []
    if system_prompt:
        oai_messages.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = str(msg.get("role") or "user")
        parts = [p for p in msg.get("parts", []) if isinstance(p, Mapping)]
        if role == "user":
            text_chunks: list[str] = []
            for part in parts:
                kind = part.get("part_kind")
                if kind == "tool-return":
                    oai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(part["tool_call_id"]),
                            "content": stringify_or_compact_json(part.get("content")),
                        }
                    )
                elif kind == "text":
                    txt = str(part.get("content") or "")
                    if txt:
                        text_chunks.append(txt)
            if text_chunks:
                oai_messages.append({"role": "user", "content": "\n\n".join(text_chunks)})
        elif role == "assistant":
            text_chunks = []
            tool_calls: list[dict[str, Any]] = []
            for part in parts:
                kind = part.get("part_kind")
                if kind == "text":
                    txt = str(part.get("content") or "")
                    if txt:
                        text_chunks.append(txt)
                elif kind == "tool-call":
                    tool_calls.append(
                        {
                            "id": str(part["tool_call_id"]),
                            "type": "function",
                            "function": {
                                "name": str(part["tool_name"]),
                                "arguments": compact_json(part.get("args") or {}),
                            },
                        }
                    )
            content_val: str | None = (
                "\n\n".join(text_chunks) if text_chunks else ("" if not tool_calls else None)
            )
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": content_val,
            }
            if tool_calls:
                entry["tool_calls"] = tool_calls
            oai_messages.append(entry)
        elif role == "system":
            text_chunks = [
                str(p.get("content") or "")
                for p in parts
                if p.get("part_kind") == "text" and p.get("content")
            ]
            if text_chunks:
                oai_messages.append({"role": "system", "content": "\n\n".join(text_chunks)})

    payload = {"messages": oai_messages}
    if provider_config.get("model"):
        payload["model"] = provider_config["model"]
    if provider_tools:
        payload["tools"] = provider_tools
    return payload


def _tool_batch_signature(tool_calls: Sequence[Mapping[str, Any]]) -> str:
    canonical = [
        {
            "name": str(tc.get("tool_name") or ""),
            "args": dict(tc["args"]) if isinstance(tc.get("args"), Mapping) else {},
        }
        for tc in tool_calls
    ]
    return compact_json(canonical)


class ThreadLoopRunner:
    """Executes one leased wakeup for a ``Thread`` under ``(thread_id, fencing_token)``.

    Recognized ``runtime_config`` keys (locked once per turn from ``AdmissionResult``):
    - ``provider`` (mapping with ``type``/``model``/``max_tokens``) or top-level
      ``provider_type`` / ``model``.
    - ``system_prompt`` (str): custom system instruction prefix.
    - ``tool_policies`` (mapping of ``tool_name -> "allow"|"deny"|bool``).
    - ``request_limit`` (int), ``turn_timeout_seconds`` (float),
      ``max_identical_tool_repeats`` (int), ``max_egress_retries`` (int).
    - ``harness_type`` / ``harness.type`` (``"pydantic_ai"`` | ``"oar"``),
      ``oar_runtime`` (str), ``mcp_servers`` (mapping for OAR external MCP proxies).

    State & error contracts:
    - ``_admission_failures``: per-``thread_id`` transient admission failure attempt
      counter driving bounded exponential backoff via ``next_wake_at``. Cleared
      immediately upon ``admitted`` or permanent ``denied``.
    - ``FencingError`` raised by any fenced repository write is caught at the top
      level of ``run_turn``, returning ``TurnOutcome(status="interrupted",
      reason="fencing_lost")`` without overwriting another Worker's lease.
    """

    def __init__(
        self,
        *,
        database: Database,
        redis: RedisClient | None,
        switchboard: SwitchboardService,
        admission_guard: AdmissionGuard,
        model_gateway: ModelGateway,
        egress_gate: SwitchboardEgressGate,
        tool_executor: KalyRuntimeToolExecutor,
        artifact_store: ArtifactStore | None = None,
        telemetry: TelemetrySink | None = None,
        actor_callbacks: ActorCallbackSink | None = None,
        oar_driver: OarTurnDriver | None = None,
        machine_registry: MachineBackendRegistry | None = None,
        compaction: TieredCompaction | None = None,
        max_contiguous_runs_per_lease: int = 10,
        lease_ttl_seconds: int = 30,
        trajectory_inline_max_bytes: int = DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
        default_request_limit: int = 20,
        default_turn_timeout_seconds: float = 300.0,
        default_max_identical_tool_repeats: int = 3,
        default_max_egress_retries: int = 2,
        cooperative_cancel_grace_seconds: float = 15.0,
        delta_flush_interval_seconds: float = 0.08,
        delta_flush_max_chars: int = 4096,
    ) -> None:
        self._database = database
        self._redis = redis
        self._switchboard = switchboard
        self._admission_guard = admission_guard
        self._model_gateway = model_gateway
        self._egress_gate = egress_gate
        self._tool_executor = tool_executor
        self._artifact_store: ArtifactStore | None = (
            artifact_store if artifact_store is not None else tool_executor.artifact_store
        )
        self._telemetry = telemetry
        self._actor_callbacks = actor_callbacks
        self._oar_driver = oar_driver
        self._machine_registry = machine_registry
        self._compaction = compaction if compaction is not None else TieredCompaction()
        self._max_contiguous_runs_per_lease = max(1, max_contiguous_runs_per_lease)
        self._lease_ttl_seconds = max(5, lease_ttl_seconds)
        self._trajectory_inline_max_bytes = max(1, trajectory_inline_max_bytes)
        self._default_request_limit = max(1, default_request_limit)
        self._default_turn_timeout_seconds = max(0.1, default_turn_timeout_seconds)
        self._default_max_identical_tool_repeats = max(2, default_max_identical_tool_repeats)
        self._default_max_egress_retries = max(0, default_max_egress_retries)
        self._cooperative_cancel_grace_seconds = max(0.05, cooperative_cancel_grace_seconds)
        self._delta_flush_interval = max(0.01, delta_flush_interval_seconds)
        self._delta_flush_max_chars = max(1, delta_flush_max_chars)
        self._admission_failures: dict[str, int] = {}

    async def run_turn(
        self,
        thread_id: str,
        fencing_token: int,
        *,
        drain_event: asyncio.Event | None = None,
    ) -> TurnOutcome:
        """Execute one leased Thread wakeup (including bounded intra-lease continuations).

        Within one DB lease, after each clean ``completed`` run, inspects
        ``Switchboard v1`` for further ``Tier A`` due work or ``Tier B`` ``low``
        work and runs up to ``max_contiguous_runs_per_lease`` runs sequentially,
        renewing lease TTL between runs. If pending items remain at the cap,
        releases the lease with ``has_pending_work=True, next_wake_at=now`` and
        publishes ``WAKE_CHANNEL`` for fair Worker scheduling.
        """
        endpoint_id = f"thread:{thread_id}"
        runs_executed = 0
        total_steps = 0
        total_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        last_turn_id = new_id("turn")
        last_committed_id: str | None = None
        last_harness: HarnessType = "pydantic_ai"
        last_config_hash: str | None = None

        try:
            while True:
                outcome, can_continue, cfg_hash = await self._run_single_turn_in_lease(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    run_index=runs_executed,
                    drain_event=drain_event,
                )
                if cfg_hash is not None:
                    last_config_hash = cfg_hash

                if not can_continue:
                    if runs_executed > 0 and outcome.status == "noop":
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            harness_type=last_harness,
                            committed_message_id=last_committed_id,
                            steps_executed=total_steps,
                            runs_executed=runs_executed,
                            usage=total_usage,
                        )
                    if runs_executed > 0:
                        for k in ("input_tokens", "output_tokens", "total_tokens"):
                            total_usage[k] += outcome.usage.get(k) or 0
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=outcome.turn_id,
                            status=outcome.status,
                            reason=outcome.reason,
                            harness_type=outcome.harness_type,
                            committed_message_id=outcome.committed_message_id or last_committed_id,
                            steps_executed=total_steps + outcome.steps_executed,
                            runs_executed=runs_executed + 1,
                            usage=total_usage,
                        )
                    return outcome

                runs_executed += 1
                total_steps += outcome.steps_executed
                last_turn_id = outcome.turn_id
                last_harness = outcome.harness_type
                if outcome.committed_message_id is not None:
                    last_committed_id = outcome.committed_message_id
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    total_usage[k] += outcome.usage.get(k) or 0

                # Evaluate post-run intra-lease continuation (Tier A due or Tier B low).
                draining = drain_event is not None and drain_event.is_set()
                async with self._database.session() as session:
                    ts = datetime.now(UTC)
                    schedule = await self._switchboard.compute_schedule(
                        session, endpoint_id, now=ts
                    )
                    has_wake_sig = await self._has_wake_control_signal(session, thread_id)
                    has_more_any = schedule.pending_total > 0 or has_wake_sig

                    if not has_more_any:
                        await repositories.release_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            status="idle",
                            last_config_hash=last_config_hash,
                            has_pending_work=False,
                            next_wake_at=None,
                            now=ts,
                        )
                        await session.commit()
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            harness_type=last_harness,
                            committed_message_id=last_committed_id,
                            steps_executed=total_steps,
                            runs_executed=runs_executed,
                            usage=total_usage,
                        )

                    if draining or runs_executed >= self._max_contiguous_runs_per_lease:
                        next_wake = None if (schedule.has_immediate_work or has_wake_sig) else ts
                        await repositories.release_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            status="idle",
                            last_config_hash=last_config_hash,
                            has_pending_work=True,
                            next_wake_at=next_wake,
                            wake_requested_at=ts,
                            now=ts,
                        )
                        await session.commit()
                        if not draining:
                            yield_notifications = [
                                PostCommitNotification(
                                    topic=WAKE_CHANNEL,
                                    payload={"type": "wake", "thread_id": thread_id},
                                )
                            ]
                            await publish_notifications_best_effort(
                                self._redis, yield_notifications
                            )
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            reason="worker_draining" if draining else None,
                            harness_type=last_harness,
                            committed_message_id=last_committed_id,
                            steps_executed=total_steps,
                            runs_executed=runs_executed,
                            usage=total_usage,
                        )

                    # Renew lease TTL before starting the next contiguous run.
                    await repositories.renew_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        lease_ttl_seconds=self._lease_ttl_seconds,
                        now=ts,
                    )
                    await session.commit()
        except FencingError:
            logger.warning(
                "Fencing lost during turn %s on thread %s (token=%d); aborting locally",
                last_turn_id,
                thread_id,
                fencing_token,
            )
            return TurnOutcome(
                thread_id=thread_id,
                turn_id=last_turn_id,
                status="interrupted",
                reason="fencing_lost",
                runs_executed=runs_executed,
            )
        finally:
            self._admission_guard.clear_credentials(thread_id)

    async def _run_single_turn_in_lease(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        run_index: int,
        drain_event: asyncio.Event | None = None,
    ) -> tuple[TurnOutcome, bool, str | None]:
        """Execute one Switchboard run inside an active lease.

        Returns ``(outcome, can_continue, config_hash)``. When ``can_continue`` is
        ``True``, the lease is intentionally kept open for the caller's intra-lease
        continuation check; otherwise the lease has already been released.
        """
        endpoint_id = f"thread:{thread_id}"
        turn_id = new_id("turn")
        control = _TurnControlState()
        control_listener_task: asyncio.Task[None] | None = None

        try:
            # ------------------------------------------------------------------
            # 0. Load Thread state, pre-turn ControlSignals, and Switchboard preview
            # ------------------------------------------------------------------
            async with self._database.session() as session:
                thread = await repositories.get_thread(session, thread_id)
                if thread is None:
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="noop",
                            reason="thread_not_found",
                            runs_executed=0,
                        ),
                        False,
                        None,
                    )
                initial_thread_last_seq = thread.last_seq
                mounts = await repositories.list_thread_machines(session, thread_id)
                latest_checkpoint = await repositories.get_latest_checkpoint(session, thread_id)
                unresolved_effects = await repositories.list_tool_effects(
                    session, thread_id, status="started"
                )
                pre_signals = await repositories.consume_control_signals(
                    session, thread_id=thread_id, expected_token=fencing_token
                )
                schedule_preview = await self._switchboard.compute_schedule(session, endpoint_id)
                recent_events = await self._load_recent_events(session, thread_id, limit=10)
                await session.commit()

            was_interrupted, inferred_reason, inferred_at = self._detect_prior_interruption(
                checkpoint=latest_checkpoint,
                unresolved_effects=unresolved_effects,
                recent_events=recent_events,
            )

            (
                pre_cancel_mode,
                pre_cancel_reason,
                want_compact,
                want_rebuild,
                rebuild_reason,
                want_revocation_check,
            ) = self._parse_pre_signals(pre_signals)
            if want_revocation_check:
                await self._evict_thread_machine_credentials(thread)
            if pre_cancel_mode is not None:
                return (
                    await self._handle_pre_turn_cancel(
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        mode=pre_cancel_mode,
                        reason=pre_cancel_reason,
                    ),
                    False,
                    thread.last_config_hash,
                )

            if (
                run_index > 0
                and schedule_preview.pending_total == 0
                and not want_compact
                and not want_rebuild
                and not was_interrupted
            ):
                await self._release_clean_idle(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    last_config_hash=thread.last_config_hash,
                )
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="noop",
                        reason="no_pending_items",
                        runs_executed=0,
                    ),
                    False,
                    thread.last_config_hash,
                )

            # ------------------------------------------------------------------
            # 1. Admission & Intra-Turn Config Lock (Design 02 §6)
            # ------------------------------------------------------------------
            admission_or_outcome = await self._admit_turn(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                was_interrupted=was_interrupted,
            )
            if isinstance(admission_or_outcome, TurnOutcome):
                return admission_or_outcome, False, thread.last_config_hash
            admission = admission_or_outcome

            runtime_config = dict(admission.runtime_config)
            ephemeral_credentials = dict(admission.ephemeral_credentials)
            config_hash = admission.config_hash
            harness_type = _resolve_harness_type(thread, runtime_config)
            target_provider_family = resolve_provider_family(runtime_config)
            effective_tool_policies = build_effective_tool_policies(
                runtime_config,
                harness_type=harness_type,
                artifact_store_enabled=self._tool_executor.artifact_store_enabled,
            )
            await self._record_config_change_if_needed(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
            )

            # ------------------------------------------------------------------
            # 2. Checkpoint Load, Rebuild, Interruption Repair & Unfolded Catch-Up
            # ------------------------------------------------------------------
            exec_host_mount = next(
                (m for m in mounts if m.is_execution_host and m.permissions == "rw"), None
            )
            exec_host_machine_id = exec_host_mount.machine_id if exec_host_mount else None
            has_pending_items = schedule_preview.pending_total > 0
            (
                snapshot,
                latest_checkpoint,
                rebuilt_context_text,
                pre_inbound_notices,
                was_interrupted,
            ) = await self._prepare_turn_context(
                thread=thread,
                initial_thread_last_seq=initial_thread_last_seq,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                harness_type=harness_type,
                runtime_config=runtime_config,
                target_provider_family=target_provider_family,
                mounts=mounts,
                exec_host_machine_id=exec_host_machine_id,
                latest_checkpoint=latest_checkpoint,
                unresolved_effects=unresolved_effects,
                was_interrupted=was_interrupted,
                inferred_reason=inferred_reason,
                inferred_at=inferred_at,
                want_rebuild=want_rebuild,
                rebuild_reason=rebuild_reason,
                has_pending_items=has_pending_items,
            )

            # Handle explicit pre-turn `compact` control signal for built-in loop.
            if want_compact and harness_type == "pydantic_ai":
                await self._run_compact_and_save(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    snapshot=snapshot,
                    origin_source=None,
                )
                if not schedule_preview.has_immediate_work and run_index == 0:
                    await self._release_clean_idle(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        last_config_hash=config_hash,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="completed",
                            reason="compacted",
                            harness_type=harness_type,
                        ),
                        False,
                        config_hash,
                    )

            # ------------------------------------------------------------------
            # 3. Switchboard Batch Claim & input_ingested Recording
            # ------------------------------------------------------------------
            allow_undue_low = (run_index > 0) or not (want_compact or want_rebuild)
            async with self._database.session() as session:
                ingest_res = await claim_and_record_next_batch(
                    session,
                    switchboard=self._switchboard,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    allow_undue_low=allow_undue_low,
                )
                bound_sources = await self._switchboard.list_sources(session, endpoint_id)
                await session.commit()
            if ingest_res is not None and ingest_res.post_commit_events:
                await publish_notifications_best_effort(self._redis, ingest_res.post_commit_events)

            has_effective_input = ingest_res is not None and len(ingest_res.batch.items) > 0
            standalone_oar_compact = (
                want_compact
                and harness_type == "oar"
                and not has_effective_input
                and not was_interrupted
            )
            if not has_effective_input and not was_interrupted and not standalone_oar_compact:
                await self._release_clean_idle(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    last_config_hash=config_hash,
                )
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="noop",
                        reason="no_pending_deliveries",
                        harness_type=harness_type,
                        runs_executed=0,
                    ),
                    False,
                    config_hash,
                )

            sources_by_id: dict[str, SwitchboardSource] = {
                s.source_id: s for s in bound_sources
            }
            writable_sources = [s for s in bound_sources if s.writable]
            authorized_source_ids = [s.source_id for s in writable_sources]
            default_source_id = (
                writable_sources[0].source_id if len(writable_sources) == 1 else None
            )

            origin_source: SwitchboardSource | None = (
                sources_by_id.get(ingest_res.batch.source_id) if ingest_res is not None else None
            )
            causation_message_id = (
                ingest_res.batch.last_external_message_id if ingest_res is not None else None
            )
            sink_contexts_by_source: dict[str, list[dict[str, Any]]] = {}
            all_sink_contexts: list[dict[str, Any]] = []
            if ingest_res is not None:
                for item in ingest_res.batch.items:
                    if item.sink_context:
                        sc = dict(item.sink_context)
                        sink_contexts_by_source.setdefault(item.source_id, []).append(sc)
                        all_sink_contexts.append(sc)

            tunnel_ctx = TunnelContext(
                tunnel_id=f"local_{turn_id}",
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                machine_id=exec_host_machine_id or "",
                turn_id=turn_id,
                fencing_token=fencing_token,
                sink_contexts_by_source={
                    sid: tuple(items) for sid, items in sink_contexts_by_source.items()
                },
                all_sink_contexts=tuple(all_sink_contexts),
                runtime_config=runtime_config,
                ephemeral_credentials=ephemeral_credentials,
                tool_policies=effective_tool_policies,
            )

            # Emit turn_started milestone before LLM / OAR execution.
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=self._egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_started",
                payload={
                    "harness_type": harness_type,
                    "config_hash": config_hash,
                    "source_id": ingest_res.batch.source_id if ingest_res is not None else None,
                    "item_count": len(ingest_res.batch.items) if ingest_res is not None else 0,
                },
                origin_source=origin_source,
                causation_message_id=causation_message_id,
            )

            # Compute canonical machine-state digest and optional <machine_state_update> delta
            # without ever mutating system prompt prefix or tools JSON Schema (Overlay §6.2).
            prev_machine_digest = (
                latest_checkpoint.last_machine_state_digest
                if latest_checkpoint is not None
                else None
            ) or snapshot.last_machine_state_digest
            prev_machine_entries = list(snapshot.mounted_machines)
            current_machine_entries, current_machine_digest, machine_state_block = (
                await self._compute_machine_state_delta(
                    mounts=mounts,
                    previous_entries=prev_machine_entries,
                    previous_digest=prev_machine_digest,
                )
            )
            if not standalone_oar_compact:
                snapshot.mounted_machines = current_machine_entries
                snapshot.last_machine_state_digest = current_machine_digest

            inbound_blocks: list[str] = list(pre_inbound_notices)
            if machine_state_block and not standalone_oar_compact:
                inbound_blocks.append(machine_state_block)
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=self._egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    event_type="context_injected",
                    payload=build_context_injected_payload(
                        turn_id=turn_id,
                        kind="machine_state_update",
                        text=machine_state_block,
                        details={
                            "digest": current_machine_digest,
                            "previous_digest": prev_machine_digest,
                            "mounted_machine_ids": [
                                str(e.get("machine_id") or "") for e in current_machine_entries
                            ],
                        },
                    ),
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
            if not standalone_oar_compact and ingest_res is not None:
                inbound_blocks.extend(ingest_res.batch.rendered_blocks)

            # ------------------------------------------------------------------
            # 4. Start Redis Control Listener
            # ------------------------------------------------------------------
            if self._redis is not None:
                control_listener_task = asyncio.create_task(
                    self._redis_control_listener(thread_id, control),
                    name=f"kaly-ctrl-{thread_id}",
                )

            # ------------------------------------------------------------------
            # 5. Execute Selected Harness (OAR vs Built-in Pydantic AI Loop)
            # ------------------------------------------------------------------
            if harness_type == "oar":
                oar_turn_outcome, oar_can_continue = await self._execute_oar_harness(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    admission=admission,
                    config_hash=config_hash,
                    effective_tool_policies=effective_tool_policies,
                    inbound_blocks=inbound_blocks,
                    standalone_oar_compact=standalone_oar_compact,
                    want_compact=want_compact,
                    latest_checkpoint=latest_checkpoint,
                    rebuilt_context_text=rebuilt_context_text,
                    sources_by_id=sources_by_id,
                    authorized_source_ids=authorized_source_ids,
                    default_source_id=default_source_id,
                    origin_source=origin_source,
                    control=control,
                    drain_event=drain_event,
                    causation_message_id=causation_message_id,
                    last_machine_state_digest=(
                        prev_machine_digest if standalone_oar_compact else current_machine_digest
                    ),
                    mounted_machines=(
                        prev_machine_entries
                        if standalone_oar_compact
                        else current_machine_entries
                    ),
                    sink_contexts_by_source=sink_contexts_by_source,
                    all_sink_contexts=all_sink_contexts,
                )
                return oar_turn_outcome, oar_can_continue, config_hash

            if inbound_blocks:
                snapshot.messages.append(make_text_message("user", "\n\n".join(inbound_blocks)))
                snapshot.messages = normalize_message_alternation(snapshot.messages)
            elif not snapshot.messages:
                snapshot.messages.append(make_text_message("user", "Resume execution."))

            # Persist checkpoint watermark immediately after ingesting inbound messages
            # so a mid-turn crash cannot duplicate-inject them.
            async with self._database.session() as session:
                await self._save_control_plane_checkpoint(
                    session,
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    state="complete",
                    config_hash=config_hash,
                    snapshot=snapshot,
                )
                await session.commit()

            builtin_outcome, builtin_can_continue = await self._run_builtin_loop(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                runtime_config=runtime_config,
                ephemeral_credentials=ephemeral_credentials,
                config_hash=config_hash,
                provider_family=target_provider_family,
                effective_tool_policies=effective_tool_policies,
                tunnel_ctx=tunnel_ctx,
                snapshot=snapshot,
                sources_by_id=sources_by_id,
                authorized_source_ids=authorized_source_ids,
                default_source_id=default_source_id,
                origin_source=origin_source,
                causation_message_id=causation_message_id,
                sink_contexts_by_source=sink_contexts_by_source,
                all_sink_contexts=all_sink_contexts,
                control=control,
                drain_event=drain_event,
            )
            return builtin_outcome, builtin_can_continue, config_hash
        finally:
            if control_listener_task is not None and not control_listener_task.done():
                control_listener_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await control_listener_task

    # ------------------------------------------------------------------
    # Turn Preparation & OAR Dispatch Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_pre_signals(
        pre_signals: Sequence[ControlSignal],
    ) -> tuple[str | None, str | None, bool, bool, str | None, bool]:
        pre_cancel_mode: str | None = None
        pre_cancel_reason: str | None = None
        want_compact = False
        want_rebuild = False
        rebuild_reason: str | None = None
        want_revocation_check = False
        for sig in pre_signals:
            payload = sig.payload_json or {}
            if sig.kind == "cancel":
                mode = str(payload.get("mode") or "cooperative")
                if mode == "force" or pre_cancel_mode is None:
                    pre_cancel_mode = mode
                    pre_cancel_reason = (
                        str(payload.get("reason")) if payload.get("reason") else None
                    )
            elif sig.kind == "compact":
                want_compact = True
            elif sig.kind == "rebuild_context":
                want_rebuild = True
                rebuild_reason = (
                    str(payload.get("reason")) if payload.get("reason") else "explicit_rebuild"
                )
            elif sig.kind == "revocation_check":
                want_revocation_check = True
        return (
            pre_cancel_mode,
            pre_cancel_reason,
            want_compact,
            want_rebuild,
            rebuild_reason,
            want_revocation_check,
        )

    async def _admit_turn(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        was_interrupted: bool,
    ) -> AdmissionResult | TurnOutcome:
        attempt = self._admission_failures.get(thread.thread_id, 0) + 1
        admission_outcome = await self._admission_guard.check(
            AdmissionRequest(
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                namespace=thread.namespace,
                profile_id=thread.profile_id,
                last_config_hash=thread.last_config_hash,
                purpose="wake",
                inline_runtime_config=thread.inline_runtime_config,
            ),
            attempt=attempt,
        )

        if admission_outcome.status == "denied":
            self._admission_failures.pop(thread.thread_id, None)
            self._admission_guard.clear_credentials(thread.thread_id)
            await self._evict_thread_machine_credentials(thread)
            return await self._handle_admission_denied(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                status_code=admission_outcome.status_code,
                reason=admission_outcome.reason or "admission_denied",
            )

        if admission_outcome.status == "transient_error":
            self._admission_failures[thread.thread_id] = attempt
            backoff_sec = admission_outcome.backoff_seconds or 1.0
            next_wake = datetime.now(UTC) + timedelta(seconds=backoff_sec)
            restore_status: Literal["idle", "interrupted"] = (
                "interrupted" if was_interrupted else "idle"
            )
            with contextlib.suppress(FencingError):
                async with self._database.session() as session:
                    await repositories.release_lease(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        status=restore_status,
                        has_pending_work=True,
                        next_wake_at=next_wake,
                    )
                    await session.commit()
            return TurnOutcome(
                thread_id=thread.thread_id,
                turn_id=turn_id,
                status="transient_backoff",
                reason=admission_outcome.reason,
            )

        assert admission_outcome.result is not None
        self._admission_failures.pop(thread.thread_id, None)
        return admission_outcome.result

    async def _record_config_change_if_needed(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
    ) -> None:
        if thread.last_config_hash == config_hash:
            return
        prev_hash = thread.last_config_hash
        endpoint_id = f"thread:{thread.thread_id}"
        async with self._database.session() as session:
            t_row = await repositories.get_thread(session, thread.thread_id)
            if t_row is not None:
                t_row.last_config_hash = config_hash
            _ev, notes = await append_and_build_execution_step(
                session,
                egress_gate=self._egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="config_changed",
                payload={"from_hash": prev_hash, "to_hash": config_hash},
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, notes)
        thread.last_config_hash = config_hash

    async def _compute_machine_state_delta(
        self,
        *,
        mounts: Sequence[ThreadMachine],
        previous_entries: Sequence[Mapping[str, Any]],
        previous_digest: str | None,
    ) -> tuple[list[dict[str, Any]], str, str | None]:
        """Compute mounted-machine state entries, digest, and optional Prompt delta block."""
        mounted_ids = [m.machine_id for m in mounts]
        prev_ids = [
            str(e.get("machine_id") or "")
            for e in previous_entries
            if e.get("machine_id") and str(e.get("machine_id")) not in mounted_ids
        ]
        all_lookup_ids = list(dict.fromkeys([*mounted_ids, *prev_ids]))
        machines_by_id: dict[str, Machine] = {}
        if all_lookup_ids:
            async with self._database.session() as session:
                rows = (
                    (
                        await session.execute(
                            select(Machine).where(col(Machine.machine_id).in_(all_lookup_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
                machines_by_id = {m.machine_id: m for m in rows}

        current_entries = build_machine_state_entries(mounts, machines_by_id)
        current_digest = compute_machine_state_digest(current_entries)

        should_inject = (
            previous_digest is None and (len(current_entries) > 0 or len(previous_entries) > 0)
        ) or (previous_digest is not None and current_digest != previous_digest)
        if not should_inject:
            return current_entries, current_digest, None

        removed_statuses: dict[str, str] = {}
        for mid in prev_ids:
            row = machines_by_id.get(mid)
            if row is None:
                removed_statuses[mid] = "removed"
            elif row.status == "active":
                removed_statuses[mid] = "unmounted"
            else:
                removed_statuses[mid] = row.status

        reason = (
            "initial_mounts"
            if previous_digest is None and not previous_entries
            else "mount_changed"
        )
        block = format_machine_state_update(
            previous_entries,
            current_entries,
            removed_statuses=removed_statuses,
            reason=reason,
        )
        return current_entries, current_digest, block

    @staticmethod
    async def _save_control_plane_checkpoint(
        session: Any,
        *,
        thread_id: str,
        fencing_token: int,
        state: Literal["complete", "interrupted"],
        config_hash: str,
        snapshot: ContinuableSnapshot,
        last_folded_event_seq: int | None = None,
        now: datetime | None = None,
    ) -> ThreadCheckpoint:
        return await repositories.save_checkpoint(
            session,
            thread_id=thread_id,
            expected_token=fencing_token,
            locality="control_plane",
            harness_type="pydantic_ai",
            state=state,
            config_hash=config_hash,
            last_folded_event_seq=last_folded_event_seq,
            snapshot_payload=snapshot.to_dict(),
            last_machine_state_digest=snapshot.last_machine_state_digest,
            now=now,
        )

    async def _prepare_turn_context(
        self,
        *,
        thread: Thread,
        initial_thread_last_seq: int,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        harness_type: HarnessType,
        runtime_config: Mapping[str, Any],
        target_provider_family: str | None,
        mounts: Sequence[ThreadMachine],
        exec_host_machine_id: str | None,
        latest_checkpoint: ThreadCheckpoint | None,
        unresolved_effects: Sequence[ToolEffect],
        was_interrupted: bool,
        inferred_reason: str | None,
        inferred_at: str | None,
        want_rebuild: bool,
        rebuild_reason: str | None,
        has_pending_items: bool,
    ) -> tuple[
        ContinuableSnapshot,
        ThreadCheckpoint | None,
        str | None,
        list[str],
        bool,
    ]:
        harness_cfg = thread.harness_config if isinstance(thread.harness_config, Mapping) else {}
        target_oar_runtime = str(
            harness_cfg.get("oar_runtime") or runtime_config.get("oar_runtime") or "default"
        )
        need_rebuild, rebuild_event_type, effective_rebuild_reason = self._check_rebuild_needed(
            want_rebuild=want_rebuild,
            rebuild_reason=rebuild_reason,
            checkpoint=latest_checkpoint,
            initial_thread_last_seq=initial_thread_last_seq,
            target_harness_type=harness_type,
            target_oar_runtime=target_oar_runtime,
            exec_host_machine_id=exec_host_machine_id,
        )

        pre_inbound_notices: list[str] = []

        if need_rebuild:
            rebuild_ckpt_state: Literal["complete", "invalidated"] = (
                "invalidated"
                if harness_type == "oar"
                and not has_pending_items
                and not (was_interrupted and not want_rebuild)
                else "complete"
            )
            async with self._database.session() as session:
                rebuild_res = await rebuild_context_from_thread(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    config_hash=config_hash,
                    provider_family=target_provider_family,
                    locality="machine_local" if harness_type == "oar" else "control_plane",
                    harness_type=harness_type,
                    checkpoint_state=rebuild_ckpt_state,
                    event_type=rebuild_event_type,
                    reason=effective_rebuild_reason,
                    turn_id=turn_id,
                    oar_runtime=target_oar_runtime if harness_type == "oar" else None,
                    host_machine_id=exec_host_machine_id if harness_type == "oar" else None,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, rebuild_res.post_commit_events)
            return (
                rebuild_res.snapshot,
                rebuild_res.checkpoint,
                rebuild_res.replay_prompt_text,
                pre_inbound_notices,
                False if want_rebuild else was_interrupted,
            )

        if latest_checkpoint is None or latest_checkpoint.locality == "machine_local":
            prior_mounts: list[dict[str, Any]] = []
            if (
                latest_checkpoint is not None
                and isinstance(latest_checkpoint.snapshot_payload, Mapping)
                and isinstance(latest_checkpoint.snapshot_payload.get("mounted_machines"), list)
            ):
                prior_mounts = [
                    dict(m)
                    for m in latest_checkpoint.snapshot_payload["mounted_machines"]
                    if isinstance(m, Mapping)
                ]
            snapshot = ContinuableSnapshot(
                provider_family=target_provider_family,
                messages=[],
                mounted_machines=prior_mounts,
                last_machine_state_digest=(
                    latest_checkpoint.last_machine_state_digest
                    if latest_checkpoint is not None
                    else None
                ),
            )
            # Load any unfolded post-checkpoint trajectory events BEFORE appending new
            # recovery_notice / tool_result(interrupted) events so we only fold the prior tail.
            unfolded_machine_local: list[ThreadEvent] = []
            if latest_checkpoint is not None:
                async with self._database.session() as session:
                    unfolded_machine_local = await load_trajectory_events(
                        session,
                        thread.thread_id,
                        after_seq=latest_checkpoint.last_folded_event_seq,
                    )
            if was_interrupted:
                eff_reason = inferred_reason or "worker_crash"
                eff_at = inferred_at or datetime.now(UTC).isoformat()
                repaired_calls = [
                    (eff.tool_call_id, eff.tool_name)
                    for eff in unresolved_effects
                    if eff.status == "started"
                ]
                recovery_text = format_recovery_notice(
                    interrupted_at=eff_at,
                    interrupted_reason=eff_reason,
                    unresolved_calls=repaired_calls,
                )
                repaired_tool_events: list[ThreadEvent] = []
                async with self._database.session() as session:
                    if unresolved_effects:
                        await close_unresolved_tool_effects_interrupted(
                            session,
                            thread_id=thread.thread_id,
                            expected_token=fencing_token,
                            unresolved_effects=unresolved_effects,
                            reason=eff_reason,
                            turn_id=turn_id,
                            emitted_events=repaired_tool_events,
                        )
                    ctx_ev = await repositories.append_thread_event(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        event_type="context_injected",
                        turn_id=turn_id,
                        payload_json=build_context_injected_payload(
                            turn_id=turn_id,
                            kind="recovery_notice",
                            text=recovery_text,
                            details={
                                "interrupted_reason": eff_reason,
                                "interrupted_at": eff_at,
                                "unresolved_call_ids": [cid for cid, _ in repaired_calls],
                            },
                        ),
                    )
                    await session.commit()
                await publish_notifications_best_effort(
                    self._redis,
                    [
                        *(
                            build_thread_live_notification(ev, turn_id=ev.turn_id or turn_id)
                            for ev in repaired_tool_events
                        ),
                        build_thread_live_notification(ctx_ev, turn_id=turn_id),
                    ],
                )
                pre_inbound_notices.append(recovery_text)
            # Fold post-checkpoint trajectory tail from prior crash.
            if unfolded_machine_local:
                tail_proj = project_trajectory_events(
                    unfolded_machine_local,
                    locality="machine_local",
                    harness_type="oar",
                    target_provider_family=target_provider_family,
                )
                if tail_proj.messages:
                    pre_inbound_notices.append(
                        render_replay_prompt_text(tail_proj.messages)
                    )
            return (
                snapshot,
                latest_checkpoint,
                None,
                pre_inbound_notices,
                was_interrupted,
            )

        parsed_snap = ContinuableSnapshot.from_dict(latest_checkpoint.snapshot_payload)
        assert parsed_snap is not None
        snapshot = parsed_snap

        # Load any unfolded post-checkpoint trajectory events BEFORE appending new
        # recovery_notice / tool_result(interrupted) events so we only fold the prior crash tail.
        async with self._database.session() as session:
            unfolded = await load_trajectory_events(
                session,
                thread.thread_id,
                after_seq=latest_checkpoint.last_folded_event_seq,
            )

        if was_interrupted:
            repaired_tool_events = []
            ctx_events: list[ThreadEvent] = []
            orig_interrupted_reason = snapshot.interrupted_reason
            orig_interrupted_at = snapshot.interrupted_at
            unresolved_call_ids = [
                eff.tool_call_id for eff in unresolved_effects if eff.status == "started"
            ]
            async with self._database.session() as session:
                snapshot, injected_notices = await repair_interrupted_history(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    snapshot=snapshot,
                    unresolved_effects=unresolved_effects,
                    current_mounts=mounts,
                    interrupted_reason=inferred_reason,
                    interrupted_at=inferred_at,
                    turn_id=turn_id,
                    emitted_events=repaired_tool_events,
                )
                for notice in injected_notices:
                    ctx_events.append(
                        await repositories.append_thread_event(
                            session,
                            thread_id=thread.thread_id,
                            expected_token=fencing_token,
                            event_type="context_injected",
                            turn_id=turn_id,
                            payload_json=build_context_injected_payload(
                                turn_id=turn_id,
                                kind="recovery_notice",
                                text=notice,
                                details={
                                    "interrupted_reason": inferred_reason
                                    or orig_interrupted_reason
                                    or "worker_crash",
                                    "interrupted_at": inferred_at or orig_interrupted_at,
                                    "unresolved_call_ids": unresolved_call_ids,
                                },
                            ),
                        )
                    )
                await session.commit()
            await publish_notifications_best_effort(
                self._redis,
                [
                    *(
                        build_thread_live_notification(ev, turn_id=ev.turn_id or turn_id)
                        for ev in repaired_tool_events
                    ),
                    *(build_thread_live_notification(ev, turn_id=turn_id) for ev in ctx_events),
                ],
            )

        # Fold any post-checkpoint trajectory events recorded before a prior turn crash
        # (after interruption repair so tool-call pairing stays valid).
        if unfolded:
            tail_proj = project_trajectory_events(
                unfolded,
                locality="control_plane",
                harness_type="pydantic_ai",
                target_provider_family=snapshot.provider_family or target_provider_family,
            )
            if tail_proj.messages:
                snapshot.messages.extend(tail_proj.messages)
                snapshot.messages = normalize_message_alternation(snapshot.messages)

        # Cross-provider history sanitization (LD-9).
        if (
            snapshot.provider_family is not None
            and target_provider_family is not None
            and snapshot.provider_family != target_provider_family
        ):
            snapshot.messages = sanitize_history_for_provider_switch(
                snapshot.messages,
                previous_provider=snapshot.provider_family,
                next_provider=target_provider_family,
            )
        if target_provider_family is not None:
            snapshot.provider_family = target_provider_family

        return (
            snapshot,
            latest_checkpoint,
            None,
            pre_inbound_notices,
            was_interrupted,
        )

    async def _run_compact_and_save(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None = None,
    ) -> CompactionResult:
        endpoint_id = f"thread:{thread.thread_id}"
        compacted = await self._compaction.compact(snapshot.messages, force=True)
        snapshot.messages = compacted.messages
        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                snapshot=snapshot,
            )
            _ev, notes = await append_and_build_execution_step(
                session,
                egress_gate=self._egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="context_compacted",
                payload={
                    "tier1_applied": compacted.tier1_applied,
                    "tier2_applied": compacted.tier2_applied,
                    "cleared_tool_results": compacted.cleared_tool_results,
                    "original_chars": compacted.original_chars,
                    "final_chars": compacted.final_chars,
                },
                origin_source=origin_source,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, notes)
        return compacted

    async def _evict_thread_machine_credentials(self, thread: Thread) -> None:
        """Evict pooled credentials for ``thread``'s RG and mounted machines (incl. cross-RG)."""
        mounted_ids: tuple[str, ...] = ()
        try:
            async with self._database.session() as session:
                mounts = await repositories.list_thread_machines(session, thread.thread_id)
                mounted_ids = tuple(m.machine_id for m in mounts)
        except Exception:
            logger.debug(
                "Failed to load mounted machine_ids for scoped credential eviction on thread %s",
                thread.thread_id,
                exc_info=True,
            )
        if self._machine_registry is not None:
            self._machine_registry.evict_credentials(
                resource_group_ids=(thread.resource_group_id,),
                machine_ids=mounted_ids or None,
                preserve_gc_profiles=True,
            )
        elif self._oar_driver is not None:
            self._oar_driver.evict_credentials(
                resource_group_ids=(thread.resource_group_id,),
                machine_ids=mounted_ids or None,
                preserve_gc_profiles=True,
            )

    async def _execute_oar_harness(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        admission: AdmissionResult,
        config_hash: str,
        effective_tool_policies: Mapping[str, ToolPolicyDecision],
        inbound_blocks: Sequence[str],
        standalone_oar_compact: bool,
        want_compact: bool,
        latest_checkpoint: ThreadCheckpoint | None,
        rebuilt_context_text: str | None,
        sources_by_id: Mapping[str, SwitchboardSource],
        authorized_source_ids: Collection[str],
        default_source_id: str | None,
        origin_source: SwitchboardSource | None,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        causation_message_id: str | None,
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
        sink_contexts_by_source: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        all_sink_contexts: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[TurnOutcome, bool]:
        if self._oar_driver is None:
            raise RuntimeError(
                "Thread configured for harness='oar' but OarTurnDriver is not wired"
            )
        oar_prompt_text = (
            ""
            if standalone_oar_compact
            else ("\n\n".join(inbound_blocks) if inbound_blocks else "Resume execution.")
        )

        async def _renew_admission() -> bool:
            await self._evict_thread_machine_credentials(thread)
            renew = await self._admission_guard.check(
                AdmissionRequest(
                    resource_group_id=thread.resource_group_id,
                    thread_id=thread.thread_id,
                    namespace=thread.namespace,
                    profile_id=thread.profile_id,
                    last_config_hash=config_hash,
                    purpose="renew",
                    inline_runtime_config=thread.inline_runtime_config,
                )
            )
            return renew.status != "denied"

        oar_outcome = await self._oar_driver.execute_turn(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            admission=admission,
            tool_policies=effective_tool_policies,
            inbound_prompt=oar_prompt_text,
            checkpoint=latest_checkpoint,
            rebuilt_context_text=rebuilt_context_text,
            egress_gate=self._egress_gate,
            sources_by_id=sources_by_id,
            authorized_source_ids=authorized_source_ids,
            default_source_id=default_source_id,
            origin_source=origin_source,
            control_queue=control.oar_queue,
            drain_event=drain_event,
            causation_message_id=causation_message_id,
            sink_contexts_by_source=sink_contexts_by_source,
            all_sink_contexts=all_sink_contexts,
            last_machine_state_digest=last_machine_state_digest,
            mounted_machines=mounted_machines,
            want_compact=want_compact,
            renew_admission=_renew_admission,
        )
        return await self._finalize_oar_turn(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            config_hash=config_hash,
            oar_outcome=oar_outcome,
            origin_source=origin_source,
            standalone_oar_compact=standalone_oar_compact,
        )

    # ------------------------------------------------------------------
    # Built-in Streaming Multi-Step Loop
    # ------------------------------------------------------------------

    async def _check_revocation_signal(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        control: _TurnControlState,
        origin_source: SwitchboardSource | None = None,
        snapshot: ContinuableSnapshot | None = None,
        partial_tool_return_parts: Sequence[dict[str, Any]] | None = None,
        remaining_tool_calls: Sequence[Mapping[str, Any]] | None = None,
        steps_executed: int = 0,
        usage: Mapping[str, int] | None = None,
    ) -> TurnOutcome | None:
        """Process a pending revocation signal: evict pooled credentials and renew admission."""
        if not control.revocation_event.is_set():
            return None
        control.revocation_event.clear()
        await self._evict_thread_machine_credentials(thread)
        renew = await self._admission_guard.check(
            AdmissionRequest(
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                namespace=thread.namespace,
                profile_id=thread.profile_id,
                last_config_hash=config_hash,
                purpose="renew",
                inline_runtime_config=thread.inline_runtime_config,
            )
        )
        if renew.status != "denied":
            return None
        self._admission_guard.clear_credentials(thread.thread_id)
        if snapshot is not None:
            combined_parts: list[dict[str, Any]] = list(partial_tool_return_parts or ())
            revoked_notes: list[PostCommitNotification] = []
            async with self._database.session() as session:
                for rem_tc in remaining_tool_calls or ():
                    part, notes = await self._append_non_executed_tool_trajectory(
                        session,
                        endpoint_id=f"thread:{thread.thread_id}",
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        step=steps_executed or None,
                        tool_call=rem_tc,
                        status="cancelled",
                        output={"status": "revoked_before_execution"},
                        origin_source=origin_source,
                        causation_message_id=None,
                    )
                    combined_parts.append(part)
                    revoked_notes.extend(notes)
                if combined_parts:
                    snapshot.messages.append({"role": "user", "parts": combined_parts})
                    await self._save_control_plane_checkpoint(
                        session,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        state="complete",
                        config_hash=config_hash,
                        snapshot=snapshot,
                    )
                await session.commit()
            if revoked_notes:
                await publish_notifications_best_effort(self._redis, revoked_notes)
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                f"thread:{thread.thread_id}",
                turn_id,
                reason="revoked",
            )
        return await self._handle_admission_denied(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            status_code=renew.status_code,
            reason=renew.reason or "revoked",
            origin_source=origin_source,
            steps_executed=steps_executed,
            usage=usage,
        )

    async def _check_active_abort(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        provider_config: Mapping[str, Any],
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        steps_executed: int,
        usage: dict[str, int],
    ) -> TurnOutcome | None:
        if drain_event is not None and drain_event.is_set():
            return await self._abort_turn_interrupted(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                provider_config=provider_config,
                snapshot=snapshot,
                origin_source=origin_source,
                reason="worker_draining",
                is_drain=True,
                steps_executed=steps_executed,
                usage=usage,
            )
        if control.force_cancel_event.is_set():
            return await self._abort_turn_interrupted(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                provider_config=provider_config,
                snapshot=snapshot,
                origin_source=origin_source,
                reason=control.cancel_reason or "force_cancelled",
                is_drain=False,
                steps_executed=steps_executed,
                usage=usage,
            )
        if control.cooperative_cancel_event.is_set():
            return await self._finish_cooperative_cancel(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                provider_config=provider_config,
                snapshot=snapshot,
                origin_source=origin_source,
                reason=control.cancel_reason or "cooperative_cancelled",
                steps_executed=steps_executed,
                usage=usage,
            )
        return None

    async def _run_builtin_loop(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        runtime_config: dict[str, Any],
        ephemeral_credentials: dict[str, Any],
        config_hash: str,
        provider_family: str | None,
        effective_tool_policies: dict[str, ToolPolicyDecision],
        tunnel_ctx: TunnelContext,
        snapshot: ContinuableSnapshot,
        sources_by_id: Mapping[str, SwitchboardSource],
        authorized_source_ids: Sequence[str],
        default_source_id: str | None,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        sink_contexts_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
        all_sink_contexts: Sequence[Mapping[str, Any]],
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
    ) -> tuple[TurnOutcome, bool]:
        endpoint_id = f"thread:{thread.thread_id}"
        current_sink_by_source: dict[str, list[dict[str, Any]]] = {
            sid: [dict(x) for x in items] for sid, items in sink_contexts_by_source.items()
        }
        current_all_sinks: list[dict[str, Any]] = [dict(x) for x in all_sink_contexts]
        current_tunnel_ctx = tunnel_ctx
        request_limit = max(
            1, int(runtime_config.get("request_limit", self._default_request_limit))
        )
        turn_timeout = max(
            0.1,
            float(
                runtime_config.get("turn_timeout_seconds", self._default_turn_timeout_seconds)
            ),
        )
        max_tool_repeats = max(
            2,
            int(
                runtime_config.get(
                    "max_identical_tool_repeats", self._default_max_identical_tool_repeats
                )
            ),
        )
        max_egress_retries = max(
            0, int(runtime_config.get("max_egress_retries", self._default_max_egress_retries))
        )

        provider_config = _resolve_provider_config(runtime_config)
        tool_defs = get_active_tool_definitions(
            effective_tool_policies,
            extra_definitions=self._tool_executor.custom_schemas,
        )
        system_prompt = _build_system_prompt(
            runtime_config,
            authorized_source_ids=authorized_source_ids,
            default_source_id=default_source_id,
        )

        deadline = time.monotonic() + turn_timeout
        steps_executed = 0
        egress_retries = 0
        total_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        committed_message_id: str | None = None
        last_tool_sig: str | None = None
        identical_tool_repeats = 0
        final_failure_reason: str | None = None

        while True:
            # 1. Step-boundary DB fallback control poll + revocation/compact/abort/steer checks.
            await self._poll_db_controls(thread.thread_id, fencing_token, control)

            revoked_outcome = await self._check_revocation_signal(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                control=control,
                origin_source=origin_source,
                steps_executed=steps_executed,
                usage=total_usage,
            )
            if revoked_outcome is not None:
                return revoked_outcome, False

            abort_outcome = await self._check_active_abort(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                provider_config=provider_config,
                snapshot=snapshot,
                origin_source=origin_source,
                control=control,
                drain_event=drain_event,
                steps_executed=steps_executed,
                usage=total_usage,
            )
            if abort_outcome is not None:
                return abort_outcome, False

            if control.compact_event.is_set():
                control.compact_event.clear()
                await self._run_compact_and_save(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    snapshot=snapshot,
                    origin_source=origin_source,
                )

            # Mid-run steer drain at safe step boundary (Law 2: ONLY pending high + prefix).
            steered_batches = await drain_mid_run_steer(
                database=self._database,
                redis=self._redis,
                switchboard=self._switchboard,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
            )
            if steered_batches:
                steered_texts: list[str] = []
                for res in steered_batches:
                    steered_texts.append(res.batch.rendered_text)
                    for item in res.batch.items:
                        if item.sink_context:
                            sc = dict(item.sink_context)
                            current_sink_by_source.setdefault(item.source_id, []).append(sc)
                            current_all_sinks.append(sc)
                current_tunnel_ctx = replace(
                    current_tunnel_ctx,
                    sink_contexts_by_source={
                        sid: tuple(items) for sid, items in current_sink_by_source.items()
                    },
                    all_sink_contexts=tuple(current_all_sinks),
                )
                snapshot.messages.append(
                    make_text_message("user", "\n\n".join(steered_texts))
                )
                snapshot.messages = normalize_message_alternation(snapshot.messages)
                async with self._database.session() as session:
                    await self._save_control_plane_checkpoint(
                        session,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        state="complete",
                        config_hash=config_hash,
                        snapshot=snapshot,
                    )
                    await session.commit()
                last_tool_sig = None
                identical_tool_repeats = 0

            # 2. Enforce single-thread guardrails: request_limit & wall-clock timeout.
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                final_failure_reason = "turn_timeout"
                break
            if steps_executed >= request_limit:
                final_failure_reason = "request_limit_exceeded"
                break

            # 3. Invoke LLM (streaming preferred, with SourceStreamFilter & coalescing).
            steps_executed += 1
            control.stream_abort_event.clear()
            if (
                control.force_cancel_event.is_set()
                or control.cooperative_cancel_event.is_set()
                or (drain_event is not None and drain_event.is_set())
            ):
                control.stream_abort_event.set()

            stream_filter = SourceStreamFilter(
                turn_id=turn_id,
                authorized_source_ids=authorized_source_ids,
                default_source_id=default_source_id,
            )
            payload = _build_provider_payload(
                provider_family=provider_family,
                provider_config=provider_config,
                system_prompt=system_prompt,
                messages=snapshot.messages,
                tool_definitions=tool_defs,
            )

            try:
                step_output = await self._invoke_llm_step(
                    thread=thread,
                    turn_id=turn_id,
                    provider_config=provider_config,
                    credentials=ephemeral_credentials,
                    payload=payload,
                    stream_filter=stream_filter,
                    sources_by_id=sources_by_id,
                    control=control,
                    drain_event=drain_event,
                    timeout_seconds=remaining_seconds,
                )
            except TimeoutError:
                final_failure_reason = "turn_timeout"
                break

            for key in ("input_tokens", "output_tokens", "total_tokens"):
                total_usage[key] += step_output.usage.get(key) or 0

            if step_output.aborted:
                abort_outcome = await self._check_active_abort(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    provider_config=provider_config,
                    snapshot=snapshot,
                    origin_source=origin_source,
                    control=control,
                    drain_event=drain_event,
                    steps_executed=steps_executed,
                    usage=total_usage,
                )
                if abort_outcome is not None:
                    return abort_outcome, False

            # Normalize tool calls before persisting assistant_step and appending to snapshot.
            normalized_step_calls = self._normalize_step_tool_calls(step_output)
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=self._egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="assistant_step",
                payload=build_assistant_step_payload(
                    turn_id=turn_id,
                    step=steps_executed,
                    harness_type="pydantic_ai",
                    provider_family=normalize_provider_family(provider_family),
                    model=(
                        str(provider_config["model"])
                        if provider_config.get("model")
                        else None
                    ),
                    thinking=step_output.thinking or None,
                    thought_signature=step_output.thought_signature,
                    text=step_output.text or None,
                    tool_calls=normalized_step_calls,
                    finish_reason=step_output.finish_reason,
                    usage=step_output.usage,
                ),
                origin_source=origin_source,
                causation_message_id=causation_message_id,
            )

            self._append_assistant_step_message(snapshot, step_output, normalized_step_calls)

            # 4. Tool Execution Branch
            if normalized_step_calls:
                if step_output.emitted_text_delta:
                    await self._egress_gate.reset_draft(
                        endpoint_id,
                        turn_id,
                        reason="tool_call_superseded",
                    )

                sig = _tool_batch_signature(normalized_step_calls)
                if sig == last_tool_sig:
                    identical_tool_repeats += 1
                else:
                    last_tool_sig = sig
                    identical_tool_repeats = 1

                if identical_tool_repeats >= max_tool_repeats:
                    await self._handle_loop_detected(
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        step_num=steps_executed,
                        repeat_count=identical_tool_repeats,
                        tool_calls=normalized_step_calls,
                        snapshot=snapshot,
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                    )
                    final_failure_reason = "loop_detected"
                    break

                batch_outcome = await self._execute_tool_batch(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    effective_tool_policies=effective_tool_policies,
                    tunnel_ctx=current_tunnel_ctx,
                    snapshot=snapshot,
                    tool_calls=normalized_step_calls,
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                    control=control,
                    drain_event=drain_event,
                    steps_executed=steps_executed,
                    usage=total_usage,
                )
                if batch_outcome.revoked_outcome is not None:
                    return batch_outcome.revoked_outcome, False
                if batch_outcome.degraded_to_force is not None:
                    if batch_outcome.tool_return_parts:
                        snapshot.messages.append(
                            {"role": "user", "parts": batch_outcome.tool_return_parts}
                        )
                    return (
                        await self._abort_turn_interrupted(
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            config_hash=config_hash,
                            provider_config=provider_config,
                            snapshot=snapshot,
                            origin_source=origin_source,
                            reason=batch_outcome.degraded_to_force,
                            is_drain=(batch_outcome.degraded_to_force == "worker_draining"),
                            steps_executed=steps_executed,
                            usage=total_usage,
                        ),
                        False,
                    )

                if batch_outcome.tool_return_parts:
                    snapshot.messages.append(
                        {"role": "user", "parts": batch_outcome.tool_return_parts}
                    )

                async with self._database.session() as session:
                    await self._save_control_plane_checkpoint(
                        session,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        state="complete",
                        config_hash=config_hash,
                        snapshot=snapshot,
                    )
                    await session.commit()

                if (
                    batch_outcome.cancelled_cooperatively
                    or control.cooperative_cancel_event.is_set()
                ):
                    return (
                        await self._finish_cooperative_cancel(
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            config_hash=config_hash,
                            provider_config=provider_config,
                            snapshot=snapshot,
                            origin_source=origin_source,
                            reason=control.cancel_reason or "cooperative_cancelled",
                            steps_executed=steps_executed,
                            usage=total_usage,
                        ),
                        False,
                    )
                continue

            # 5. Final Text Branch (no tool calls returned)
            fin = await finalize_source_stream_filter(
                database=self._database,
                egress_gate=self._egress_gate,
                stream_filter=stream_filter,
                endpoint_id=endpoint_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                sources_by_id=sources_by_id,
                sink_context_builder=current_tunnel_ctx.build_sink_context,
                authorized_source_ids=list(authorized_source_ids),
                step=steps_executed,
                origin_source=origin_source,
                causation_message_id=causation_message_id,
            )
            if fin.action == "committed":
                committed_message_id = fin.committed_message_id
                break
            if fin.action == "suppressed":
                break

            if egress_retries < max_egress_retries:
                egress_retries += 1
                recovery_text = fin.recovery_prompt or ""
                await emit_execution_step_committed(
                    database=self._database,
                    egress_gate=self._egress_gate,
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
                            "retry_attempt": egress_retries,
                        },
                    ),
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                snapshot.messages.append(make_text_message("user", recovery_text))
                continue

            final_failure_reason = "egress_protocol_violation"
            break

        return await self._finalize_builtin_turn(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            config_hash=config_hash,
            provider_config=provider_config,
            snapshot=snapshot,
            origin_source=origin_source,
            causation_message_id=causation_message_id,
            steps_executed=steps_executed,
            total_usage=total_usage,
            committed_message_id=committed_message_id,
            final_failure_reason=final_failure_reason,
        )

    @staticmethod
    def _normalize_step_tool_calls(step_output: _LlmStepOutput) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for idx_tc, tc in enumerate(step_output.tool_calls):
            tc_id = str(tc.get("id") or new_id(f"tc{idx_tc}"))
            tc_name = str(tc.get("name") or "")
            tc_args = parse_tool_arguments(tc.get("arguments"))
            thought_sig = (
                str(tc["thought_signature"]) if tc.get("thought_signature") else None
            )
            normalized.append(
                {
                    "tool_call_id": tc_id,
                    "tool_name": tc_name,
                    "args": tc_args,
                    "thought_signature": thought_sig,
                }
            )
        return normalized

    @staticmethod
    def _append_assistant_step_message(
        snapshot: ContinuableSnapshot,
        step_output: _LlmStepOutput,
        normalized_calls: Sequence[Mapping[str, Any]],
    ) -> None:
        asst_parts: list[dict[str, Any]] = []
        if step_output.thinking:
            thinking_part: dict[str, Any] = {
                "part_kind": "thinking",
                "content": step_output.thinking,
            }
            if step_output.thought_signature:
                thinking_part["thought_signature"] = step_output.thought_signature
            asst_parts.append(thinking_part)
        if step_output.text:
            asst_parts.append({"part_kind": "text", "content": step_output.text})
        for tc in normalized_calls:
            raw_args = tc.get("args")
            args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            thought_sig = (
                str(tc["thought_signature"]) if tc.get("thought_signature") else None
            )
            asst_parts.append(
                make_tool_call_part(
                    tool_call_id=str(tc["tool_call_id"]),
                    tool_name=str(tc.get("tool_name") or ""),
                    args=args_dict,
                    thought_signature=thought_sig,
                )
            )
        if asst_parts:
            snapshot.messages.append({"role": "assistant", "parts": asst_parts})

    async def _append_non_executed_tool_trajectory(
        self,
        session: Any,
        *,
        endpoint_id: str,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        step: int | None,
        tool_call: Mapping[str, Any],
        status: ToolResultStatus,
        output: Any,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
    ) -> tuple[dict[str, Any], list[PostCommitNotification]]:
        """Append ``tool_call`` + ``tool_result`` for a non-executed call and build return part."""
        tc_id = str(tool_call["tool_call_id"])
        tc_name = str(tool_call.get("tool_name") or "")
        raw_args = tool_call.get("args")
        tc_args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        notes: list[PostCommitNotification] = []
        _ev1, n1 = await append_and_build_execution_step(
            session,
            egress_gate=self._egress_gate,
            endpoint_id=endpoint_id,
            thread_id=thread_id,
            expected_token=fencing_token,
            turn_id=turn_id,
            event_type="tool_call",
            payload=build_tool_call_payload(
                turn_id=turn_id,
                step=step,
                tool_call_id=tc_id,
                tool_name=tc_name,
                args=tc_args,
                origin="builtin",
            ),
            origin_source=origin_source,
            causation_message_id=causation_message_id,
        )
        notes.extend(n1)
        _ev2, n2 = await append_and_build_execution_step(
            session,
            egress_gate=self._egress_gate,
            endpoint_id=endpoint_id,
            thread_id=thread_id,
            expected_token=fencing_token,
            turn_id=turn_id,
            event_type="tool_result",
            payload=build_tool_result_payload(
                turn_id=turn_id,
                step=step,
                tool_call_id=tc_id,
                tool_name=tc_name,
                status=status,
                result_payload=ToolResultTrajectoryPayload(output=output),
            ),
            origin_source=origin_source,
            causation_message_id=causation_message_id,
        )
        notes.extend(n2)
        return (
            make_tool_return_part(tool_call_id=tc_id, tool_name=tc_name, content=output),
            notes,
        )

    async def _handle_loop_detected(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        step_num: int,
        repeat_count: int,
        tool_calls: Sequence[Mapping[str, Any]],
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
    ) -> None:
        await emit_execution_step_committed(
            database=self._database,
            egress_gate=self._egress_gate,
            endpoint_id=f"thread:{thread.thread_id}",
            thread_id=thread.thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            event_type="loop_detected",
            payload={
                "step": step_num,
                "repeat_count": repeat_count,
                "tool_names": [str(tc.get("tool_name") or "") for tc in tool_calls],
            },
            origin_source=origin_source,
            causation_message_id=causation_message_id,
        )
        synth_returns = [
            make_tool_return_part(
                tool_call_id=str(tc["tool_call_id"]),
                tool_name=str(tc.get("tool_name") or ""),
                content={
                    "error": "loop_detected",
                    "message": "Identical tool call repeated too many times.",
                },
            )
            for tc in tool_calls
        ]
        snapshot.messages.append({"role": "user", "parts": synth_returns})

    async def _execute_tool_batch(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        effective_tool_policies: Mapping[str, ToolPolicyDecision],
        tunnel_ctx: TunnelContext,
        snapshot: ContinuableSnapshot,
        tool_calls: Sequence[Mapping[str, Any]],
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        steps_executed: int = 0,
        usage: Mapping[str, int] | None = None,
    ) -> _ToolBatchOutcome:
        endpoint_id = f"thread:{thread.thread_id}"
        # Save snapshot containing assistant tool-calls BEFORE dispatching side effects
        # so a crash or force-cancel during tool execution has the exact unpaired tool-call.
        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="interrupted",
                config_hash=config_hash,
                snapshot=snapshot,
            )
            await session.commit()

        self._egress_gate.hold_for_tool(turn_id)
        tool_return_parts: list[dict[str, Any]] = []
        degraded_to_force: str | None = None
        cancelled_cooperatively = False

        for idx, tc in enumerate(tool_calls):
            await self._poll_db_controls(thread.thread_id, fencing_token, control)
            revoked_outcome = await self._check_revocation_signal(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                control=control,
                origin_source=origin_source,
                snapshot=snapshot,
                partial_tool_return_parts=tool_return_parts,
                remaining_tool_calls=tool_calls[idx:],
                steps_executed=steps_executed,
                usage=usage,
            )
            if revoked_outcome is not None:
                return _ToolBatchOutcome(
                    tool_return_parts=tool_return_parts,
                    degraded_to_force=degraded_to_force,
                    cancelled_cooperatively=cancelled_cooperatively,
                    revoked_outcome=revoked_outcome,
                )
            if drain_event is not None and drain_event.is_set():
                degraded_to_force = "worker_draining"
                break
            if control.force_cancel_event.is_set():
                degraded_to_force = control.cancel_reason or "force_cancelled"
                break
            if control.cooperative_cancel_event.is_set():
                async with self._database.session() as session:
                    part, cancel_notes = await self._append_non_executed_tool_trajectory(
                        session,
                        endpoint_id=endpoint_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        step=steps_executed or None,
                        tool_call=tc,
                        status="cancelled",
                        output={"status": "cancelled_before_execution"},
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                    )
                    await session.commit()
                await publish_notifications_best_effort(self._redis, cancel_notes)
                tool_return_parts.append(part)
                cancelled_cooperatively = True
                continue

            tc_id = str(tc["tool_call_id"])
            tc_name = str(tc.get("tool_name") or "")
            raw_args = tc.get("args")
            tc_args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            policy = resolve_effective_tool_policy(effective_tool_policies, tc_name, tc_args)

            if policy == "deny":
                async with self._database.session() as session:
                    part, deny_notes = await self._append_non_executed_tool_trajectory(
                        session,
                        endpoint_id=endpoint_id,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        step=steps_executed or None,
                        tool_call=tc,
                        status="policy_denied",
                        output={"error": "policy_denied", "tool_name": tc_name},
                        origin_source=origin_source,
                        causation_message_id=causation_message_id,
                    )
                    await session.commit()
                await publish_notifications_best_effort(self._redis, deny_notes)
                tool_return_parts.append(part)
                continue

            # policy == "allow": two-phase ToolEffect + interruptible execution.
            async with self._database.session() as session:
                await record_tool_effect_started(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    tool_call_id=tc_id,
                    tool_name=tc_name,
                    turn_id=turn_id,
                )
                _ev, call_notes = await append_and_build_execution_step(
                    session,
                    egress_gate=self._egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="tool_call",
                    payload=build_tool_call_payload(
                        turn_id=turn_id,
                        step=steps_executed or None,
                        tool_call_id=tc_id,
                        tool_name=tc_name,
                        args=tc_args,
                        origin="builtin",
                    ),
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, call_notes)

            exec_status, exec_result, abort_reason = await self._execute_single_tool_guarded(
                tunnel_ctx=tunnel_ctx,
                tool_name=tc_name,
                arguments=tc_args,
                control=control,
                drain_event=drain_event,
            )
            if abort_reason is not None:
                degraded_to_force = abort_reason
                break

            prepared_result = await prepare_tool_result_output(
                exec_result,
                inline_max_bytes=self._trajectory_inline_max_bytes,
                artifact_store=self._artifact_store,
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                tool_call_id=tc_id,
                http_client=self._tool_executor.http_client
                if self._artifact_store is not None
                else None,
            )
            async with self._database.session() as session:
                await record_tool_effect_finished(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    tool_call_id=tc_id,
                    tool_name=tc_name,
                    status=exec_status,
                    turn_id=turn_id,
                    result_summary={"ok": exec_status == "completed"},
                )
                _ev, res_notes = await append_and_build_execution_step(
                    session,
                    egress_gate=self._egress_gate,
                    endpoint_id=endpoint_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="tool_result",
                    payload=build_tool_result_payload(
                        turn_id=turn_id,
                        step=steps_executed or None,
                        tool_call_id=tc_id,
                        tool_name=tc_name,
                        status=exec_status,
                        result_payload=prepared_result,
                    ),
                    origin_source=origin_source,
                    causation_message_id=causation_message_id,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, res_notes)

            tool_return_parts.append(
                make_tool_return_part(
                    tool_call_id=tc_id,
                    tool_name=tc_name,
                    content=exec_result,
                )
            )

        return _ToolBatchOutcome(
            tool_return_parts=tool_return_parts,
            degraded_to_force=degraded_to_force,
            cancelled_cooperatively=cancelled_cooperatively,
        )

    async def _finalize_builtin_turn(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        provider_config: Mapping[str, Any],
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None,
        causation_message_id: str | None,
        steps_executed: int,
        total_usage: dict[str, int],
        committed_message_id: str | None,
        final_failure_reason: str | None,
    ) -> tuple[TurnOutcome, bool]:
        endpoint_id = f"thread:{thread.thread_id}"
        if final_failure_reason is not None:
            async with self._database.session() as session:
                fail_notes = await self._append_terminal_event(
                    session,
                    origin_source=origin_source,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="turn_failed",
                    payload={"reason": final_failure_reason, "steps": steps_executed},
                    causation_message_id=causation_message_id,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, fail_notes)
            with contextlib.suppress(ConflictError):
                await self._egress_gate.abort_turn(
                    endpoint_id, turn_id, reason=final_failure_reason
                )

        if self._compaction.should_compact(snapshot.messages):
            compacted = await self._compaction.compact(snapshot.messages)
            snapshot.messages = compacted.messages

        await self._emit_telemetry_and_callbacks(
            thread=thread,
            turn_id=turn_id,
            provider_config=provider_config,
            usage=total_usage,
            status="failed" if final_failure_reason else "completed",
            reason=final_failure_reason,
            committed_message_id=committed_message_id,
            origin_source_id=origin_source.source_id if origin_source is not None else None,
        )

        clean_completed = final_failure_reason is None
        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                snapshot=snapshot,
            )
            end_notes = await self._append_terminal_event(
                session,
                origin_source=origin_source,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_ended",
                payload={
                    "status": "failed" if final_failure_reason else "completed",
                    "reason": final_failure_reason,
                    "steps": steps_executed,
                    "usage": total_usage,
                    "committed_message_id": committed_message_id,
                },
                causation_message_id=causation_message_id,
            )
            if not clean_completed:
                has_more, next_wake = await self._compute_release_schedule(
                    session, thread.thread_id
                )
                await repositories.release_lease(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    status="idle",
                    last_config_hash=config_hash,
                    has_pending_work=has_more,
                    next_wake_at=next_wake,
                )
            await session.commit()
        await publish_notifications_best_effort(self._redis, end_notes)

        return (
            TurnOutcome(
                thread_id=thread.thread_id,
                turn_id=turn_id,
                status="failed" if final_failure_reason else "completed",
                reason=final_failure_reason,
                harness_type="pydantic_ai",
                committed_message_id=committed_message_id,
                steps_executed=steps_executed,
                usage=total_usage,
            ),
            clean_completed,
        )

    # ------------------------------------------------------------------
    # LLM Streaming & Guarded Tool Execution Helpers
    # ------------------------------------------------------------------

    async def _invoke_llm_step(
        self,
        *,
        thread: Thread,
        turn_id: str,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
        stream_filter: SourceStreamFilter,
        sources_by_id: Mapping[str, SwitchboardSource],
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        timeout_seconds: float,
    ) -> _LlmStepOutput:
        out = _LlmStepOutput(usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        coalescer = DeltaCoalescer(
            egress_gate=self._egress_gate,
            endpoint_id=f"thread:{thread.thread_id}",
            source_resolver=lambda: (
                sources_by_id.get(stream_filter.target_source_id)
                if stream_filter.target_source_id is not None
                else None
            ),
            stream_id=turn_id,
            flush_interval_seconds=self._delta_flush_interval,
            flush_max_chars=self._delta_flush_max_chars,
        )

        abort_waiters: list[asyncio.Task[bool]] = [
            asyncio.create_task(control.stream_abort_event.wait())
        ]
        if drain_event is not None:
            abort_waiters.append(asyncio.create_task(drain_event.wait()))

        def _is_aborted() -> bool:
            return control.stream_abort_event.is_set() or (
                drain_event is not None and drain_event.is_set()
            )

        try:
            if isinstance(self._model_gateway, StreamingModelGateway):
                raw_iter = self._model_gateway.stream(
                    provider_config=provider_config,
                    credentials=credentials,
                    payload=payload,
                )
                aiter: AsyncIterator[ModelStreamChunk] = raw_iter.__aiter__()
                text_parts: list[str] = []
                thinking_parts: list[str] = []
                tool_slots: dict[int, dict[str, Any]] = {}
                deadline = time.monotonic() + timeout_seconds

                async def _next_stream_chunk() -> ModelStreamChunk:
                    return await aiter.__anext__()

                try:
                    while True:
                        if _is_aborted():
                            out.aborted = True
                            break
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError("LLM stream step timed out")
                        next_task = asyncio.create_task(_next_stream_chunk())
                        done, _ = await asyncio.wait(
                            {next_task, *abort_waiters},
                            timeout=rem,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done:
                            next_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                                await next_task
                            raise TimeoutError("LLM stream step timed out")
                        if next_task not in done:
                            next_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                                await next_task
                            out.aborted = True
                            break
                        try:
                            chunk = next_task.result()
                        except StopAsyncIteration:
                            break

                        if chunk.kind == "text_delta":
                            if chunk.text:
                                text_parts.append(chunk.text)
                                authorized = stream_filter.feed(chunk.text)
                                if authorized:
                                    await coalescer.append(authorized)
                            if chunk.thought_signature:
                                out.thought_signature = chunk.thought_signature
                        elif chunk.kind == "thinking_delta":
                            if chunk.text:
                                thinking_parts.append(chunk.text)
                                await publish_thinking_delta(
                                    self._redis,
                                    thread_id=thread.thread_id,
                                    turn_id=turn_id,
                                    text=chunk.text,
                                )
                            if chunk.thought_signature:
                                out.thought_signature = chunk.thought_signature
                        elif chunk.kind == "tool_call_delta":
                            slot_idx = (
                                chunk.tool_call_index
                                if chunk.tool_call_index is not None
                                else len(tool_slots)
                            )
                            slot = tool_slots.setdefault(
                                slot_idx,
                                {
                                    "id": None,
                                    "name": None,
                                    "arg_chunks": [],
                                    "thought_signature": None,
                                },
                            )
                            if chunk.tool_call_id:
                                slot["id"] = chunk.tool_call_id
                            if chunk.tool_name:
                                slot["name"] = chunk.tool_name
                            if chunk.arguments_delta:
                                slot["arg_chunks"].append(chunk.arguments_delta)
                            if chunk.thought_signature:
                                slot["thought_signature"] = chunk.thought_signature
                        elif chunk.kind == "usage" and chunk.usage:
                            for k in ("input_tokens", "output_tokens", "total_tokens"):
                                out.usage[k] = int(chunk.usage.get(k) or out.usage[k])
                        elif chunk.kind == "done":
                            out.finish_reason = chunk.finish_reason
                            break
                finally:
                    aclose = getattr(aiter, "aclose", None)
                    if callable(aclose):
                        with contextlib.suppress(Exception):
                            await aclose()

                if out.aborted or tool_slots:
                    coalescer.discard_buffered()
                else:
                    await coalescer.flush(force=True)
                out.emitted_text_delta = coalescer.emitted_any
                out.text = "".join(text_parts)
                out.thinking = "".join(thinking_parts)
                for idx in sorted(tool_slots):
                    slot = tool_slots[idx]
                    tc_entry: dict[str, Any] = {
                        "id": slot["id"] or new_id(f"tc{idx}"),
                        "name": slot["name"] or "",
                        "arguments": "".join(slot["arg_chunks"]),
                    }
                    if slot["thought_signature"]:
                        tc_entry["thought_signature"] = slot["thought_signature"]
                    out.tool_calls.append(tc_entry)
                return out

            # Fallback: non-streaming ModelGateway.invoke(...)
            invoke_task = asyncio.create_task(
                self._model_gateway.invoke(
                    provider_config=provider_config,
                    credentials=credentials,
                    payload=payload,
                )
            )
            done, _ = await asyncio.wait(
                {invoke_task, *abort_waiters},
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                invoke_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await invoke_task
                raise TimeoutError("LLM invoke step timed out")
            if invoke_task not in done:
                invoke_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await invoke_task
                out.aborted = True
                return out

            resp = invoke_task.result()
            text = str(resp.get("content") or "")
            out.text = text
            if resp.get("thinking"):
                out.thinking = str(resp["thinking"])
            if resp.get("thought_signature"):
                out.thought_signature = str(resp["thought_signature"])
            raw_tcs = resp.get("tool_calls") or []
            if isinstance(raw_tcs, Sequence):
                for tc in raw_tcs:
                    if isinstance(tc, Mapping):
                        out.tool_calls.append(dict(tc))
            if text and not out.tool_calls:
                authorized = stream_filter.feed(text)
                if authorized:
                    await coalescer.append(authorized)
                    await coalescer.flush(force=True)
            out.emitted_text_delta = coalescer.emitted_any
            raw_usage = resp.get("usage")
            if isinstance(raw_usage, Mapping):
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    out.usage[k] = int(raw_usage.get(k) or 0)
            out.finish_reason = (
                str(resp["finish_reason"]) if resp.get("finish_reason") is not None else None
            )
            return out
        finally:
            for waiter in abort_waiters:
                if not waiter.done():
                    waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await waiter

    async def _execute_single_tool_guarded(
        self,
        *,
        tunnel_ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
    ) -> tuple[Literal["completed", "failed"], Any, str | None]:
        """Run one tool call respecting force cancel, drain, and cooperative grace degradation."""
        tool_task = asyncio.create_task(
            self._tool_executor.call_tool(tunnel_ctx, tool_name, arguments)
        )
        force_waiter = asyncio.create_task(control.force_cancel_event.wait())
        coop_waiter = asyncio.create_task(control.cooperative_cancel_event.wait())
        drain_waiter: asyncio.Task[bool] | None = (
            asyncio.create_task(drain_event.wait()) if drain_event is not None else None
        )
        waiters: list[asyncio.Task[Any]] = [force_waiter, coop_waiter]
        if drain_waiter is not None:
            waiters.append(drain_waiter)

        try:
            done, _ = await asyncio.wait(
                {tool_task, *waiters},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if tool_task in done:
                return self._unpack_tool_task(tool_task, tool_name)

            if drain_waiter is not None and drain_waiter in done:
                tool_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tool_task
                return "failed", None, "worker_draining"

            if force_waiter in done:
                tool_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tool_task
                return "failed", None, control.cancel_reason or "force_cancelled"

            hard_waiters: set[asyncio.Task[Any]] = {tool_task, force_waiter}
            if drain_waiter is not None:
                hard_waiters.add(drain_waiter)
            done2, _ = await asyncio.wait(
                hard_waiters,
                timeout=self._cooperative_cancel_grace_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if tool_task in done2:
                return self._unpack_tool_task(tool_task, tool_name)

            tool_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tool_task
            if drain_waiter is not None and drain_waiter in done2:
                return "failed", None, "worker_draining"
            if force_waiter in done2:
                return "failed", None, control.cancel_reason or "force_cancelled"
            return "failed", None, "cooperative_cancel_grace_expired"
        finally:
            for w in waiters:
                if not w.done():
                    w.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await w

    @staticmethod
    def _unpack_tool_task(
        tool_task: asyncio.Task[Any], tool_name: str
    ) -> tuple[Literal["completed", "failed"], Any, str | None]:
        try:
            res = tool_task.result()
            if isinstance(res, Mapping) and res.get("error"):
                return "failed", dict(res), None
            return "completed", res, None
        except Exception as exc:
            return (
                "failed",
                {"error": "tool_execution_error", "tool_name": tool_name, "message": str(exc)},
                None,
            )

    # ------------------------------------------------------------------
    # Control Listener, Inbox Drain, & Terminal State Helpers
    # ------------------------------------------------------------------

    async def _redis_control_listener(
        self, thread_id: str, control: _TurnControlState
    ) -> None:
        assert self._redis is not None
        topic = thread_control_key(thread_id)
        try:
            async for _chan, payload in self._redis.subscribe_json(topic):
                ctype = str(payload.get("type") or "")
                if ctype == "cancel":
                    mode = str(payload.get("mode") or "cooperative")
                    reason = str(payload.get("reason")) if payload.get("reason") else None
                    control.trigger_cancel(mode, reason)
                elif ctype == "revocation_check":
                    control.revocation_event.set()
                elif ctype == "compact":
                    control.compact_event.set()
                control.oar_queue.put_nowait(dict(payload))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Redis control listener for thread %s ended", thread_id, exc_info=True)

    async def _poll_db_controls(
        self, thread_id: str, fencing_token: int, control: _TurnControlState
    ) -> None:
        async with self._database.session() as session:
            signals = await repositories.consume_control_signals(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                kinds=("cancel", "revocation_check", "compact"),
            )
            await session.commit()
        for sig in signals:
            control.apply_signal(sig)

    async def _load_recent_events(
        self, session: Any, thread_id: str, *, limit: int = 10
    ) -> list[ThreadEvent]:
        stmt = (
            select(ThreadEvent)
            .where(col(ThreadEvent.thread_id) == thread_id)
            .order_by(col(ThreadEvent.seq).desc())
            .limit(limit)
        )
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    def _detect_prior_interruption(
        *,
        checkpoint: ThreadCheckpoint | None,
        unresolved_effects: Sequence[ToolEffect],
        recent_events: Sequence[ThreadEvent],
    ) -> tuple[bool, str | None, str | None]:
        if unresolved_effects:
            return True, "interrupted_tool_call", unresolved_effects[0].updated_at.isoformat()
        if checkpoint is not None and checkpoint.state == "interrupted":
            payload = checkpoint.snapshot_payload or {}
            return (
                True,
                str(payload.get("interrupted_reason") or "interrupted"),
                str(payload.get("interrupted_at")) if payload.get("interrupted_at") else None,
            )
        for ev in recent_events:
            if ev.event_type in ("turn_ended", "context_rebuilt"):
                break
            if ev.event_type == "worker_lease_expired":
                return True, "worker_crash", ev.created_at.isoformat()
            if ev.event_type == "worker_draining":
                return True, "worker_draining", ev.created_at.isoformat()
        return False, None, None

    @staticmethod
    def _check_rebuild_needed(
        *,
        want_rebuild: bool,
        rebuild_reason: str | None,
        checkpoint: ThreadCheckpoint | None,
        initial_thread_last_seq: int,
        target_harness_type: HarnessType,
        target_oar_runtime: str,
        exec_host_machine_id: str | None,
    ) -> tuple[
        bool,
        Literal["context_rebuilt", "harness_switched", "harness_session_rebuilt"],
        str | None,
    ]:
        if want_rebuild:
            return True, "context_rebuilt", rebuild_reason or "explicit_rebuild"
        if checkpoint is None:
            if initial_thread_last_seq > 0:
                return True, "context_rebuilt", "missing_checkpoint"
            return False, "context_rebuilt", None
        if checkpoint.harness_type != target_harness_type:
            return (
                True,
                "harness_switched",
                f"harness_switched:{checkpoint.harness_type}->{target_harness_type}",
            )
        if checkpoint.state == "invalidated":
            ev_type: Literal["context_rebuilt", "harness_session_rebuilt"] = (
                "harness_session_rebuilt"
                if checkpoint.locality == "machine_local"
                else "context_rebuilt"
            )
            return True, ev_type, checkpoint.invalidated_reason or "checkpoint_invalidated"
        if checkpoint.locality == "machine_local":
            if (
                checkpoint.host_machine_id is None
                or checkpoint.host_machine_id != exec_host_machine_id
            ):
                return True, "harness_session_rebuilt", "host_machine_changed"
            if (checkpoint.oar_runtime or "default") != target_oar_runtime:
                return (
                    True,
                    "harness_switched",
                    f"oar_runtime_switched:{checkpoint.oar_runtime}->{target_oar_runtime}",
                )
            if not checkpoint.harness_session_id:
                return True, "harness_session_rebuilt", "missing_harness_session"
            return False, "context_rebuilt", None
        if ContinuableSnapshot.from_dict(checkpoint.snapshot_payload) is None:
            return True, "context_rebuilt", "corrupted_checkpoint"
        return False, "context_rebuilt", None

    async def _has_wake_control_signal(self, session: Any, thread_id: str) -> bool:
        sig = (
            await session.execute(
                select(col(ControlSignal.signal_id))
                .where(
                    col(ControlSignal.thread_id) == thread_id,
                    col(ControlSignal.status) == "pending",
                    col(ControlSignal.kind).in_(list(_WAKE_CONTROL_KINDS)),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return sig is not None

    async def _compute_release_schedule(
        self,
        session: Any,
        thread_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        """Compute ``(has_pending_work, next_wake_at)`` for lease release."""
        schedule = await self._switchboard.compute_schedule(
            session, f"thread:{thread_id}", now=now
        )
        has_sig = await self._has_wake_control_signal(session, thread_id)
        if schedule.has_immediate_work or has_sig:
            return True, None
        if schedule.next_due_at is not None:
            return True, schedule.next_due_at
        return False, None

    async def _release_clean_idle(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        last_config_hash: str | None,
    ) -> None:
        async with self._database.session() as session:
            has_more, next_wake = await self._compute_release_schedule(session, thread_id)
            await repositories.release_lease(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                status="idle",
                last_config_hash=last_config_hash,
                has_pending_work=has_more,
                next_wake_at=next_wake,
            )
            await session.commit()

    async def _drop_pending_with_events(
        self,
        session: Any,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        drop_reason: str,
        origin_source: SwitchboardSource | None = None,
        now: datetime | None = None,
    ) -> list[PostCommitNotification]:
        dropped = await self._switchboard.drop_pending_items(
            session,
            f"thread:{thread.thread_id}",
            drop_reason=drop_reason,
        )
        notifications: list[PostCommitNotification] = []
        for item in dropped:
            notifications.extend(
                await self._append_terminal_event(
                    session,
                    origin_source=origin_source,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="input_dropped",
                    payload={
                        "inbox_id": item.inbox_id,
                        "source_id": item.source_id,
                        "external_message_id": item.external_message_id,
                        "message_id": item.external_message_id,
                        "reason": drop_reason,
                    },
                    now=now,
                )
            )
        return notifications

    async def _append_terminal_event(
        self,
        session: Any,
        *,
        thread_id: str,
        expected_token: int,
        turn_id: str,
        event_type: str,
        origin_source: SwitchboardSource | None = None,
        payload: Mapping[str, Any] | None = None,
        causation_message_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[PostCommitNotification, ...]:
        """Persist a fenced terminal ThreadEvent without violating SwitchboardEgressGate state."""
        _ev, notes = await append_and_build_execution_step(
            session,
            egress_gate=self._egress_gate,
            endpoint_id=f"thread:{thread_id}",
            thread_id=thread_id,
            expected_token=expected_token,
            turn_id=turn_id,
            event_type=event_type,
            payload=payload,
            origin_source=origin_source,
            causation_message_id=causation_message_id,
            now=now,
        )
        return notes

    async def _handle_pre_turn_cancel(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        mode: str,
        reason: str | None,
    ) -> TurnOutcome:
        effective_reason = reason or (
            "force_cancelled" if mode == "force" else "cooperative_cancelled"
        )
        notifications: list[PostCommitNotification] = []
        async with self._database.session() as session:
            if mode == "force":
                notifications.extend(
                    await self._drop_pending_with_events(
                        session,
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        drop_reason=effective_reason,
                    )
                )
            notifications.extend(
                await self._append_terminal_event(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="cancelled",
                    payload={"mode": mode, "reason": effective_reason},
                )
            )
            if mode == "force":
                has_more, next_wake = False, None
            else:
                has_more, next_wake = await self._compute_release_schedule(
                    session, thread.thread_id
                )
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="interrupted" if mode == "force" else "idle",
                has_pending_work=has_more,
                next_wake_at=next_wake,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)
        await self._emit_telemetry_and_callbacks(
            thread=thread,
            turn_id=turn_id,
            provider_config={"type": "unknown"},
            usage={},
            status="cancelled",
            reason=effective_reason,
            committed_message_id=None,
            origin_source_id=None,
        )
        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status="cancelled",
            reason=effective_reason,
        )

    async def _handle_admission_denied(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        status_code: int | None,
        reason: str,
        origin_source: SwitchboardSource | None = None,
        steps_executed: int = 0,
        usage: Mapping[str, int] | None = None,
    ) -> TurnOutcome:
        notifications: list[PostCommitNotification] = []
        async with self._database.session() as session:
            # Canonical lock order: SwitchboardEndpoint (via drop_pending_items) -> Thread!
            notifications.extend(
                await self._drop_pending_with_events(
                    session,
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    drop_reason="admission_denied",
                    origin_source=origin_source,
                )
            )
            notifications.extend(
                await self._append_terminal_event(
                    session,
                    origin_source=origin_source,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="admission_denied",
                    payload={"status_code": status_code, "reason": reason},
                )
            )
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="idle",
                has_pending_work=False,
                next_wake_at=None,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)
        if self._actor_callbacks is not None:
            with contextlib.suppress(Exception):
                await self._actor_callbacks.emit(
                    event_type="admission_denied",
                    payload={
                        "thread_id": thread.thread_id,
                        "source_id": (
                            origin_source.source_id if origin_source is not None else None
                        ),
                        "resource_group_id": thread.resource_group_id,
                        "reason": reason,
                        "status_code": status_code,
                    },
                )
        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status="admission_denied",
            reason=reason,
            steps_executed=steps_executed,
            usage=dict(usage) if usage is not None else {},
        )

    async def _finish_cooperative_cancel(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        provider_config: Mapping[str, Any],
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None,
        reason: str,
        steps_executed: int,
        usage: dict[str, int],
    ) -> TurnOutcome:
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                f"thread:{thread.thread_id}", turn_id, reason=reason
            )
        async with self._database.session() as session:
            await repositories.consume_control_signals(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                kinds=("cancel",),
            )
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                snapshot=snapshot,
            )
            cancel_notes = await self._append_terminal_event(
                session,
                origin_source=origin_source,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="cancelled",
                payload={"mode": "cooperative", "reason": reason},
            )
            has_more, next_wake = await self._compute_release_schedule(session, thread.thread_id)
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="idle",
                last_config_hash=config_hash,
                has_pending_work=has_more,
                next_wake_at=next_wake,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, cancel_notes)
        await self._emit_telemetry_and_callbacks(
            thread=thread,
            turn_id=turn_id,
            provider_config=provider_config,
            usage=usage,
            status="cancelled",
            reason=reason,
            committed_message_id=None,
            origin_source_id=origin_source.source_id if origin_source is not None else None,
        )
        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status="cancelled",
            reason=reason,
            steps_executed=steps_executed,
            usage=usage,
        )

    async def _abort_turn_interrupted(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        provider_config: Mapping[str, Any],
        snapshot: ContinuableSnapshot,
        origin_source: SwitchboardSource | None,
        reason: str,
        is_drain: bool,
        steps_executed: int,
        usage: dict[str, int],
    ) -> TurnOutcome:
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                f"thread:{thread.thread_id}", turn_id, reason=reason
            )
        ts = datetime.now(UTC)
        interrupted_snap = copy.deepcopy(snapshot)
        interrupted_snap.interrupted_reason = reason
        interrupted_snap.interrupted_at = ts.isoformat()

        notifications: list[PostCommitNotification] = []
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                # Canonical lock order: SwitchboardEndpoint first (drop_pending_items) -> Thread!
                if not is_drain:
                    notifications.extend(
                        await self._drop_pending_with_events(
                            session,
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            drop_reason=reason,
                            origin_source=origin_source,
                            now=ts,
                        )
                    )
                    await repositories.consume_control_signals(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        kinds=("cancel",),
                    )
                await self._save_control_plane_checkpoint(
                    session,
                    thread_id=thread.thread_id,
                    fencing_token=fencing_token,
                    state="interrupted",
                    config_hash=config_hash,
                    snapshot=interrupted_snap,
                    now=ts,
                )
                ev_type = "worker_draining" if is_drain else "cancelled"
                ev_payload = (
                    {"reason": reason}
                    if is_drain
                    else {"mode": "force", "reason": reason}
                )
                notifications.extend(
                    await self._append_terminal_event(
                        session,
                        origin_source=origin_source,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        turn_id=turn_id,
                        event_type=ev_type,
                        payload=ev_payload,
                        now=ts,
                    )
                )
                await repositories.release_lease(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    status="interrupted",
                    last_config_hash=config_hash,
                    has_pending_work=True if is_drain else False,
                    next_wake_at=None,
                    now=ts,
                )
                await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)
        terminal_status: Literal["interrupted", "cancelled"] = (
            "interrupted" if is_drain else "cancelled"
        )
        await self._emit_telemetry_and_callbacks(
            thread=thread,
            turn_id=turn_id,
            provider_config=provider_config,
            usage=usage,
            status=terminal_status,
            reason=reason,
            committed_message_id=None,
            origin_source_id=origin_source.source_id if origin_source is not None else None,
        )
        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status=terminal_status,
            reason=reason,
            steps_executed=steps_executed,
            usage=usage,
        )

    async def _finalize_oar_turn(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        config_hash: str,
        oar_outcome: OarTurnOutcome,
        origin_source: SwitchboardSource | None,
        standalone_oar_compact: bool = False,
    ) -> tuple[TurnOutcome, bool]:
        if oar_outcome.status == "admission_denied":
            return (
                await self._handle_admission_denied(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    status_code=None,
                    reason=oar_outcome.reason or "revoked",
                    origin_source=origin_source,
                ),
                False,
            )

        is_interrupted = oar_outcome.status == "interrupted"
        is_drain = is_interrupted and oar_outcome.reason == "worker_draining"
        is_force_cancel = oar_outcome.cancel_mode == "force" or (
            is_interrupted and not is_drain
        )
        target_status: Literal["idle", "interrupted"] = (
            "interrupted" if (is_interrupted or is_force_cancel) else "idle"
        )

        await self._emit_telemetry_and_callbacks(
            thread=thread,
            turn_id=turn_id,
            provider_config={"type": "oar"},
            usage=oar_outcome.usage,
            status=oar_outcome.status,
            reason=oar_outcome.reason,
            committed_message_id=oar_outcome.committed_message_id,
            origin_source_id=origin_source.source_id if origin_source is not None else None,
        )

        clean_completed = (
            oar_outcome.status == "completed" and not standalone_oar_compact
        )
        notifications: list[PostCommitNotification] = []
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                if is_force_cancel:
                    notifications.extend(
                        await self._drop_pending_with_events(
                            session,
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            drop_reason=oar_outcome.reason or "force_cancelled",
                            origin_source=origin_source,
                        )
                    )
                if oar_outcome.status == "cancelled" or is_force_cancel:
                    await repositories.consume_control_signals(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        kinds=("cancel",),
                    )
                ev_type = (
                    "worker_draining"
                    if is_drain
                    else "cancelled"
                    if oar_outcome.status in ("cancelled", "interrupted")
                    else "turn_ended"
                )
                notifications.extend(
                    await self._append_terminal_event(
                        session,
                        origin_source=origin_source,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        turn_id=turn_id,
                        event_type=ev_type,
                        payload={
                            "status": oar_outcome.status,
                            "mode": oar_outcome.cancel_mode,
                            "reason": oar_outcome.reason,
                            "harness_type": "oar",
                            "harness_session_id": oar_outcome.harness_session_id,
                        },
                    )
                )
                if not clean_completed:
                    if is_drain:
                        has_more, next_wake = True, None
                    elif is_force_cancel:
                        has_more, next_wake = False, None
                    else:
                        has_more, next_wake = await self._compute_release_schedule(
                            session, thread.thread_id
                        )
                    await repositories.release_lease(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        status=target_status,
                        last_config_hash=config_hash,
                        has_pending_work=has_more,
                        next_wake_at=next_wake,
                    )
                await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)

        return (
            TurnOutcome(
                thread_id=thread.thread_id,
                turn_id=turn_id,
                status=oar_outcome.status,
                reason=oar_outcome.reason,
                harness_type="oar",
                committed_message_id=oar_outcome.committed_message_id,
                usage=dict(oar_outcome.usage),
            ),
            clean_completed,
        )

    async def _emit_telemetry_and_callbacks(
        self,
        *,
        thread: Thread,
        turn_id: str,
        provider_config: Mapping[str, Any],
        usage: Mapping[str, int],
        status: str,
        reason: str | None,
        committed_message_id: str | None,
        origin_source_id: str | None = None,
    ) -> None:
        if self._telemetry is not None:
            with contextlib.suppress(Exception):
                await self._telemetry.record_usage(
                    metrics={
                        "event": "turn_usage",
                        "namespace": thread.namespace,
                        "resource_group_id": thread.resource_group_id,
                        "thread_id": thread.thread_id,
                        "turn_id": turn_id,
                        "provider": str(provider_config.get("type") or "unknown"),
                        "model": str(provider_config.get("model") or "unknown"),
                        "input_tokens": usage.get("input_tokens") or 0,
                        "output_tokens": usage.get("output_tokens") or 0,
                        "total_tokens": usage.get("total_tokens") or 0,
                        "status": status,
                    }
                )
        if self._actor_callbacks is not None:
            with contextlib.suppress(Exception):
                await self._actor_callbacks.emit(
                    event_type="turn_ended",
                    payload={
                        "thread_id": thread.thread_id,
                        "source_id": origin_source_id,
                        "resource_group_id": thread.resource_group_id,
                        "turn_id": turn_id,
                        "status": status,
                        "reason": reason,
                        "committed_message_id": committed_message_id,
                    },
                )


__all__ = [
    "ThreadLoopRunner",
    "TurnOutcome",
]
