"""Control-plane checkpoints, two-phase ToolEffect, interruption repair, rebuild, and compaction.

Implements Design 02 §2 & §5 with strict Thread/Channel decoupling (zero
``Channel`` / ``ChannelMember`` / ``ChannelMessage`` / ``MessageRouter`` imports):
- ``ContinuableSnapshot``: canonical JSONB payload persisted in
  ``kaly_thread_checkpoints.snapshot_payload`` when
  ``locality="control_plane"`` (directly compatible with
  ``kaly.spi.plumbing.sanitize_history_for_provider_switch``).
- Two-phase ``ToolEffect`` persistence (``record_tool_effect_started`` /
  ``record_tool_effect_finished``) guarded by ``fencing_token``.
- ``repair_interrupted_history`` / ``close_unresolved_tool_effects_interrupted``:
  synthesizes provider-valid ``tool-return`` parts for dangling ``tool-call``s,
  injects ``[system:recovery]`` notices, transitions repaired ``started``
  ``ToolEffect`` rows to ``"interrupted"``, and idempotently persists
  ``tool_result(status="interrupted")`` trajectory facts.
- ``project_trajectory_events`` / ``rebuild_context_from_thread``: pragmatic
  best-effort projection over the faithful ``kaly_thread_events`` trajectory
  ledger (``input_ingested``, ``context_injected``, ``assistant_step``,
  ``tool_call``, ``tool_result``, ``egress_held``, ``reply_committed``,
  ``turn_silent_done``) supporting cold rebuild, corruption self-healing,
  cross-provider / cross-harness switching, and OAR host-machine loss recovery.
- ``claim_and_record_next_batch`` / ``claim_and_record_mid_run_steer``:
  Switchboard v1 inbox consumption and ``input_ingested`` trajectory recording
  shared by ``ThreadLoopRunner`` and ``OarTurnDriver`` while preserving the
  canonical ``SwitchboardEndpoint -> Thread`` lock order.
- ``TieredCompaction``: Tier 1 ``clear_tool_results`` (excluding ``reply``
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

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.machine.backend import MachineCapabilities, MachineHandle, MachineOwnershipMode
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.storage import repositories
from kaly.storage.errors import NotFoundError
from kaly.storage.models import (
    CheckpointLocality,
    CheckpointState,
    HarnessType,
    Machine,
    ThreadCheckpoint,
    ThreadEvent,
    ThreadMachine,
    ToolEffect,
    ToolIdempotencyClass,
    serialize_thread_event,
)
from kaly.storage.redis import PostCommitNotification, thread_events_key
from kaly.switchboard.models import SwitchboardClaimedBatch, format_switchboard_item_block
from kaly.switchboard.service import SwitchboardService

from ._trajectory import (
    ToolResultTrajectoryPayload,
    build_context_injected_payload,
    build_tool_result_payload,
    stringify_or_compact_json,
)

logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
DEFAULT_TIER1_EXCLUDE_TOOLS: frozenset[str] = frozenset({"reply", "deliver_draft"})
_DRAFT_ID_RE = re.compile(r"draft_id[=:\s\"']+([A-Za-z0-9_-]+)")

SummarizerFn = Callable[[Sequence[Mapping[str, Any]]], Awaitable[str]]


def build_thread_live_notification(
    event: ThreadEvent,
    *,
    turn_id: str | None = None,
) -> PostCommitNotification:
    """Build the Redis ``live_event`` frame targeting ``thread_events_key(event.thread_id)``."""
    return PostCommitNotification(
        topic=thread_events_key(event.thread_id),
        payload={
            "type": "live_event",
            "thread_id": event.thread_id,
            "seq": event.seq,
            "turn_id": turn_id if turn_id is not None else event.turn_id,
            "event": serialize_thread_event(event),
        },
    )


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
    turn_id: str | None = None,
    emitted_events: list[ThreadEvent] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Transition ``status="started"`` ``ToolEffect`` rows to ``"interrupted"`` (flush-only).

    Also appends a corresponding ``tool_result(status="interrupted")`` trajectory
    fact to ``kaly_thread_events`` for each repaired call that does not yet have
    a persisted ``tool_result`` row on ``thread_id``. Returns the list of
    transitioned ``tool_call_id`` values; callers own ``session.commit()``.
    """
    ts = now if now is not None else datetime.now(UTC)
    started_effects = [eff for eff in unresolved_effects if eff.status == "started"]
    if not started_effects:
        return []

    candidate_ids = [eff.tool_call_id for eff in started_effects]
    existing_result_ids: set[str] = set(
        cid
        for cid in (
            await session.execute(
                select(
                    sa.func.jsonb_extract_path_text(
                        col(ThreadEvent.payload_json), "tool_call_id"
                    )
                ).where(
                    col(ThreadEvent.thread_id) == thread_id,
                    col(ThreadEvent.event_type) == "tool_result",
                    sa.func.jsonb_extract_path_text(
                        col(ThreadEvent.payload_json), "tool_call_id"
                    ).in_(candidate_ids),
                )
            )
        )
        .scalars()
        .all()
        if isinstance(cid, str) and cid
    )

    repaired_ids: list[str] = []
    for eff in started_effects:
        interrupted_output = {
            "status": "interrupted_without_observed_result",
            "reason": reason,
            "repaired_at": ts.isoformat(),
        }
        await record_tool_effect_finished(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            tool_call_id=eff.tool_call_id,
            tool_name=eff.tool_name,
            status="interrupted",
            idempotency_class=eff.idempotency_class,  # type: ignore[arg-type]
            turn_id=eff.turn_id,
            result_summary=interrupted_output,
            now=ts,
        )
        if eff.tool_call_id not in existing_result_ids:
            eff_turn_id = eff.turn_id or turn_id
            ev = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=expected_token,
                event_type="tool_result",
                turn_id=eff_turn_id,
                payload_json=build_tool_result_payload(
                    turn_id=eff_turn_id,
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
    turn_id: str | None = None,
    emitted_events: list[ThreadEvent] | None = None,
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
    return repaired_snapshot, injected_notices


# ---------------------------------------------------------------------------
# Faithful Trajectory Projection & Best-Effort rebuild_context_from_thread
# ---------------------------------------------------------------------------

FOLDED_TRAJECTORY_EVENT_TYPES: tuple[str, str] = ("input_ingested", "reply_committed")

TRAJECTORY_EVENT_TYPES: tuple[str, ...] = (
    "input_ingested",
    "context_injected",
    "assistant_step",
    "tool_call",
    "tool_result",
    "egress_held",
    "reply_committed",
    "turn_silent_done",
)

DEFAULT_REBUILD_TOOL_OUTPUT_MAX_CHARS = 16_384
_EGRESS_RECOVERY_TOOL_NAMES: frozenset[str] = frozenset({"deliver_draft", "discard_draft"})


def project_trajectory_event(ev: ThreadEvent) -> dict[str, Any] | None:
    """Project one ``input_ingested`` or ``reply_committed`` event to a canonical message."""
    payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
    if ev.event_type == "input_ingested":
        rendered = payload.get("rendered_text")
        if isinstance(rendered, str) and rendered.strip():
            return make_text_message("user", rendered)
        source_id = str(payload.get("source_id") or "")
        raw_items = payload.get("items")
        if (
            isinstance(raw_items, Sequence)
            and not isinstance(raw_items, (str, bytes))
            and raw_items
        ):
            blocks = [
                format_switchboard_item_block(item, source_id=source_id)
                for item in raw_items
                if isinstance(item, Mapping)
            ]
            if blocks:
                return make_text_message("user", "\n\n".join(blocks))
        # Defensive fallback for legacy 0004 transcript_input rows migrated to input_ingested.
        text = str(payload.get("text") or "")
        legacy_cid = payload.get("channel_id")
        if not source_id and isinstance(legacy_cid, str) and legacy_cid:
            source_id = f"channel:{legacy_cid}"
        header_parts = [f"source: {source_id or 'unknown'}"]
        if payload.get("channel_seq") is not None:
            header_parts.append(f"seq: {payload.get('channel_seq')}")
        raw_from = payload.get("from")
        if isinstance(raw_from, Mapping):
            fk = str(raw_from.get("kind") or "unknown")
            fi = str(raw_from.get("id") or "unknown")
            header_parts.append(f"from: {fk}:{fi}")
        lines = [f"[{' | '.join(header_parts)}]"]
        if text:
            lines.append(text)
        raw_atts = payload.get("attachments")
        if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes)) and raw_atts:
            atts_json = compact_json([dict(a) for a in raw_atts if isinstance(a, Mapping)])
            lines.append(f"[attachments: {atts_json}]")
        return make_text_message("user", "\n".join(lines))

    if ev.event_type == "reply_committed":
        source_id = str(payload.get("source_id") or "")
        if not source_id and isinstance(payload.get("channel_id"), str) and payload["channel_id"]:
            source_id = f"channel:{payload['channel_id']}"
        text = str(payload.get("text") or "")
        body = f"@to: {source_id}\n{text}" if source_id else text
        raw_atts = payload.get("attachments")
        attachments: list[dict[str, Any]] = (
            [dict(a) for a in raw_atts if isinstance(a, Mapping)]
            if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
            else []
        )
        if attachments:
            body = f"{body}\n[attachments: {compact_json(attachments)}]"
        return make_text_message("assistant", body)
    return None


