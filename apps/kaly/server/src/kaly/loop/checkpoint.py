"""Control-plane checkpoints, two-phase ToolEffect, interruption repair, rebuild, and compaction.

Implements Design 02 §2 & §5:
- ``ContinuableSnapshot``: canonical JSONB payload persisted in
  ``kaly_thread_checkpoints.snapshot_payload`` when
  ``locality="control_plane"`` (directly compatible with
  ``kaly.spi.plumbing.sanitize_history_for_provider_switch``).
- Two-phase ``ToolEffect`` persistence (``record_tool_effect_started`` /
  ``record_tool_effect_finished``) guarded by ``fencing_token``.
- ``repair_interrupted_history``: synthesizes provider-valid ``tool-return``
  parts for dangling ``tool-call``s, injects ``[system:recovery]`` notices,
  and transitions repaired ``started`` ``ToolEffect`` rows to ``"interrupted"``.
- ``rebuild_context_from_thread``: deterministic 4-step Thread Transcript
  Projection over ``kaly_thread_events`` (``transcript_input`` /
  ``transcript_output``) supporting cold rebuild, corruption self-healing,
  harness switching, and OAR host-machine loss recovery even after leaving
  Channels or archiving/tombstoning external Channels.
- ``ingest_inbox_deliveries``: shared FIFO inbox consumer and per-Channel
  catch-up / ``transcript_input`` recorder used by both ``ThreadLoopRunner``
  and ``OarTurnDriver``.
- ``TieredCompaction``: Tier 1 ``clear_tool_results`` (excluding ``reply_to``
  and ``deliver_draft``) and Tier 2 ``summarize_history`` (normalizing egress
  tool pairs/draft triples ONLY when compaction triggers to protect Prompt
  Cache prefixes).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.egress.router import PostCommitNotification, build_thread_event_notifications
from kaly.machine.backend import MachineCapabilities, MachineHandle, MachineOwnershipMode
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    ChannelMember,
    ChannelMessage,
    CheckpointLocality,
    CheckpointState,
    HarnessType,
    InboxDelivery,
    Machine,
    Thread,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ToolEffect,
    ToolIdempotencyClass,
)

logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
DEFAULT_TIER1_EXCLUDE_TOOLS: frozenset[str] = frozenset({"reply_to", "deliver_draft"})
_DRAFT_ID_RE = re.compile(r"draft_id[=:\s\"']+([A-Za-z0-9_-]+)")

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


def extract_plain_text(msg: Mapping[str, Any]) -> str:
    """Join all canonical ``text`` parts of a message into a trimmed string."""
    texts = [
        str(p.get("content") or "")
        for p in msg.get("parts", [])
        if isinstance(p, Mapping) and p.get("part_kind") == "text"
    ]
    return "\n".join(t for t in texts if t).strip()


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
    """Build the honest ``[system:recovery]`` notice injected after worker interruption."""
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
    """Create a canonical ``tool-call`` part.

    When ``thought_signature`` is provided (e.g. Gemini 3 ``thoughtSignature``),
    it is preserved on the part for same-provider continuation and automatically
    stripped by ``sanitize_history_for_provider_switch`` on cross-provider switches.
    """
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


def normalize_message_alternation(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Merge adjacent same-role messages to guarantee strict provider alternation.

    Preserves all ``tool-call`` / ``tool-return`` / ``thinking`` / ``text`` parts
    and combines adjacent ``text`` parts cleanly with double newlines when both
    messages contain text.
    """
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
    """Canonical ``control_plane`` Checkpoint payload persisted in PostgreSQL JSONB."""

    version: int = SNAPSHOT_VERSION
    provider_family: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    mounted_machines: list[dict[str, Any]] = field(default_factory=list)
    last_machine_state_digest: str | None = None
    interrupted_reason: str | None = None
    interrupted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to a JSONB-safe dictionary."""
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
        """Validate and deserialize a snapshot payload; returns ``None`` if corrupted."""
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
# Two-Phase ToolEffect Persistence
# ---------------------------------------------------------------------------


async def record_tool_effect_started(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_id: str,
    tool_name: str,
    idempotency_class: ToolIdempotencyClass = "non_idempotent",
    turn_id: str | None = None,
    now: datetime | None = None,
) -> ToolEffect:
    """Flush ``ToolEffect(status="started")`` under ``expected_token`` BEFORE tool execution.

    Flush-only (never commits implicitly): callers MUST commit ``session`` before
    invoking the tool so any Worker crash during execution leaves a durable
    ``started`` record for recovery.
    """
    return await repositories.upsert_tool_effect(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        idempotency_class=idempotency_class,
        status="started",
        turn_id=turn_id,
        result_summary=None,
        now=now,
    )


async def record_tool_effect_finished(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    tool_call_id: str,
    tool_name: str,
    status: Literal["completed", "failed", "interrupted"],
    idempotency_class: ToolIdempotencyClass = "non_idempotent",
    turn_id: str | None = None,
    result_summary: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> ToolEffect:
    """Flush a ``ToolEffect`` transition to ``completed``, ``failed``, or ``interrupted``.

    Flush-only (never commits implicitly): callers own transaction commit/rollback.
    """
    return await repositories.upsert_tool_effect(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        idempotency_class=idempotency_class,
        status=status,
        turn_id=turn_id,
        result_summary=result_summary,
        now=now,
    )


async def close_unresolved_tool_effects_interrupted(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    unresolved_effects: Sequence[ToolEffect],
    reason: str,
    now: datetime | None = None,
) -> list[str]:
    """Transition all ``status="started"`` ``ToolEffect`` rows to ``"interrupted"`` (flush-only).

    Returns the list of transitioned ``tool_call_id`` values. Callers own ``session.commit()``.
    """
    ts = now if now is not None else datetime.now(UTC)
    repaired_ids: list[str] = []
    for eff in unresolved_effects:
        if eff.status != "started":
            continue
        await record_tool_effect_finished(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            tool_call_id=eff.tool_call_id,
            tool_name=eff.tool_name,
            status="interrupted",
            idempotency_class=eff.idempotency_class,  # type: ignore[arg-type]
            turn_id=eff.turn_id,
            result_summary={
                "status": "interrupted_without_observed_result",
                "reason": reason,
                "repaired_at": ts.isoformat(),
            },
            now=ts,
        )
        repaired_ids.append(eff.tool_call_id)
    return repaired_ids


# ---------------------------------------------------------------------------
# Provider Pairing Validation & Interruption / Machine-Change Repair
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
            # A new assistant turn cannot begin while previous tool calls remain unanswered.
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
            # All tool calls from the preceding assistant turn must be answered together.
            if pending_call_ids:
                return False
    return not pending_call_ids


async def repair_interrupted_history(
    session: AsyncSession | None,
    *,
    thread_id: str,
    expected_token: int,
    snapshot: ContinuableSnapshot,
    unresolved_effects: Sequence[ToolEffect],
    current_mounts: Sequence[ThreadMachine] = (),
    interrupted_reason: str | None = None,
    interrupted_at: str | None = None,
    now: datetime | None = None,
) -> tuple[ContinuableSnapshot, list[str]]:
    """Repair unpaired tool calls, inject recovery notice, and mark effects interrupted.

    Preserves ``snapshot.mounted_machines`` and ``snapshot.last_machine_state_digest`` so
    the unified ``<machine_state_update>`` Prompt delta projector computes the complete
    delta (including ``Removed since last turn:``) on the resumed turn without duplicate
    legacy mount notices.

    Returns ``(repaired_snapshot, injected_notices)`` guaranteed to satisfy
    ``is_provider_valid(repaired_snapshot.messages)``.

    Transaction & dry-run contract:
    - When ``session`` is provided, transitions unresolved ``started`` ``ToolEffect``
      rows to ``"interrupted"`` via flush-only writes (callers MUST commit ``session``).
    - When ``session is None``, performs pure in-memory history repair without DB writes
      (useful for unit tests and offline inspection).
    """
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

    # Merge any unresolved ToolEffect(status="started") rows not already in unpaired_in_messages.
    unresolved_summary: list[tuple[str, str]] = list(unpaired_in_messages.items())
    seen_ids = set(unpaired_in_messages.keys())
    for call_id, eff in effects_by_call_id.items():
        if call_id not in seen_ids:
            unresolved_summary.append((call_id, eff.tool_name))
            seen_ids.add(call_id)

    del current_mounts
    injected_notices: list[str] = []
    recovery_notice = format_recovery_notice(
        interrupted_at=effective_at,
        interrupted_reason=effective_reason,
        unresolved_calls=unresolved_summary,
    )
    injected_notices.append(recovery_notice)

    for notice in injected_notices:
        repaired_messages.append(make_text_message("user", notice))

    repaired_messages = normalize_message_alternation(repaired_messages)

    if session is not None and effects_by_call_id:
        await close_unresolved_tool_effects_interrupted(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            unresolved_effects=list(effects_by_call_id.values()),
            reason=effective_reason,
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
    return repaired_snapshot, injected_notices


# ---------------------------------------------------------------------------
# Thread Transcript Projection & 4-Step rebuild_context_from_thread
# ---------------------------------------------------------------------------

TRANSCRIPT_EVENT_TYPES: tuple[str, str] = ("transcript_input", "transcript_output")


def format_inbound_message_block(
    *,
    from_kind: str,
    from_id: str,
    channel_id: str,
    channel_seq: int,
    text: str,
    message_id: str | None = None,
    to_members: Sequence[str] = (),
    reply_to: str | None = None,
    attachments: Sequence[Mapping[str, Any]] = (),
    budget_remaining: int | None = None,
) -> str:
    """Single shared formatter for live inbound messages and ``transcript_input`` replay."""
    header_parts = [
        f"from: {from_kind}:{from_id}",
        f"channel: {channel_id}",
        f"seq: {channel_seq}",
    ]
    if message_id:
        header_parts.append(f"message_id: {message_id}")
    if reply_to:
        header_parts.append(f"reply_to: {reply_to}")
    if to_members:
        header_parts.append(f"to: {', '.join(to_members)}")
    lines = [f"[{' | '.join(header_parts)}]"]
    if isinstance(budget_remaining, int) and budget_remaining <= 2:
        lines.append(f"[budget: {budget_remaining} auto-wakes left]")
    if text:
        lines.append(text)
    if attachments:
        lines.append(f"[attachments: {compact_json(list(attachments))}]")
    return "\n".join(lines)


def project_transcript_event(ev: ThreadEvent) -> dict[str, Any] | None:
    """Project one ``transcript_input`` or ``transcript_output`` event to a canonical message."""
    payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
    raw_atts = payload.get("attachments")
    attachments: list[dict[str, Any]] = (
        [dict(a) for a in raw_atts if isinstance(a, Mapping)]
        if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
        else []
    )
    if ev.event_type == "transcript_input":
        raw_from = payload.get("from")
        from_map: Mapping[str, Any] = raw_from if isinstance(raw_from, Mapping) else {}
        from_kind = str(from_map.get("kind") or "unknown")
        from_id = str(from_map.get("id") or "unknown")
        channel_id = str(payload.get("channel_id") or "")
        channel_seq = int(payload.get("channel_seq") or 0)
        raw_mid = payload.get("channel_message_id")
        message_id = raw_mid if isinstance(raw_mid, str) and raw_mid else None
        raw_reply_to = payload.get("reply_to")
        reply_to = raw_reply_to if isinstance(raw_reply_to, str) and raw_reply_to else None
        raw_to = payload.get("to")
        to_members = (
            [item for item in raw_to if isinstance(item, str) and item]
            if isinstance(raw_to, Sequence) and not isinstance(raw_to, (str, bytes))
            else []
        )
        text = str(payload.get("text") or "")
        return make_text_message(
            "user",
            format_inbound_message_block(
                from_kind=from_kind,
                from_id=from_id,
                channel_id=channel_id,
                channel_seq=channel_seq,
                text=text,
                message_id=message_id,
                to_members=to_members,
                reply_to=reply_to,
                attachments=attachments,
            ),
        )
    if ev.event_type == "transcript_output":
        channel_id = str(payload.get("channel_id") or "")
        text = str(payload.get("text") or "")
        body = f"@to: channel:{channel_id}\n{text}"
        if attachments:
            body = f"{body}\n[attachments: {compact_json(attachments)}]"
        return make_text_message("assistant", body)
    return None


async def load_transcript_events(
    session: AsyncSession,
    thread_id: str,
    *,
    after_seq: int = 0,
    batch_size: int = 500,
) -> list[ThreadEvent]:
    """Paginate all ``transcript_input`` / ``transcript_output`` events after ``after_seq``."""
    all_events: list[ThreadEvent] = []
    cursor = after_seq
    while True:
        batch = await repositories.list_thread_events(
            session,
            thread_id,
            after_seq=cursor,
            limit=batch_size,
            event_types=TRANSCRIPT_EVENT_TYPES,
        )
        if not batch:
            break
        all_events.extend(batch)
        cursor = batch[-1].seq
        if len(batch) < batch_size:
            break
    return all_events


def render_replay_prompt_text(messages: Sequence[Mapping[str, Any]]) -> str:
    """Render canonical messages into plain-text blocks for OAR session seeding."""
    blocks: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        joined = extract_plain_text(msg)
        if joined:
            blocks.append(f"[{role}]\n{joined}")
    return "\n\n".join(blocks)


@dataclass(frozen=True)
class ThreadRebuildResult:
    """Output of the 4-step ``rebuild_context_from_thread`` pipeline."""

    checkpoint: ThreadCheckpoint
    snapshot: ContinuableSnapshot
    event: ThreadEvent
    replay_prompt_text: str
    last_transcript_event_seq: int
    transcript_event_count: int
    repaired_effect_ids: tuple[str, ...] = ()


async def rebuild_context_from_thread(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    config_hash: str | None = None,
    provider_family: str | None = None,
    locality: CheckpointLocality = "control_plane",
    harness_type: HarnessType = "pydantic_ai",
    checkpoint_state: CheckpointState = "complete",
    max_verbatim_messages: int = 80,
    event_type: Literal["context_rebuilt", "harness_switched", "harness_session_rebuilt"] = (
        "context_rebuilt"
    ),
    reason: str | None = None,
    oar_runtime: str | None = None,
    harness_session_id: str | None = None,
    host_machine_id: str | None = None,
    session_dir: str | None = None,
    summarizer: SummarizerFn | None = None,
    now: datetime | None = None,
) -> ThreadRebuildResult:
    """Execute the 4-step ``Thread Transcript Projection`` pipeline over ``kaly_thread_events``.

    Operates strictly inside the caller's ``AsyncSession`` transaction (flush-only);
    callers commit PostgreSQL after this returns. Because ``transcript_input`` and
    ``transcript_output`` carry self-contained ``text``, ``attachments``, ``to``,
    and ``reply_to``, a Thread remains 100% rebuildable even after leaving a Channel
    or after an external Channel is archived or tombstoned.
    """
    thread = await repositories.get_thread(session, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})

    ts = now if now is not None else datetime.now(UTC)

    # Step 1: Query all transcript_input / transcript_output events for thread_id.
    transcript_events = await load_transcript_events(session, thread_id)
    last_seq = transcript_events[-1].seq if transcript_events else 0

    # Step 2: Project transcript events (+ Tier 2 summary if over window).
    projected: list[dict[str, Any]] = []
    for ev in transcript_events:
        msg = project_transcript_event(ev)
        if msg is not None:
            projected.append(msg)

    if max_verbatim_messages > 0 and len(projected) > max_verbatim_messages:
        older = projected[:-max_verbatim_messages]
        recent = projected[-max_verbatim_messages:]
        summary_text = await _run_summarizer_with_fallback(
            older,
            summarizer=summarizer,
            log_context="Thread transcript rebuild",
        )
        projected = [
            make_text_message("user", f"[system:compacted_summary]\n{summary_text}"),
            *recent,
        ]

    # Step 3: Append [system:context_rebuilt] + merge/transition unresolved ToolEffects.
    unresolved = await repositories.list_tool_effects(session, thread_id, status="started")
    notice_lines = [
        "[system:context_rebuilt]",
        (
            f"Context was rebuilt from Thread '{thread_id}' transcript history up to "
            f"event seq={last_seq}. Earlier raw intermediate tool outputs from completed "
            "turns were omitted."
        ),
    ]
    if reason:
        notice_lines.append(f"Rebuild reason: {reason}.")
    if unresolved:
        notice_lines.append(
            "Unresolved tool calls had been dispatched before interruption without results:"
        )
        for eff in unresolved:
            notice_lines.append(
                f"- call_id={eff.tool_call_id} tool={eff.tool_name} "
                "(side effects may already have occurred; verify state before retrying)"
            )
    repaired_ids = await close_unresolved_tool_effects_interrupted(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        unresolved_effects=unresolved,
        reason=reason or event_type,
        now=ts,
    )

    projected.append(make_text_message("user", "\n".join(notice_lines)))
    projected = normalize_message_alternation(projected)

    snapshot = ContinuableSnapshot(
        version=SNAPSHOT_VERSION,
        provider_family=normalize_provider_family(provider_family),
        messages=projected,
        mounted_machines=[],
        last_machine_state_digest=None,
        interrupted_reason=None,
        interrupted_at=None,
    )

    # Step 4: Fenced atomic save of Checkpoint(last_transcript_event_seq) + ThreadEvent.
    checkpoint = await repositories.save_checkpoint(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        locality=locality,
        harness_type=harness_type,
        state=checkpoint_state,
        config_hash=config_hash,
        last_transcript_event_seq=last_seq,
        snapshot_payload=snapshot.to_dict() if locality == "control_plane" else None,
        oar_runtime=oar_runtime if locality == "machine_local" else None,
        harness_session_id=harness_session_id if locality == "machine_local" else None,
        host_machine_id=host_machine_id if locality == "machine_local" else None,
        session_dir=session_dir if locality == "machine_local" else None,
        now=ts,
    )
    event = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type=event_type,
        payload_json={
            "last_transcript_event_seq": last_seq,
            "transcript_event_count": len(transcript_events),
            "harness_type": harness_type,
            "locality": locality,
            "checkpoint_id": checkpoint.checkpoint_id,
            "reason": reason,
            "repaired_effect_ids": repaired_ids,
        },
        now=ts,
    )
    return ThreadRebuildResult(
        checkpoint=checkpoint,
        snapshot=snapshot,
        event=event,
        replay_prompt_text=render_replay_prompt_text(projected),
        last_transcript_event_seq=last_seq,
        transcript_event_count=len(transcript_events),
        repaired_effect_ids=tuple(repaired_ids),
    )


# ---------------------------------------------------------------------------
# Shared Multi-Channel Inbox Consumption & Transcript Recording
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestDeliveriesResult:
    """Transactional output of ``ingest_inbox_deliveries`` shared by Runner and OAR."""

    consumed_deliveries: tuple[InboxDelivery, ...] = ()
    ingested_messages: tuple[ChannelMessage, ...] = ()
    inbound_blocks: tuple[str, ...] = ()
    transcript_events: tuple[ThreadEvent, ...] = ()
    post_commit_events: tuple[PostCommitNotification, ...] = ()
    touched_channel_ids: tuple[str, ...] = ()
    causation_message_id: str | None = None
    turn_min_hop_count: int = 0
    trigger_messages_by_channel: dict[str, ChannelMessage] = field(default_factory=dict)
    last_transcript_event_seq: int = 0


async def ingest_inbox_deliveries(
    session: AsyncSession,
    *,
    thread: Thread,
    expected_token: int,
    turn_id: str,
    batch_size: int = 200,
    now: datetime | None = None,
) -> IngestDeliveriesResult:
    """Consume pending FIFO deliveries, catch up touched Channels, and record ``transcript_input``.

    Operates flush-only inside ``session``:
    - Consumes all pending ``InboxDelivery`` rows in a single FIFO pass
      (``created_at ASC``).
    - Touches ONLY Channels present in the consumed deliveries so unrelated joined
      Channels never inject extraneous chatter.
    - For each touched Channel, loads ``kaly_channel_members(ch, "thread", tid)``;
      if the membership was detached, skips catch-up and watermark advance cleanly.
    - Runs one bounded query on ``kaly_inbox_deliveries JOIN kaly_channel_messages``
      with ``seq > last_consumed_seq`` (excluding this call's consumed delivery IDs)
      to skip ``withdrawn`` and previously ``consumed`` messages.
    - Paginates unread ``kaly_channel_messages`` (skipping self-authored and skipped
      messages), merges this call's consumed messages, appends ``transcript_input``
      events, computes ``turn_min_hop_count = max(m.hop_count) + 1``, and advances
      ``kaly_channel_members.last_consumed_seq`` via
      ``repositories.advance_member_watermark``.
    """
    pending = await list_pending_inbox_deliveries(session, thread.thread_id)
    if not pending:
        return IngestDeliveriesResult()

    target_ids = [d.delivery_id for d in pending]
    consumed = await repositories.consume_inbox_deliveries(
        session,
        thread_id=thread.thread_id,
        expected_token=expected_token,
        delivery_ids=target_ids,
        now=now,
    )
    if not consumed:
        return IngestDeliveriesResult()

    consumed_delivery_ids = {d.delivery_id for d in consumed}
    consumed_msg_ids = [d.channel_message_id for d in consumed]

    loaded_consumed = await load_channel_messages_by_ids(session, consumed_msg_ids)
    msg_by_id = {m.message_id: m for m in loaded_consumed}

    # Preserve distinct channel encounter order across consumed deliveries.
    candidate_channel_ids: list[str] = []
    consumed_msgs_by_channel: dict[str, list[ChannelMessage]] = {}
    for dlv in consumed:
        msg = msg_by_id.get(dlv.channel_message_id)
        if msg is None:
            continue
        if msg.channel_id not in consumed_msgs_by_channel:
            candidate_channel_ids.append(msg.channel_id)
            consumed_msgs_by_channel[msg.channel_id] = []
        consumed_msgs_by_channel[msg.channel_id].append(msg)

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

    active_touched_channel_ids: list[str] = []
    ingested_messages: list[ChannelMessage] = []
    inbound_blocks: list[str] = []
    transcript_events: list[ThreadEvent] = []
    post_commit_events: list[PostCommitNotification] = []
    trigger_messages_by_channel: dict[str, ChannelMessage] = {}
    last_transcript_seq = 0

    for channel_id in candidate_channel_ids:
        member = await session.get(ChannelMember, (channel_id, "thread", thread.thread_id))
        if member is None:
            # Detached via remove_channel_member or archive_channel: skip cleanly.
            continue
        active_touched_channel_ids.append(channel_id)

        last_consumed_seq = member.last_consumed_seq

        dlv_rows = (
            await session.execute(
                select(
                    col(InboxDelivery.delivery_id),
                    col(InboxDelivery.channel_message_id),
                    col(InboxDelivery.status),
                )
                .join(
                    ChannelMessage,
                    col(ChannelMessage.message_id) == col(InboxDelivery.channel_message_id),
                )
                .where(
                    col(InboxDelivery.target_thread_id) == thread.thread_id,
                    col(ChannelMessage.channel_id) == channel_id,
                    col(InboxDelivery.status).in_(["withdrawn", "consumed"]),
                    col(ChannelMessage.seq) > last_consumed_seq,
                )
            )
        ).all()

        withdrawn_ids: set[str] = set()
        skip_message_ids: set[str] = set()
        for dlv_id, msg_id, status in dlv_rows:
            if dlv_id in consumed_delivery_ids:
                continue
            if status == "withdrawn":
                withdrawn_ids.add(msg_id)
                skip_message_ids.add(msg_id)
            elif status == "consumed":
                skip_message_ids.add(msg_id)

        # Paginate all unread messages in ascending seq order.
        cursor = last_consumed_seq
        contiguous_watermark = last_consumed_seq
        selected_by_id: dict[str, ChannelMessage] = {}
        while True:
            stmt = (
                select(ChannelMessage)
                .where(
                    col(ChannelMessage.channel_id) == channel_id,
                    col(ChannelMessage.seq) > cursor,
                )
                .order_by(col(ChannelMessage.seq).asc())
                .limit(batch_size)
            )
            batch = list((await session.execute(stmt)).scalars().all())
            if not batch:
                break
            for msg in batch:
                contiguous_watermark = max(contiguous_watermark, msg.seq)
                if msg.message_id in skip_message_ids:
                    continue
                if msg.from_kind == "thread" and msg.from_id == thread.thread_id:
                    continue
                selected_by_id[msg.message_id] = msg
            cursor = batch[-1].seq
            if len(batch) < batch_size:
                break

        # Explicitly merge this call's consumed messages and record trigger message.
        last_trigger: ChannelMessage | None = None
        for msg in consumed_msgs_by_channel[channel_id]:
            if msg.message_id in withdrawn_ids:
                continue
            selected_by_id[msg.message_id] = msg
            contiguous_watermark = max(contiguous_watermark, msg.seq)
            last_trigger = msg

        ordered = sorted(selected_by_id.values(), key=lambda m: m.seq)
        if last_trigger is not None:
            trigger_messages_by_channel[channel_id] = last_trigger
        elif ordered:
            trigger_messages_by_channel[channel_id] = ordered[-1]

        for msg in ordered:
            ev = await repositories.append_thread_event(
                session,
                thread_id=thread.thread_id,
                expected_token=expected_token,
                event_type="transcript_input",
                turn_id=turn_id,
                causation_message_id=msg.message_id,
                payload_json={
                    "channel_id": msg.channel_id,
                    "channel_message_id": msg.message_id,
                    "channel_seq": msg.seq,
                    "from": {
                        "kind": msg.from_kind,
                        "id": msg.from_id,
                        "display_name": msg.from_display_name,
                    },
                    "to": list(msg.to_members),
                    "reply_to": msg.reply_to,
                    "hop_count": msg.hop_count,
                    "woken_members": list(msg.woken_members),
                    "text": msg.body_text,
                    "attachments": [dict(a) for a in msg.attachments_json],
                },
                now=now,
            )
            transcript_events.append(ev)
            last_transcript_seq = max(last_transcript_seq, ev.seq)
            post_commit_events.extend(build_thread_event_notifications(ev, turn_id=turn_id))
            ingested_messages.append(msg)
            inbound_blocks.append(
                format_inbound_channel_message(msg, fallback_budget_left=fallback_budget_left)
            )

        if contiguous_watermark > last_consumed_seq:
            await repositories.advance_member_watermark(
                session,
                channel_id=channel_id,
                actor_kind="thread",
                actor_id=thread.thread_id,
                last_consumed_seq=contiguous_watermark,
                expected_token=expected_token,
                now=now,
            )

    causation_message_id = ingested_messages[-1].message_id if ingested_messages else None
    turn_min_hop_count = (
        max(m.hop_count for m in ingested_messages) + 1 if ingested_messages else 0
    )
    return IngestDeliveriesResult(
        consumed_deliveries=tuple(consumed),
        ingested_messages=tuple(ingested_messages),
        inbound_blocks=tuple(inbound_blocks),
        transcript_events=tuple(transcript_events),
        post_commit_events=tuple(post_commit_events),
        touched_channel_ids=tuple(active_touched_channel_ids),
        causation_message_id=causation_message_id,
        turn_min_hop_count=turn_min_hop_count,
        trigger_messages_by_channel=trigger_messages_by_channel,
        last_transcript_event_seq=last_transcript_seq,
    )


# ---------------------------------------------------------------------------
# TieredCompaction (Tier 1 ClearToolResults + Tier 2 SummarizingCompaction)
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
    """Tier 1 compaction: clear bulky older ``tool-return`` payloads excluding formal replies.

    Returns ``(compacted_messages, cleared_count)`` without mutating the input.
    """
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


def _is_successful_egress_return(content: Any) -> bool:
    if isinstance(content, Mapping):
        if content.get("error"):
            return False
        if content.get("ok") is False or content.get("delivered") is False:
            return False
        return True
    return True


def _extract_draft_id_from_user_msg(msg: Mapping[str, Any]) -> str | None:
    for part in msg.get("parts", []):
        if isinstance(part, Mapping) and part.get("part_kind") == "text":
            text = str(part.get("content") or "")
            match = _DRAFT_ID_RE.search(text)
            if match is not None:
                return match.group(1)
    return None


def normalize_egress_tool_pairs(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Tier 2 helper: fold delivered ``reply_to`` pairs and ``deliver_draft`` triples.

    MUST ONLY be called when Tier 2 compaction triggers — never on normal turns,
    so Prompt Cache prefixes remain untouched during steady-state execution.
    """
    source = [copy.deepcopy(dict(m)) for m in messages]
    result: list[dict[str, Any]] = []
    idx = 0
    n = len(source)

    while idx < n:
        # Pattern A: (held_draft assistant -> private correction user -> deliver_draft call + ret)
        if idx + 3 < n:
            held_msg = source[idx]
            corr_msg = source[idx + 1]
            call_msg = source[idx + 2]
            ret_msg = source[idx + 3]
            if (
                held_msg.get("role") == "assistant"
                and corr_msg.get("role") == "user"
                and call_msg.get("role") == "assistant"
                and ret_msg.get("role") == "user"
            ):
                held_text = extract_plain_text(held_msg)
                corr_draft_id = _extract_draft_id_from_user_msg(corr_msg)
                call_parts = [
                    p
                    for p in call_msg.get("parts", [])
                    if isinstance(p, Mapping) and p.get("part_kind") == "tool-call"
                ]
                ret_parts = [
                    p
                    for p in ret_msg.get("parts", [])
                    if isinstance(p, Mapping) and p.get("part_kind") == "tool-return"
                ]
                if (
                    held_text
                    and corr_draft_id is not None
                    and len(call_parts) == 1
                    and call_parts[0].get("tool_name") == "deliver_draft"
                    and len(ret_parts) == 1
                    and ret_parts[0].get("tool_call_id") == call_parts[0].get("tool_call_id")
                    and _is_successful_egress_return(ret_parts[0].get("content"))
                ):
                    args = call_parts[0].get("args") or {}
                    if isinstance(args, Mapping) and args.get("draft_id") == corr_draft_id:
                        target_channel_id = str(args.get("channel_id") or "").strip()
                        if target_channel_id:
                            result.append(
                                make_text_message(
                                    "assistant", f"@to: channel:{target_channel_id}\n{held_text}"
                                )
                            )
                            idx += 4
                            continue

        # Pattern B: assistant reply_to(channel_id, content) tool-call + user tool-return receipt
        if idx + 1 < n and source[idx].get("role") == "assistant":
            call_msg = source[idx]
            ret_msg = source[idx + 1]
            if ret_msg.get("role") == "user":
                parts = call_msg.get("parts", [])
                ret_parts = ret_msg.get("parts", [])
                returns_by_id: dict[str, Mapping[str, Any]] = {
                    str(p["tool_call_id"]): p
                    for p in ret_parts
                    if isinstance(p, Mapping)
                    and p.get("part_kind") == "tool-return"
                    and isinstance(p.get("tool_call_id"), str)
                }
                folded_call_ids: set[str] = set()
                new_asst_parts: list[dict[str, Any]] = []
                for p in parts:
                    if (
                        isinstance(p, Mapping)
                        and p.get("part_kind") == "tool-call"
                        and p.get("tool_name") == "reply_to"
                    ):
                        cid = str(p.get("tool_call_id") or "")
                        args = p.get("args") or {}
                        ret = returns_by_id.get(cid)
                        if (
                            ret is not None
                            and isinstance(args, Mapping)
                            and isinstance(args.get("channel_id"), str)
                            and args["channel_id"].strip()
                            and isinstance(args.get("content"), str)
                            and _is_successful_egress_return(ret.get("content"))
                        ):
                            folded_call_ids.add(cid)
                            new_asst_parts.append(
                                {
                                    "part_kind": "text",
                                    "content": (
                                        f"@to: channel:{args['channel_id'].strip()}\n"
                                        f"{args['content']}"
                                    ),
                                }
                            )
                            continue
                    if isinstance(p, Mapping):
                        new_asst_parts.append(dict(p))

                if folded_call_ids:
                    if new_asst_parts:
                        result.append({"role": "assistant", "parts": new_asst_parts})
                    remaining_user_parts = [
                        dict(p)
                        for p in ret_parts
                        if isinstance(p, Mapping)
                        and not (
                            p.get("part_kind") == "tool-return"
                            and str(p.get("tool_call_id") or "") in folded_call_ids
                        )
                    ]
                    if remaining_user_parts:
                        result.append({"role": "user", "parts": remaining_user_parts})
                    idx += 2
                    continue

        result.append(source[idx])
        idx += 1

    return normalize_message_alternation(result)


def _extractive_fallback_summary(older_messages: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic structured fallback summary when no LLM summarizer is available."""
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
    """Invoke optional LLM ``summarizer`` and fall back to deterministic extractive summary."""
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
    """Ensure the Tier 2 split boundary never separates a ``tool-call`` from its ``tool-return``."""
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
    """Tier 2 compaction: normalize egress tool pairs and summarize older messages."""
    normalized = normalize_egress_tool_pairs(messages)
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
    """Two-tier context compaction preserving Prompt Cache prefixes on normal turns."""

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
        """Return ``True`` when message size exceeds the Tier 1 compaction threshold."""
        return estimate_messages_chars(messages) > self._tier1_threshold_chars

    async def compact(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        force: bool = False,
        summarizer: SummarizerFn | None = None,
    ) -> CompactionResult:
        """Apply Tier 1 and (if still over budget or ``force=True``) Tier 2 compaction."""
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


def format_inbound_channel_message(
    msg: ChannelMessage,
    *,
    fallback_budget_left: int | None = None,
) -> str:
    """Render a homogeneous ``ChannelMessage`` into the canonical model-facing inbound block."""
    raw_budget = msg.metadata_json.get("budget_remaining")
    budget_left: int | None = raw_budget if isinstance(raw_budget, int) else None
    if budget_left is None and msg.from_kind != "user":
        budget_left = fallback_budget_left
    return format_inbound_message_block(
        from_kind=msg.from_kind,
        from_id=msg.from_id,
        channel_id=msg.channel_id,
        channel_seq=msg.seq,
        text=msg.body_text,
        message_id=msg.message_id,
        to_members=msg.to_members,
        reply_to=msg.reply_to,
        attachments=msg.attachments_json,
        budget_remaining=budget_left,
    )


def machine_handle_from_row(machine: Machine) -> MachineHandle:
    """Construct a ``MachineHandle`` from a persisted ``Machine`` ORM row."""
    ownership: MachineOwnershipMode = (
        "attached" if machine.ownership_mode == "attached" else "managed"
    )
    return MachineHandle.from_machine_ref(
        machine.machine_ref,
        machine_id=machine.machine_id,
        backend_type=machine.backend_type,
        namespace=machine.namespace,
        resource_group_id=machine.resource_group_id,
        ownership_mode=ownership,
    )


# ---------------------------------------------------------------------------
# Machine State Digest & <machine_state_update> Prompt Delta Projector (Overlay §6.2)
# ---------------------------------------------------------------------------


def _compact_capabilities_for_digest(caps: MachineCapabilities) -> dict[str, Any]:
    """Canonical capability subset driving ``last_machine_state_digest`` and prompt lines."""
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
    """Build deterministic mounted-machine state entries for digesting and prompt injection."""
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
                "is_execution_host": mount.is_execution_host,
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
    """Render concise ``<machine_state_update>`` XML Prompt delta block (Overlay §6.2)."""
    lines: list[str] = [f'<machine_state_update reason="{reason}">']
    if current_entries:
        lines.append("Current mounted machines:")
        for entry in current_entries:
            alias = str(entry.get("alias") or "")
            perms = str(entry.get("permissions") or "rw")
            ownership = str(entry.get("ownership_mode") or "managed")
            raw_caps = entry.get("capabilities")
            caps: Mapping[str, Any] = raw_caps if isinstance(raw_caps, Mapping) else {}
            tags: list[str] = []
            if entry.get("is_default"):
                tags.append("default")
            if entry.get("is_execution_host"):
                tags.append("exec_host")
            tags.append(perms)
            tags.append(ownership)
            tag_str = ", ".join(tags)

            sleep_b = str(caps.get("sleep_behavior") or "never")
            if caps.get("supports_keep_awake"):
                ka_str = f"keep_awake(max={int(caps.get('max_keep_awake_seconds', 3600))}s)"
            else:
                ka_str = "keep_awake=unsupported"
            fork_f = str(caps.get("fork_fidelity") or "none")
            snap_f = str(caps.get("snapshot_fidelity") or "none")
            exec_stdin = "true" if caps.get("exec_stdin") else "false"
            if caps.get("files_enabled"):
                eff_files_mode = "ro" if perms == "ro" else str(caps.get("files_mode") or "rw")
                list_suffix = "" if caps.get("files_supports_list") else ",no_list"
                files_str = f"files={eff_files_mode}{list_suffix}"
            else:
                files_str = "files=disabled"
            procs_str = (
                "processes=enabled" if caps.get("processes_enabled") else "processes=disabled"
            )

            lines.append(
                f'- alias="{alias}" ({tag_str}): sleep={sleep_b}, {ka_str}, '
                f"fork={fork_f}, snapshot={snap_f}, exec(stdin={exec_stdin}), "
                f"{files_str}, {procs_str}"
            )
    else:
        lines.append("Current mounted machines: none")

    curr_ids = {str(e.get("machine_id") or "") for e in current_entries}
    removed_lines: list[str] = []
    status_lookup = removed_statuses or {}
    for prev in previous_entries:
        prev_mid = str(prev.get("machine_id") or "")
        prev_alias = str(prev.get("alias") or "")
        if not prev_mid:
            continue
        if prev_mid not in curr_ids:
            st = status_lookup.get(prev_mid, "detached")
            removed_lines.append(f'- alias="{prev_alias}" ({st})')
    if removed_lines:
        lines.append("Removed since last turn:")
        lines.extend(removed_lines)

    lines.append("</machine_state_update>")
    return "\n".join(lines)


async def list_pending_inbox_deliveries(
    session: AsyncSession,
    thread_id: str,
) -> list[InboxDelivery]:
    """Return pending ``InboxDelivery`` rows for ``thread_id`` in FIFO order."""
    stmt = (
        select(InboxDelivery)
        .where(
            col(InboxDelivery.target_thread_id) == thread_id,
            col(InboxDelivery.status) == "pending",
        )
        .order_by(
            col(InboxDelivery.created_at).asc(),
            col(InboxDelivery.delivery_id).asc(),
        )
    )
    return list((await session.execute(stmt)).scalars().all())


async def load_channel_messages_by_ids(
    session: AsyncSession,
    message_ids: Sequence[str],
) -> list[ChannelMessage]:
    """Load ``ChannelMessage`` rows matching ``message_ids`` ordered by ``seq`` ascending."""
    if not message_ids:
        return []
    stmt = (
        select(ChannelMessage)
        .where(col(ChannelMessage.message_id).in_(list(message_ids)))
        .order_by(col(ChannelMessage.seq).asc())
    )
    return list((await session.execute(stmt)).scalars().all())


__all__ = [
    "DEFAULT_TIER1_EXCLUDE_TOOLS",
    "SNAPSHOT_VERSION",
    "TRANSCRIPT_EVENT_TYPES",
    "CompactionResult",
    "ContinuableSnapshot",
    "IngestDeliveriesResult",
    "SummarizerFn",
    "ThreadRebuildResult",
    "TieredCompaction",
    "build_machine_state_entries",
    "clear_tool_results",
    "close_unresolved_tool_effects_interrupted",
    "compact_json",
    "compute_machine_state_digest",
    "estimate_messages_chars",
    "extract_plain_text",
    "format_inbound_channel_message",
    "format_inbound_message_block",
    "format_machine_state_update",
    "format_recovery_notice",
    "ingest_inbox_deliveries",
    "is_provider_valid",
    "list_pending_inbox_deliveries",
    "load_channel_messages_by_ids",
    "load_transcript_events",
    "machine_handle_from_row",
    "make_interrupted_tool_return_part",
    "make_text_message",
    "make_tool_call_part",
    "make_tool_return_part",
    "normalize_egress_tool_pairs",
    "normalize_message_alternation",
    "normalize_provider_family",
    "project_transcript_event",
    "rebuild_context_from_thread",
    "record_tool_effect_finished",
    "record_tool_effect_started",
    "render_replay_prompt_text",
    "repair_interrupted_history",
    "resolve_provider_family",
    "summarize_history",
]
