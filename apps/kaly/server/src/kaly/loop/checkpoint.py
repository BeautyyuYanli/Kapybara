"""Control-plane checkpoints, interruption repair, lightweight context reset, and compaction.

Implements Design 02 §2, §5 and Design 04 §3.1 (LD-9 / D7 / D8):
- ``ContinuableSnapshot``: canonical JSON payload persisted in
  ``kaly_thread_checkpoints.snapshot_payload`` (compatible with
  ``kaly.spi.plumbing.sanitize_history_for_provider_switch``).
- ``repair_interrupted_history`` / ``close_unresolved_tool_effects_interrupted``:
  synthesizes provider-valid ``tool-return`` parts for dangling ``tool-call``s,
  injects ``[system:recovery]``, marks unresolved ``ToolEffect(status="started")``
  rows ``interrupted``, and appends ``tool_result(status="interrupted")`` facts.
- ``reset_context_from_events`` (D7): lightweight conversation-summary context
  reset seeding a clean working-memory ``Checkpoint`` from ``input_ingested``
  and ``reply_committed`` facts in ``kaly_thread_events``.
- ``TieredCompaction``: Tier 1 ``clear_tool_results`` (excluding ``reply``) and
  Tier 2 ``summarize_history``.
- ``build_machine_state_entries`` / ``compute_machine_state_digest`` /
  ``format_machine_state_update``: frozen-tool Prompt delta projector (D8).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.machine.backend import MachineCapabilities
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    Machine,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ToolEffect,
)
from kaly.storage.redis import PostCommitNotification
from kaly.switchboard.models import (
    SwitchboardClaimedBatch,
    SwitchboardClaimPhase,
    format_claimed_batch,
)
from kaly.switchboard.service import SwitchboardService

from ._stream import build_thread_live_notification
from ._trajectory import (
    ToolResultTrajectoryPayload,
    build_context_injected_payload,
    build_tool_result_payload,
)

logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
DEFAULT_TIER1_EXCLUDE_TOOLS: frozenset[str] = frozenset({"reply"})

SummarizerFn = Callable[[Sequence[Mapping[str, Any]]], Awaitable[str]]


# ---------------------------------------------------------------------------
# Provider Family & Canonical Message Helpers
# ---------------------------------------------------------------------------


def normalize_provider_family(provider: str | None) -> str | None:
    """Normalize provider identifiers onto ``openai | anthropic | google`` families."""
    if not provider:
        return None
    cleaned = provider.strip().lower()
    if cleaned in ("openai", "openai_compatible"):
        return "openai"
    if cleaned == "anthropic":
        return "anthropic"
    if cleaned in ("gemini", "google"):
        return "google"
    return cleaned


def resolve_provider_family(runtime_config: Mapping[str, Any] | None) -> str | None:
    """Extract normalized provider family from a locked Turn ``runtime_config``."""
    if not isinstance(runtime_config, Mapping):
        return None
    provider = runtime_config.get("provider")
    if isinstance(provider, Mapping):
        raw = provider.get("type") or provider.get("kind") or provider.get("provider")
        if isinstance(raw, str) and raw.strip():
            return normalize_provider_family(raw)
    elif isinstance(provider, str) and provider.strip():
        return normalize_provider_family(provider)
    raw_top = runtime_config.get("provider_type") or runtime_config.get("provider_family")
    if isinstance(raw_top, str) and raw_top.strip():
        return normalize_provider_family(raw_top)
    return None


def compact_json(value: Any) -> str:
    """Serialize ``value`` to deterministic compact UTF-8 JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def make_text_message(role: Literal["system", "user", "assistant"], text: str) -> dict[str, Any]:
    """Create a canonical message containing a single ``text`` part."""
    return {"role": role, "parts": [{"part_kind": "text", "content": text}]}


def make_tool_call_part(
    *,
    tool_call_id: str,
    tool_name: str,
    args: Mapping[str, Any],
    thought_signature: str | None = None,
) -> dict[str, Any]:
    """Create a canonical ``tool-call`` part."""
    part: dict[str, Any] = {
        "part_kind": "tool-call",
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "args": copy.deepcopy(dict(args)),
    }
    if thought_signature:
        part["thought_signature"] = thought_signature
    return part


def make_tool_return_part(
    *,
    tool_call_id: str,
    tool_name: str,
    content: Any,
) -> dict[str, Any]:
    """Create a canonical ``tool-return`` part."""
    return {
        "part_kind": "tool-return",
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "content": copy.deepcopy(content),
    }


def make_interrupted_tool_return_part(
    *,
    tool_call_id: str,
    tool_name: str,
) -> dict[str, Any]:
    """Create a synthetic ``tool-return`` part for an interrupted tool invocation."""
    return make_tool_return_part(
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        content={
            "status": "interrupted_without_observed_result",
            "tool_name": tool_name,
            "warning": (
                "Side effects may already have occurred; "
                "verify current state before retrying."
            ),
        },
    )


