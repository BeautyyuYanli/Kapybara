"""Single-Thread persistent Agent Loop execution engine (``ThreadLoopRunner``).

Implements Design 02 (all sections), Design 03 §1–5, Design 06 §3, and
Proposal §3.4 for a single leased Thread wakeup holding ``(thread_id, fencing_token)``:

1. Control & Inbox ingestion with pre-turn cancel handling.
2. Admission & strict intra-turn config lock (``AdmissionGuard``):
   - ``denied`` -> ``admission_denied`` + ``drop_pending_deliveries`` +
     ``input_dropped`` events + clear credentials + release to ``idle``.
   - ``transient_error`` -> per-thread exponential backoff via ``next_wake_at``
     preserving ``has_pending_work=True``.
   - ``admitted`` -> lock ``(config_hash, runtime_config, ephemeral_credentials)``,
     compute normalized ``effective_tool_policies`` once, record ``config_changed``.
3. Checkpoint load, 4-step ``rebuild_context_from_channel`` (on ``rebuild_context``,
   invalidated/corrupted checkpoint, harness switch, or OAR host-machine loss),
   interruption repair (``repair_interrupted_history`` and unresolved ``ToolEffect``
   closure even when no control-plane checkpoint exists), machine-change notices,
   cross-provider history sanitization (``sanitize_history_for_provider_switch``),
   and pre-turn / mid-turn ``compact`` control signal handling.
4. Priority-ordered in-lease ``PendingAction`` execution / denial handling and
   lossless unread ``ChannelMessage`` catch-up (respecting ``withdrawn`` inputs,
   ``when_idle`` / ``after_turn`` deferral without leakage or double-injection,
   and low-budget auto-wake convergence hints).
5. Active Redis ``thread_control_key`` listener + step-boundary DB fallback for
   dual-mode ``cooperative`` & ``force`` cancel, mid-turn ``steer`` (``now``),
   ``interrupt``, ``compact``, ``revocation_check``, and ``worker_draining``.
6. Dual-harness execution:
   - ``pydantic_ai`` bounded multi-step streaming loop with ``TurnStreamFilter``,
     delta coalescing, draft resets on tool calls / mid-stream ``interrupt``,
     two-phase ``ToolEffect``, ``PendingActionGate`` (honoring
     ``yield_turn_on_pending``), ``deliver_draft`` private recovery, and
     guardrails (``request_limit``, ``turn_timeout_seconds``, repeated-tool loop
     detection).
   - ``oar`` delegation to ``OarTurnDriver`` over Reverse-H2 Transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlmodel import col, select

from kaly.egress.gate import (
    EgressGate,
    TurnStreamFilter,
    is_implicit_default_eligible,
)
from kaly.egress.router import (
    ActorRef,
    PostCommitNotification,
    publish_notifications_best_effort,
    serialize_thread_event,
)
from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.plumbing import (
    AdmissionGuard,
    sanitize_history_for_provider_switch,
)
from kaly.spi.protocols import (
    ActorCallbackSink,
    AdmissionPurpose,
    AdmissionRequest,
    AdmissionResult,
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
    ChannelMember,
    ChannelMessage,
    ControlSignal,
    HarnessType,
    InboxDelivery,
    Machine,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ToolEffect,
)
from kaly.storage.redis import (
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)
from kaly.transport.context import ToolPolicyDecision, TunnelContext
from kaly.transport.runtime_mcp import resolve_effective_tool_policy

from ._stream import (
    DeltaCoalescer,
    emit_execution_step_committed,
    finalize_turn_stream_filter,
    publish_draft_reset,
    publish_thinking_delta,
)
from .checkpoint import (
    CompactionResult,
    ContinuableSnapshot,
    TieredCompaction,
    build_machine_state_entries,
    close_unresolved_tool_effects_interrupted,
    compact_json,
    compute_machine_state_digest,
    format_inbound_channel_message,
    format_machine_state_update,
    format_recovery_notice,
    get_thread_channel_role,
    is_message_visible_to_thread,
    list_pending_inbox_deliveries,
    load_channel_messages_by_ids,
    make_text_message,
    make_tool_call_part,
    make_tool_return_part,
    normalize_message_alternation,
    normalize_provider_family,
    rebuild_context_from_channel,
    record_tool_effect_finished,
    record_tool_effect_started,
    repair_interrupted_history,
    resolve_provider_family,
)
from .oar_driver import OarTurnDriver, OarTurnOutcome
from .pending_actions import (
    PendingActionGate,
    execute_approved_action,
    handle_denied_action,
)
from .tools import (
    KalyRuntimeToolExecutor,
    build_effective_tool_policies,
    build_provider_tools,
    get_active_tool_definitions,
    should_yield_turn_on_pending,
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
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class _TurnControlState:
    """In-turn mutable coordination state shared between Redis control listener and loop."""

    force_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cooperative_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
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

    def trigger_interrupt(self) -> None:
        self.interrupt_event.set()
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
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str | None = None
    aborted: bool = False
    emitted_text_delta: bool = False


@dataclass
class _ToolBatchOutcome:
    tool_return_parts: list[dict[str, Any]]
    yield_turn_triggered: bool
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
    addressing_mode: str,
    channel_id: str,
    authorized_targets: Mapping[str, ActorRef],
) -> str:
    sections: list[str] = []
    custom = runtime_config.get("system_prompt")
    if isinstance(custom, str) and custom.strip():
        sections.append(custom.strip())
    targets_preview = ", ".join(sorted(authorized_targets.keys())[:10])
    if addressing_mode == "strict_addressed":
        sections.append(
            "Addressing rules: Start every direct reply with '@to: <target>' on the first line "
            f"(e.g. '@to: channel:{channel_id}'), use reply_to(to, content), or output DONE alone "
            f"to end silently. Authorized targets include: {targets_preview}."
        )
    else:
        sections.append(
            f"Addressing rules: Direct replies default to channel:{channel_id}; you may also use "
            "'@to: <target>', reply_to(to, content), or DONE to finish silently."
        )
    sections.append(
        "Anti-loop rule: When receiving a polite acknowledgment, pure confirmation, or message "
        "from a non-human sender (from.kind != 'user') requiring no substantive follow-up, "
        "output DONE alone and terminate silently."
    )
    return "\n\n".join(sections)


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return dict(raw_args)
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            return {"_raw": raw_args}
    return {}


def _serialize_tool_return(value: Any) -> str:
    if isinstance(value, str):
        return value
    return compact_json(value)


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
                    if txt:
                        blocks.append({"type": "thinking", "thinking": txt})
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
                            "content": _serialize_tool_return(part.get("content")),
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
                            "content": _serialize_tool_return(part.get("content")),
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
            "name": str(tc.get("name") or ""),
            "args": _parse_tool_arguments(tc.get("arguments")),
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
    - ``tool_policies`` (mapping of ``tool_name -> "allow"|"deny"|"require_approval"|bool``).
    - ``yield_turn_on_pending`` (bool or mapping): whether pending approvals end the turn.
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
        admission_guard: AdmissionGuard,
        model_gateway: ModelGateway,
        egress_gate: EgressGate,
        tool_executor: KalyRuntimeToolExecutor,
        pending_action_gate: PendingActionGate,
        telemetry: TelemetrySink | None = None,
        actor_callbacks: ActorCallbackSink | None = None,
        oar_driver: OarTurnDriver | None = None,
        machine_registry: MachineBackendRegistry | None = None,
        compaction: TieredCompaction | None = None,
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
        self._admission_guard = admission_guard
        self._model_gateway = model_gateway
        self._egress_gate = egress_gate
        self._tool_executor = tool_executor
        self._pending_action_gate = pending_action_gate
        self._telemetry = telemetry
        self._actor_callbacks = actor_callbacks
        self._oar_driver = oar_driver
        self._machine_registry = machine_registry
        self._compaction = compaction if compaction is not None else TieredCompaction()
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
        """Execute one leased Thread turn from claim through checkpoint & lease release.

        Parameters:
        - ``thread_id`` / ``fencing_token``: the active DB lease obtained via
          ``repositories.claim_pending_threads``.
        - ``drain_event``: optional Worker shutdown signal; when set during an
          active turn, the runner saves an ``interrupted`` checkpoint, emits
          ``worker_draining``, and releases the lease with ``has_pending_work=True``
          for rapid replica takeover.
        """
        turn_id = new_id("turn")
        control = _TurnControlState()
        control_listener_task: asyncio.Task[None] | None = None

        try:
            # ------------------------------------------------------------------
            # 0. Load Thread state, pre-turn ControlSignals, and detect prior interruption
            # ------------------------------------------------------------------
            async with self._database.session() as session:
                thread = await repositories.get_thread(session, thread_id)
                if thread is None:
                    return TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="noop",
                        reason="thread_not_found",
                    )
                mounts = await repositories.list_thread_machines(session, thread_id)
                latest_checkpoint = await repositories.get_latest_checkpoint(session, thread_id)
                unresolved_effects = await repositories.list_tool_effects(
                    session, thread_id, status="started"
                )
                pre_signals = await repositories.consume_control_signals(
                    session, thread_id=thread_id, expected_token=fencing_token
                )
                pending_deliveries_preview = await list_pending_inbox_deliveries(session, thread_id)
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
                return await self._handle_pre_turn_cancel(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    mode=pre_cancel_mode,
                    reason=pre_cancel_reason,
                )

            # ------------------------------------------------------------------
            # 1. Admission & Intra-Turn Config Lock (Design 02 §6)
            # ------------------------------------------------------------------
            admission_or_outcome = await self._admit_turn(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                pending_deliveries_preview=pending_deliveries_preview,
                was_interrupted=was_interrupted,
            )
            if isinstance(admission_or_outcome, TurnOutcome):
                return admission_or_outcome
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
            # 2. Checkpoint Load, Rebuild, Interruption Repair & Provider Sanitization
            # ------------------------------------------------------------------
            exec_host_mount = next(
                (m for m in mounts if m.is_execution_host and m.permissions == "rw"), None
            )
            exec_host_machine_id = exec_host_mount.machine_id if exec_host_mount else None
            pending_message_ids = [
                d.channel_message_id
                for d in pending_deliveries_preview
                if d.channel_message_id is not None
            ]
            (
                snapshot,
                latest_checkpoint,
                rebuilt_context_text,
                highest_consumed_seq,
                pre_inbound_notices,
                was_interrupted,
            ) = await self._prepare_turn_context(
                thread=thread,
                fencing_token=fencing_token,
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
                has_pending_deliveries=bool(pending_deliveries_preview),
                pending_message_ids=pending_message_ids,
            )

            # Handle explicit pre-turn `compact` control signal for built-in loop.
            if want_compact and harness_type == "pydantic_ai":
                await self._run_compact_and_save(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    snapshot=snapshot,
                    highest_consumed_seq=highest_consumed_seq,
                )
                if not pending_deliveries_preview:
                    await self._release_clean_idle(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        last_consumed_channel_seq=highest_consumed_seq,
                        last_config_hash=config_hash,
                    )
                    return TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="completed",
                        reason="compacted",
                        harness_type=harness_type,
                    )

            # ------------------------------------------------------------------
            # 3. Consume Inbox Deliveries, Run PendingActions, & Catch Up Unread Messages
            # ------------------------------------------------------------------
            consumed_deliveries, has_deferred_deliveries = (
                await self._consume_turn_start_deliveries(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                )
            )
            standalone_oar_compact = (
                want_compact
                and harness_type == "oar"
                and not consumed_deliveries
                and not was_interrupted
            )
            if not consumed_deliveries and not was_interrupted and not standalone_oar_compact:
                await self._release_clean_idle(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    last_consumed_channel_seq=highest_consumed_seq,
                    last_config_hash=config_hash,
                )
                return TurnOutcome(
                    thread_id=thread_id,
                    turn_id=turn_id,
                    status="noop",
                    reason="no_pending_deliveries",
                    harness_type=harness_type,
                )

            tunnel_ctx = TunnelContext(
                tunnel_id=f"local_{turn_id}",
                namespace=thread.namespace,
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                machine_id=exec_host_machine_id or "",
                turn_id=turn_id,
                fencing_token=fencing_token,
                runtime_config=runtime_config,
                ephemeral_credentials=ephemeral_credentials,
                tool_policies=effective_tool_policies,
            )

            # Emit turn_started milestone before in-lease action execution / LLM steps.
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=self._egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_started",
                payload={
                    "harness_type": harness_type,
                    "config_hash": config_hash,
                    "delivery_count": len(consumed_deliveries),
                },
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
            action_blocks, consumed_msg_ids, causation_message_id = (
                await self._process_action_and_message_deliveries(
                    consumed_deliveries,
                    thread=thread,
                    turn_id=turn_id,
                    tunnel_ctx=tunnel_ctx,
                )
            )
            inbound_blocks.extend(action_blocks)

            if not standalone_oar_compact:
                msg_blocks, new_high_seq = await self._collect_inbound_channel_messages(
                    thread=thread,
                    after_seq=highest_consumed_seq,
                    consumed_msg_ids=consumed_msg_ids,
                )
                inbound_blocks.extend(msg_blocks)
                highest_consumed_seq = max(highest_consumed_seq, new_high_seq)

            # ------------------------------------------------------------------
            # 4. Start Redis Control Listener for In-Flight Cancel / Steer / Interrupt
            # ------------------------------------------------------------------
            if self._redis is not None:
                control_listener_task = asyncio.create_task(
                    self._redis_control_listener(thread_id, control),
                    name=f"kaly-ctrl-{thread_id}",
                )

            authorized_targets, default_target, implicit_default_eligible = (
                await self._compute_addressing_context(thread, inbound_msg_ids=consumed_msg_ids)
            )

            # ------------------------------------------------------------------
            # 5. Execute Selected Harness (OAR vs Built-in Pydantic AI Loop)
            # ------------------------------------------------------------------
            if harness_type == "oar":
                return await self._execute_oar_harness(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    admission=admission,
                    config_hash=config_hash,
                    effective_tool_policies=effective_tool_policies,
                    tunnel_ctx=tunnel_ctx,
                    inbound_blocks=inbound_blocks,
                    standalone_oar_compact=standalone_oar_compact,
                    want_compact=want_compact,
                    latest_checkpoint=latest_checkpoint,
                    rebuilt_context_text=rebuilt_context_text,
                    authorized_targets=authorized_targets,
                    default_target=default_target,
                    implicit_default_eligible=implicit_default_eligible,
                    control=control,
                    drain_event=drain_event,
                    causation_message_id=causation_message_id,
                    highest_consumed_seq=highest_consumed_seq,
                    last_machine_state_digest=(
                        prev_machine_digest if standalone_oar_compact else current_machine_digest
                    ),
                    mounted_machines=(
                        prev_machine_entries
                        if standalone_oar_compact
                        else current_machine_entries
                    ),
                    has_deferred_deliveries=has_deferred_deliveries,
                )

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
                    last_consumed_channel_seq=highest_consumed_seq,
                    snapshot=snapshot,
                )
                await session.commit()

            return await self._run_builtin_loop(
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
                highest_consumed_seq=highest_consumed_seq,
                authorized_targets=authorized_targets,
                default_target=default_target,
                implicit_default_eligible=implicit_default_eligible,
                causation_message_id=causation_message_id,
                control=control,
                drain_event=drain_event,
            )

        except FencingError:
            logger.warning(
                "Fencing lost during turn %s on thread %s (token=%d); aborting locally",
                turn_id,
                thread_id,
                fencing_token,
            )
            return TurnOutcome(
                thread_id=thread_id,
                turn_id=turn_id,
                status="interrupted",
                reason="fencing_lost",
            )
        finally:
            if control_listener_task is not None and not control_listener_task.done():
                control_listener_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await control_listener_task
            self._admission_guard.clear_credentials(thread_id)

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
        pending_deliveries_preview: Sequence[InboxDelivery],
        was_interrupted: bool,
    ) -> AdmissionResult | TurnOutcome:
        has_approved_action = any(
            d.delivery_kind == "execute_approved_action" for d in pending_deliveries_preview
        )
        purpose: AdmissionPurpose = "approved_action" if has_approved_action else "wake"
        attempt = self._admission_failures.get(thread.thread_id, 0) + 1
        admission_outcome = await self._admission_guard.check(
            AdmissionRequest(
                resource_group_id=thread.resource_group_id,
                thread_id=thread.thread_id,
                namespace=thread.namespace,
                profile_id=thread.profile_id,
                last_config_hash=thread.last_config_hash,
                purpose=purpose,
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
        async with self._database.session() as session:
            t_row = await repositories.get_thread(session, thread.thread_id)
            if t_row is not None:
                t_row.last_config_hash = config_hash
            step = await self._egress_gate.emit_execution_step(
                session,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="config_changed",
                payload={"from_hash": prev_hash, "to_hash": config_hash},
                auto_commit=False,
            )
            await session.commit()
        await self._egress_gate.publish(step)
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
        last_consumed_channel_seq: int,
        snapshot: ContinuableSnapshot,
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
            last_consumed_channel_seq=last_consumed_channel_seq,
            snapshot_payload=snapshot.to_dict(),
            last_machine_state_digest=snapshot.last_machine_state_digest,
            now=now,
        )

    async def _prepare_turn_context(
        self,
        *,
        thread: Thread,
        fencing_token: int,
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
        has_pending_deliveries: bool,
        pending_message_ids: Sequence[str],
    ) -> tuple[
        ContinuableSnapshot,
        ThreadCheckpoint | None,
        str | None,
        int,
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
            target_harness_type=harness_type,
            target_oar_runtime=target_oar_runtime,
            exec_host_machine_id=exec_host_machine_id,
        )

        rebuilt_context_text: str | None = None
        highest_consumed_seq = thread.last_consumed_channel_seq
        pre_inbound_notices: list[str] = []

        if need_rebuild:
            # Standalone idle rebuild on OAR must leave the checkpoint invalidated
            # (with harness_session_id=None) so the next active OAR turn runs Channel
            # Replay Projection and seeds `rebuilt_context_text` into a fresh session.
            rebuild_ckpt_state: Literal["complete", "invalidated"] = (
                "invalidated"
                if harness_type == "oar" and not has_pending_deliveries
                else "complete"
            )
            async with self._database.session() as session:
                rebuild_res = await rebuild_context_from_channel(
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
                    oar_runtime=target_oar_runtime if harness_type == "oar" else None,
                    host_machine_id=exec_host_machine_id if harness_type == "oar" else None,
                    exclude_message_ids=pending_message_ids or None,
                )
                await session.commit()
            return (
                rebuild_res.snapshot,
                rebuild_res.checkpoint,
                rebuild_res.replay_prompt_text,
                rebuild_res.last_seq,
                pre_inbound_notices,
                False,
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
            if was_interrupted:
                eff_reason = inferred_reason or "worker_crash"
                repaired_calls = [
                    (eff.tool_call_id, eff.tool_name)
                    for eff in unresolved_effects
                    if eff.status == "started"
                ]
                if unresolved_effects:
                    async with self._database.session() as session:
                        await close_unresolved_tool_effects_interrupted(
                            session,
                            thread_id=thread.thread_id,
                            expected_token=fencing_token,
                            unresolved_effects=unresolved_effects,
                            reason=eff_reason,
                        )
                        await session.commit()
                pre_inbound_notices.append(
                    format_recovery_notice(
                        interrupted_at=inferred_at or datetime.now(UTC).isoformat(),
                        interrupted_reason=eff_reason,
                        unresolved_calls=repaired_calls,
                    )
                )
            return (
                snapshot,
                latest_checkpoint,
                rebuilt_context_text,
                highest_consumed_seq,
                pre_inbound_notices,
                was_interrupted,
            )

        parsed_snap = ContinuableSnapshot.from_dict(latest_checkpoint.snapshot_payload)
        assert parsed_snap is not None
        snapshot = parsed_snap

        if was_interrupted:
            async with self._database.session() as session:
                snapshot, _notices = await repair_interrupted_history(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    snapshot=snapshot,
                    unresolved_effects=unresolved_effects,
                    current_mounts=mounts,
                    interrupted_reason=inferred_reason,
                    interrupted_at=inferred_at,
                )
                await session.commit()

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
            rebuilt_context_text,
            highest_consumed_seq,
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
        highest_consumed_seq: int,
    ) -> CompactionResult:
        compacted = await self._compaction.compact(snapshot.messages, force=True)
        snapshot.messages = compacted.messages
        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                last_consumed_channel_seq=highest_consumed_seq,
                snapshot=snapshot,
            )
            step = await self._egress_gate.emit_execution_step(
                session,
                channel_id=thread.channel_id,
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
                auto_commit=False,
            )
            await session.commit()
        await self._egress_gate.publish(step)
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
        tunnel_ctx: TunnelContext,
        inbound_blocks: Sequence[str],
        standalone_oar_compact: bool,
        want_compact: bool,
        latest_checkpoint: ThreadCheckpoint | None,
        rebuilt_context_text: str | None,
        authorized_targets: Mapping[str, ActorRef],
        default_target: ActorRef,
        implicit_default_eligible: bool,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        causation_message_id: str | None,
        highest_consumed_seq: int,
        last_machine_state_digest: str | None = None,
        mounted_machines: Sequence[Mapping[str, Any]] | None = None,
        has_deferred_deliveries: bool,
    ) -> TurnOutcome:
        if self._oar_driver is None:
            raise RuntimeError(
                "Thread configured for harness='oar' but OarTurnDriver is not wired"
            )
        oar_prompt_text = (
            ""
            if standalone_oar_compact
            else ("\n\n".join(inbound_blocks) if inbound_blocks else "Resume execution.")
        )
        seq_box = [highest_consumed_seq]

        async def _steer_consumer() -> tuple[list[str], int]:
            blocks, new_seq = await self._drain_mid_turn_inbox(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                tunnel_ctx=tunnel_ctx,
                highest_consumed_seq=seq_box[0],
                include_interrupt=False,
            )
            seq_box[0] = max(seq_box[0], new_seq)
            return blocks, seq_box[0]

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
            authorized_targets=authorized_targets,
            default_target=default_target,
            implicit_default_eligible=implicit_default_eligible,
            control_queue=control.oar_queue,
            drain_event=drain_event,
            causation_message_id=causation_message_id,
            last_channel_seq=highest_consumed_seq,
            last_machine_state_digest=last_machine_state_digest,
            mounted_machines=mounted_machines,
            want_compact=want_compact,
            steer_consumer=_steer_consumer,
            renew_admission=_renew_admission,
        )
        return await self._finalize_oar_turn(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            config_hash=config_hash,
            highest_consumed_seq=max(
                highest_consumed_seq, seq_box[0], oar_outcome.last_consumed_channel_seq
            ),
            oar_outcome=oar_outcome,
            has_deferred_deliveries=has_deferred_deliveries,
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
        snapshot: ContinuableSnapshot | None = None,
        highest_consumed_seq: int = 0,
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
            for rem_tc in remaining_tool_calls or ():
                combined_parts.append(
                    make_tool_return_part(
                        tool_call_id=str(rem_tc["id"]),
                        tool_name=str(rem_tc.get("name") or ""),
                        content={"status": "revoked_before_execution"},
                    )
                )
            if combined_parts:
                snapshot.messages.append({"role": "user", "parts": combined_parts})
                async with self._database.session() as session:
                    await self._save_control_plane_checkpoint(
                        session,
                        thread_id=thread.thread_id,
                        fencing_token=fencing_token,
                        state="complete",
                        config_hash=config_hash,
                        last_consumed_channel_seq=highest_consumed_seq,
                        snapshot=snapshot,
                    )
                    await session.commit()
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                thread.channel_id,
                thread.thread_id,
                turn_id,
                reason="revoked",
            )
        return await self._handle_admission_denied(
            thread=thread,
            fencing_token=fencing_token,
            turn_id=turn_id,
            status_code=renew.status_code,
            reason=renew.reason or "revoked",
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
        highest_consumed_seq: int,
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
                highest_consumed_seq=highest_consumed_seq,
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
                highest_consumed_seq=highest_consumed_seq,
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
                highest_consumed_seq=highest_consumed_seq,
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
        highest_consumed_seq: int,
        authorized_targets: Mapping[str, ActorRef],
        default_target: ActorRef | None,
        implicit_default_eligible: bool,
        causation_message_id: str | None,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
    ) -> TurnOutcome:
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
            addressing_mode=thread.addressing_mode,
            channel_id=thread.channel_id,
            authorized_targets=authorized_targets,
        )

        deadline = time.monotonic() + turn_timeout
        steps_executed = 0
        egress_retries = 0
        total_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        committed_message_id: str | None = None
        last_tool_sig: str | None = None
        identical_tool_repeats = 0
        final_failure_reason: str | None = None
        completion_reason: str | None = None

        while True:
            # 1. Step-boundary DB fallback control poll + revocation/compact/abort/steer checks.
            await self._poll_db_controls(thread.thread_id, fencing_token, control)

            revoked_outcome = await self._check_revocation_signal(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                control=control,
                steps_executed=steps_executed,
                usage=total_usage,
            )
            if revoked_outcome is not None:
                return revoked_outcome

            abort_outcome = await self._check_active_abort(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                config_hash=config_hash,
                provider_config=provider_config,
                snapshot=snapshot,
                highest_consumed_seq=highest_consumed_seq,
                control=control,
                drain_event=drain_event,
                steps_executed=steps_executed,
                usage=total_usage,
            )
            if abort_outcome is not None:
                return abort_outcome

            if control.compact_event.is_set():
                control.compact_event.clear()
                await self._run_compact_and_save(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    snapshot=snapshot,
                    highest_consumed_seq=highest_consumed_seq,
                )

            # Mid-turn steer / interrupt inbox drain at safe step boundary.
            steered_blocks, highest_consumed_seq = await self._drain_mid_turn_inbox(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                tunnel_ctx=tunnel_ctx,
                highest_consumed_seq=highest_consumed_seq,
            )
            control.interrupt_event.clear()
            if steered_blocks:
                snapshot.messages.append(make_text_message("user", "\n\n".join(steered_blocks)))
                snapshot.messages = normalize_message_alternation(snapshot.messages)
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

            # 3. Invoke LLM (streaming preferred, with TurnStreamFilter & coalescing).
            steps_executed += 1
            control.stream_abort_event.clear()
            if (
                control.force_cancel_event.is_set()
                or control.cooperative_cancel_event.is_set()
                or (drain_event is not None and drain_event.is_set())
            ):
                control.stream_abort_event.set()

            stream_filter = TurnStreamFilter(
                turn_id=turn_id,
                authorized_targets=authorized_targets,
                addressing_mode=thread.addressing_mode,  # type: ignore[arg-type]
                default_target=default_target,
                implicit_default_eligible=implicit_default_eligible,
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
                    highest_consumed_seq=highest_consumed_seq,
                    control=control,
                    drain_event=drain_event,
                    steps_executed=steps_executed,
                    usage=total_usage,
                )
                if abort_outcome is not None:
                    return abort_outcome
                if control.interrupt_event.is_set():
                    if step_output.emitted_text_delta:
                        await publish_draft_reset(
                            self._redis,
                            channel_id=thread.channel_id,
                            thread_id=thread.thread_id,
                            turn_id=turn_id,
                            reason="interrupted_by_input",
                        )
                    control.interrupt_event.clear()
                    continue

            # Persist complete ModelResponse milestone to kaly_thread_events (Design 02 §2.1).
            await emit_execution_step_committed(
                database=self._database,
                egress_gate=self._egress_gate,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                event_type="model_response",
                payload={
                    "step": steps_executed,
                    "finish_reason": step_output.finish_reason,
                    "tool_call_count": len(step_output.tool_calls),
                    "usage": step_output.usage,
                },
                causation_message_id=causation_message_id,
            )

            self._append_assistant_step_message(snapshot, step_output)

            # 4. Tool Execution Branch
            if step_output.tool_calls:
                if step_output.emitted_text_delta:
                    await publish_draft_reset(
                        self._redis,
                        channel_id=thread.channel_id,
                        thread_id=thread.thread_id,
                        turn_id=turn_id,
                        reason="tool_call_superseded",
                    )

                sig = _tool_batch_signature(step_output.tool_calls)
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
                        tool_calls=step_output.tool_calls,
                        snapshot=snapshot,
                        causation_message_id=causation_message_id,
                    )
                    final_failure_reason = "loop_detected"
                    break

                batch_outcome = await self._execute_tool_batch(
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    config_hash=config_hash,
                    runtime_config=runtime_config,
                    effective_tool_policies=effective_tool_policies,
                    tunnel_ctx=tunnel_ctx,
                    snapshot=snapshot,
                    highest_consumed_seq=highest_consumed_seq,
                    tool_calls=step_output.tool_calls,
                    causation_message_id=causation_message_id,
                    control=control,
                    drain_event=drain_event,
                    steps_executed=steps_executed,
                    usage=total_usage,
                )
                if batch_outcome.revoked_outcome is not None:
                    return batch_outcome.revoked_outcome
                if batch_outcome.degraded_to_force is not None:
                    if batch_outcome.tool_return_parts:
                        snapshot.messages.append(
                            {"role": "user", "parts": batch_outcome.tool_return_parts}
                        )
                    return await self._abort_turn_interrupted(
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        config_hash=config_hash,
                        provider_config=provider_config,
                        snapshot=snapshot,
                        highest_consumed_seq=highest_consumed_seq,
                        reason=batch_outcome.degraded_to_force,
                        is_drain=(batch_outcome.degraded_to_force == "worker_draining"),
                        steps_executed=steps_executed,
                        usage=total_usage,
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
                        last_consumed_channel_seq=highest_consumed_seq,
                        snapshot=snapshot,
                    )
                    await session.commit()

                if (
                    batch_outcome.cancelled_cooperatively
                    or control.cooperative_cancel_event.is_set()
                ):
                    return await self._finish_cooperative_cancel(
                        thread=thread,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        config_hash=config_hash,
                        provider_config=provider_config,
                        snapshot=snapshot,
                        highest_consumed_seq=highest_consumed_seq,
                        reason=control.cancel_reason or "cooperative_cancelled",
                        steps_executed=steps_executed,
                        usage=total_usage,
                    )

                if batch_outcome.yield_turn_triggered:
                    completion_reason = "yield_turn_on_pending"
                    break
                continue

            # 5. Final Text Branch (no tool calls returned)
            fin = await finalize_turn_stream_filter(
                database=self._database,
                egress_gate=self._egress_gate,
                stream_filter=stream_filter,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                default_target=default_target,
                causation_message_id=causation_message_id,
                authorized_target_keys=list(authorized_targets.keys()),
            )
            if fin.action == "committed":
                committed_message_id = fin.committed_message_id
                break
            if fin.action == "suppressed":
                break

            if egress_retries < max_egress_retries:
                egress_retries += 1
                snapshot.messages.append(
                    make_text_message("user", fin.recovery_prompt or "")
                )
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
            highest_consumed_seq=highest_consumed_seq,
            causation_message_id=causation_message_id,
            steps_executed=steps_executed,
            total_usage=total_usage,
            committed_message_id=committed_message_id,
            final_failure_reason=final_failure_reason,
            completion_reason=completion_reason,
        )

    @staticmethod
    def _append_assistant_step_message(
        snapshot: ContinuableSnapshot,
        step_output: _LlmStepOutput,
    ) -> None:
        asst_parts: list[dict[str, Any]] = []
        if step_output.thinking:
            asst_parts.append({"part_kind": "thinking", "content": step_output.thinking})
        if step_output.text:
            asst_parts.append({"part_kind": "text", "content": step_output.text})
        for idx_tc, tc in enumerate(step_output.tool_calls):
            tc_id = str(tc.get("id") or new_id(f"tc{idx_tc}"))
            tc["id"] = tc_id
            tc_name = str(tc.get("name") or "")
            tc_args = _parse_tool_arguments(tc.get("arguments"))
            tc["_parsed_args"] = tc_args
            thought_sig = (
                str(tc["thought_signature"]) if tc.get("thought_signature") else None
            )
            asst_parts.append(
                make_tool_call_part(
                    tool_call_id=tc_id,
                    tool_name=tc_name,
                    args=tc_args,
                    thought_signature=thought_sig,
                )
            )
        if asst_parts:
            snapshot.messages.append({"role": "assistant", "parts": asst_parts})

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
        causation_message_id: str | None,
    ) -> None:
        await emit_execution_step_committed(
            database=self._database,
            egress_gate=self._egress_gate,
            channel_id=thread.channel_id,
            thread_id=thread.thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            event_type="loop_detected",
            payload={
                "step": step_num,
                "repeat_count": repeat_count,
                "tool_names": [str(tc.get("name") or "") for tc in tool_calls],
            },
            causation_message_id=causation_message_id,
        )
        synth_returns = [
            make_tool_return_part(
                tool_call_id=str(tc["id"]),
                tool_name=str(tc.get("name") or ""),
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
        runtime_config: Mapping[str, Any],
        effective_tool_policies: Mapping[str, ToolPolicyDecision],
        tunnel_ctx: TunnelContext,
        snapshot: ContinuableSnapshot,
        highest_consumed_seq: int,
        tool_calls: Sequence[Mapping[str, Any]],
        causation_message_id: str | None,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        steps_executed: int = 0,
        usage: Mapping[str, int] | None = None,
    ) -> _ToolBatchOutcome:
        # Save snapshot containing assistant tool-calls BEFORE dispatching side effects
        # so a crash or force-cancel during tool execution has the exact unpaired tool-call.
        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="interrupted",
                config_hash=config_hash,
                last_consumed_channel_seq=highest_consumed_seq,
                snapshot=snapshot,
            )
            await session.commit()

        self._egress_gate.hold_for_tool(turn_id)
        tool_return_parts: list[dict[str, Any]] = []
        yield_turn_triggered = False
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
                snapshot=snapshot,
                highest_consumed_seq=highest_consumed_seq,
                partial_tool_return_parts=tool_return_parts,
                remaining_tool_calls=tool_calls[idx:],
                steps_executed=steps_executed,
                usage=usage,
            )
            if revoked_outcome is not None:
                return _ToolBatchOutcome(
                    tool_return_parts=tool_return_parts,
                    yield_turn_triggered=yield_turn_triggered,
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
                tool_return_parts.append(
                    make_tool_return_part(
                        tool_call_id=str(tc["id"]),
                        tool_name=str(tc.get("name") or ""),
                        content={"status": "cancelled_before_execution"},
                    )
                )
                cancelled_cooperatively = True
                continue

            tc_id = str(tc["id"])
            tc_name = str(tc.get("name") or "")
            tc_args: dict[str, Any] = dict(tc.get("_parsed_args") or {})
            policy = resolve_effective_tool_policy(effective_tool_policies, tc_name, tc_args)

            if policy == "deny":
                tool_return_parts.append(
                    make_tool_return_part(
                        tool_call_id=tc_id,
                        tool_name=tc_name,
                        content={"error": "policy_denied", "tool_name": tc_name},
                    )
                )
                continue

            if policy == "require_approval":
                yield_turn = should_yield_turn_on_pending(runtime_config, tc_name)
                approval_outcome = await self._pending_action_gate.request_approval(
                    thread_id=thread.thread_id,
                    channel_id=thread.channel_id,
                    expected_token=fencing_token,
                    tool_name=tc_name,
                    validated_args=tc_args,
                    turn_id=turn_id,
                    tool_call_id=tc_id,
                    yield_turn=yield_turn,
                    causation_id=causation_message_id,
                )
                tool_return_parts.append(
                    make_tool_return_part(
                        tool_call_id=tc_id,
                        tool_name=tc_name,
                        content=approval_outcome.payload,
                    )
                )
                if approval_outcome.yield_turn:
                    yield_turn_triggered = True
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
                call_step = await self._egress_gate.emit_execution_step(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="tool_call",
                    payload={
                        "tool_call_id": tc_id,
                        "tool_name": tc_name,
                        "args": tc_args,
                    },
                    causation_message_id=causation_message_id,
                    auto_commit=False,
                )
                await session.commit()
            await self._egress_gate.publish(call_step)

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

            if tc_name == "request_user_approval" and should_yield_turn_on_pending(
                runtime_config, tc_name
            ):
                yield_turn_triggered = True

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
                res_step = await self._egress_gate.emit_execution_step(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="tool_result",
                    payload={
                        "tool_call_id": tc_id,
                        "tool_name": tc_name,
                        "status": exec_status,
                    },
                    causation_message_id=causation_message_id,
                    auto_commit=False,
                )
                await session.commit()
            await self._egress_gate.publish(res_step)

            tool_return_parts.append(
                make_tool_return_part(
                    tool_call_id=tc_id,
                    tool_name=tc_name,
                    content=exec_result,
                )
            )

        return _ToolBatchOutcome(
            tool_return_parts=tool_return_parts,
            yield_turn_triggered=yield_turn_triggered,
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
        highest_consumed_seq: int,
        causation_message_id: str | None,
        steps_executed: int,
        total_usage: dict[str, int],
        committed_message_id: str | None,
        final_failure_reason: str | None,
        completion_reason: str | None,
    ) -> TurnOutcome:
        if final_failure_reason is not None:
            async with self._database.session() as session:
                fail_notes = await self._append_terminal_event(
                    session,
                    channel_id=thread.channel_id,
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
                    thread.channel_id, thread.thread_id, turn_id, reason=final_failure_reason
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
        )

        async with self._database.session() as session:
            await self._save_control_plane_checkpoint(
                session,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                last_consumed_channel_seq=highest_consumed_seq,
                snapshot=snapshot,
            )
            end_notes = await self._append_terminal_event(
                session,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="turn_ended",
                payload={
                    "status": "failed" if final_failure_reason else "completed",
                    "reason": final_failure_reason or completion_reason,
                    "steps": steps_executed,
                    "usage": total_usage,
                    "committed_message_id": committed_message_id,
                },
                causation_message_id=causation_message_id,
            )
            has_more = await self._has_pending_work(session, thread.thread_id)
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="idle",
                last_consumed_channel_seq=highest_consumed_seq,
                last_config_hash=config_hash,
                has_pending_work=has_more,
                next_wake_at=None,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, end_notes)

        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status="failed" if final_failure_reason else "completed",
            reason=final_failure_reason or completion_reason,
            harness_type="pydantic_ai",
            committed_message_id=committed_message_id,
            steps_executed=steps_executed,
            usage=total_usage,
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
        stream_filter: TurnStreamFilter,
        control: _TurnControlState,
        drain_event: asyncio.Event | None,
        timeout_seconds: float,
    ) -> _LlmStepOutput:
        out = _LlmStepOutput(usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        coalescer = DeltaCoalescer(
            egress_gate=self._egress_gate,
            channel_id=thread.channel_id,
            thread_id=thread.thread_id,
            turn_id=turn_id,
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

                        if chunk.kind == "text_delta" and chunk.text:
                            text_parts.append(chunk.text)
                            authorized = stream_filter.feed(chunk.text)
                            if authorized:
                                await coalescer.append(authorized)
                        elif chunk.kind == "thinking_delta" and chunk.text:
                            thinking_parts.append(chunk.text)
                            await publish_thinking_delta(
                                self._redis,
                                thread_id=thread.thread_id,
                                turn_id=turn_id,
                                text=chunk.text,
                            )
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
                elif ctype == "interrupt":
                    control.trigger_interrupt()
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

    async def _consume_turn_start_deliveries(
        self,
        *,
        thread_id: str,
        fencing_token: int,
    ) -> tuple[list[InboxDelivery], bool]:
        """Consume turn-start deliveries honoring ``when_idle`` low-priority deferral."""
        async with self._database.session() as session:
            pending = await list_pending_inbox_deliveries(session, thread_id)
            if not pending:
                return [], False

            immediate_ids = [
                d.delivery_id
                for d in pending
                if d.delivery_kind in ("execute_approved_action", "action_denied")
                or d.when in ("now", "interrupt", "after_turn")
            ]
            deferred_ids = [d.delivery_id for d in pending if d.delivery_id not in immediate_ids]

            if immediate_ids:
                consumed = await repositories.consume_inbox_deliveries(
                    session,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    delivery_ids=immediate_ids,
                )
                await session.commit()
                return consumed, bool(deferred_ids)

            consumed = await repositories.consume_inbox_deliveries(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                delivery_ids=deferred_ids,
            )
            await session.commit()
            return consumed, False

    async def _process_action_and_message_deliveries(
        self,
        deliveries: Sequence[InboxDelivery],
        *,
        thread: Thread,
        turn_id: str,
        tunnel_ctx: TunnelContext,
    ) -> tuple[list[str], list[str], str | None]:
        """Execute approved/denied ``PendingAction`` deliveries and collect message IDs."""
        action_blocks: list[str] = []
        msg_ids: list[str] = []
        causation_message_id: str | None = None
        for dlv in deliveries:
            if dlv.delivery_kind == "execute_approved_action" and dlv.action_id:
                act_res = await execute_approved_action(
                    database=self._database,
                    egress_gate=self._egress_gate,
                    tool_executor=self._tool_executor,
                    tunnel_ctx=tunnel_ctx,
                    action_id=dlv.action_id,
                    channel_id=thread.channel_id,
                    turn_id=turn_id,
                )
                action_blocks.append(act_res.injected_text)
            elif dlv.delivery_kind == "action_denied" and dlv.action_id:
                denied_text = await handle_denied_action(
                    database=self._database,
                    egress_gate=self._egress_gate,
                    tunnel_ctx=tunnel_ctx,
                    action_id=dlv.action_id,
                    channel_id=thread.channel_id,
                    turn_id=turn_id,
                )
                action_blocks.append(denied_text)
            elif dlv.channel_message_id:
                msg_ids.append(dlv.channel_message_id)
                causation_message_id = dlv.channel_message_id
        return action_blocks, msg_ids, causation_message_id

    async def _drain_mid_turn_inbox(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        tunnel_ctx: TunnelContext,
        highest_consumed_seq: int,
        include_interrupt: bool = True,
    ) -> tuple[list[str], int]:
        """Drain mid-turn ``now`` (and optionally ``interrupt``) deliveries & resolved actions."""
        allowed_when: tuple[str, ...] = ("now", "interrupt") if include_interrupt else ("now",)
        async with self._database.session() as session:
            pending = await list_pending_inbox_deliveries(session, thread.thread_id)
            mid_turn_ids = [
                d.delivery_id
                for d in pending
                if d.delivery_kind in ("execute_approved_action", "action_denied")
                or d.when in allowed_when
            ]
            if not mid_turn_ids:
                return [], highest_consumed_seq
            consumed = await repositories.consume_inbox_deliveries(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                delivery_ids=mid_turn_ids,
            )
            await session.commit()

        blocks, msg_ids, _ = await self._process_action_and_message_deliveries(
            consumed,
            thread=thread,
            turn_id=turn_id,
            tunnel_ctx=tunnel_ctx,
        )
        if msg_ids:
            msg_blocks, new_high = await self._collect_inbound_channel_messages(
                thread=thread,
                after_seq=highest_consumed_seq,
                consumed_msg_ids=msg_ids,
            )
            blocks.extend(msg_blocks)
            highest_consumed_seq = max(highest_consumed_seq, new_high)

        return blocks, highest_consumed_seq

    async def _collect_inbound_channel_messages(
        self,
        *,
        thread: Thread,
        after_seq: int,
        consumed_msg_ids: Sequence[str],
    ) -> tuple[list[str], int]:
        """Load delivered messages plus unread visible channel catch-up.

        Excludes withdrawn deliveries, unconsumed pending (deferred ``when_idle`` /
        ``after_turn``) deliveries, and already-consumed out-of-order deliveries so
        deferred messages never leak prematurely or get injected twice. Also holds
        ``highest_seq`` strictly below the earliest pending deferred message seq.
        """
        consumed_id_set = set(consumed_msg_ids)
        async with self._database.session() as session:
            role = await get_thread_channel_role(
                session, channel_id=thread.channel_id, thread_id=thread.thread_id
            )
            delivery_rows = (
                await session.execute(
                    select(
                        col(InboxDelivery.channel_message_id),
                        col(InboxDelivery.status),
                    ).where(
                        col(InboxDelivery.target_thread_id) == thread.thread_id,
                        col(InboxDelivery.status).in_(["withdrawn", "pending", "consumed"]),
                        col(InboxDelivery.channel_message_id).is_not(None),
                    )
                )
            ).all()
            withdrawn_msg_ids: set[str] = set()
            pending_deferred_ids: set[str] = set()
            already_consumed_ids: set[str] = set()
            for raw_msg_id, raw_status in delivery_rows:
                if not isinstance(raw_msg_id, str):
                    continue
                if raw_status == "withdrawn":
                    withdrawn_msg_ids.add(raw_msg_id)
                elif raw_status == "pending" and raw_msg_id not in consumed_id_set:
                    pending_deferred_ids.add(raw_msg_id)
                elif raw_status == "consumed" and raw_msg_id not in consumed_id_set:
                    already_consumed_ids.add(raw_msg_id)

            unread_raw = await repositories.list_channel_messages(
                session, thread.channel_id, after_seq=after_seq, limit=200
            )
            consumed_rows = await load_channel_messages_by_ids(session, consumed_msg_ids)

            fallback_budget_left: int | None = None
            rg = await repositories.get_resource_group(session, thread.resource_group_id)
            if rg is not None:
                pool_rg = (
                    rg
                    if rg.credit_pool_group_id == rg.resource_group_id
                    else await repositories.get_resource_group(session, rg.credit_pool_group_id)
                )
                if (
                    pool_rg is not None
                    and pool_rg.auto_wake_credit_limit is not None
                    and pool_rg.auto_wake_credits is not None
                ):
                    fallback_budget_left = pool_rg.auto_wake_credits

        min_pending_seq: int | None = None
        for msg in unread_raw:
            if msg.message_id in pending_deferred_ids and msg.channel_id == thread.channel_id:
                min_pending_seq = (
                    msg.seq if min_pending_seq is None else min(min_pending_seq, msg.seq)
                )

        by_id: dict[str, ChannelMessage] = {}
        excluded_from_catchup = withdrawn_msg_ids | pending_deferred_ids | already_consumed_ids
        for msg in unread_raw:
            if msg.message_id in excluded_from_catchup:
                continue
            if min_pending_seq is not None and msg.seq >= min_pending_seq:
                continue
            if msg.from_kind == "thread" and msg.from_id == thread.thread_id:
                continue
            if is_message_visible_to_thread(msg, thread_id=thread.thread_id, thread_role=role):
                by_id[msg.message_id] = msg

        for msg in consumed_rows:
            if msg.message_id not in withdrawn_msg_ids:
                by_id[msg.message_id] = msg

        ordered = sorted(by_id.values(), key=lambda m: m.seq)
        highest_seq = after_seq
        for m in unread_raw:
            if m.channel_id != thread.channel_id:
                continue
            if min_pending_seq is not None and m.seq >= min_pending_seq:
                break
            highest_seq = max(highest_seq, m.seq)
        if min_pending_seq is None:
            for m in ordered:
                if m.channel_id == thread.channel_id:
                    highest_seq = max(highest_seq, m.seq)

        return (
            [
                format_inbound_channel_message(m, fallback_budget_left=fallback_budget_left)
                for m in ordered
            ],
            highest_seq,
        )

    async def _compute_addressing_context(
        self,
        thread: Thread,
        *,
        inbound_msg_ids: Sequence[str],
    ) -> tuple[dict[str, ActorRef], ActorRef, bool]:
        async with self._database.session() as session:
            members = await repositories.list_channel_members(session, thread.channel_id)
            active_thread_ids = list(
                (
                    await session.execute(
                        select(col(Thread.thread_id)).where(
                            col(Thread.channel_id) == thread.channel_id,
                            col(Thread.status) != "archived",
                        )
                    )
                )
                .scalars()
                .all()
            )
            ext_channel_ids = list(
                (
                    await session.execute(
                        select(col(ChannelMember.channel_id)).where(
                            col(ChannelMember.actor_kind) == "thread",
                            col(ChannelMember.actor_id) == thread.thread_id,
                            col(ChannelMember.role) == "external_sender",
                        )
                    )
                )
                .scalars()
                .all()
            )
            ext_thread_ids: list[str] = []
            if ext_channel_ids:
                ext_thread_ids = list(
                    (
                        await session.execute(
                            select(col(Thread.thread_id)).where(
                                col(Thread.channel_id).in_(ext_channel_ids),
                                col(Thread.namespace) == thread.namespace,
                                col(Thread.status) != "archived",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            inbound_ext_actors: list[str] = []
            if inbound_msg_ids:
                inbound_ext_actors = list(
                    (
                        await session.execute(
                            select(col(ChannelMessage.from_id)).where(
                                col(ChannelMessage.message_id).in_(list(inbound_msg_ids)),
                                col(ChannelMessage.from_kind) == "external_actor",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )

        default_target = ActorRef(kind="channel", id=thread.channel_id)
        targets: dict[str, ActorRef] = {default_target.compact(): default_target}
        for tid in active_thread_ids:
            if tid != thread.thread_id:
                actor = ActorRef(kind="thread", id=tid)
                targets[actor.compact()] = actor
        for ch_id in ext_channel_ids:
            actor = ActorRef(kind="channel", id=ch_id)
            targets[actor.compact()] = actor
        for tid in ext_thread_ids:
            actor = ActorRef(kind="thread", id=tid)
            targets[actor.compact()] = actor
        for ext_id in inbound_ext_actors:
            actor = ActorRef(kind="external_actor", id=ext_id)
            targets[actor.compact()] = actor

        implicit_eligible = is_implicit_default_eligible(members, active_thread_ids)
        return targets, default_target, implicit_eligible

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

    async def _has_pending_work(self, session: Any, thread_id: str) -> bool:
        """Return ``True`` if any pending delivery or wake-bearing ``ControlSignal`` exists."""
        dlv = (
            await session.execute(
                select(col(InboxDelivery.delivery_id))
                .where(
                    col(InboxDelivery.target_thread_id) == thread_id,
                    col(InboxDelivery.status) == "pending",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if dlv is not None:
            return True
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

    async def _release_clean_idle(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        last_consumed_channel_seq: int,
        last_config_hash: str | None,
    ) -> None:
        async with self._database.session() as session:
            has_more = await self._has_pending_work(session, thread_id)
            await repositories.release_lease(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                status="idle",
                last_consumed_channel_seq=last_consumed_channel_seq,
                last_config_hash=last_config_hash,
                has_pending_work=has_more,
                next_wake_at=None,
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
        now: datetime | None = None,
    ) -> list[PostCommitNotification]:
        dropped = await repositories.drop_pending_deliveries(
            session,
            thread_id=thread.thread_id,
            drop_reason=drop_reason,
            expected_token=fencing_token,
        )
        notifications: list[PostCommitNotification] = []
        for dlv in dropped:
            notifications.extend(
                await self._append_terminal_event(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="input_dropped",
                    payload={
                        "input_id": dlv.input_id,
                        "delivery_id": dlv.delivery_id,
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
        channel_id: str,
        thread_id: str,
        expected_token: int,
        turn_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        causation_message_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[PostCommitNotification, ...]:
        """Persist a fenced terminal ThreadEvent without violating EgressGate terminal state."""
        event = await repositories.append_thread_event(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            event_type=event_type,
            payload_json=payload,
            turn_id=turn_id,
            causation_message_id=causation_message_id,
            now=now,
        )
        serialized = serialize_thread_event(event)
        return (
            PostCommitNotification(
                topic=channel_stream_key(channel_id),
                payload={
                    "type": "execution_step",
                    "channel_id": channel_id,
                    "thread_id": thread_id,
                    "thread_seq": event.seq,
                    "turn_id": turn_id,
                    "causation_message_id": causation_message_id,
                    "event": serialized,
                },
            ),
            PostCommitNotification(
                topic=thread_events_key(thread_id),
                payload={
                    "type": "live_event",
                    "thread_id": thread_id,
                    "seq": event.seq,
                    "turn_id": turn_id,
                    "event": serialized,
                },
            ),
        )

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
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="cancelled",
                    payload={"mode": mode, "reason": effective_reason},
                )
            )
            has_more = (
                False
                if mode == "force"
                else await self._has_pending_work(session, thread.thread_id)
            )
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="interrupted" if mode == "force" else "idle",
                has_pending_work=has_more,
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
        steps_executed: int = 0,
        usage: Mapping[str, int] | None = None,
    ) -> TurnOutcome:
        notifications: list[PostCommitNotification] = []
        async with self._database.session() as session:
            notifications.extend(
                await self._append_terminal_event(
                    session,
                    channel_id=thread.channel_id,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    event_type="admission_denied",
                    payload={"status_code": status_code, "reason": reason},
                )
            )
            notifications.extend(
                await self._drop_pending_with_events(
                    session,
                    thread=thread,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    drop_reason="admission_denied",
                )
            )
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="idle",
                has_pending_work=False,
            )
            await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)
        if self._actor_callbacks is not None:
            with contextlib.suppress(Exception):
                await self._actor_callbacks.emit(
                    event_type="admission_denied",
                    payload={
                        "thread_id": thread.thread_id,
                        "channel_id": thread.channel_id,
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
        highest_consumed_seq: int,
        reason: str,
        steps_executed: int,
        usage: dict[str, int],
    ) -> TurnOutcome:
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                thread.channel_id, thread.thread_id, turn_id, reason=reason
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
                last_consumed_channel_seq=highest_consumed_seq,
                snapshot=snapshot,
            )
            cancel_notes = await self._append_terminal_event(
                session,
                channel_id=thread.channel_id,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="cancelled",
                payload={"mode": "cooperative", "reason": reason},
            )
            has_more = await self._has_pending_work(session, thread.thread_id)
            await repositories.release_lease(
                session,
                thread_id=thread.thread_id,
                expected_token=fencing_token,
                status="idle",
                last_consumed_channel_seq=highest_consumed_seq,
                last_config_hash=config_hash,
                has_pending_work=has_more,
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
        highest_consumed_seq: int,
        reason: str,
        is_drain: bool,
        steps_executed: int,
        usage: dict[str, int],
    ) -> TurnOutcome:
        with contextlib.suppress(ConflictError):
            await self._egress_gate.abort_turn(
                thread.channel_id, thread.thread_id, turn_id, reason=reason
            )
        ts = datetime.now(UTC)
        interrupted_snap = copy.deepcopy(snapshot)
        interrupted_snap.interrupted_reason = reason
        interrupted_snap.interrupted_at = ts.isoformat()

        notifications: list[PostCommitNotification] = []
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                if not is_drain:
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
                    last_consumed_channel_seq=highest_consumed_seq,
                    snapshot=interrupted_snap,
                    now=ts,
                )
                if not is_drain:
                    notifications.extend(
                        await self._drop_pending_with_events(
                            session,
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            drop_reason=reason,
                            now=ts,
                        )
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
                        channel_id=thread.channel_id,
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
                    last_consumed_channel_seq=highest_consumed_seq,
                    last_config_hash=config_hash,
                    has_pending_work=True if is_drain else False,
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
        highest_consumed_seq: int,
        oar_outcome: OarTurnOutcome,
        has_deferred_deliveries: bool,
    ) -> TurnOutcome:
        if oar_outcome.status == "admission_denied":
            return await self._handle_admission_denied(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                status_code=None,
                reason=oar_outcome.reason or "revoked",
            )

        is_interrupted = oar_outcome.status == "interrupted"
        is_drain = is_interrupted and oar_outcome.reason == "worker_draining"
        is_interrupt_replan = is_interrupted and oar_outcome.reason == "interrupted_by_input"
        is_force_cancel = oar_outcome.cancel_mode == "force" or (
            is_interrupted and not is_drain and not is_interrupt_replan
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
        )

        notifications: list[PostCommitNotification] = []
        with contextlib.suppress(FencingError):
            async with self._database.session() as session:
                if oar_outcome.status == "cancelled" or is_force_cancel:
                    await repositories.consume_control_signals(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        kinds=("cancel",),
                    )
                if is_force_cancel:
                    notifications.extend(
                        await self._drop_pending_with_events(
                            session,
                            thread=thread,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            drop_reason=oar_outcome.reason or "force_cancelled",
                        )
                    )
                ev_type = (
                    "worker_draining"
                    if is_drain
                    else "turn_interrupted"
                    if is_interrupt_replan
                    else "cancelled"
                    if oar_outcome.status in ("cancelled", "interrupted")
                    else "turn_ended"
                )
                notifications.extend(
                    await self._append_terminal_event(
                        session,
                        channel_id=thread.channel_id,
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
                has_more = (
                    True
                    if (is_drain or is_interrupt_replan)
                    else (
                        False
                        if is_force_cancel
                        else (
                            has_deferred_deliveries
                            or await self._has_pending_work(session, thread.thread_id)
                        )
                    )
                )
                await repositories.release_lease(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    status=target_status,
                    last_consumed_channel_seq=highest_consumed_seq,
                    last_config_hash=config_hash,
                    has_pending_work=has_more,
                    next_wake_at=None,
                )
                await session.commit()
        await publish_notifications_best_effort(self._redis, notifications)

        return TurnOutcome(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            status=oar_outcome.status,
            reason=oar_outcome.reason,
            harness_type="oar",
            committed_message_id=oar_outcome.committed_message_id,
            usage=dict(oar_outcome.usage),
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
                        "channel_id": thread.channel_id,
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