async def load_trajectory_events(
    session: AsyncSession,
    thread_id: str,
    *,
    after_seq: int = 0,
    batch_size: int = 500,
) -> list[ThreadEvent]:
    """Paginate all faithful trajectory events in ``TRAJECTORY_EVENT_TYPES`` after ``after_seq``."""
    all_events: list[ThreadEvent] = []
    cursor = after_seq
    while True:
        batch = await repositories.list_thread_events(
            session,
            thread_id,
            after_seq=cursor,
            limit=batch_size,
            event_types=TRAJECTORY_EVENT_TYPES,
        )
        if not batch:
            break
        all_events.extend(batch)
        cursor = batch[-1].seq
        if len(batch) < batch_size:
            break
    return all_events


def _event_turn_key(ev: ThreadEvent) -> str:
    payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
    raw_turn = ev.turn_id or payload.get("turn_id")
    if isinstance(raw_turn, str) and raw_turn.strip():
        return raw_turn.strip()
    return f"__seq_{ev.seq}"


def _step_number(payload: Mapping[str, Any]) -> int | None:
    raw = payload.get("step")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _project_tool_return_content(
    res_payload: Mapping[str, Any],
    *,
    max_chars: int,
    omitted_categories: set[str],
) -> Any:
    """Extract safe prompt-sized ``tool-return`` content from a ``tool_result`` event."""
    status = str(res_payload.get("status") or "completed")
    raw_output = res_payload.get("output")
    truncated = bool(res_payload.get("truncated"))
    artifact_id = res_payload.get("artifact_id")
    sha256_digest = res_payload.get("sha256")

    if raw_output is None:
        return {"status": status}

    serialized = stringify_or_compact_json(raw_output)
    if truncated or len(serialized) > max_chars:
        omitted_categories.add("oversized_tool_outputs")
        preview = serialized[:max_chars]
        summary: dict[str, Any] = {
            "status": status,
            "truncated": True,
            "output_preview": preview,
        }
        if isinstance(artifact_id, str) and artifact_id:
            summary["artifact_id"] = artifact_id
        if isinstance(sha256_digest, str) and sha256_digest:
            summary["sha256"] = sha256_digest
        return summary
    return copy.deepcopy(raw_output)