def format_recovery_notice(
    *,
    interrupted_at: str,
    interrupted_reason: str,
    unresolved_calls: Sequence[tuple[str, str]],
) -> str:
    """Build the honest ``[system:recovery]`` notice injected after interruption."""
    lines = [
        "[system:recovery]",
        (
            f"The previous execution was interrupted at {interrupted_at} "
            f"(reason: {interrupted_reason})."
        ),
    ]
    if unresolved_calls:
        lines.append(
            "The following tool calls had been dispatched before interruption "
            "and their outcomes were not recorded:"
        )
        for call_id, tool_name in unresolved_calls:
            lines.append(
                f"- call_id={call_id} tool={tool_name} (side effects may already have occurred)"
            )
    lines.append("Verify current state before retrying any non-idempotent action.")
    return "\n".join(lines)


def normalize_message_alternation(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Merge adjacent same-role messages to guarantee strict provider alternation."""
    normalized: list[dict[str, Any]] = []
    for raw in messages:
        role = str(raw.get("role") or "user")
        raw_parts = raw.get("parts")
        parts: list[dict[str, Any]] = (
            [copy.deepcopy(dict(p)) for p in raw_parts if isinstance(p, Mapping)]
            if isinstance(raw_parts, list)
            else []
        )
        if not parts:
            continue
        if normalized and normalized[-1]["role"] == role:
            prev_parts: list[dict[str, Any]] = normalized[-1]["parts"]
            for part in parts:
                if (
                    prev_parts
                    and prev_parts[-1].get("part_kind") == "text"
                    and part.get("part_kind") == "text"
                ):
                    prev_text = str(prev_parts[-1].get("content") or "")
                    next_text = str(part.get("content") or "")
                    if prev_text and next_text:
                        prev_parts[-1]["content"] = f"{prev_text}\n\n{next_text}"
                    elif next_text:
                        prev_parts[-1]["content"] = next_text
                else:
                    prev_parts.append(part)
        else:
            normalized.append({"role": role, "parts": parts})
    return normalized


# ---------------------------------------------------------------------------
# Control-Plane ContinuableSnapshot
# ---------------------------------------------------------------------------


class _SnapshotPartModel(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    part_kind: Literal["text", "thinking", "tool-call", "tool-return"]
    tool_call_id: str | None = None
    tool_name: str | None = None

    @model_validator(mode="after")
    def _validate_tool_fields(self) -> _SnapshotPartModel:
        if self.part_kind == "tool-call":
            if not self.tool_call_id or not self.tool_name:
                raise ValueError("tool-call part requires string tool_call_id and tool_name")
        elif self.part_kind == "tool-return":
            if not self.tool_call_id:
                raise ValueError("tool-return part requires string tool_call_id")
        return self


class _SnapshotMessageModel(BaseModel):
    model_config = ConfigDict(strict=True)

    role: Literal["system", "user", "assistant"]
    parts: list[_SnapshotPartModel]


class _SnapshotMountModel(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    machine_id: str
    alias: str
    permissions: str | None = None


class _ContinuableSnapshotModel(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    version: int
    provider_family: str | None = None
    messages: list[_SnapshotMessageModel]
    mounted_machines: list[_SnapshotMountModel] = Field(default_factory=list)
    last_machine_state_digest: str | None = None
    interrupted_reason: str | None = None
    interrupted_at: str | None = None

    @model_validator(mode="after")
    def _validate_version(self) -> _ContinuableSnapshotModel:
        if type(self.version) is not int or self.version != SNAPSHOT_VERSION:
            raise ValueError(f"Unsupported snapshot version: {self.version!r}")
        return self


@dataclass
class ContinuableSnapshot:
    """Canonical ``control_plane`` Checkpoint payload persisted in ``kaly_thread_checkpoints``."""

    version: int = SNAPSHOT_VERSION
    provider_family: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    mounted_machines: list[dict[str, Any]] = field(default_factory=list)
    last_machine_state_digest: str | None = None
    interrupted_reason: str | None = None
    interrupted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "provider_family": self.provider_family,
            "messages": copy.deepcopy(self.messages),
            "mounted_machines": [copy.deepcopy(dict(m)) for m in self.mounted_machines],
            "last_machine_state_digest": self.last_machine_state_digest,
            "interrupted_reason": self.interrupted_reason,
            "interrupted_at": self.interrupted_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ContinuableSnapshot | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            parsed = _ContinuableSnapshotModel.model_validate(dict(raw))
        except ValidationError:
            return None

        validated_messages: list[dict[str, Any]] = [
            {
                "role": msg.role,
                "parts": [
                    copy.deepcopy(part.model_dump(exclude_none=True))
                    if part.part_kind not in ("tool-call", "tool-return")
                    else copy.deepcopy(
                        {
                            k: v
                            for k, v in part.model_dump().items()
                            if v is not None or k == "content"
                        }
                    )
                    for part in msg.parts
                ],
            }
            for msg in parsed.messages
        ]
        validated_mounts: list[dict[str, Any]] = [
            copy.deepcopy(mount.model_dump(exclude_none=True)) for mount in parsed.mounted_machines
        ]
        return cls(
            version=SNAPSHOT_VERSION,
            provider_family=normalize_provider_family(parsed.provider_family),
            messages=validated_messages,
            mounted_machines=validated_mounts,
            last_machine_state_digest=parsed.last_machine_state_digest,
            interrupted_reason=parsed.interrupted_reason,
            interrupted_at=parsed.interrupted_at,
        )


# ---------------------------------------------------------------------------
# Interruption Repair & Unresolved ToolEffect Closure
# ---------------------------------------------------------------------------


def is_provider_valid(messages: Sequence[Mapping[str, Any]]) -> bool:
    """Verify every ``tool-call`` has a matching subsequent ``tool-return`` with zero orphans."""
    pending_call_ids: set[str] = set()
    for msg in messages:
        role = str(msg.get("role") or "")
        parts = msg.get("parts")
        if not isinstance(parts, list):
            return False
        if role == "assistant":
            if pending_call_ids:
                return False
            for part in parts:
                if isinstance(part, Mapping) and part.get("part_kind") == "tool-call":
                    cid = part.get("tool_call_id")
                    if not isinstance(cid, str) or not cid:
                        return False
                    pending_call_ids.add(cid)
        elif role == "user":
            returned_ids: set[str] = set()
            for part in parts:
                if isinstance(part, Mapping) and part.get("part_kind") == "tool-return":
                    cid = part.get("tool_call_id")
                    if not isinstance(cid, str) or cid not in pending_call_ids:
                        return False
                    returned_ids.add(cid)
            pending_call_ids -= returned_ids
            if pending_call_ids:
                return False
    return not pending_call_ids


async def close_unresolved_tool_effects_interrupted(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    unresolved_effects: Sequence[ToolEffect],
    reason: str,
    turn_id: str | None = None,
    emitted_events: list[ThreadEvent] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Transition ``started`` ``ToolEffect`` rows to ``interrupted`` and append ``tool_result``."""
    ts = now if now is not None else datetime.now(UTC)
    started_effects = [eff for eff in unresolved_effects if eff.status == "started"]
    if not started_effects:
        return []

    candidate_ids = [eff.tool_call_id for eff in started_effects]
    await repositories.mark_tool_effects_interrupted(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        tool_call_ids=candidate_ids,
        now=ts,
    )

    # Check existing tool_result events dialect-agnostically (PostgreSQL + SQLite).
    existing_payloads = (
        await session.execute(
            select(col(ThreadEvent.payload_json)).where(
                col(ThreadEvent.thread_id) == thread_id,
                col(ThreadEvent.event_type) == "tool_result",
            )
        )
    ).scalars().all()
    existing_result_ids: set[str] = {
        p["tool_call_id"]
        for p in existing_payloads
        if isinstance(p, Mapping) and isinstance(p.get("tool_call_id"), str)
    }

    repaired_ids: list[str] = []
    for eff in started_effects:
        interrupted_output = {
            "status": "interrupted_without_observed_result",
            "reason": reason,
            "repaired_at": ts.isoformat(),
        }
        if eff.tool_call_id not in existing_result_ids:
            ev, _ = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=expected_token,
                event_type="tool_result",
                turn_id=turn_id,
                payload_json=build_tool_result_payload(
                    turn_id=turn_id,
                    tool_call_id=eff.tool_call_id,
                    tool_name=eff.tool_name,
                    status="interrupted",
                    result_payload=ToolResultTrajectoryPayload(output=interrupted_output),
                ),
                now=ts,
            )
            existing_result_ids.add(eff.tool_call_id)
            if emitted_events is not None:
                emitted_events.append(ev)
        repaired_ids.append(eff.tool_call_id)
    return repaired_ids


