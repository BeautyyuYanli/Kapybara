"""Single-Thread persistent Agent Loop execution engine (``ThreadLoopRunner``).

Implements Design 02 (all sections) and Design 03 §1–3 (Scheme-2 streaming):
- Runs solely in ``kaly-worker`` against ``ModelGateway`` / ``StreamingModelGateway``.
- Zero ``Channel`` / ``SourceStreamFilter`` / ``StagedDraft`` / OAR / Redis RPC.
- Decouples Switchboard formal committed replies (``reply`` tool or sole-writable-source
  final text commit -> ``reply_committed`` + durable ``OutboundDelivery``) from
  read-only Thread observation deltas (``event: delta``, ``(turn_id, step, kind, text)``).
- Enforces intra-turn config lock, proactive credential renewal, two-phase
  ``ToolEffect``, interruption repair, lightweight ``reset_context``, standard
  ``TieredCompaction(exclude_tools={"reply"})``, frozen tools + ``<machine_state_update>``
  Prompt deltas, dual-mode ``cooperative | force`` cancel, mid-run ``high`` steer,
  and bounded intra-lease continuations.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from kaly.spi.plumbing import (
    AdmissionGuard,
    AdmissionOutcome,
    compute_backoff_seconds,
    sanitize_history_for_provider_switch,
)
from kaly.spi.protocols import (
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
from kaly.storage.errors import FencingError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    ControlSignal,
    Machine,
    SwitchboardSource,
    Thread,
    ThreadCheckpoint,
    ThreadMachine,
    ToolEffect,
)
from kaly.storage.redis import (
    OUTBOUND_CALLBACK_WAKE_CHANNEL,
    WAKE_CHANNEL,
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
    thread_control_key,
)
from kaly.switchboard import scheduler as sb_scheduler
from kaly.switchboard.service import SwitchboardService

from ._stream import (
    DeltaCoalescer,
    append_thread_event_committed,
    build_thread_live_notification,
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
    ContinuableSnapshot,
    TieredCompaction,
    build_machine_state_entries,
    claim_and_record_mid_run_steer,
    claim_and_record_next_batch,
    compact_json,
    compute_machine_state_digest,
    format_machine_state_update,
    make_text_message,
    make_tool_call_part,
    make_tool_return_part,
    normalize_message_alternation,
    normalize_provider_family,
    repair_interrupted_history,
    reset_context_from_events,
    resolve_provider_family,
)
from .tools import (
    KalyRuntimeToolExecutor,
    ToolContext,
    build_effective_tool_policies,
    build_provider_tools,
    get_active_tool_definitions,
)

logger = logging.getLogger(__name__)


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
    committed_reply_event_id: str | None = None
    steps_executed: int = 0
    runs_executed: int = 1
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class _TurnControlState:
    force_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cooperative_cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    revocation_event: asyncio.Event = field(default_factory=asyncio.Event)
    compact_event: asyncio.Event = field(default_factory=asyncio.Event)
    steer_event: asyncio.Event = field(default_factory=asyncio.Event)
    stream_abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_reason: str | None = None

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
        elif sig.kind == "revocation_check":
            self.revocation_event.set()
        elif sig.kind == "compact":
            self.compact_event.set()


@dataclass
class _LlmStepOutput:
    text: str = ""
    thinking: str = ""
    thought_signature: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str | None = None
    aborted: bool = False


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
    writable_sources: Sequence[SwitchboardSource],
) -> str:
    sections: list[str] = []
    custom = runtime_config.get("system_prompt")
    if isinstance(custom, str) and custom.strip():
        sections.append(custom.strip())

    if len(writable_sources) == 1:
        sid = writable_sources[0].source_id
        sections.append(
            f"Reply routing: Your final response text is committed automatically to "
            f"source '{sid}'. You may also call reply(source_id='{sid}', content=..., "
            "attachments=...) explicitly for mid-run updates or attachments."
        )
    elif len(writable_sources) > 1:
        ids_preview = ", ".join(s.source_id for s in writable_sources[:10])
        sections.append(
            "Reply routing: Multiple writable Switchboard sources are bound "
            f"({ids_preview}). Call reply(source_id='<id>', content=..., attachments=...) "
            "explicitly to send a committed reply; plain final text without reply() is "
            "recorded internally without dispatching externally."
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
    """Translate canonical messages & frozen tool schemas to OpenAI/Anthropic/Gemini wire format."""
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
                    thought_sig = (
                        str(part["thought_signature"])
                        if part.get("thought_signature")
                        else "skip_thought_signature_validator"
                    )
                    g_parts.append({"functionCall": fc_body, "thoughtSignature": thought_sig})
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
            entry: dict[str, Any] = {"role": "assistant", "content": content_val}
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
    """Executes one leased wakeup for a ``Thread`` under ``(thread_id, fencing_token)``."""

    def __init__(
        self,
        *,
        database: Database,
        redis: RedisClient | None,
        switchboard: SwitchboardService,
        admission_guard: AdmissionGuard,
        model_gateway: ModelGateway,
        tool_executor: KalyRuntimeToolExecutor,
        artifact_store: ArtifactStore | None = None,
        telemetry: TelemetrySink | None = None,
        compaction: TieredCompaction | None = None,
        enqueue_callbacks: bool = True,
        max_contiguous_runs_per_lease: int = 10,
        lease_ttl_seconds: int = 30,
        trajectory_inline_max_bytes: int = DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
        default_request_limit: int = 20,
        default_turn_timeout_seconds: float = 300.0,
        default_max_identical_tool_repeats: int = 3,
        cooperative_cancel_grace_seconds: float = 15.0,
        delta_flush_interval_seconds: float = 0.08,
        delta_flush_max_chars: int = 4096,
    ) -> None:
        self._database = database
        self._redis = redis
        self._switchboard = switchboard
        self._admission_guard = admission_guard
        self._model_gateway = model_gateway
        self._tool_executor = tool_executor
        self._artifact_store = (
            artifact_store if artifact_store is not None else tool_executor.artifact_store
        )
        self._telemetry = telemetry
        self._compaction = compaction if compaction is not None else TieredCompaction()
        self._enqueue_callbacks = enqueue_callbacks
        self._max_contiguous_runs_per_lease = max(1, max_contiguous_runs_per_lease)
        self._lease_ttl_seconds = max(5, lease_ttl_seconds)
        self._trajectory_inline_max_bytes = max(1, trajectory_inline_max_bytes)
        self._default_request_limit = max(1, default_request_limit)
        self._default_turn_timeout_seconds = max(0.1, default_turn_timeout_seconds)
        self._default_max_identical_tool_repeats = max(2, default_max_identical_tool_repeats)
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
        """Execute one leased Thread wakeup (including bounded intra-lease continuations)."""
        runs_executed = 0
        total_steps = 0
        total_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        last_turn_id = new_id("trn")
        last_reply_event_id: str | None = None

        try:
            while True:
                outcome, can_continue = await self._run_single_turn_in_lease(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    run_index=runs_executed,
                    drain_event=drain_event,
                )
                if not can_continue:
                    if runs_executed > 0 and outcome.status == "noop":
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            committed_reply_event_id=last_reply_event_id,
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
                            committed_reply_event_id=(
                                outcome.committed_reply_event_id or last_reply_event_id
                            ),
                            steps_executed=total_steps + outcome.steps_executed,
                            runs_executed=runs_executed + 1,
                            usage=total_usage,
                        )
                    return outcome

                runs_executed += 1
                total_steps += outcome.steps_executed
                last_turn_id = outcome.turn_id
                if outcome.committed_reply_event_id is not None:
                    last_reply_event_id = outcome.committed_reply_event_id
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    total_usage[k] += outcome.usage.get(k) or 0

                draining = drain_event is not None and drain_event.is_set()
                async with self._database.session() as session:
                    ts = datetime.now(UTC)
                    has_more = await sb_scheduler.has_pending_items(
                        session, thread_id, include_low=True
                    )
                    if not has_more:
                        await repositories.release_thread_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            target_status="idle",
                            has_pending_work=False,
                            next_wake_at=None,
                            now=ts,
                        )
                        await session.commit()
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            committed_reply_event_id=last_reply_event_id,
                            steps_executed=total_steps,
                            runs_executed=runs_executed,
                            usage=total_usage,
                        )

                    if draining or runs_executed >= self._max_contiguous_runs_per_lease:
                        await repositories.release_thread_lease(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            target_status="idle",
                            has_pending_work=True,
                            next_wake_at=ts,
                            now=ts,
                        )
                        await session.commit()
                        if not draining:
                            await publish_notifications_best_effort(
                                self._redis,
                                [
                                    PostCommitNotification(
                                        topic=WAKE_CHANNEL,
                                        payload={"type": "wake", "thread_id": thread_id},
                                    )
                                ],
                            )
                        return TurnOutcome(
                            thread_id=thread_id,
                            turn_id=last_turn_id,
                            status="completed",
                            reason="worker_draining" if draining else None,
                            committed_reply_event_id=last_reply_event_id,
                            steps_executed=total_steps,
                            runs_executed=runs_executed,
                            usage=total_usage,
                        )

                    await repositories.renew_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        lease_ttl_seconds=self._lease_ttl_seconds,
                        now=ts,
                    )
                    await session.commit()
        except FencingError:
            logger.warning(
                "Fencing lost during turn %s on thread %s (token=%d)",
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
    ) -> tuple[TurnOutcome, bool]:
        turn_id = new_id("trn")
        control = _TurnControlState()
        control_listener_task: asyncio.Task[None] | None = None

        try:
            # 1. Load Thread, mounts, sources, checkpoint, unresolved ToolEffects, control signals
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
                    )
                mount_rows = await repositories.list_thread_mounts(session, thread_id)
                sources = await self._switchboard.list_sources(session, thread_id)
                latest_checkpoint = await repositories.get_latest_checkpoint(session, thread_id)
                unresolved_effects = await repositories.list_started_tool_effects(
                    session, thread_id
                )
                pre_signals = await repositories.consume_pending_control_signals(
                    session, thread_id=thread_id
                )
                has_any_pending = await sb_scheduler.has_pending_items(
                    session, thread_id, include_low=True
                )
                await session.commit()

            pre_reset = False
            pre_compact = False
            for sig in pre_signals:
                if sig.kind == "reset_context":
                    pre_reset = True
                elif sig.kind == "compact":
                    pre_compact = True
                else:
                    control.apply_signal(sig)

            # Handle pre-turn cancel immediately.
            if control.force_cancel_event.is_set() or control.cooperative_cancel_event.is_set():
                mode = "force" if control.force_cancel_event.is_set() else "cooperative"
                await self._finalize_cancelled(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    mode=mode,
                    reason=control.cancel_reason or "cancelled",
                    snapshot=None,
                    config_hash=thread.last_config_hash,
                )
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="cancelled",
                        reason=control.cancel_reason or mode,
                    ),
                    False,
                )

            if not has_any_pending and not pre_reset and not pre_compact:
                async with self._database.session() as session:
                    await repositories.release_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        target_status="idle",
                        has_pending_work=False,
                        next_wake_at=None,
                    )
                    await session.commit()
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="noop",
                        reason="no_pending_work",
                        runs_executed=0,
                    ),
                    False,
                )

            # 2. Wake admission & intra-turn config lock (LD-6)
            attempt = self._admission_failures.get(thread_id, 0) + 1
            admission_outcome = await self._admit_thread(thread, purpose="wake", attempt=attempt)
            if admission_outcome.status == "denied":
                self._admission_failures.pop(thread_id, None)
                await self._handle_admission_denied(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    reason=admission_outcome.reason or "admission_denied",
                )
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="admission_denied",
                        reason=admission_outcome.reason,
                    ),
                    False,
                )
            if admission_outcome.status == "transient_error" or admission_outcome.result is None:
                self._admission_failures[thread_id] = attempt
                backoff = (
                    admission_outcome.backoff_seconds
                    if admission_outcome.backoff_seconds is not None
                    else compute_backoff_seconds(attempt, base_seconds=2.0, max_seconds=120.0)
                )
                ts = datetime.now(UTC)
                async with self._database.session() as session:
                    await repositories.release_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        target_status="idle",
                        has_pending_work=True,
                        next_wake_at=ts + timedelta(seconds=backoff),
                        now=ts,
                    )
                    await session.commit()
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="transient_backoff",
                        reason=admission_outcome.reason or "transient_error",
                    ),
                    False,
                )

            self._admission_failures.pop(thread_id, None)
            admission_result: AdmissionResult = admission_outcome.result
            locked_config: dict[str, Any] = (
                dict(admission_result.runtime_config)
                if isinstance(admission_result.runtime_config, Mapping)
                else dict(thread.inline_runtime_config_json or {})
            )
            locked_config_hash = admission_result.config_hash
            if locked_config_hash and locked_config_hash != thread.last_config_hash:
                async with self._database.session() as session:
                    t_row = await repositories.get_thread(session, thread_id)
                    if t_row is not None:
                        old_hash = t_row.last_config_hash
                        t_row.last_config_hash = locked_config_hash
                        ev, _ = await repositories.append_thread_event(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            event_type="config_changed",
                            turn_id=turn_id,
                            payload_json={
                                "from_hash": old_hash,
                                "to_hash": locked_config_hash,
                            },
                        )
                        await session.commit()
                        await publish_notifications_best_effort(
                            self._redis, [build_thread_live_notification(ev, turn_id=turn_id)]
                        )

            provider_config = _resolve_provider_config(locked_config)
            provider_family = resolve_provider_family(locked_config)
            tool_policies = build_effective_tool_policies(
                locked_config,
                artifact_store_enabled=self._tool_executor.artifact_store_enabled,
            )
            active_tool_defs = get_active_tool_definitions(
                tool_policies,
                extra_definitions=self._tool_executor.custom_schemas,
            )

            # 3. Prepare Checkpoint working memory (reset / repair / sanitize / machine delta)
            snapshot = await self._prepare_snapshot(
                thread=thread,
                fencing_token=fencing_token,
                turn_id=turn_id,
                latest_checkpoint=latest_checkpoint,
                unresolved_effects=unresolved_effects,
                mount_rows=mount_rows,
                provider_family=provider_family,
                config_hash=locked_config_hash,
                force_reset=pre_reset,
                force_compact=pre_compact,
            )

            # If this wakeup was solely for compact / reset_context with no pending inbox items
            if not has_any_pending:
                async with self._database.session() as session:
                    await repositories.release_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        target_status="idle",
                        has_pending_work=False,
                        next_wake_at=None,
                    )
                    await session.commit()
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="completed",
                        steps_executed=0,
                    ),
                    False,
                )

            # 4. Claim Switchboard batch & append input_ingested
            phase = "continuation" if run_index > 0 else "turn_start"
            async with self._database.session() as session:
                ingested = await claim_and_record_next_batch(
                    session,
                    switchboard=self._switchboard,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    turn_id=turn_id,
                    allow_low=True,
                    phase=phase,
                )
                if ingested is not None:
                    sources = await self._switchboard.list_sources(session, thread_id)
                await session.commit()

            if ingested is None:
                async with self._database.session() as session:
                    await repositories.release_thread_lease(
                        session,
                        thread_id=thread_id,
                        expected_token=fencing_token,
                        target_status="idle",
                        has_pending_work=False,
                        next_wake_at=None,
                    )
                    await session.commit()
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="noop",
                        reason="batch_empty",
                        runs_executed=0,
                    ),
                    False,
                )

            await publish_notifications_best_effort(self._redis, ingested.post_commit_events)
            snapshot.messages = normalize_message_alternation(
                [*snapshot.messages, make_text_message("user", ingested.rendered_text)]
            )

            # 5. Start Redis control listener for cancel / steer / compact / revocation
            if self._redis is not None:
                control_listener_task = asyncio.create_task(
                    self._listen_control_channel(thread_id, control),
                    name=f"kaly-ctrl-{thread_id}",
                )

            # 6. Execute bounded multi-step LLM + Tool loop
            writable_sources = [s for s in sources if s.writable]
            system_prompt = _build_system_prompt(
                locked_config, writable_sources=writable_sources
            )
            request_limit = max(
                1, int(locked_config.get("request_limit", self._default_request_limit))
            )
            raw_timeout = locked_config.get(
                "turn_timeout_seconds", self._default_turn_timeout_seconds
            )
            turn_timeout = max(0.1, float(raw_timeout))
            max_repeats = max(
                2,
                int(
                    locked_config.get(
                        "max_identical_tool_repeats",
                        self._default_max_identical_tool_repeats,
                    )
                ),
            )
            deadline = time.monotonic() + turn_timeout
            steps_executed = 0
            turn_usage: dict[str, int] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            }
            last_tool_sig: str | None = None
            repeat_count = 0
            committed_reply_event_id: str | None = None

            while steps_executed < request_limit:
                # Poll DB fallback control signals + Redis events at step boundary
                await self._poll_mid_run_controls(thread_id, control)

                if drain_event is not None and drain_event.is_set():
                    await self._finalize_interrupted(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        reason="worker_draining",
                        snapshot=snapshot,
                        config_hash=locked_config_hash,
                        requeue=True,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="interrupted",
                            reason="worker_draining",
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        ),
                        False,
                    )

                if control.force_cancel_event.is_set():
                    await self._finalize_cancelled(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        mode="force",
                        reason=control.cancel_reason or "force_cancelled",
                        snapshot=snapshot,
                        config_hash=locked_config_hash,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="cancelled",
                            reason=control.cancel_reason or "force_cancelled",
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        ),
                        False,
                    )

                if control.cooperative_cancel_event.is_set():
                    await self._finalize_cancelled(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        mode="cooperative",
                        reason=control.cancel_reason or "cooperative_cancelled",
                        snapshot=snapshot,
                        config_hash=locked_config_hash,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="cancelled",
                            reason=control.cancel_reason or "cooperative_cancelled",
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        ),
                        False,
                    )

                if control.revocation_event.is_set():
                    control.revocation_event.clear()
                    renew_out = await self._admit_thread(thread, purpose="renew")
                    if renew_out.status == "denied":
                        await self._handle_admission_denied(
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            reason=renew_out.reason or "revoked",
                        )
                        return (
                            TurnOutcome(
                                thread_id=thread_id,
                                turn_id=turn_id,
                                status="admission_denied",
                                reason=renew_out.reason or "revoked",
                                steps_executed=steps_executed,
                                usage=turn_usage,
                            ),
                            False,
                        )
                    if renew_out.result is not None:
                        admission_result = renew_out.result

                # Proactive credential renewal before expiry on long turns
                if self._admission_guard.is_renewal_due(admission_result):
                    renew_out = await self._admit_thread(thread, purpose="renew")
                    if renew_out.status == "denied":
                        await self._handle_admission_denied(
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            reason=renew_out.reason or "credential_renewal_denied",
                        )
                        return (
                            TurnOutcome(
                                thread_id=thread_id,
                                turn_id=turn_id,
                                status="admission_denied",
                                reason=renew_out.reason,
                                steps_executed=steps_executed,
                                usage=turn_usage,
                            ),
                            False,
                        )
                    if renew_out.result is not None:
                        admission_result = renew_out.result

                # Mid-run high-priority Switchboard steer (D2)
                if steps_executed > 0 or control.steer_event.is_set():
                    control.steer_event.clear()
                    async with self._database.session() as session:
                        steered = await claim_and_record_mid_run_steer(
                            session,
                            switchboard=self._switchboard,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            turn_id=turn_id,
                        )
                        await session.commit()
                    if steered is not None:
                        await publish_notifications_best_effort(
                            self._redis, steered.post_commit_events
                        )
                        snapshot.messages = normalize_message_alternation(
                            [*snapshot.messages, make_text_message("user", steered.rendered_text)]
                        )

                if time.monotonic() >= deadline:
                    await self._save_and_end_turn(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        snapshot=snapshot,
                        config_hash=locked_config_hash,
                        reason="turn_timeout",
                        steps_executed=steps_executed,
                        usage=turn_usage,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="completed",
                            reason="turn_timeout",
                            committed_reply_event_id=committed_reply_event_id,
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        ),
                        True,
                    )

                steps_executed += 1
                step_output = await self._call_llm_step(
                    thread_id=thread_id,
                    turn_id=turn_id,
                    step=steps_executed,
                    provider_family=provider_family,
                    provider_config=provider_config,
                    system_prompt=system_prompt,
                    messages=snapshot.messages,
                    tool_definitions=active_tool_defs,
                    control=control,
                )
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    turn_usage[k] += step_output.usage.get(k) or 0

                if step_output.aborted:
                    mode = "force" if control.force_cancel_event.is_set() else "cooperative"
                    await self._finalize_cancelled(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        mode=mode,
                        reason=control.cancel_reason or f"{mode}_cancelled",
                        snapshot=snapshot,
                        config_hash=locked_config_hash,
                    )
                    return (
                        TurnOutcome(
                            thread_id=thread_id,
                            turn_id=turn_id,
                            status="cancelled",
                            reason=control.cancel_reason or mode,
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        ),
                        False,
                    )

                # Persist faithful assistant_step trajectory event
                await append_thread_event_committed(
                    database=self._database,
                    redis=self._redis,
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    event_type="assistant_step",
                    turn_id=turn_id,
                    payload=build_assistant_step_payload(
                        turn_id=turn_id,
                        step=steps_executed,
                        provider_family=provider_family,
                        model=str(provider_config.get("model") or "") or None,
                        thinking=step_output.thinking or None,
                        thought_signature=step_output.thought_signature,
                        text=step_output.text or None,
                        tool_calls=step_output.tool_calls,
                        finish_reason=step_output.finish_reason,
                        usage=step_output.usage,
                    ),
                )

                # Append assistant message to working memory
                asst_parts: list[dict[str, Any]] = []
                if step_output.thinking:
                    think_part: dict[str, Any] = {
                        "part_kind": "thinking",
                        "content": step_output.thinking,
                    }
                    if step_output.thought_signature:
                        think_part["thought_signature"] = step_output.thought_signature
                    asst_parts.append(think_part)
                if step_output.text:
                    asst_parts.append({"part_kind": "text", "content": step_output.text})
                for tc in step_output.tool_calls:
                    asst_parts.append(
                        make_tool_call_part(
                            tool_call_id=tc["tool_call_id"],
                            tool_name=tc["tool_name"],
                            args=tc["args"],
                            thought_signature=tc.get("thought_signature"),
                        )
                    )
                if asst_parts:
                    snapshot.messages.append({"role": "assistant", "parts": asst_parts})

                # Branch A: Tool calls present -> execute with two-phase ToolEffect
                if step_output.tool_calls:
                    sig = _tool_batch_signature(step_output.tool_calls)
                    if sig == last_tool_sig:
                        repeat_count += 1
                    else:
                        last_tool_sig = sig
                        repeat_count = 1

                    if repeat_count >= max_repeats:
                        # Close dangling tool-calls cleanly before stopping loop
                        guard_returns = [
                            make_tool_return_part(
                                tool_call_id=tc["tool_call_id"],
                                tool_name=tc["tool_name"],
                                content={
                                    "error": "loop_guard_triggered",
                                    "message": "Identical tool batch repeated too many times",
                                },
                            )
                            for tc in step_output.tool_calls
                        ]
                        snapshot.messages.append({"role": "user", "parts": guard_returns})
                        await self._save_and_end_turn(
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            snapshot=snapshot,
                            config_hash=locked_config_hash,
                            reason="repeated_tool_guard",
                            steps_executed=steps_executed,
                            usage=turn_usage,
                        )
                        return (
                            TurnOutcome(
                                thread_id=thread_id,
                                turn_id=turn_id,
                                status="completed",
                                reason="repeated_tool_guard",
                                committed_reply_event_id=committed_reply_event_id,
                                steps_executed=steps_executed,
                                usage=turn_usage,
                            ),
                            True,
                        )

                    tool_ctx = ToolContext(
                        namespace=thread.namespace,
                        resource_group_id=thread.resource_group_id,
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        turn_id=turn_id,
                        tool_policies=tool_policies,
                        enqueue_callbacks=self._enqueue_callbacks,
                    )
                    returns, tool_cancelled_mode, reply_ev_id, compact_req = (
                        await self._execute_tool_batch(
                            ctx=tool_ctx,
                            step=steps_executed,
                            tool_calls=step_output.tool_calls,
                            control=control,
                        )
                    )
                    if reply_ev_id is not None:
                        committed_reply_event_id = reply_ev_id

                    if tool_cancelled_mode == "force":
                        await self._finalize_cancelled(
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            mode="force",
                            reason=control.cancel_reason or "force_cancelled",
                            snapshot=snapshot,
                            config_hash=locked_config_hash,
                        )
                        return (
                            TurnOutcome(
                                thread_id=thread_id,
                                turn_id=turn_id,
                                status="cancelled",
                                reason=control.cancel_reason or "force_cancelled",
                                steps_executed=steps_executed,
                                usage=turn_usage,
                            ),
                            False,
                        )

                    snapshot.messages.append({"role": "user", "parts": returns})
                    snapshot.messages = normalize_message_alternation(snapshot.messages)

                    if tool_cancelled_mode == "cooperative":
                        await self._finalize_cancelled(
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            turn_id=turn_id,
                            mode="cooperative",
                            reason=control.cancel_reason or "cooperative_cancelled",
                            snapshot=snapshot,
                            config_hash=locked_config_hash,
                        )
                        return (
                            TurnOutcome(
                                thread_id=thread_id,
                                turn_id=turn_id,
                                status="cancelled",
                                reason=control.cancel_reason or "cooperative_cancelled",
                                steps_executed=steps_executed,
                                usage=turn_usage,
                            ),
                            False,
                        )

                    # Apply explicit or automatic TieredCompaction after tool batch
                    should_compact = (
                        compact_req
                        or control.compact_event.is_set()
                        or self._compaction.should_compact(snapshot.messages)
                    )
                    if should_compact:
                        force_flag = compact_req or control.compact_event.is_set()
                        control.compact_event.clear()
                        comp_res = await self._compaction.compact(
                            snapshot.messages, force=force_flag
                        )
                        snapshot.messages = comp_res.messages
                        await append_thread_event_committed(
                            database=self._database,
                            redis=self._redis,
                            thread_id=thread_id,
                            fencing_token=fencing_token,
                            event_type="context_compacted",
                            turn_id=turn_id,
                            payload={
                                "tier1_applied": comp_res.tier1_applied,
                                "tier2_applied": comp_res.tier2_applied,
                                "cleared_tool_results": comp_res.cleared_tool_results,
                                "original_chars": comp_res.original_chars,
                                "final_chars": comp_res.final_chars,
                            },
                        )

                    # Persist intra-turn Checkpoint after completed tool batch
                    await self._save_checkpoint(
                        thread_id=thread_id,
                        fencing_token=fencing_token,
                        snapshot=snapshot,
                        state="complete",
                        config_hash=locked_config_hash,
                    )
                    continue

                # Branch B: Final step (zero tool calls) -> Scheme-2 direct sole-source commit
                final_text = step_output.text.strip()
                if final_text and len(writable_sources) == 1:
                    sole_source = writable_sources[0]
                    async with self._database.session() as session:
                        reply_res = await self._switchboard.commit_reply(
                            session,
                            thread_id=thread_id,
                            expected_token=fencing_token,
                            turn_id=turn_id,
                            source_id=sole_source.source_id,
                            text=final_text,
                            method="direct_text",
                            enqueue_callback=self._enqueue_callbacks,
                        )
                        await session.commit()
                    await publish_notifications_best_effort(self._redis, reply_res.notifications)
                    committed_reply_event_id = reply_res.event.event_id

                await self._save_and_end_turn(
                    thread_id=thread_id,
                    fencing_token=fencing_token,
                    turn_id=turn_id,
                    snapshot=snapshot,
                    config_hash=locked_config_hash,
                    reason="completed",
                    steps_executed=steps_executed,
                    usage=turn_usage,
                )
                return (
                    TurnOutcome(
                        thread_id=thread_id,
                        turn_id=turn_id,
                        status="completed",
                        committed_reply_event_id=committed_reply_event_id,
                        steps_executed=steps_executed,
                        usage=turn_usage,
                    ),
                    True,
                )

            # Request limit reached
            await self._save_and_end_turn(
                thread_id=thread_id,
                fencing_token=fencing_token,
                turn_id=turn_id,
                snapshot=snapshot,
                config_hash=locked_config_hash,
                reason="request_limit_reached",
                steps_executed=steps_executed,
                usage=turn_usage,
            )
            return (
                TurnOutcome(
                    thread_id=thread_id,
                    turn_id=turn_id,
                    status="completed",
                    reason="request_limit_reached",
                    committed_reply_event_id=committed_reply_event_id,
                    steps_executed=steps_executed,
                    usage=turn_usage,
                ),
                True,
            )
        finally:
            if control_listener_task is not None and not control_listener_task.done():
                control_listener_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await control_listener_task

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    async def _admit_thread(
        self,
        thread: Thread,
        *,
        purpose: Literal["wake", "renew"],
        attempt: int = 1,
    ) -> AdmissionOutcome:
        req = AdmissionRequest(
            namespace=thread.namespace,
            resource_group_id=thread.resource_group_id,
            thread_id=thread.thread_id,
            profile_id=thread.profile_id,
            last_config_hash=thread.last_config_hash,
            purpose=purpose,
            inline_runtime_config=thread.inline_runtime_config_json,
        )
        return await self._admission_guard.check(req, attempt=attempt)

    async def _handle_admission_denied(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        reason: str,
    ) -> None:
        async with self._database.session() as session:
            ev, delivery = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                event_type="admission_denied",
                turn_id=turn_id,
                payload_json={"reason": reason},
                enqueue_callback=self._enqueue_callbacks,
            )
            dropped = await sb_scheduler.drop_pending_items(
                session, thread_id=thread_id, reason="admission_denied"
            )
            drop_events = []
            if dropped:
                drop_ev, _ = await repositories.append_thread_event(
                    session,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    event_type="input_dropped",
                    turn_id=turn_id,
                    payload_json={
                        "reason": "admission_denied",
                        "inbox_ids": [item.inbox_id for item in dropped],
                    },
                )
                drop_events.append(drop_ev)
            await repositories.release_thread_lease(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                target_status="idle",
                has_pending_work=False,
                next_wake_at=None,
            )
            await session.commit()

        notes: list[PostCommitNotification] = [
            build_thread_live_notification(ev, turn_id=turn_id),
            *(build_thread_live_notification(de, turn_id=turn_id) for de in drop_events),
        ]
        if delivery is not None:
            notes.append(
                PostCommitNotification(
                    topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                    payload={"type": "wake", "delivery_id": delivery.delivery_id},
                )
            )
        await publish_notifications_best_effort(self._redis, notes)

    async def _prepare_snapshot(
        self,
        *,
        thread: Thread,
        fencing_token: int,
        turn_id: str,
        latest_checkpoint: ThreadCheckpoint | None,
        unresolved_effects: Sequence[ToolEffect],
        mount_rows: Sequence[tuple[ThreadMachine, Machine]],
        provider_family: str | None,
        config_hash: str | None,
        force_reset: bool,
        force_compact: bool,
    ) -> ContinuableSnapshot:
        snapshot: ContinuableSnapshot | None = None
        if not force_reset and latest_checkpoint is not None:
            snapshot = ContinuableSnapshot.from_dict(latest_checkpoint.snapshot_payload)

        if force_reset or (snapshot is None and thread.last_seq > 0):
            async with self._database.session() as session:
                reset_res = await reset_context_from_events(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    config_hash=config_hash,
                    provider_family=provider_family,
                    reason="explicit_reset" if force_reset else "missing_or_corrupt_checkpoint",
                    turn_id=turn_id,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, reset_res.post_commit_events)
            snapshot = reset_res.snapshot
            unresolved_effects = ()
        elif snapshot is None:
            snapshot = ContinuableSnapshot(provider_family=provider_family)

        # Interruption repair if previous checkpoint was interrupted or ToolEffects remain started
        was_interrupted = (
            (latest_checkpoint is not None and latest_checkpoint.state == "interrupted")
            or bool(unresolved_effects)
            or bool(snapshot.interrupted_reason)
        )
        if was_interrupted:
            emitted_repair_events = []
            async with self._database.session() as session:
                snapshot, notices = await repair_interrupted_history(
                    session,
                    thread_id=thread.thread_id,
                    expected_token=fencing_token,
                    snapshot=snapshot,
                    unresolved_effects=unresolved_effects,
                    turn_id=turn_id,
                    emitted_events=emitted_repair_events,
                )
                for notice in notices:
                    ev, _ = await repositories.append_thread_event(
                        session,
                        thread_id=thread.thread_id,
                        expected_token=fencing_token,
                        event_type="context_injected",
                        turn_id=turn_id,
                        payload_json=build_context_injected_payload(
                            turn_id=turn_id, kind="recovery_notice", text=notice
                        ),
                    )
                    emitted_repair_events.append(ev)
                await session.commit()
            await publish_notifications_best_effort(
                self._redis,
                [
                    build_thread_live_notification(ev, turn_id=turn_id)
                    for ev in emitted_repair_events
                ],
            )

        # Cross-provider history sanitization (LD-9)
        if (
            provider_family
            and snapshot.provider_family
            and snapshot.provider_family != provider_family
        ):
            snapshot.messages = sanitize_history_for_provider_switch(
                snapshot.messages,
                previous_provider=snapshot.provider_family,
                next_provider=provider_family,
            )
        snapshot.provider_family = provider_family or snapshot.provider_family

        # <machine_state_update> Prompt delta injection (D8)
        mounts = [m for m, _ in mount_rows]
        machines_by_id = {mc.machine_id: mc for _, mc in mount_rows}
        curr_entries = build_machine_state_entries(mounts, machines_by_id)
        curr_digest = compute_machine_state_digest(curr_entries)
        prev_digest = snapshot.last_machine_state_digest
        if (curr_entries and prev_digest is None) or (
            prev_digest is not None and prev_digest != curr_digest
        ):
            reason = "initial_mounts" if prev_digest is None else "mount_changed"
            update_xml = format_machine_state_update(
                snapshot.mounted_machines, curr_entries, reason=reason
            )
            snapshot.messages = normalize_message_alternation(
                [*snapshot.messages, make_text_message("user", update_xml)]
            )
            snapshot.mounted_machines = curr_entries
            snapshot.last_machine_state_digest = curr_digest
            await append_thread_event_committed(
                database=self._database,
                redis=self._redis,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                event_type="context_injected",
                turn_id=turn_id,
                payload=build_context_injected_payload(
                    turn_id=turn_id,
                    kind="machine_state_update",
                    text=update_xml,
                    details={"digest": curr_digest, "reason": reason},
                ),
            )
        else:
            snapshot.mounted_machines = curr_entries
            snapshot.last_machine_state_digest = curr_digest

        # Pre-turn manual compaction signal
        if force_compact and snapshot.messages:
            comp_res = await self._compaction.compact(snapshot.messages, force=True)
            snapshot.messages = comp_res.messages
            await append_thread_event_committed(
                database=self._database,
                redis=self._redis,
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                event_type="context_compacted",
                turn_id=turn_id,
                payload={
                    "tier1_applied": comp_res.tier1_applied,
                    "tier2_applied": comp_res.tier2_applied,
                    "cleared_tool_results": comp_res.cleared_tool_results,
                    "original_chars": comp_res.original_chars,
                    "final_chars": comp_res.final_chars,
                },
            )
            await self._save_checkpoint(
                thread_id=thread.thread_id,
                fencing_token=fencing_token,
                snapshot=snapshot,
                state="complete",
                config_hash=config_hash,
            )

        return snapshot

    async def _listen_control_channel(
        self, thread_id: str, control: _TurnControlState
    ) -> None:
        assert self._redis is not None
        topic = thread_control_key(thread_id)
        try:
            async for _chan, payload in self._redis.subscribe_json(topic):
                msg_type = str(payload.get("type") or "")
                if msg_type == "cancel":
                    control.trigger_cancel(
                        str(payload.get("mode") or "cooperative"),
                        str(payload.get("reason")) if payload.get("reason") else None,
                    )
                elif msg_type == "steer":
                    control.steer_event.set()
                elif msg_type == "compact":
                    control.compact_event.set()
                elif msg_type == "revocation_check":
                    control.revocation_event.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Control listener for %s exited on transient error", thread_id)

    async def _poll_mid_run_controls(
        self, thread_id: str, control: _TurnControlState
    ) -> None:
        async with self._database.session() as session:
            sigs = await repositories.consume_pending_control_signals(
                session,
                thread_id=thread_id,
                kinds=("cancel", "compact", "revocation_check"),
            )
            await session.commit()
        for sig in sigs:
            control.apply_signal(sig)

    async def _call_llm_step(
        self,
        *,
        thread_id: str,
        turn_id: str,
        step: int,
        provider_family: str | None,
        provider_config: Mapping[str, Any],
        system_prompt: str,
        messages: Sequence[Mapping[str, Any]],
        tool_definitions: Sequence[Mapping[str, Any]],
        control: _TurnControlState,
    ) -> _LlmStepOutput:
        creds = self._admission_guard.get_ephemeral_credentials(thread_id) or {}
        payload = _build_provider_payload(
            provider_family=provider_family,
            provider_config=provider_config,
            system_prompt=system_prompt,
            messages=messages,
            tool_definitions=tool_definitions,
        )

        # Internal streaming preferred (Scheme-2 read-only deltas, fast cancel)
        if isinstance(self._model_gateway, StreamingModelGateway):
            return await self._stream_llm_step(
                thread_id=thread_id,
                turn_id=turn_id,
                step=step,
                provider_config=provider_config,
                payload=payload,
                credentials=creds,
                control=control,
            )

        resp = await self._model_gateway.invoke(
            provider_config=provider_config,
            credentials=creds,
            payload=payload,
        )
        return self._parse_non_streaming_response(resp)

    async def _stream_llm_step(
        self,
        *,
        thread_id: str,
        turn_id: str,
        step: int,
        provider_config: Mapping[str, Any],
        payload: Mapping[str, Any],
        credentials: Mapping[str, Any],
        control: _TurnControlState,
    ) -> _LlmStepOutput:
        assert isinstance(self._model_gateway, StreamingModelGateway)
        text_coalescer = DeltaCoalescer(
            redis=self._redis,
            thread_id=thread_id,
            turn_id=turn_id,
            step=step,
            kind="text",
            flush_interval_seconds=self._delta_flush_interval,
            flush_max_chars=self._delta_flush_max_chars,
        )
        thinking_coalescer = DeltaCoalescer(
            redis=self._redis,
            thread_id=thread_id,
            turn_id=turn_id,
            step=step,
            kind="thinking",
            flush_interval_seconds=self._delta_flush_interval,
            flush_max_chars=self._delta_flush_max_chars,
        )
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thought_sig: str | None = None
        tc_builders: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        finish_reason: str | None = None

        stream_iter = self._model_gateway.stream(
            provider_config=provider_config,
            credentials=credentials,
            payload=payload,
        )
        try:
            async for chunk in stream_iter:
                if control.stream_abort_event.is_set():
                    return _LlmStepOutput(aborted=True)
                self._consume_stream_chunk(
                    chunk,
                    text_parts=text_parts,
                    thinking_parts=thinking_parts,
                    tc_builders=tc_builders,
                    usage=usage,
                )
                if chunk.kind == "text_delta" and chunk.text:
                    await text_coalescer.append(chunk.text)
                elif chunk.kind == "thinking_delta" and chunk.text:
                    await thinking_coalescer.append(chunk.text)
                if chunk.thought_signature and chunk.kind != "tool_call_delta":
                    thought_sig = chunk.thought_signature
                if chunk.finish_reason:
                    finish_reason = chunk.finish_reason
        finally:
            await thinking_coalescer.flush(force=True)
            await text_coalescer.flush(force=True)
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()

        tool_calls: list[dict[str, Any]] = []
        for idx in sorted(tc_builders):
            entry = tc_builders[idx]
            name = str(entry.get("tool_name") or "")
            if not name:
                continue
            raw_args = "".join(entry["args_chunks"])
            tool_calls.append(
                {
                    "tool_call_id": str(entry.get("tool_call_id") or new_id("tc")),
                    "tool_name": name,
                    "args": parse_tool_arguments(raw_args),
                    "thought_signature": entry.get("thought_signature"),
                }
            )

        return _LlmStepOutput(
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            thought_signature=thought_sig,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
            aborted=False,
        )

    def _consume_stream_chunk(
        self,
        chunk: ModelStreamChunk,
        *,
        text_parts: list[str],
        thinking_parts: list[str],
        tc_builders: dict[int, dict[str, Any]],
        usage: dict[str, int],
    ) -> None:
        if chunk.kind == "text_delta" and chunk.text:
            text_parts.append(chunk.text)
        elif chunk.kind == "thinking_delta" and chunk.text:
            thinking_parts.append(chunk.text)
        elif chunk.kind == "tool_call_delta":
            idx = chunk.tool_call_index if chunk.tool_call_index is not None else len(tc_builders)
            slot = tc_builders.setdefault(
                idx,
                {
                    "tool_call_id": None,
                    "tool_name": None,
                    "args_chunks": [],
                    "thought_signature": None,
                },
            )
            if chunk.tool_call_id:
                slot["tool_call_id"] = chunk.tool_call_id
            if chunk.tool_name:
                slot["tool_name"] = chunk.tool_name
            if chunk.arguments_delta:
                slot["args_chunks"].append(chunk.arguments_delta)
            if chunk.thought_signature:
                slot["thought_signature"] = chunk.thought_signature
        elif chunk.kind == "usage" and chunk.usage:
            for k in ("input_tokens", "output_tokens", "total_tokens"):
                if chunk.usage.get(k) is not None:
                    usage[k] = int(chunk.usage[k])

    def _parse_non_streaming_response(self, resp: Mapping[str, Any]) -> _LlmStepOutput:
        text = str(resp.get("content") or resp.get("text") or "")
        thinking = str(resp.get("thinking") or "")
        thought_sig = (
            str(resp["thought_signature"]) if resp.get("thought_signature") else None
        )
        tool_calls: list[dict[str, Any]] = []
        raw_calls = resp.get("tool_calls")
        if isinstance(raw_calls, Sequence) and not isinstance(raw_calls, (str, bytes)):
            for tc in raw_calls:
                if not isinstance(tc, Mapping):
                    continue
                name = str(tc.get("tool_name") or tc.get("name") or "")
                if not name:
                    continue
                tool_calls.append(
                    {
                        "tool_call_id": str(tc.get("tool_call_id") or tc.get("id") or new_id("tc")),
                        "tool_name": name,
                        "args": parse_tool_arguments(tc.get("args") or tc.get("arguments")),
                        "thought_signature": tc.get("thought_signature"),
                    }
                )
        raw_usage = resp.get("usage")
        usage = (
            {
                k: int(raw_usage[k])
                for k in ("input_tokens", "output_tokens", "total_tokens")
                if isinstance(raw_usage, Mapping) and raw_usage.get(k) is not None
            }
            if isinstance(raw_usage, Mapping)
            else {}
        )
        return _LlmStepOutput(
            text=text,
            thinking=thinking,
            thought_signature=thought_sig,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=str(resp["finish_reason"]) if resp.get("finish_reason") else None,
        )

    async def _execute_tool_batch(
        self,
        *,
        ctx: ToolContext,
        step: int,
        tool_calls: Sequence[Mapping[str, Any]],
        control: _TurnControlState,
    ) -> tuple[list[dict[str, Any]], Literal["cooperative", "force"] | None, str | None, bool]:
        """Execute a step's tool calls with two-phase ``ToolEffect`` and binary policy checks."""
        returns: list[dict[str, Any]] = []
        cancelled_mode: Literal["cooperative", "force"] | None = None
        reply_event_id: str | None = None
        compact_requested = False

        for tc in tool_calls:
            call_id = str(tc["tool_call_id"])
            tool_name = str(tc["tool_name"])
            args = dict(tc.get("args") or {})

            # Cooperative cancel closes new tool admission immediately
            if control.force_cancel_event.is_set():
                return returns, "force", reply_event_id, compact_requested
            if control.cooperative_cancel_event.is_set():
                cancelled_mode = "cooperative"
                cancel_out = {"error": "cancelled", "message": "Turn cancelled cooperatively"}
                await append_thread_event_committed(
                    database=self._database,
                    redis=self._redis,
                    thread_id=ctx.thread_id,
                    fencing_token=ctx.fencing_token,
                    event_type="tool_result",
                    turn_id=ctx.turn_id,
                    payload=build_tool_result_payload(
                        turn_id=ctx.turn_id,
                        step=step,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        status="cancelled",
                        result_payload=ToolResultTrajectoryPayload(output=cancel_out),
                    ),
                )
                returns.append(
                    make_tool_return_part(
                        tool_call_id=call_id, tool_name=tool_name, content=cancel_out
                    )
                )
                continue

            # Binary allow | deny tool policy check (LD-2)
            decision = ctx.tool_policies.get(tool_name, "deny")
            if decision != "allow":
                denied_out = {"error": "policy_denied", "tool_name": tool_name}
                await append_thread_event_committed(
                    database=self._database,
                    redis=self._redis,
                    thread_id=ctx.thread_id,
                    fencing_token=ctx.fencing_token,
                    event_type="tool_call",
                    turn_id=ctx.turn_id,
                    payload=build_tool_call_payload(
                        turn_id=ctx.turn_id,
                        step=step,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        args=args,
                        origin="builtin",
                    ),
                )
                await append_thread_event_committed(
                    database=self._database,
                    redis=self._redis,
                    thread_id=ctx.thread_id,
                    fencing_token=ctx.fencing_token,
                    event_type="tool_result",
                    turn_id=ctx.turn_id,
                    payload=build_tool_result_payload(
                        turn_id=ctx.turn_id,
                        step=step,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        status="policy_denied",
                        result_payload=ToolResultTrajectoryPayload(output=denied_out),
                    ),
                )
                returns.append(
                    make_tool_return_part(
                        tool_call_id=call_id, tool_name=tool_name, content=denied_out
                    )
                )
                continue

            # Phase 1: Synchronously persist ToolEffect(started) + tool_call BEFORE executing
            async with self._database.session() as session:
                await repositories.record_tool_effect_started(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    tool_call_id=call_id,
                    tool_name=tool_name,
                )
                call_ev, _ = await repositories.append_thread_event(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    event_type="tool_call",
                    turn_id=ctx.turn_id,
                    payload_json=build_tool_call_payload(
                        turn_id=ctx.turn_id,
                        step=step,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        args=args,
                        origin="builtin",
                    ),
                )
                await session.commit()
            await publish_notifications_best_effort(
                self._redis, [build_thread_live_notification(call_ev, turn_id=ctx.turn_id)]
            )

            # Execute tool with force-cancel race & cooperative grace
            tool_task = asyncio.create_task(
                self._tool_executor.call_tool(ctx, tool_name, args),
                name=f"kaly-tool-{tool_name}-{call_id[:8]}",
            )
            force_waiter = asyncio.create_task(control.force_cancel_event.wait())
            coop_waiter = asyncio.create_task(control.cooperative_cancel_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {tool_task, force_waiter, coop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if force_waiter in done and not tool_task.done():
                    tool_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await tool_task
                    # Leave ToolEffect(status="started") honestly undecided on force cancel
                    return returns, "force", reply_event_id, compact_requested

                if coop_waiter in done and not tool_task.done():
                    cancelled_mode = "cooperative"
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(tool_task),
                            timeout=self._cooperative_cancel_grace_seconds,
                        )
                    except TimeoutError:
                        tool_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await tool_task
                        return returns, "force", reply_event_id, compact_requested

                raw_output = await tool_task
                status: ToolResultStatus = "completed"
                effect_status: Literal["completed", "failed"] = "completed"
            except Exception as exc:
                raw_output = {"error": type(exc).__name__, "message": str(exc)}
                status = "failed"
                effect_status = "failed"
            finally:
                for waiter in (force_waiter, coop_waiter):
                    if not waiter.done():
                        waiter.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await waiter

            if (
                tool_name == "reply"
                and isinstance(raw_output, Mapping)
                and raw_output.get("ok") is True
                and isinstance(raw_output.get("event_id"), str)
            ):
                reply_event_id = raw_output["event_id"]
            if (
                tool_name == "compact_context"
                and isinstance(raw_output, Mapping)
                and raw_output.get("compact_requested") is True
            ):
                compact_requested = True

            bounded = await prepare_tool_result_output(
                raw_output,
                inline_max_bytes=self._trajectory_inline_max_bytes,
                artifact_store=self._artifact_store,
                namespace=ctx.namespace,
                resource_group_id=ctx.resource_group_id,
                tool_call_id=call_id,
                http_client=self._tool_executor.http_client,
            )

            # Phase 2: Complete ToolEffect + persist tool_result atomically
            async with self._database.session() as session:
                await repositories.complete_tool_effect(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    tool_call_id=call_id,
                    status=effect_status,
                    result_summary={
                        "status": status,
                        "truncated": bounded.truncated,
                        "artifact_id": bounded.artifact_id,
                    },
                )
                res_ev, _ = await repositories.append_thread_event(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    event_type="tool_result",
                    turn_id=ctx.turn_id,
                    payload_json=build_tool_result_payload(
                        turn_id=ctx.turn_id,
                        step=step,
                        tool_call_id=call_id,
                        tool_name=tool_name,
                        status=status,
                        result_payload=bounded,
                    ),
                )
                await session.commit()
            await publish_notifications_best_effort(
                self._redis, [build_thread_live_notification(res_ev, turn_id=ctx.turn_id)]
            )

            returns.append(
                make_tool_return_part(
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    content=bounded.output,
                )
            )

        return returns, cancelled_mode, reply_event_id, compact_requested

    async def _save_checkpoint(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        snapshot: ContinuableSnapshot,
        state: Literal["complete", "interrupted"],
        config_hash: str | None,
    ) -> None:
        async with self._database.session() as session:
            thread = await repositories.get_thread(session, thread_id)
            last_seq = thread.last_seq if thread is not None else 0
            await repositories.save_checkpoint(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                state=state,
                config_hash=config_hash,
                last_folded_event_seq=last_seq,
                last_machine_state_digest=snapshot.last_machine_state_digest,
                snapshot_payload=snapshot.to_dict(),
            )
            await session.commit()

    async def _save_and_end_turn(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        snapshot: ContinuableSnapshot,
        config_hash: str | None,
        reason: str,
        steps_executed: int,
        usage: Mapping[str, int],
    ) -> None:
        async with self._database.session() as session:
            ev, delivery = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                event_type="turn_ended",
                turn_id=turn_id,
                payload_json={
                    "turn_id": turn_id,
                    "reason": reason,
                    "steps_executed": steps_executed,
                    "usage": dict(usage),
                },
                enqueue_callback=self._enqueue_callbacks,
            )
            await repositories.save_checkpoint(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                state="complete",
                config_hash=config_hash,
                last_folded_event_seq=ev.seq,
                last_machine_state_digest=snapshot.last_machine_state_digest,
                snapshot_payload=snapshot.to_dict(),
            )
            await session.commit()

        notes: list[PostCommitNotification] = [
            build_thread_live_notification(ev, turn_id=turn_id)
        ]
        if delivery is not None:
            notes.append(
                PostCommitNotification(
                    topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                    payload={"type": "wake", "delivery_id": delivery.delivery_id},
                )
            )
        await publish_notifications_best_effort(self._redis, notes)

    async def _finalize_cancelled(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        mode: Literal["cooperative", "force"],
        reason: str,
        snapshot: ContinuableSnapshot | None,
        config_hash: str | None,
    ) -> None:
        target_status: Literal["idle", "interrupted"] = (
            "interrupted" if mode == "force" else "idle"
        )
        cp_state: Literal["complete", "interrupted"] = (
            "interrupted" if mode == "force" else "complete"
        )
        ts = datetime.now(UTC)
        async with self._database.session() as session:
            ev, delivery = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                event_type="cancelled",
                turn_id=turn_id,
                payload_json={"turn_id": turn_id, "mode": mode, "reason": reason},
                enqueue_callback=self._enqueue_callbacks,
                now=ts,
            )
            if snapshot is not None:
                snap_copy = copy.deepcopy(snapshot)
                if mode == "force":
                    snap_copy.interrupted_reason = reason
                    snap_copy.interrupted_at = ts.isoformat()
                await repositories.save_checkpoint(
                    session,
                    thread_id=thread_id,
                    expected_token=fencing_token,
                    state=cp_state,
                    config_hash=config_hash,
                    last_folded_event_seq=ev.seq,
                    last_machine_state_digest=snap_copy.last_machine_state_digest,
                    snapshot_payload=snap_copy.to_dict(),
                    now=ts,
                )
            await repositories.release_thread_lease(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                target_status=target_status,
                has_pending_work=False,
                next_wake_at=None,
                now=ts,
            )
            await session.commit()

        notes: list[PostCommitNotification] = [
            build_thread_live_notification(ev, turn_id=turn_id)
        ]
        if delivery is not None:
            notes.append(
                PostCommitNotification(
                    topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                    payload={"type": "wake", "delivery_id": delivery.delivery_id},
                )
            )
        await publish_notifications_best_effort(self._redis, notes)

    async def _finalize_interrupted(
        self,
        *,
        thread_id: str,
        fencing_token: int,
        turn_id: str,
        reason: str,
        snapshot: ContinuableSnapshot,
        config_hash: str | None,
        requeue: bool,
    ) -> None:
        ts = datetime.now(UTC)
        snap_copy = copy.deepcopy(snapshot)
        snap_copy.interrupted_reason = reason
        snap_copy.interrupted_at = ts.isoformat()
        async with self._database.session() as session:
            ev, delivery = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                event_type="interrupted",
                turn_id=turn_id,
                payload_json={"turn_id": turn_id, "reason": reason},
                enqueue_callback=self._enqueue_callbacks,
                now=ts,
            )
            await repositories.save_checkpoint(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                state="interrupted",
                config_hash=config_hash,
                last_folded_event_seq=ev.seq,
                last_machine_state_digest=snap_copy.last_machine_state_digest,
                snapshot_payload=snap_copy.to_dict(),
                now=ts,
            )
            await repositories.release_thread_lease(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                target_status="interrupted",
                has_pending_work=requeue,
                next_wake_at=ts if requeue else None,
                now=ts,
            )
            await session.commit()

        notes: list[PostCommitNotification] = [
            build_thread_live_notification(ev, turn_id=turn_id)
        ]
        if delivery is not None:
            notes.append(
                PostCommitNotification(
                    topic=OUTBOUND_CALLBACK_WAKE_CHANNEL,
                    payload={"type": "wake", "delivery_id": delivery.delivery_id},
                )
            )
        if requeue:
            notes.append(
                PostCommitNotification(
                    topic=WAKE_CHANNEL,
                    payload={"type": "wake", "thread_id": thread_id},
                )
            )
        await publish_notifications_best_effort(self._redis, notes)


__all__ = ["ThreadLoopRunner", "TurnOutcome"]