def _format_tool_activity_preview(res_payload: Mapping[str, Any], *, max_chars: int = 240) -> str:
    status = str(res_payload.get("status") or "completed")
    tool_name = str(res_payload.get("tool_name") or "tool")
    raw_output = res_payload.get("output")
    if raw_output is None:
        return f"[tool_activity] {tool_name} ({status})"
    text = stringify_or_compact_json(raw_output)
    one_line = " ".join(text.split())
    if len(one_line) > max_chars:
        one_line = f"{one_line[:max_chars]}..."
    if one_line:
        return f"[tool_activity] {tool_name} ({status}): {one_line}"
    return f"[tool_activity] {tool_name} ({status})"


def _project_thinking_part(
    thinking_text: str,
    thought_signature: str | None,
    *,
    same_provider: bool,
    target_provider: str | None,
    is_oar_target: bool,
    omitted_categories: set[str],
) -> dict[str, Any] | None:
    """Project a step's ``thinking``/``thought_signature`` safely for the target runtime.

    - ``oar`` / ``machine_local`` targets always omit provider reasoning internals.
    - Cross-provider targets omit ``thinking`` and ``thought_signature``.
    - Anthropic targets require a non-empty ``thought_signature`` on every
      replayed ``thinking`` block (unsigned ``thinking`` blocks fail HTTP 400).
    """
    if is_oar_target:
        if thinking_text:
            omitted_categories.add("provider_thinking")
        if thought_signature:
            omitted_categories.add("provider_thought_signatures")
        return None

    if thinking_text:
        if not same_provider:
            omitted_categories.add("incompatible_thinking")
            if thought_signature:
                omitted_categories.add("incompatible_thought_signatures")
            return None
        if target_provider == "anthropic" and not thought_signature:
            omitted_categories.add("incompatible_thinking")
            return None
        part: dict[str, Any] = {"part_kind": "thinking", "content": thinking_text}
        if thought_signature:
            part["thought_signature"] = thought_signature
        return part

    if thought_signature and not same_provider:
        omitted_categories.add("incompatible_thought_signatures")
    return None


@dataclass(frozen=True)
class TrajectoryProjectionResult:
    """Output of best-effort projection over ``kaly_thread_events``."""

    messages: list[dict[str, Any]]
    folded_event_count: int
    trajectory_event_count: int
    degraded_step_count: int
    omitted_categories: tuple[str, ...]