async def repair_interrupted_history(
    session: AsyncSession | None,
    *,
    thread_id: str,
    expected_token: int,
    snapshot: ContinuableSnapshot,
    unresolved_effects: Sequence[ToolEffect],
    interrupted_reason: str | None = None,
    interrupted_at: str | None = None,
    turn_id: str | None = None,
    emitted_events: list[ThreadEvent] | None = None,
    now: datetime | None = None,
) -> tuple[ContinuableSnapshot, list[str]]:
    """Repair unpaired tool calls, inject ``[system:recovery]``, and close started effects."""
    ts = now if now is not None else datetime.now(UTC)
    effective_reason = interrupted_reason or snapshot.interrupted_reason or "worker_crash"
    effective_at = interrupted_at or snapshot.interrupted_at or ts.isoformat()

    effects_by_call_id: dict[str, ToolEffect] = {
        eff.tool_call_id: eff for eff in unresolved_effects if eff.status == "started"
    }

    repaired_messages: list[dict[str, Any]] = []
    unpaired_in_messages: dict[str, str] = {}
    messages = [copy.deepcopy(m) for m in snapshot.messages]

    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        repaired_messages.append(msg)
        if msg.get("role") == "assistant":
            call_parts = [
                p
                for p in msg.get("parts", [])
                if isinstance(p, Mapping) and p.get("part_kind") == "tool-call"
            ]
            if call_parts:
                call_order = [
                    (str(p["tool_call_id"]), str(p.get("tool_name") or "unknown"))
                    for p in call_parts
                ]
                answered: set[str] = set()
                next_msg = messages[idx + 1] if idx + 1 < len(messages) else None
                if next_msg is not None and next_msg.get("role") == "user":
                    for np in next_msg.get("parts", []):
                        if isinstance(np, Mapping) and np.get("part_kind") == "tool-return":
                            answered.add(str(np.get("tool_call_id") or ""))
                    missing = [(cid, tname) for cid, tname in call_order if cid not in answered]
                    if missing:
                        synth_parts = [
                            make_interrupted_tool_return_part(tool_call_id=cid, tool_name=tname)
                            for cid, tname in missing
                        ]
                        next_msg["parts"] = [*synth_parts, *next_msg.get("parts", [])]
                        for cid, tname in missing:
                            unpaired_in_messages[cid] = tname
                else:
                    synth_parts = [
                        make_interrupted_tool_return_part(tool_call_id=cid, tool_name=tname)
                        for cid, tname in call_order
                    ]
                    repaired_messages.append({"role": "user", "parts": synth_parts})
                    for cid, tname in call_order:
                        unpaired_in_messages[cid] = tname
        idx += 1

    unresolved_summary: list[tuple[str, str]] = list(unpaired_in_messages.items())
    seen_ids = set(unpaired_in_messages.keys())
    for call_id, eff in effects_by_call_id.items():
        if call_id not in seen_ids:
            unresolved_summary.append((call_id, eff.tool_name))
            seen_ids.add(call_id)

    recovery_notice = format_recovery_notice(
        interrupted_at=effective_at,
        interrupted_reason=effective_reason,
        unresolved_calls=unresolved_summary,
    )
    repaired_messages.append(make_text_message("user", recovery_notice))
    repaired_messages = normalize_message_alternation(repaired_messages)

    if session is not None and effects_by_call_id:
        await close_unresolved_tool_effects_interrupted(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            unresolved_effects=list(effects_by_call_id.values()),
            reason=effective_reason,
            turn_id=turn_id,
            emitted_events=emitted_events,
            now=ts,
        )

    repaired_snapshot = ContinuableSnapshot(
        version=SNAPSHOT_VERSION,
        provider_family=snapshot.provider_family,
        messages=repaired_messages,
        mounted_machines=list(snapshot.mounted_machines),
        last_machine_state_digest=snapshot.last_machine_state_digest,
        interrupted_reason=None,
        interrupted_at=None,
    )
    return repaired_snapshot, [recovery_notice]


# ---------------------------------------------------------------------------
# Lightweight Conversation-Summary Context Reset (D7 / LD-9)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextResetResult:
    """Output of ``reset_context_from_events``."""

    checkpoint: ThreadCheckpoint
    snapshot: ContinuableSnapshot
    event: ThreadEvent
    repaired_effect_ids: tuple[str, ...] = ()
    post_commit_events: tuple[PostCommitNotification, ...] = ()


def _project_conversation_event(ev: ThreadEvent) -> dict[str, Any] | None:
    payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
    if ev.event_type == "input_ingested":
        rendered = payload.get("rendered_text")
        if isinstance(rendered, str) and rendered.strip():
            return make_text_message("user", rendered.strip())
        return None
    if ev.event_type == "reply_committed":
        source_id = str(payload.get("source_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not text:
            return None
        prefix = f"[replied to {source_id}]\n" if source_id else ""
        return make_text_message("assistant", f"{prefix}{text}")
    return None


async def reset_context_from_events(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    config_hash: str | None = None,
    provider_family: str | None = None,
    max_recent_messages: int = 20,
    reason: str | None = None,
    turn_id: str | None = None,
    summarizer: SummarizerFn | None = None,
    now: datetime | None = None,
) -> ContextResetResult:
    """Seed a clean baseline ``Checkpoint`` from ``input_ingested`` & ``reply_committed`` facts."""
    thread = await repositories.get_thread(session, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})
    ts = now if now is not None else datetime.now(UTC)

    await repositories.invalidate_checkpoints(
        session, thread_id=thread_id, expected_token=expected_token
    )

    events = await repositories.list_thread_events(
        session,
        thread_id=thread_id,
        after_seq=0,
        limit=1000,
        event_types=("input_ingested", "reply_committed"),
    )
    last_seq = events[-1].seq if events else thread.last_seq

    projected = [m for ev in events if (m := _project_conversation_event(ev)) is not None]
    projected = normalize_message_alternation(projected)

    if max_recent_messages > 0 and len(projected) > max_recent_messages:
        split = len(projected) - max_recent_messages
        older = projected[:split]
        recent = projected[split:]
        summary_text = await _run_summarizer_with_fallback(
            older,
            summarizer=summarizer,
            log_context="Thread context reset",
        )
        projected = normalize_message_alternation(
            [make_text_message("user", f"[system:conversation_summary]\n{summary_text}"), *recent]
        )

    unresolved = await repositories.list_started_tool_effects(session, thread_id)
    repaired_events: list[ThreadEvent] = []
    repaired_ids = await close_unresolved_tool_effects_interrupted(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        unresolved_effects=unresolved,
        reason=reason or "context_reset",
        turn_id=turn_id,
        emitted_events=repaired_events,
        now=ts,
    )

    notice_lines = [
        "[system:context_reset]",
        (
            f"Working memory for Thread '{thread_id}' was reset from conversation history "
            f"up to seq={last_seq}."
        ),
    ]
    if reason:
        notice_lines.append(f"Reason: {reason}.")
    if unresolved:
        notice_lines.append("Unresolved tool calls prior to reset (verify state before retrying):")
        for eff in unresolved:
            notice_lines.append(f"- call_id={eff.tool_call_id} tool={eff.tool_name}")
    notice_text = "\n".join(notice_lines)

    if projected or unresolved or reason:
        projected = normalize_message_alternation(
            [*projected, make_text_message("user", notice_text)]
        )

    context_injected_ev, _ = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="context_injected",
        turn_id=turn_id,
        payload_json=build_context_injected_payload(
            turn_id=turn_id,
            kind="context_reset_notice",
            text=notice_text,
            details={
                "scanned_event_seq": last_seq,
                "scanned_event_count": len(events),
                "repaired_effect_ids": repaired_ids,
            },
        ),
        now=ts,
    )
    final_folded_seq = max(
        last_seq,
        *(ev.seq for ev in repaired_events),
        context_injected_ev.seq,
    )

    snapshot = ContinuableSnapshot(
        version=SNAPSHOT_VERSION,
        provider_family=normalize_provider_family(provider_family),
        messages=projected,
        mounted_machines=[],
        last_machine_state_digest=None,
    )
    checkpoint = await repositories.save_checkpoint(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        state="complete",
        config_hash=config_hash,
        last_folded_event_seq=final_folded_seq,
        last_machine_state_digest=None,
        snapshot_payload=snapshot.to_dict(),
        now=ts,
    )
    reset_ev, _ = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="context_reset",
        turn_id=turn_id,
        payload_json={
            "checkpoint_id": checkpoint.checkpoint_id,
            "last_folded_event_seq": final_folded_seq,
            "scanned_event_count": len(events),
            "repaired_effect_ids": repaired_ids,
            "reason": reason,
        },
        now=ts,
    )
    notes = tuple(
        build_thread_live_notification(ev, turn_id=turn_id)
        for ev in (*repaired_events, context_injected_ev, reset_ev)
    )
    return ContextResetResult(
        checkpoint=checkpoint,
        snapshot=snapshot,
        event=reset_ev,
        repaired_effect_ids=tuple(repaired_ids),
        post_commit_events=notes,
    )