def project_trajectory_events(
    events: Sequence[ThreadEvent],
    *,
    locality: CheckpointLocality = "control_plane",
    harness_type: HarnessType = "pydantic_ai",
    target_provider_family: str | None = None,
    max_tool_output_chars: int = DEFAULT_REBUILD_TOOL_OUTPUT_MAX_CHARS,
) -> TrajectoryProjectionResult:
    """Project a full faithful trajectory onto a valid target-harness message sequence.

    Decouples recording fidelity from rebuild compatibility:
    - For ``control_plane`` (``pydantic_ai``): reconstructs ``input_ingested``,
      paired compatible ``assistant_step`` + ``tool_result`` turns (preserving
      ``thinking`` and ``thought_signature`` ONLY when ``provider_family``
      matches ``target_provider_family``), and ``reply_committed``. Gracefully
      degrades/omits incompatible ``oar``/``oar_native`` or unpaired tool
      sub-steps, historical ``egress_held`` retry loops, and transient
      ``context_injected`` prompts while always satisfying ``is_provider_valid``.
    - For ``machine_local`` (``oar``): projects a clean chronological transcript
      of ``input_ingested``, concise tool activity summaries, and
      ``reply_committed``, omitting provider-specific ``thought_signature`` /
      ``thinking`` internals and ``egress_held`` retries.
    """
    target_provider = normalize_provider_family(target_provider_family)
    is_oar_target = locality == "machine_local" or harness_type == "oar"
    omitted_categories: set[str] = set()
    degraded_step_count = 0
    folded_event_count = 0

    # --- Pre-pass: index per-turn tool calls/results, egress holds, stream replies & DONEs ---
    tool_calls_by_key: dict[tuple[str, str], ThreadEvent] = {}
    tool_results_by_key: dict[tuple[str, str], ThreadEvent] = {}
    egress_held_steps: set[tuple[str, int]] = set()
    egress_held_texts_by_turn: dict[str, set[str]] = {}
    turns_with_reply_committed: set[str] = set()
    silent_done_steps: set[tuple[str, int]] = set()
    turns_with_silent_done: set[str] = set()

    # Map stream reply_committed event seq -> source assistant_step seq (to avoid text duplication).
    stream_source_step_for_reply: dict[int, ThreadEvent] = {}
    absorbed_step_seqs: set[int] = set()
    last_plain_step_by_turn: dict[str, ThreadEvent | None] = {}

    for ev in events:
        payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
        tkey = _event_turn_key(ev)
        if ev.event_type in FOLDED_TRAJECTORY_EVENT_TYPES:
            folded_event_count += 1

        if ev.event_type == "tool_call":
            cid = str(payload.get("tool_call_id") or "")
            if cid:
                tool_calls_by_key[(tkey, cid)] = ev
        elif ev.event_type == "tool_result":
            cid = str(payload.get("tool_call_id") or "")
            if cid:
                tool_results_by_key[(tkey, cid)] = ev
        elif ev.event_type == "egress_held":
            step_n = _step_number(payload)
            if step_n is not None:
                egress_held_steps.add((tkey, step_n))
            held_txt = str(payload.get("held_text") or "").strip()
            if held_txt:
                egress_held_texts_by_turn.setdefault(tkey, set()).add(held_txt)
            last_plain_step_by_turn[tkey] = None
        elif ev.event_type == "turn_silent_done":
            turns_with_silent_done.add(tkey)
            step_n = _step_number(payload)
            if step_n is not None:
                silent_done_steps.add((tkey, step_n))
        elif ev.event_type == "assistant_step":
            raw_tcs = payload.get("tool_calls")
            has_tcs = (
                isinstance(raw_tcs, Sequence)
                and not isinstance(raw_tcs, (str, bytes))
                and len(raw_tcs) > 0
            )
            if not has_tcs:
                last_plain_step_by_turn[tkey] = ev
            else:
                last_plain_step_by_turn[tkey] = None
        elif ev.event_type == "reply_committed":
            turns_with_reply_committed.add(tkey)
            method = str(payload.get("method") or "")
            if method == "stream":
                src_step = last_plain_step_by_turn.get(tkey)
                if src_step is not None:
                    stream_source_step_for_reply[ev.seq] = src_step
                    absorbed_step_seqs.add(src_step.seq)
                    last_plain_step_by_turn[tkey] = None

    messages: list[dict[str, Any]] = []
    # Track tool_call_ids handled as part of an assistant_step so standalone tool events
    # don't double-count or double-render them.
    handled_tool_call_ids: set[tuple[str, str]] = set()
    # Track verbatim reconstructed reply(source_id, content) calls in control_plane mode
    # so the paired reply_committed(method="reply_tool") is not duplicated.
    reconstructed_reply_calls: list[tuple[str, str, str]] = []

    def _is_egress_held_step(ev: ThreadEvent, payload: Mapping[str, Any], tkey: str) -> bool:
        step_n = _step_number(payload)
        if step_n is not None and (tkey, step_n) in egress_held_steps:
            return True
        held_texts = egress_held_texts_by_turn.get(tkey)
        if held_texts:
            step_txt = str(payload.get("text") or "").strip()
            if step_txt and step_txt in held_texts:
                return True
        return False

    def _is_egress_recovery_tool_step(tool_calls: Sequence[Mapping[str, Any]]) -> bool:
        return bool(tool_calls) and all(
            str(tc.get("tool_name") or "") in _EGRESS_RECOVERY_TOOL_NAMES for tc in tool_calls
        )

    def _is_silent_done_step(payload: Mapping[str, Any], tkey: str) -> bool:
        step_n = _step_number(payload)
        if step_n is not None and (tkey, step_n) in silent_done_steps:
            return True
        txt = str(payload.get("text") or "").strip()
        return txt == "DONE" and tkey in turns_with_silent_done

    def _step_provider_matches(payload: Mapping[str, Any]) -> bool:
        step_prov = normalize_provider_family(
            str(payload["provider_family"])
            if isinstance(payload.get("provider_family"), str)
            else None
        )
        return (
            step_prov is not None
            and target_provider is not None
            and step_prov == target_provider
        )

    for ev in events:
        payload = ev.payload_json if isinstance(ev.payload_json, Mapping) else {}
        tkey = _event_turn_key(ev)

        if ev.event_type == "input_ingested":
            msg = project_trajectory_event(ev)
            if msg is not None:
                messages.append(msg)
            continue

        if ev.event_type == "context_injected":
            kind = str(payload.get("kind") or "")
            if kind == "egress_recovery_prompt":
                omitted_categories.add("egress_recovery_prompts")
            elif kind == "recovery_notice":
                omitted_categories.add("historical_recovery_notices")
            elif kind == "machine_state_update":
                omitted_categories.add("stale_machine_state_updates")
            elif kind == "context_rebuilt_notice":
                omitted_categories.add("historical_rebuild_notices")
            else:
                omitted_categories.add("context_injected")
            continue

        if ev.event_type == "egress_held":
            omitted_categories.add("egress_held")
            continue

        if ev.event_type == "turn_silent_done":
            continue

        if ev.event_type == "assistant_step":
            if ev.seq in absorbed_step_seqs:
                continue

            raw_tcs = payload.get("tool_calls")
            step_tcs: list[Mapping[str, Any]] = (
                [tc for tc in raw_tcs if isinstance(tc, Mapping)]
                if isinstance(raw_tcs, Sequence) and not isinstance(raw_tcs, (str, bytes))
                else []
            )
            thinking_text = str(payload.get("thinking") or "")
            step_sig = (
                str(payload["thought_signature"]) if payload.get("thought_signature") else None
            )
            step_text = str(payload.get("text") or "")

            # Exclude internal egress_held drafts and deliver_draft/discard_draft retry steps.
            if _is_egress_held_step(ev, payload, tkey) or _is_egress_recovery_tool_step(step_tcs):
                omitted_categories.add("egress_recovery")
                for tc in step_tcs:
                    cid = str(tc.get("tool_call_id") or "")
                    if cid:
                        handled_tool_call_ids.add((tkey, cid))
                continue

            # Exclude silent DONE step if the turn already committed a formal reply.
            if not step_tcs and _is_silent_done_step(payload, tkey):
                if tkey not in turns_with_reply_committed:
                    messages.append(make_text_message("assistant", "DONE"))
                continue

            if is_oar_target:
                # OAR replay transcript ignores provider-specific thinking/thought_signatures;
                # completed tool activity is summarized cleanly at tool_result boundaries.
                if thinking_text:
                    omitted_categories.add("provider_thinking")
                if step_sig or any(tc.get("thought_signature") for tc in step_tcs):
                    omitted_categories.add("provider_thought_signatures")
                if step_text.strip() and tkey not in turns_with_reply_committed:
                    messages.append(make_text_message("assistant", step_text.strip()))
                continue

            # --- control_plane (pydantic_ai) step-aware reconstruction ---
            same_provider = _step_provider_matches(payload)

            if not step_tcs:
                # Plain assistant step without tool calls (not absorbed by reply_committed).
                parts: list[dict[str, Any]] = []
                thinking_part = _project_thinking_part(
                    thinking_text,
                    step_sig,
                    same_provider=same_provider,
                    target_provider=target_provider,
                    is_oar_target=False,
                    omitted_categories=omitted_categories,
                )
                if thinking_part is not None:
                    parts.append(thinking_part)
                if step_text:
                    parts.append({"part_kind": "text", "content": step_text})
                if parts:
                    messages.append({"role": "assistant", "parts": parts})
                continue

            # Step has tool_calls: validate harness compatibility & complete tool_result pairing.
            step_harness = str(payload.get("harness_type") or "pydantic_ai")
            call_entries: list[tuple[str, str, dict[str, Any], str | None]] = []
            has_oar_native_origin = False
            all_paired = True

            for tc in step_tcs:
                cid = str(tc.get("tool_call_id") or "")
                tname = str(tc.get("tool_name") or "")
                raw_args = tc.get("args")
                args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                tc_sig = str(tc["thought_signature"]) if tc.get("thought_signature") else None
                if cid:
                    handled_tool_call_ids.add((tkey, cid))
                    tc_ev = tool_calls_by_key.get((tkey, cid))
                    if tc_ev is not None and isinstance(tc_ev.payload_json, Mapping):
                        if tc_ev.payload_json.get("origin") == "oar_native":
                            has_oar_native_origin = True
                if not cid or not tname or (tkey, cid) not in tool_results_by_key:
                    all_paired = False
                call_entries.append((cid, tname, args_dict, tc_sig))

            harness_compatible = (step_harness == harness_type) and not has_oar_native_origin
            if not harness_compatible or not all_paired:
                degraded_step_count += 1
                if not harness_compatible:
                    omitted_categories.add("incompatible_harness_steps")
                if not all_paired:
                    omitted_categories.add("unpaired_tool_steps")
                if thinking_text and not same_provider:
                    omitted_categories.add("incompatible_thinking")
                if step_sig or any(sig for _, _, _, sig in call_entries):
                    omitted_categories.add("incompatible_thought_signatures")

                # If no formal reply_committed followed in this turn, keep a concise text summary.
                if tkey not in turns_with_reply_committed:
                    summaries: list[str] = []
                    for cid, tname, _, _ in call_entries:
                        res_ev = tool_results_by_key.get((tkey, cid))
                        st = (
                            str(res_ev.payload_json.get("status") or "completed")
                            if res_ev is not None and isinstance(res_ev.payload_json, Mapping)
                            else "unobserved"
                        )
                        summaries.append(f"{tname or 'tool'} ({st})")
                    summary_line = f"[degraded tool step] {', '.join(summaries)}"
                    if step_text.strip():
                        summary_line = f"{step_text.strip()}\n{summary_line}"
                    messages.append(make_text_message("assistant", summary_line))
                continue

            # Compatible & completely paired: emit assistant(thinking?, text?, tool-call+)
            # followed by user(tool-return+).
            asst_parts: list[dict[str, Any]] = []
            thinking_part = _project_thinking_part(
                thinking_text,
                step_sig,
                same_provider=same_provider,
                target_provider=target_provider,
                is_oar_target=False,
                omitted_categories=omitted_categories,
            )
            if thinking_part is not None:
                asst_parts.append(thinking_part)

            if step_text:
                asst_parts.append({"part_kind": "text", "content": step_text})

            return_parts: list[dict[str, Any]] = []
            for cid, tname, args_dict, tc_sig in call_entries:
                if tc_sig and not same_provider:
                    omitted_categories.add("incompatible_thought_signatures")
                asst_parts.append(
                    make_tool_call_part(
                        tool_call_id=cid,
                        tool_name=tname,
                        args=args_dict,
                        thought_signature=tc_sig if same_provider else None,
                    )
                )
                res_ev = tool_results_by_key[(tkey, cid)]
                res_payload = (
                    res_ev.payload_json if isinstance(res_ev.payload_json, Mapping) else {}
                )
                projected_content = _project_tool_return_content(
                    res_payload,
                    max_chars=max_tool_output_chars,
                    omitted_categories=omitted_categories,
                )
                return_parts.append(
                    make_tool_return_part(
                        tool_call_id=cid,
                        tool_name=tname,
                        content=projected_content,
                    )
                )
                if (
                    tname == "reply"
                    and str(res_payload.get("status") or "") == "completed"
                    and isinstance(args_dict.get("source_id"), str)
                    and isinstance(args_dict.get("content"), str)
                ):
                    reconstructed_reply_calls.append(
                        (tkey, args_dict["source_id"].strip(), args_dict["content"])
                    )

            messages.append({"role": "assistant", "parts": asst_parts})
            messages.append({"role": "user", "parts": return_parts})
            continue

        if ev.event_type == "tool_call":
            cid = str(payload.get("tool_call_id") or "")
            origin = str(payload.get("origin") or "")
            tname = str(payload.get("tool_name") or "")
            if tname in _EGRESS_RECOVERY_TOOL_NAMES:
                omitted_categories.add("egress_recovery")
                continue
            if cid and (tkey, cid) in handled_tool_call_ids:
                continue
            if not is_oar_target:
                if origin == "oar_native":
                    degraded_step_count += 1
                    omitted_categories.add("unpaired_oar_native_steps")
                else:
                    omitted_categories.add("unpaired_tool_calls")
            continue

        if ev.event_type == "tool_result":
            cid = str(payload.get("tool_call_id") or "")
            tname = str(payload.get("tool_name") or "")
            if tname in _EGRESS_RECOVERY_TOOL_NAMES:
                omitted_categories.add("egress_recovery")
                continue
            if is_oar_target:
                if tname == "reply" and tkey in turns_with_reply_committed:
                    continue
                messages.append(
                    make_text_message("assistant", _format_tool_activity_preview(payload))
                )
            elif cid and (tkey, cid) not in handled_tool_call_ids:
                if tkey not in turns_with_reply_committed:
                    messages.append(
                        make_text_message("assistant", _format_tool_activity_preview(payload))
                    )
            continue

        if ev.event_type == "reply_committed":
            source_id = str(payload.get("source_id") or "").strip()
            text = str(payload.get("text") or "")
            method = str(payload.get("method") or "")
            if not is_oar_target and method == "reply_tool":
                match_key = (tkey, source_id, text)
                if match_key in reconstructed_reply_calls:
                    reconstructed_reply_calls.remove(match_key)
                    continue
            msg = project_trajectory_event(ev)
            if msg is None:
                continue
            # Preserve compatible same-provider thinking from the stream source assistant_step.
            src_step = stream_source_step_for_reply.get(ev.seq)
            if src_step is not None and isinstance(src_step.payload_json, Mapping):
                src_payload = src_step.payload_json
                src_thinking = str(src_payload.get("thinking") or "")
                src_sig = (
                    str(src_payload["thought_signature"])
                    if src_payload.get("thought_signature")
                    else None
                )
                thinking_part = _project_thinking_part(
                    src_thinking,
                    src_sig,
                    same_provider=_step_provider_matches(src_payload),
                    target_provider=target_provider,
                    is_oar_target=is_oar_target,
                    omitted_categories=omitted_categories,
                )
                if thinking_part is not None:
                    msg["parts"] = [thinking_part, *msg["parts"]]
            messages.append(msg)

    normalized = normalize_message_alternation(messages)
    return TrajectoryProjectionResult(
        messages=normalized,
        folded_event_count=folded_event_count,
        trajectory_event_count=len(events),
        degraded_step_count=degraded_step_count,
        omitted_categories=tuple(sorted(omitted_categories)),
    )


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
    """Output of the pragmatic best-effort ``rebuild_context_from_thread`` pipeline."""

    checkpoint: ThreadCheckpoint
    snapshot: ContinuableSnapshot
    event: ThreadEvent
    replay_prompt_text: str
    last_folded_event_seq: int
    folded_event_count: int
    repaired_effect_ids: tuple[str, ...] = ()
    trajectory_event_count: int = 0
    degraded_step_count: int = 0
    omitted_categories: tuple[str, ...] = ()
    context_injected_event: ThreadEvent | None = None
    post_commit_events: tuple[PostCommitNotification, ...] = ()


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
    max_tool_output_chars: int = DEFAULT_REBUILD_TOOL_OUTPUT_MAX_CHARS,
    event_type: Literal["context_rebuilt", "harness_switched", "harness_session_rebuilt"] = (
        "context_rebuilt"
    ),
    reason: str | None = None,
    turn_id: str | None = None,
    oar_runtime: str | None = None,
    harness_session_id: str | None = None,
    host_machine_id: str | None = None,
    session_dir: str | None = None,
    summarizer: SummarizerFn | None = None,
    now: datetime | None = None,
) -> ThreadRebuildResult:
    """Execute pragmatic best-effort Checkpoint rebuild over faithful ``kaly_thread_events``.

    Operates strictly inside the caller's ``AsyncSession`` transaction (flush-only);
    callers commit PostgreSQL and publish ``result.post_commit_events`` afterwards.
    """
    thread = await repositories.get_thread(session, thread_id)
    if thread is None:
        raise NotFoundError(f"Thread '{thread_id}' not found", details={"thread_id": thread_id})

    ts = now if now is not None else datetime.now(UTC)

    # Step 1: Query the full faithful trajectory in kaly_thread_events.
    trajectory_events = await load_trajectory_events(session, thread_id)
    last_seq = trajectory_events[-1].seq if trajectory_events else 0

    # Step 2: Best-effort target-aware projection (+ Tier 2 summary if over window).
    projection = project_trajectory_events(
        trajectory_events,
        locality=locality,
        harness_type=harness_type,
        target_provider_family=provider_family,
        max_tool_output_chars=max_tool_output_chars,
    )
    projected = list(projection.messages)

    if max_verbatim_messages > 0 and len(projected) > max_verbatim_messages:
        desired_split = len(projected) - max_verbatim_messages
        split = _find_safe_split_index(projected, desired_split)
        if split > 0:
            older = normalize_egress_tool_pairs(projected[:split])
            recent = projected[split:]
            summary_text = await _run_summarizer_with_fallback(
                older,
                summarizer=summarizer,
                log_context="Thread trajectory rebuild",
            )
            projected = [
                make_text_message("user", f"[system:compacted_summary]\n{summary_text}"),
                *recent,
            ]

    # Step 3: Close unresolved ToolEffects -> tool_result(interrupted) & build honest notice.
    unresolved = await repositories.list_tool_effects(session, thread_id, status="started")
    repaired_tool_events: list[ThreadEvent] = []
    repaired_ids = await close_unresolved_tool_effects_interrupted(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        unresolved_effects=unresolved,
        reason=reason or event_type,
        turn_id=turn_id,
        emitted_events=repaired_tool_events,
        now=ts,
    )

    notice_lines = [
        "[system:context_rebuilt]",
        (
            f"Context was rebuilt from Thread '{thread_id}' trajectory history up to "
            f"event seq={last_seq} ({projection.trajectory_event_count} trajectory "
            "event(s) scanned)."
        ),
    ]
    if projection.degraded_step_count > 0 or projection.omitted_categories:
        omitted_str = (
            ", ".join(projection.omitted_categories)
            if projection.omitted_categories
            else "none"
        )
        target_prov_label = normalize_provider_family(provider_family) or "default"
        notice_lines.append(
            f"Best-effort projection for {harness_type}/{target_prov_label} "
            f"degraded {projection.degraded_step_count} step(s); "
            f"omitted categories: {omitted_str}."
        )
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
    notice_text = "\n".join(notice_lines)

    projected.append(make_text_message("user", notice_text))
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

    # Step 4: Emit context_injected BEFORE save_checkpoint so last_folded_event_seq covers
    # rebuild-emitted tool_result(interrupted) and context_rebuilt_notice events cleanly.
    context_injected_event = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="context_injected",
        turn_id=turn_id,
        payload_json=build_context_injected_payload(
            turn_id=turn_id,
            kind="context_rebuilt_notice",
            text=notice_text,
            details={
                "scanned_event_seq": last_seq,
                "trajectory_event_count": projection.trajectory_event_count,
                "degraded_step_count": projection.degraded_step_count,
                "omitted_categories": list(projection.omitted_categories),
                "repaired_effect_ids": repaired_ids,
            },
        ),
        now=ts,
    )
    final_folded_seq = max(
        last_seq,
        *(ev.seq for ev in repaired_tool_events),
        context_injected_event.seq,
    )
    context_injected_event.payload_json = build_context_injected_payload(
        turn_id=turn_id,
        kind="context_rebuilt_notice",
        text=notice_text,
        details={
            "scanned_event_seq": last_seq,
            "last_folded_event_seq": final_folded_seq,
            "trajectory_event_count": projection.trajectory_event_count,
            "degraded_step_count": projection.degraded_step_count,
            "omitted_categories": list(projection.omitted_categories),
            "repaired_effect_ids": repaired_ids,
        },
    )
    await session.flush()

    checkpoint = await repositories.save_checkpoint(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        locality=locality,
        harness_type=harness_type,
        state=checkpoint_state,
        config_hash=config_hash,
        last_folded_event_seq=final_folded_seq,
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
        turn_id=turn_id,
        payload_json={
            "last_folded_event_seq": final_folded_seq,
            "trajectory_event_count": projection.trajectory_event_count,
            "folded_event_count": projection.folded_event_count,
            "degraded_step_count": projection.degraded_step_count,
            "omitted_categories": list(projection.omitted_categories),
            "harness_type": harness_type,
            "locality": locality,
            "checkpoint_id": checkpoint.checkpoint_id,
            "reason": reason,
            "repaired_effect_ids": repaired_ids,
        },
        now=ts,
    )
    post_commit_notes = tuple(
        build_thread_live_notification(ev, turn_id=turn_id)
        for ev in (*repaired_tool_events, context_injected_event, event)
    )
    return ThreadRebuildResult(
        checkpoint=checkpoint,
        snapshot=snapshot,
        event=event,
        replay_prompt_text=render_replay_prompt_text(projected),
        last_folded_event_seq=final_folded_seq,
        folded_event_count=projection.folded_event_count,
        repaired_effect_ids=tuple(repaired_ids),
        trajectory_event_count=projection.trajectory_event_count,
        degraded_step_count=projection.degraded_step_count,
        omitted_categories=projection.omitted_categories,
        context_injected_event=context_injected_event,
        post_commit_events=post_commit_notes,
    )