# ---------------------------------------------------------------------------
# Switchboard Batch Claim & input_ingested Recording
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestBatchResult:
    """Output of claiming one Switchboard batch and appending ``input_ingested``."""

    batch: SwitchboardClaimedBatch
    rendered_text: str
    input_event: ThreadEvent
    post_commit_events: tuple[PostCommitNotification, ...] = ()


async def _record_ingested_batch(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    batch: SwitchboardClaimedBatch,
    now: datetime | None = None,
) -> IngestBatchResult:
    rendered_text = format_claimed_batch(batch)
    items_payload = [
        {
            "inbox_id": item.inbox_id,
            "inbox_seq": item.inbox_seq,
            "arrived_at": item.arrived_at.isoformat(),
            "priority": item.priority,
            "external_message_id": item.external_message_id,
            "sender": item.sender_label,
            "text": item.body_text,
            "attachments": list(item.attachments_json),
            "metadata": dict(item.metadata_json),
        }
        for item in batch.items
    ]
    ev, _ = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="input_ingested",
        turn_id=turn_id,
        payload_json={
            "turn_id": turn_id,
            "phase": batch.phase,
            "source_id": batch.source_id,
            "items": items_payload,
            "rendered_text": rendered_text,
        },
        now=now,
    )
    return IngestBatchResult(
        batch=batch,
        rendered_text=rendered_text,
        input_event=ev,
        post_commit_events=(build_thread_live_notification(ev, turn_id=turn_id),),
    )


async def claim_and_record_next_batch(
    session: AsyncSession,
    *,
    switchboard: SwitchboardService,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    allow_low: bool = True,
    phase: SwitchboardClaimPhase = "turn_start",
    now: datetime | None = None,
) -> IngestBatchResult | None:
    """Claim the next Switchboard run batch and append ``input_ingested`` atomically."""
    batch = await switchboard.claim_next_run_batch(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        allow_low=allow_low,
        phase=phase,
        now=now,
    )
    if batch is None:
        return None
    return await _record_ingested_batch(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        turn_id=turn_id,
        batch=batch,
        now=now,
    )


async def claim_and_record_mid_run_steer(
    session: AsyncSession,
    *,
    switchboard: SwitchboardService,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    now: datetime | None = None,
) -> IngestBatchResult | None:
    """Claim a pending ``high`` mid-run steer batch (with FIFO prefix) and record it."""
    batch = await switchboard.claim_mid_run_steer(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        now=now,
    )
    if batch is None:
        return None
    return await _record_ingested_batch(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        turn_id=turn_id,
        batch=batch,
        now=now,
    )


# ---------------------------------------------------------------------------
# Standard TieredCompaction (Tier 1 ClearToolResults + Tier 2 Summarizing)
# ---------------------------------------------------------------------------


def _serialize_part_payload(content: Any) -> str:
    if isinstance(content, str):
        return content
    return compact_json(content)


def estimate_messages_chars(messages: Sequence[Mapping[str, Any]]) -> int:
    """Return deterministic serialized character length of canonical messages."""
    return len(json.dumps(list(messages), separators=(",", ":"), ensure_ascii=False))


def clear_tool_results(
    messages: Sequence[Mapping[str, Any]],
    *,
    max_tool_result_chars: int = 2000,
    keep_recent_messages: int = 6,
    exclude_tools: frozenset[str] = DEFAULT_TIER1_EXCLUDE_TOOLS,
) -> tuple[list[dict[str, Any]], int]:
    """Tier 1 compaction: clear bulky older ``tool-return`` payloads excluding ``reply``."""
    copied = [copy.deepcopy(dict(m)) for m in messages]
    cutoff = max(0, len(copied) - max(0, keep_recent_messages))
    cleared_count = 0

    for idx in range(cutoff):
        msg = copied[idx]
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("part_kind") != "tool-return":
                continue
            tool_name = str(part.get("tool_name") or "")
            if tool_name in exclude_tools:
                continue
            content = part.get("content")
            if isinstance(content, Mapping) and content.get("cleared") is True:
                continue
            serialized = _serialize_part_payload(content)
            if len(serialized) > max_tool_result_chars:
                part["content"] = {
                    "cleared": True,
                    "tool_name": tool_name,
                    "original_chars": len(serialized),
                }
                cleared_count += 1
    return copied, cleared_count