# ---------------------------------------------------------------------------
# Shared Switchboard Batch Claim & input_ingested Recording
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestBatchResult:
    """Transactional output of claiming one Switchboard batch and recording ``input_ingested``."""

    batch: SwitchboardClaimedBatch
    input_event: ThreadEvent
    post_commit_events: tuple[PostCommitNotification, ...] = ()
    last_folded_event_seq: int = 0


async def record_ingested_batch(
    session: AsyncSession,
    *,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    batch: SwitchboardClaimedBatch,
    now: datetime | None = None,
) -> IngestBatchResult:
    """Append an ``input_ingested`` ``ThreadEvent`` for a claimed Switchboard batch (flush-only)."""
    ev = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type="input_ingested",
        turn_id=turn_id,
        causation_message_id=batch.last_external_message_id,
        payload_json={
            "turn_id": turn_id,
            "phase": batch.phase,
            "source_id": batch.source_id,
            "items": [item.to_event_item_dict() for item in batch.items],
            "rendered_text": batch.rendered_text,
        },
        now=now,
    )
    return IngestBatchResult(
        batch=batch,
        input_event=ev,
        post_commit_events=(build_thread_live_notification(ev, turn_id=turn_id),),
        last_folded_event_seq=ev.seq,
    )


async def claim_and_record_next_batch(
    session: AsyncSession,
    *,
    switchboard: SwitchboardService,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    allow_undue_low: bool = True,
    now: datetime | None = None,
) -> IngestBatchResult | None:
    """Claim the next Switchboard run batch and record ``input_ingested`` atomically.

    Preserves canonical lock order: locks ``SwitchboardEndpoint`` first inside
    ``switchboard.claim_next_run_batch``, then locks ``Thread`` inside
    ``repositories.append_thread_event``.
    """
    endpoint_id = f"thread:{thread_id}"
    batch = await switchboard.claim_next_run_batch(
        session,
        endpoint_id,
        allow_undue_low=allow_undue_low,
        now=now,
    )
    if batch is None:
        return None
    return await record_ingested_batch(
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
) -> list[IngestBatchResult]:
    """Claim pending ``high`` mid-run steer batches and record ``input_ingested`` events.

    Preserves canonical lock order (``SwitchboardEndpoint -> Thread``).
    """
    endpoint_id = f"thread:{thread_id}"
    batches = await switchboard.claim_mid_run_steer(session, endpoint_id, now=now)
    results: list[IngestBatchResult] = []
    for batch in batches:
        results.append(
            await record_ingested_batch(
                session,
                thread_id=thread_id,
                expected_token=expected_token,
                turn_id=turn_id,
                batch=batch,
                now=now,
            )
        )
    return results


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
    """Tier 2 helper: fold delivered ``reply`` pairs and ``deliver_draft`` triples.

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
                        target_source_id = str(args.get("source_id") or "").strip()
                        if target_source_id:
                            result.append(
                                make_text_message(
                                    "assistant", f"@to: {target_source_id}\n{held_text}"
                                )
                            )
                            idx += 4
                            continue

        # Pattern B: assistant reply(source_id, content) tool-call + user tool-return receipt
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
                        and p.get("tool_name") == "reply"
                    ):
                        cid = str(p.get("tool_call_id") or "")
                        args = p.get("args") or {}
                        ret = returns_by_id.get(cid)
                        if (
                            ret is not None
                            and isinstance(args, Mapping)
                            and isinstance(args.get("source_id"), str)
                            and args["source_id"].strip()
                            and isinstance(args.get("content"), str)
                            and _is_successful_egress_return(ret.get("content"))
                        ):
                            folded_call_ids.add(cid)
                            new_asst_parts.append(
                                {
                                    "part_kind": "text",
                                    "content": (
                                        f"@to: {args['source_id'].strip()}\n"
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


__all__ = [
    "DEFAULT_REBUILD_TOOL_OUTPUT_MAX_CHARS",
    "DEFAULT_TIER1_EXCLUDE_TOOLS",
    "FOLDED_TRAJECTORY_EVENT_TYPES",
    "SNAPSHOT_VERSION",
    "TRAJECTORY_EVENT_TYPES",
    "CompactionResult",
    "ContinuableSnapshot",
    "IngestBatchResult",
    "SummarizerFn",
    "ThreadRebuildResult",
    "TieredCompaction",
    "TrajectoryProjectionResult",
    "build_machine_state_entries",
    "build_thread_live_notification",
    "claim_and_record_mid_run_steer",
    "claim_and_record_next_batch",
    "clear_tool_results",
    "close_unresolved_tool_effects_interrupted",
    "compact_json",
    "compute_machine_state_digest",
    "estimate_messages_chars",
    "extract_plain_text",
    "format_machine_state_update",
    "format_recovery_notice",
    "is_provider_valid",
    "load_trajectory_events",
    "machine_handle_from_row",
    "make_interrupted_tool_return_part",
    "make_text_message",
    "make_tool_call_part",
    "make_tool_return_part",
    "normalize_egress_tool_pairs",
    "normalize_message_alternation",
    "normalize_provider_family",
    "project_trajectory_event",
    "project_trajectory_events",
    "rebuild_context_from_thread",
    "record_ingested_batch",
    "record_tool_effect_finished",
    "record_tool_effect_started",
    "render_replay_prompt_text",
    "repair_interrupted_history",
    "resolve_provider_family",
    "summarize_history",
]