def _extractive_fallback_summary(older_messages: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = [f"Summary of {len(older_messages)} earlier conversation turns:"]
    for msg in older_messages:
        role = str(msg.get("role") or "user")
        snippets: list[str] = []
        for part in msg.get("parts", []):
            if not isinstance(part, Mapping):
                continue
            kind = part.get("part_kind")
            if kind == "text":
                txt = " ".join(str(part.get("content") or "").split())
                if txt:
                    snippets.append(txt[:200] + ("..." if len(txt) > 200 else ""))
            elif kind == "tool-call":
                snippets.append(f"[tool:{part.get('tool_name')}]")
            elif kind == "tool-return":
                snippets.append(f"[result:{part.get('tool_name')}]")
        if snippets:
            lines.append(f"- ({role}) {' '.join(snippets)}")
    return "\n".join(lines)


async def _run_summarizer_with_fallback(
    older: Sequence[Mapping[str, Any]],
    *,
    summarizer: SummarizerFn | None,
    log_context: str,
) -> str:
    if summarizer is not None:
        try:
            candidate = await summarizer(older)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        except Exception:
            logger.warning(
                "%s summarizer failed; using extractive fallback",
                log_context,
                exc_info=True,
            )
    return _extractive_fallback_summary(older)


def _find_safe_split_index(messages: Sequence[Mapping[str, Any]], desired_split: int) -> int:
    split = max(0, min(desired_split, len(messages)))
    while split > 0 and split < len(messages):
        candidate = messages[split]
        has_tool_return = any(
            isinstance(p, Mapping) and p.get("part_kind") == "tool-return"
            for p in candidate.get("parts", [])
        )
        if has_tool_return:
            split -= 1
        else:
            break
    return split


async def summarize_history(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_recent_messages: int = 8,
    summarizer: SummarizerFn | None = None,
) -> list[dict[str, Any]]:
    """Tier 2 compaction: summarize older turns past the verbatim retention window."""
    normalized = normalize_message_alternation(messages)
    if len(normalized) <= keep_recent_messages:
        return normalized
    desired_split = len(normalized) - max(1, keep_recent_messages)
    split = _find_safe_split_index(normalized, desired_split)
    if split <= 0:
        return normalized
    older = normalized[:split]
    recent = normalized[split:]
    summary_text = await _run_summarizer_with_fallback(
        older,
        summarizer=summarizer,
        log_context="Tier 2 LLM",
    )
    summary_msg = make_text_message("user", f"[system:compacted_summary]\n{summary_text}")
    return normalize_message_alternation([summary_msg, *recent])


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of running ``TieredCompaction.compact``."""

    messages: list[dict[str, Any]]
    tier1_applied: bool
    tier2_applied: bool
    cleared_tool_results: int
    original_chars: int
    final_chars: int


class TieredCompaction:
    """Standard two-tier context compaction protecting ``reply`` outputs & KV cache prefixes."""

    def __init__(
        self,
        *,
        tier1_threshold_chars: int = 40_000,
        tier2_threshold_chars: int = 80_000,
        max_tool_result_chars: int = 2_000,
        tier1_keep_recent_messages: int = 6,
        tier2_keep_recent_messages: int = 8,
        exclude_tools: frozenset[str] = DEFAULT_TIER1_EXCLUDE_TOOLS,
        summarizer: SummarizerFn | None = None,
    ) -> None:
        self._tier1_threshold_chars = max(1, tier1_threshold_chars)
        self._tier2_threshold_chars = max(self._tier1_threshold_chars, tier2_threshold_chars)
        self._max_tool_result_chars = max(1, max_tool_result_chars)
        self._tier1_keep_recent = max(0, tier1_keep_recent_messages)
        self._tier2_keep_recent = max(1, tier2_keep_recent_messages)
        self._exclude_tools = exclude_tools
        self._summarizer = summarizer

    def should_compact(self, messages: Sequence[Mapping[str, Any]]) -> bool:
        return estimate_messages_chars(messages) > self._tier1_threshold_chars

    async def compact(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        force: bool = False,
        summarizer: SummarizerFn | None = None,
    ) -> CompactionResult:
        original_chars = estimate_messages_chars(messages)
        current = [copy.deepcopy(dict(m)) for m in messages]
        tier1_applied = False
        tier2_applied = False
        cleared = 0

        if force or original_chars > self._tier1_threshold_chars:
            current, cleared = clear_tool_results(
                current,
                max_tool_result_chars=self._max_tool_result_chars,
                keep_recent_messages=self._tier1_keep_recent,
                exclude_tools=self._exclude_tools,
            )
            tier1_applied = cleared > 0

        after_tier1_chars = estimate_messages_chars(current)
        if force or after_tier1_chars > self._tier2_threshold_chars:
            current = await summarize_history(
                current,
                keep_recent_messages=self._tier2_keep_recent,
                summarizer=summarizer if summarizer is not None else self._summarizer,
            )
            tier2_applied = True

        final_chars = estimate_messages_chars(current)
        return CompactionResult(
            messages=current,
            tier1_applied=tier1_applied,
            tier2_applied=tier2_applied,
            cleared_tool_results=cleared,
            original_chars=original_chars,
            final_chars=final_chars,
        )


# ---------------------------------------------------------------------------
# Machine State Digest & <machine_state_update> Prompt Delta Projector (D8)
# ---------------------------------------------------------------------------


def _compact_capabilities_for_digest(caps: MachineCapabilities) -> dict[str, Any]:
    return {
        "ownership_mode": caps.ownership_mode,
        "sleep_behavior": caps.sleep_behavior,
        "supports_keep_awake": caps.supports_keep_awake,
        "max_keep_awake_seconds": caps.max_keep_awake_seconds,
        "fork_fidelity": caps.fork_fidelity,
        "snapshot_fidelity": caps.snapshot_fidelity,
        "exec_stdin": caps.exec.supports_stdin,
        "files_enabled": caps.files.enabled,
        "files_mode": caps.files.mode,
        "files_supports_list": caps.files.supports_list,
        "processes_enabled": bool(caps.processes.get("enabled", False)),
    }


def build_machine_state_entries(
    mounts: Sequence[ThreadMachine],
    machines_by_id: Mapping[str, Machine],
) -> list[dict[str, Any]]:
    """Build deterministic mounted-machine state entries for digesting and prompt deltas."""
    entries: list[dict[str, Any]] = []
    for mount in mounts:
        machine = machines_by_id.get(mount.machine_id)
        if machine is not None:
            caps_raw = extract_static_machine_capabilities(machine)
            caps = MachineCapabilities.from_dict(caps_raw)
            ownership = machine.ownership_mode
            status = machine.status
        else:
            caps = MachineCapabilities()
            ownership = "managed"
            status = "unknown"
        entries.append(
            {
                "machine_id": mount.machine_id,
                "alias": mount.alias,
                "is_default": mount.is_default,
                "permissions": mount.permissions,
                "ownership_mode": ownership,
                "status": status,
                "capabilities": _compact_capabilities_for_digest(caps),
            }
        )
    entries.sort(key=lambda item: (str(item["alias"]), str(item["machine_id"])))
    return entries


def compute_machine_state_digest(entries: Sequence[Mapping[str, Any]]) -> str:
    """Compute canonical ``sha256:`` digest over mounted Machine states & capabilities."""
    canonical = compact_json(list(entries))
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def format_machine_state_update(
    previous_entries: Sequence[Mapping[str, Any]],
    current_entries: Sequence[Mapping[str, Any]],
    *,
    removed_statuses: Mapping[str, str] | None = None,
    reason: str = "mount_changed",
) -> str:
    """Render concise ``<machine_state_update>`` XML Prompt delta block (Design 04 §3.1)."""
    lines: list[str] = [f'<machine_state_update reason="{reason}">']
    if current_entries:
        lines.append("Current mounted machines:")
        for entry in current_entries:
            alias = str(entry.get("alias") or entry.get("machine_id"))
            tags: list[str] = []
            if entry.get("is_default"):
                tags.append("default")
            tags.append(str(entry.get("permissions") or "rw"))
            tags.append(str(entry.get("ownership_mode") or "managed"))
            caps = entry.get("capabilities")
            caps_map = caps if isinstance(caps, Mapping) else {}
            sleep = caps_map.get("sleep_behavior", "never")
            ka = (
                f"keep_awake(max={caps_map.get('max_keep_awake_seconds', 3600)}s)"
                if caps_map.get("supports_keep_awake")
                else "keep_awake=unsupported"
            )
            fork_f = caps_map.get("fork_fidelity", "none")
            snap_f = caps_map.get("snapshot_fidelity", "none")
            exec_stdin = "true" if caps_map.get("exec_stdin") else "false"
            files_desc = (
                f"{caps_map.get('files_mode') or entry.get('permissions', 'rw')}(transfer)"
                if caps_map.get("files_enabled")
                else "disabled"
            )
            proc_desc = "enabled" if caps_map.get("processes_enabled") else "disabled"
            lines.append(
                f'- alias="{alias}" ({", ".join(tags)}): '
                f"sleep={sleep}, {ka}, fork={fork_f}, snapshot={snap_f}, "
                f"exec(stdin={exec_stdin}), files={files_desc}, processes={proc_desc}"
            )
    else:
        lines.append("Current mounted machines: (none)")

    curr_ids = {str(e.get("machine_id") or "") for e in current_entries}
    removed_lines: list[str] = []
    for prev in previous_entries:
        mid = str(prev.get("machine_id") or "")
        if mid and mid not in curr_ids:
            alias = str(prev.get("alias") or mid)
            st = (removed_statuses or {}).get(mid, "unmounted")
            removed_lines.append(f'- alias="{alias}" ({st})')
    if removed_lines:
        lines.append("Removed since last turn:")
        lines.extend(removed_lines)

    lines.append("</machine_state_update>")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_TIER1_EXCLUDE_TOOLS",
    "SNAPSHOT_VERSION",
    "CompactionResult",
    "ContextResetResult",
    "ContinuableSnapshot",
    "IngestBatchResult",
    "SummarizerFn",
    "TieredCompaction",
    "build_machine_state_entries",
    "claim_and_record_mid_run_steer",
    "claim_and_record_next_batch",
    "clear_tool_results",
    "close_unresolved_tool_effects_interrupted",
    "compact_json",
    "compute_machine_state_digest",
    "estimate_messages_chars",
    "format_machine_state_update",
    "format_recovery_notice",
    "is_provider_valid",
    "make_interrupted_tool_return_part",
    "make_text_message",
    "make_tool_call_part",
    "make_tool_return_part",
    "normalize_message_alternation",
    "normalize_provider_family",
    "repair_interrupted_history",
    "reset_context_from_events",
    "resolve_provider_family",
    "summarize_history",
]
