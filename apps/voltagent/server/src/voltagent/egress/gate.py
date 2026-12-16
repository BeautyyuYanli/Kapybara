"""Harness-agnostic standalone ``EgressGate`` and 4-state first-line stream filter.

Implements Design 03 §1–3 between Thread Loops (Pydantic AI or Machine-hosted
OAR harnesses) and ``MessageRouter``:

- **4-state turn lifecycle (``TurnEgressState``)**: Tracks per-turn state,
  staged drafts, and draft delivery counts in a single bounded LRU
  ``OrderedDict`` (``max_tracked_turns``, default 1024) across
  ``STREAMING_TEXT``, ``HOLDING_FOR_TOOL``, ``FLUSHED`` (terminal), and
  ``ABORTED`` (terminal).
- **4-state first-line addressing filter (``TurnStreamFilter``)**: Governs
  direct plain-text output across ``HEADER_BUFFERING``,
  ``STREAMING_AUTHORIZED``, ``SILENT_SUPPRESS``, and ``VIOLATION_HOLD`` with a
  128-byte UTF-8 header bound, ``@to: <kind>:<id>`` verification and header
  stripping, exact ``DONE`` suppression, strict ``implicit_default_recipient``
  eligibility checks, and verbatim ``StagedDraft`` capture (preserving line
  breaks across chunk boundaries) on violations.
- **Write-ahead transaction discipline**: ``emit_text_delta`` writes strictly to
  Redis ``channel_stream_key`` with zero PG writes and zero ``seq`` allocation.
  Every PG-writing method (``emit_execution_step``, ``deliver_draft``,
  ``reply_to``, ``commit_chat_message``) accepts ``auto_commit: bool = True``:
  when ``True``, PostgreSQL commits BEFORE in-memory turn state advances and
  BEFORE Redis notifications publish (so a commit failure leaves turn state
  untouched and emits zero ghost events); when ``False``, only ``flush`` occurs
  and callers own ``commit`` + ``await gate.publish(result)``.
- **Cross-channel authorization**: Crossing ``source_channel_id -> target``
  enforces matching ``namespace`` plus an explicit ``external_sender`` row in
  ``voltagent_channel_members``, automatically passing
  ``mirror_source_channel_id`` so outbound mirrors persist atomically.
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from voltagent.storage import repositories
from voltagent.storage.errors import ConflictError, ForbiddenError, NotFoundError
from voltagent.storage.ids import new_id
from voltagent.storage.models import (
    Channel,
    ChannelMember,
    DeliveryWhen,
    MessageKind,
    MessageOrigin,
    Thread,
    ThreadAddressingMode,
    ThreadEvent,
)
from voltagent.storage.redis import (
    RedisClient,
    channel_stream_key,
    thread_events_key,
)

from .router import (
    ActorRef,
    DeliverInput,
    DeliveryResult,
    MessageContent,
    MessageRouter,
    PostCommitNotification,
    publish_notifications_best_effort,
    serialize_thread_event,
)

logger = logging.getLogger(__name__)

_HEADER_PREFIX = "@to:"
_DONE_TOKEN = "DONE"
_ADDRESS_HEADER_RE = re.compile(r"^@to:\s*(\S+)\s*$")
_DEFAULT_MAX_HEADER_BYTES = 128


class TurnEgressState(StrEnum):
    """Four-state lifecycle governing egress streaming and commits for a single Turn."""

    STREAMING_TEXT = "STREAMING_TEXT"
    HOLDING_FOR_TOOL = "HOLDING_FOR_TOOL"
    FLUSHED = "FLUSHED"
    ABORTED = "ABORTED"


class FirstLineFilterState(StrEnum):
    """Four-state first-line addressing filter for direct plain-text harness streams."""

    HEADER_BUFFERING = "HEADER_BUFFERING"
    STREAMING_AUTHORIZED = "STREAMING_AUTHORIZED"
    SILENT_SUPPRESS = "SILENT_SUPPRESS"
    VIOLATION_HOLD = "VIOLATION_HOLD"


@dataclass(frozen=True)
class StagedDraft:
    """Turn-scoped staged draft held during ``VIOLATION_HOLD`` for zero-rewrite recovery."""

    draft_id: str
    turn_id: str
    content: str
    reason: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class ExecutionStepResult:
    """Result of persisting a fenced execution step plus its post-commit Redis notifications."""

    event: ThreadEvent
    state: TurnEgressState
    post_commit_events: tuple[PostCommitNotification, ...] = ()


@dataclass
class _TurnRecord:
    """Consolidated per-turn egress state stored inside ``EgressGate``'s bounded LRU."""

    state: TurnEgressState
    staged_drafts: dict[str, StagedDraft] = field(default_factory=dict)
    draft_delivery_count: int = 0


def is_implicit_default_eligible(
    members: Sequence[ChannelMember],
    active_thread_ids: Collection[str],
) -> bool:
    """Return ``True`` iff a Channel satisfies strict 1:1 ``implicit_default_recipient`` rules.

    Per Design 03 §1.4, implicit default addressing is permitted ONLY when the
    owning Channel contains:
    - exactly 1 active Thread, registered with role ``"member"`` (no other
      active ``member``, ``moderator``, or ``direct`` Threads),
    - exactly 1 authorized human ``chat_user`` row, and
    - zero ``external_sender`` rows.
    """
    active_set = set(active_thread_ids)
    active_thread_roles: list[str] = []
    chat_user_count = 0
    external_sender_count = 0

    for member in members:
        if member.role == "external_sender":
            external_sender_count += 1
        elif member.role == "chat_user":
            chat_user_count += 1
        elif member.actor_kind == "thread" and member.actor_id in active_set:
            active_thread_roles.append(member.role)

    return (
        len(active_thread_roles) == 1
        and active_thread_roles[0] == "member"
        and chat_user_count == 1
        and external_sender_count == 0
    )


def _normalize_target_map(
    authorized_targets: Sequence[ActorRef | str] | Mapping[str, ActorRef],
) -> dict[str, ActorRef]:
    if isinstance(authorized_targets, Mapping):
        result: dict[str, ActorRef] = {}
        for key, actor in authorized_targets.items():
            result[key] = actor
            result[actor.compact()] = actor
        return result

    result = {}
    for entry in authorized_targets:
        if isinstance(entry, ActorRef):
            result[entry.compact()] = entry
        elif ":" in entry:
            kind, actor_id = entry.split(":", 1)
            actor = ActorRef(kind=kind.strip(), id=actor_id.strip())
            result[actor.compact()] = actor
        else:
            token = entry.strip()
            result[token] = ActorRef(kind="actor", id=token)
    return result


def _could_be_header_or_done_prefix(text: str) -> bool:
    """Return ``True`` while stripped ``text`` may still become ``@to:`` or ``DONE``."""
    if not text:
        return True
    if _HEADER_PREFIX.startswith(text) or text.startswith(_HEADER_PREFIX):
        return True
    if _DONE_TOKEN.startswith(text):
        return True
    if text.startswith(_DONE_TOKEN):
        rest = text[len(_DONE_TOKEN) :]
        # Still a valid DONE line candidate only if everything after DONE on the
        # first line so far is horizontal whitespace or newline.
        return all(ch in (" ", "\t", "\r", "\n") for ch in rest)
    return False


class TurnStreamFilter:
    """Standalone 4-state first-line addressing filter for direct plain-text harness output.

    Initialization preconditions:
    - ``authorized_targets`` accepts ``ActorRef`` instances, compact
      ``"kind:id"`` strings, bare actor tokens (mapped to
      ``ActorRef("actor", token)``), or an explicit ``Mapping[str, ActorRef]``.
    - Implicit default recipient streaming activates ONLY when ALL three
      conditions hold: ``addressing_mode == "implicit_default_recipient"``,
      ``implicit_default_eligible is True`` (verified via
      ``is_implicit_default_eligible``), and ``default_target is not None``.
      Otherwise the filter enforces ``strict_addressed`` behavior.

    Runtime contract:
    - Call ``feed(delta)`` for each incremental text chunk from any harness and
      ``finish()`` when the stream ends.
    - In ``HEADER_BUFFERING``, ``feed`` returns ``""`` while buffering up to
      ``max_header_bytes`` (default 128 UTF-8 bytes) or until the first ``\\n``.
    - Upon transitioning to ``STREAMING_AUTHORIZED``, strips the ``@to:`` line
      and emits only authorized body text.
    - Upon matching exact ``DONE``, transitions to ``SILENT_SUPPRESS`` and emits
      nothing; any unexpected non-whitespace trailing content causes ``finish()``
      to escalate to ``VIOLATION_HOLD`` and stage a ``StagedDraft`` containing
      the trailing text.
    - Upon any header violation, transitions to ``VIOLATION_HOLD`` with zero
      chat-channel emission and captures the complete raw output (preserving the
      first-line ``\\n`` across chunk boundaries) into ``staged_draft`` when
      ``finish()`` is called.
    """

    def __init__(
        self,
        *,
        turn_id: str,
        authorized_targets: Sequence[ActorRef | str] | Mapping[str, ActorRef],
        addressing_mode: ThreadAddressingMode = "strict_addressed",
        default_target: ActorRef | None = None,
        implicit_default_eligible: bool = False,
        max_header_bytes: int = _DEFAULT_MAX_HEADER_BYTES,
    ) -> None:
        self._turn_id = turn_id
        self._authorized = _normalize_target_map(authorized_targets)
        self._default_target = default_target
        self._implicit_enabled = (
            addressing_mode == "implicit_default_recipient"
            and implicit_default_eligible
            and default_target is not None
        )
        self._max_header_bytes = max(1, max_header_bytes)

        self._state: FirstLineFilterState = FirstLineFilterState.HEADER_BUFFERING
        self._target: ActorRef | None = None
        self._buffer = ""
        self._saw_non_ws = False
        self._authorized_parts: list[str] = []
        self._held_parts: list[str] = []
        self._suppressed_trailing_parts: list[str] = []
        self._violation_reason: str | None = None
        self._staged_draft: StagedDraft | None = None
        self._finished = False

    @property
    def state(self) -> FirstLineFilterState:
        """Current filter state."""
        return self._state

    @property
    def target(self) -> ActorRef | None:
        """Authorized recipient once in ``STREAMING_AUTHORIZED``, else ``None``."""
        return self._target

    @property
    def body(self) -> str:
        """Accumulated authorized body text (with first-line ``@to:`` stripped)."""
        return "".join(self._authorized_parts)

    @property
    def held_content(self) -> str:
        """Accumulated held output when in ``VIOLATION_HOLD``."""
        return "".join(self._held_parts)

    @property
    def violation_reason(self) -> str | None:
        """Machine-readable violation reason when in ``VIOLATION_HOLD``."""
        return self._violation_reason

    @property
    def staged_draft(self) -> StagedDraft | None:
        """Staged recovery draft produced on ``VIOLATION_HOLD``."""
        return self._staged_draft

    def feed(self, delta: str) -> str:
        """Ingest one incremental text delta and return authorized chat text to emit."""
        if self._finished:
            raise ConflictError(
                f"TurnStreamFilter for turn '{self._turn_id}' is already finished",
                code="invalid_state",
                details={"turn_id": self._turn_id},
            )
        if not delta:
            return ""

        if self._state == FirstLineFilterState.STREAMING_AUTHORIZED:
            self._authorized_parts.append(delta)
            return delta

        if self._state == FirstLineFilterState.SILENT_SUPPRESS:
            self._suppressed_trailing_parts.append(delta)
            return ""

        if self._state == FirstLineFilterState.VIOLATION_HOLD:
            self._held_parts.append(delta)
            return ""

        # State == HEADER_BUFFERING: skip leading whitespace before first token.
        chunk = delta
        if not self._saw_non_ws:
            stripped = chunk.lstrip()
            if not stripped:
                return ""
            self._saw_non_ws = True
            chunk = stripped

        self._buffer += chunk

        if "\n" in self._buffer:
            first_line, remainder = self._buffer.split("\n", 1)
            self._buffer = ""
            return self._resolve_first_line(first_line, remainder, has_newline=True)

        # No newline yet: check fast implicit-default release before byte bound.
        if self._implicit_enabled and not _could_be_header_or_done_prefix(self._buffer):
            released = self._buffer
            self._buffer = ""
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target = self._default_target
            self._authorized_parts.append(released)
            return released

        if len(self._buffer.encode("utf-8")) > self._max_header_bytes:
            return self._enter_violation("header_exceeded_max_bytes", self._buffer)

        return ""

    def finish(self) -> str:
        """Finalize stream processing at turn end and return any remaining authorized text.

        Stages a ``StagedDraft`` (accessible via ``self.staged_draft``) whenever
        the filter ends in ``VIOLATION_HOLD``.
        """
        if self._finished:
            return ""
        self._finished = True

        emitted = ""
        if self._state == FirstLineFilterState.HEADER_BUFFERING:
            buf = self._buffer
            self._buffer = ""
            stripped = buf.strip()
            if not stripped or stripped == _DONE_TOKEN:
                self._state = FirstLineFilterState.SILENT_SUPPRESS
            elif stripped.startswith(_HEADER_PREFIX):
                emitted = self._resolve_first_line(buf, "", has_newline=False)
            elif self._implicit_enabled and self._default_target is not None:
                self._state = FirstLineFilterState.STREAMING_AUTHORIZED
                self._target = self._default_target
                self._authorized_parts.append(buf)
                emitted = buf
            else:
                self._enter_violation("missing_addressing_header", buf)

        elif self._state == FirstLineFilterState.SILENT_SUPPRESS:
            trailing = "".join(self._suppressed_trailing_parts)
            if trailing.strip():
                self._enter_violation("trailing_content_after_done", trailing)

        if self._state == FirstLineFilterState.VIOLATION_HOLD and self._staged_draft is None:
            self._staged_draft = StagedDraft(
                draft_id=new_id("drf"),
                turn_id=self._turn_id,
                content=self.held_content,
                reason=self._violation_reason,
            )

        return emitted

    def _resolve_first_line(
        self,
        first_line: str,
        remainder: str,
        *,
        has_newline: bool,
    ) -> str:
        full = f"{first_line}\n{remainder}" if has_newline else first_line
        if len(first_line.encode("utf-8")) > self._max_header_bytes:
            return self._enter_violation("header_exceeded_max_bytes", full)

        stripped = first_line.strip()
        if stripped == _DONE_TOKEN:
            self._state = FirstLineFilterState.SILENT_SUPPRESS
            if remainder:
                self._suppressed_trailing_parts.append(remainder)
            return ""

        match = _ADDRESS_HEADER_RE.match(stripped)
        if match is not None:
            raw_target = match.group(1)
            resolved = self._authorized.get(raw_target)
            if resolved is None:
                return self._enter_violation("unauthorized_target", full)
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target = resolved
            if remainder:
                self._authorized_parts.append(remainder)
            return remainder

        if stripped.startswith(_HEADER_PREFIX):
            return self._enter_violation("invalid_addressing_header", full)

        if self._implicit_enabled and self._default_target is not None:
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target = self._default_target
            self._authorized_parts.append(full)
            return full

        return self._enter_violation("missing_addressing_header", full)

    def _enter_violation(self, reason: str, content: str) -> str:
        self._state = FirstLineFilterState.VIOLATION_HOLD
        self._violation_reason = reason
        self._buffer = ""
        if content:
            self._held_parts.append(content)
        return ""


class EgressGate:
    """Standalone egress mediator governing live deltas, tool steps, drafts, and commits.

    State & transaction caveats:
    - Maintains a single bounded LRU ``OrderedDict`` (``max_tracked_turns``)
      tracking each ``turn_id``'s ``TurnEgressState``, staged drafts, and draft
      delivery count. When ``redis`` is omitted, defaults to ``router.redis``.
    - All PG-writing methods follow a strict single ``auto_commit: bool = True``
      contract:
      - When ``auto_commit=True``, PostgreSQL commits BEFORE in-memory turn
        state transitions (e.g. ``FLUSHED``) and BEFORE Redis notifications are
        published, ensuring a failed commit leaves turn state intact and emits
        zero ghost events.
      - When ``auto_commit=False``, PostgreSQL is flushed without committing or
        publishing, and in-memory turn state advances immediately upon flush;
        if the caller subsequently rolls back the outer DB transaction, this
        in-memory state is NOT automatically reverted, so callers should use
        ``auto_commit=False`` only when the outer transaction commits atomically
        or abandon the ``turn_id`` on rollback.
    """

    def __init__(
        self,
        *,
        router: MessageRouter,
        redis: RedisClient | None = None,
        max_tracked_turns: int = 1024,
        max_drafts_per_turn: int = 5,
        max_draft_bytes: int = 256 * 1024,
    ) -> None:
        if max_tracked_turns < 1:
            raise ValueError("max_tracked_turns must be >= 1")
        if max_drafts_per_turn < 1:
            raise ValueError("max_drafts_per_turn must be >= 1")
        if max_draft_bytes < 1:
            raise ValueError("max_draft_bytes must be >= 1")

        self._router = router
        self._redis = redis if redis is not None else router.redis
        self._max_tracked_turns = max_tracked_turns
        self._max_drafts_per_turn = max_drafts_per_turn
        self._max_draft_bytes = max_draft_bytes
        self._turns: OrderedDict[str, _TurnRecord] = OrderedDict()

    @property
    def router(self) -> MessageRouter:
        """Underlying scoped ``MessageRouter``."""
        return self._router

    def get_turn_state(self, turn_id: str) -> TurnEgressState | None:
        """Return the tracked ``TurnEgressState`` for ``turn_id``, or ``None``."""
        rec = self._turns.get(turn_id)
        if rec is not None:
            self._turns.move_to_end(turn_id)
            return rec.state
        return None

    def _touch_or_create_turn(
        self,
        turn_id: str,
        *,
        state: TurnEgressState | None = None,
        default_state: TurnEgressState = TurnEgressState.HOLDING_FOR_TOOL,
    ) -> _TurnRecord:
        rec = self._turns.get(turn_id)
        if rec is None:
            rec = _TurnRecord(state=state if state is not None else default_state)
            self._turns[turn_id] = rec
        elif state is not None:
            rec.state = state
        self._turns.move_to_end(turn_id)
        while len(self._turns) > self._max_tracked_turns:
            self._turns.popitem(last=False)
        return rec

    def _ensure_not_terminal(self, turn_id: str, action: str) -> None:
        rec = self._turns.get(turn_id)
        if rec is not None and rec.state in (TurnEgressState.FLUSHED, TurnEgressState.ABORTED):
            raise ConflictError(
                f"Cannot {action} for turn '{turn_id}' in terminal state '{rec.state.value}'",
                code="invalid_state",
                details={"turn_id": turn_id, "state": rec.state.value},
            )

    async def publish(self, result: DeliveryResult | ExecutionStepResult) -> None:
        """Publish queued post-commit Redis notifications for a committed result."""
        await publish_notifications_best_effort(self._redis, result.post_commit_events)

    async def emit_text_delta(
        self,
        channel_id: str,
        thread_id: str,
        turn_id: str,
        delta: str,
        *,
        part_index: int = 0,
    ) -> bool:
        """Emit an ephemeral authorized text delta strictly to Redis ``channel_stream_key``.

        Performs zero PostgreSQL writes and allocates zero ``seq`` numbers.
        Rejects turns already in ``FLUSHED`` or ``ABORTED`` state.
        """
        self._ensure_not_terminal(turn_id, "emit text delta")
        self._touch_or_create_turn(turn_id, state=TurnEgressState.STREAMING_TEXT)
        if self._redis is None:
            return False
        frame = {
            "type": "ephemeral_delta",
            "channel_id": channel_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "part_index": part_index,
            "delta": {"kind": "text_delta", "text": delta},
        }
        try:
            await self._redis.publish_json(channel_stream_key(channel_id), frame)
        except Exception:
            logger.warning(
                "Failed to publish ephemeral text delta for turn %s on channel %s",
                turn_id,
                channel_id,
                exc_info=True,
            )
            return False
        return True

    def hold_for_tool(self, turn_id: str) -> TurnEgressState:
        """Transition a non-terminal turn into ``HOLDING_FOR_TOOL`` during tool execution."""
        self._ensure_not_terminal(turn_id, "hold for tool")
        return self._touch_or_create_turn(turn_id, state=TurnEgressState.HOLDING_FOR_TOOL).state

    async def emit_execution_step(
        self,
        session: AsyncSession,
        *,
        channel_id: str,
        thread_id: str,
        expected_token: int,
        turn_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        causation_message_id: str | None = None,
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> ExecutionStepResult:
        """Persist a fenced ``ThreadEvent`` and schedule live ``execution_step`` fan-out.

        Transitions the turn to ``HOLDING_FOR_TOOL``. When ``auto_commit=True``,
        commits ``session`` before advancing in-memory turn state and publishing
        to ``channel_stream_key`` and ``thread_events_key``; when
        ``auto_commit=False``, flushes only and returns notifications for
        caller-managed post-commit publication.
        """
        self._ensure_not_terminal(turn_id, "emit execution step")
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
        notifications = (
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
        if auto_commit:
            await session.commit()
        state = self._touch_or_create_turn(turn_id, state=TurnEgressState.HOLDING_FOR_TOOL).state
        result = ExecutionStepResult(
            event=event,
            state=state,
            post_commit_events=notifications,
        )
        if auto_commit:
            await self.publish(result)
        return result

    def stage_draft(
        self,
        turn_id: str,
        content: str,
        *,
        draft_id: str | None = None,
        reason: str | None = None,
    ) -> StagedDraft:
        """Stage a bounded turn-scoped draft for zero-rewrite ``deliver_draft`` recovery."""
        self._ensure_not_terminal(turn_id, "stage draft")
        if len(content.encode("utf-8")) > self._max_draft_bytes:
            raise ValueError(
                f"Staged draft exceeds max_draft_bytes ({self._max_draft_bytes} bytes)"
            )
        rec = self._touch_or_create_turn(turn_id, default_state=TurnEgressState.HOLDING_FOR_TOOL)
        draft = StagedDraft(
            draft_id=draft_id or new_id("drf"),
            turn_id=turn_id,
            content=content,
            reason=reason,
        )
        rec.staged_drafts[draft.draft_id] = draft
        return draft

    def get_staged_draft(self, turn_id: str, draft_id: str) -> StagedDraft | None:
        """Look up a staged draft by ``(turn_id, draft_id)``, or ``None``."""
        rec = self._turns.get(turn_id)
        if rec is None:
            return None
        return rec.staged_drafts.get(draft_id)

    def discard_draft(self, turn_id: str, draft_id: str) -> bool:
        """Discard a previously staged draft; returns ``True`` if it existed."""
        rec = self._turns.get(turn_id)
        if rec is None or draft_id not in rec.staged_drafts:
            return False
        del rec.staged_drafts[draft_id]
        return True

    async def deliver_draft(
        self,
        session: AsyncSession,
        *,
        channel_id: str,
        thread_id: str,
        turn_id: str,
        content: str | None = None,
        draft_id: str | None = None,
        to_kind: str = "channel",
        to_id: str | None = None,
        expected_token: int | None = None,
        metadata: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        message_kind: MessageKind = "chat",
        origin: MessageOrigin = "automation",
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Promote a staged ``draft_id`` or publish bounded direct draft ``content``.

        Enforces ``max_drafts_per_turn`` (``ConflictError(code="draft_limit_exceeded")``),
        ``max_draft_bytes`` (``ValueError``), and cross-channel authorization.
        """
        self._ensure_not_terminal(turn_id, "deliver draft")

        existing_rec = self._turns.get(turn_id)
        delivered_so_far = existing_rec.draft_delivery_count if existing_rec is not None else 0
        if delivered_so_far >= self._max_drafts_per_turn:
            raise ConflictError(
                f"Turn '{turn_id}' exceeded max_drafts_per_turn ({self._max_drafts_per_turn})",
                code="draft_limit_exceeded",
                details={
                    "turn_id": turn_id,
                    "max_drafts_per_turn": self._max_drafts_per_turn,
                },
            )

        if draft_id is not None and content is not None:
            raise ValueError("Specify either draft_id or content, not both")
        if draft_id is not None:
            staged = self.get_staged_draft(turn_id, draft_id)
            if staged is None:
                raise NotFoundError(
                    f"Staged draft '{draft_id}' not found for turn '{turn_id}'",
                    details={"turn_id": turn_id, "draft_id": draft_id},
                )
            body_text = staged.content
        elif content is not None:
            body_text = content
        else:
            raise ValueError("deliver_draft requires either draft_id or content")

        if len(body_text.encode("utf-8")) > self._max_draft_bytes:
            raise ValueError(
                f"Draft content exceeds max_draft_bytes ({self._max_draft_bytes} bytes)"
            )

        extra_meta = dict(metadata) if metadata is not None else {}
        if draft_id is not None:
            extra_meta["draft_id"] = draft_id

        result = await self._deliver_from_thread(
            session,
            source_channel_id=channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            to_kind=to_kind,
            to_id=to_id if to_id is not None else channel_id,
            content=MessageContent(text=body_text, attachments=attachments or ()),
            expected_token=expected_token,
            metadata=extra_meta,
            message_kind=message_kind,
            origin=origin,
            causation_id=causation_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            when=when,
            now=now,
        )

        if auto_commit:
            await session.commit()

        rec = self._touch_or_create_turn(turn_id, default_state=TurnEgressState.HOLDING_FOR_TOOL)
        rec.draft_delivery_count += 1
        if draft_id is not None:
            rec.staged_drafts.pop(draft_id, None)

        if auto_commit:
            await self.publish(result)
        return result

    async def reply_to(
        self,
        session: AsyncSession,
        *,
        source_channel_id: str,
        thread_id: str,
        turn_id: str,
        to_kind: str,
        to_id: str,
        content: str | MessageContent,
        expected_token: int | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        message_kind: MessageKind = "chat",
        origin: MessageOrigin = "automation",
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Synchronous tool egress enforcing cross-channel authorization and atomic mirroring."""
        self._ensure_not_terminal(turn_id, "reply_to")
        result = await self._deliver_from_thread(
            session,
            source_channel_id=source_channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            to_kind=to_kind,
            to_id=to_id,
            content=_normalize_content(content, attachments),
            expected_token=expected_token,
            metadata=metadata,
            message_kind=message_kind,
            origin=origin,
            causation_id=causation_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            when=when,
            now=now,
        )
        if auto_commit:
            await session.commit()
            await self.publish(result)
        return result

    async def commit_chat_message(
        self,
        session: AsyncSession,
        *,
        channel_id: str,
        thread_id: str,
        turn_id: str,
        content: str | MessageContent,
        metadata: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        to_kind: str = "channel",
        to_id: str | None = None,
        message_kind: MessageKind = "chat",
        origin: MessageOrigin = "automation",
        expected_token: int | None = None,
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Persist the turn's final chat message, route wakes, and transition turn to ``FLUSHED``.

        Injects ``turn_id`` into ``metadata_json`` so downstream WebSocket
        clients match the committed ``live_event`` to their ephemeral draft
        buffer and clear it cleanly.
        """
        self._ensure_not_terminal(turn_id, "commit chat message")
        result = await self._deliver_from_thread(
            session,
            source_channel_id=channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            to_kind=to_kind,
            to_id=to_id if to_id is not None else channel_id,
            content=_normalize_content(content, attachments),
            expected_token=expected_token,
            metadata=metadata,
            message_kind=message_kind,
            origin=origin,
            causation_id=causation_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            when=when,
            now=now,
        )

        if auto_commit:
            await session.commit()

        rec = self._touch_or_create_turn(turn_id, state=TurnEgressState.FLUSHED)
        rec.staged_drafts.clear()

        if auto_commit:
            await self.publish(result)
        return result

    async def abort_turn(
        self,
        channel_id: str,
        thread_id: str,
        turn_id: str,
        reason: str = "aborted",
    ) -> TurnEgressState:
        """Idempotently abort a non-flushed turn and broadcast terminal ``turn_aborted`` deltas.

        Raises ``ConflictError(code="invalid_state")`` if ``turn_id`` is already
        ``FLUSHED``. Returns ``TurnEgressState.ABORTED`` without republishing if
        already ``ABORTED``.
        """
        rec = self._turns.get(turn_id)
        if rec is not None and rec.state == TurnEgressState.FLUSHED:
            raise ConflictError(
                f"Cannot abort already-flushed turn '{turn_id}'",
                code="invalid_state",
                details={"turn_id": turn_id, "state": rec.state.value},
            )
        if rec is not None and rec.state == TurnEgressState.ABORTED:
            self._turns.move_to_end(turn_id)
            return TurnEgressState.ABORTED

        updated = self._touch_or_create_turn(turn_id, state=TurnEgressState.ABORTED)
        updated.staged_drafts.clear()

        frame = {
            "type": "ephemeral_delta",
            "channel_id": channel_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "part_index": 0,
            "delta": {"kind": "turn_aborted", "reason": reason},
        }
        await publish_notifications_best_effort(
            self._redis,
            (
                PostCommitNotification(topic=channel_stream_key(channel_id), payload=frame),
                PostCommitNotification(topic=thread_events_key(thread_id), payload=frame),
            ),
        )
        return TurnEgressState.ABORTED

    async def _deliver_from_thread(
        self,
        session: AsyncSession,
        *,
        source_channel_id: str,
        thread_id: str,
        turn_id: str,
        to_kind: str,
        to_id: str,
        content: MessageContent,
        expected_token: int | None,
        metadata: Mapping[str, Any] | None,
        message_kind: MessageKind,
        origin: MessageOrigin,
        causation_id: str | None,
        correlation_id: str | None,
        idempotency_key: str | None,
        when: DeliveryWhen,
        now: datetime | None,
    ) -> DeliveryResult:
        (
            target_channel_id,
            target_thread_id,
            mirror_source,
        ) = await self._resolve_and_authorize_target(
            session,
            source_channel_id=source_channel_id,
            thread_id=thread_id,
            to_kind=to_kind,
            to_id=to_id,
        )
        merged_meta = dict(metadata) if metadata is not None else {}
        merged_meta["turn_id"] = turn_id

        return await self._router.deliver(
            session,
            DeliverInput(
                channel_id=target_channel_id,
                from_actor=ActorRef(kind="thread", id=thread_id),
                to_actor=ActorRef(kind=to_kind, id=to_id),
                content=content,
                message_kind=message_kind,
                origin=origin,
                when=when,
                idempotency_key=idempotency_key,
                causation_id=causation_id,
                correlation_id=correlation_id,
                metadata=merged_meta,
                target_thread_id=target_thread_id,
                expected_thread_fencing=(
                    (thread_id, expected_token) if expected_token is not None else None
                ),
                mirror_source_channel_id=mirror_source,
            ),
            now=now,
        )

    async def _resolve_and_authorize_target(
        self,
        session: AsyncSession,
        *,
        source_channel_id: str,
        thread_id: str,
        to_kind: str,
        to_id: str,
    ) -> tuple[str, str | None, str | None]:
        """Resolve ``(target_channel_id, target_thread_id, mirror_source_channel_id)``.

        Uses scalar selects (avoiding unlocked ORM identity-map caching ahead
        of ``FOR UPDATE`` locks in ``repositories``) and enforces Design 03
        §4.3: cross-channel delivery requires matching ``namespace`` AND an
        explicit ``external_sender`` entry in ``voltagent_channel_members``.
        """
        sender_row = (
            await session.execute(
                select(col(Thread.channel_id), col(Thread.namespace)).where(
                    col(Thread.thread_id) == thread_id
                )
            )
        ).one_or_none()
        if sender_row is None:
            raise NotFoundError(
                f"Thread '{thread_id}' not found",
                details={"thread_id": thread_id},
            )
        sender_channel_id, sender_namespace = sender_row
        if sender_channel_id != source_channel_id:
            raise ConflictError(
                f"Thread '{thread_id}' belongs to Channel '{sender_channel_id}', "
                f"not '{source_channel_id}'",
                code="invalid_state",
                details={
                    "thread_id": thread_id,
                    "source_channel_id": source_channel_id,
                    "thread_channel_id": sender_channel_id,
                },
            )

        if to_kind == "channel":
            target_channel_id = to_id
            target_thread_id: str | None = None
        elif to_kind == "thread":
            target_row = (
                await session.execute(
                    select(col(Thread.thread_id), col(Thread.channel_id)).where(
                        col(Thread.thread_id) == to_id
                    )
                )
            ).one_or_none()
            if target_row is None:
                raise NotFoundError(
                    f"Target Thread '{to_id}' not found",
                    details={"thread_id": to_id},
                )
            target_thread_id, target_channel_id = target_row
        elif to_kind == "external_actor":
            return source_channel_id, None, None
        else:
            raise ValueError(f"Unsupported recipient kind '{to_kind}'")

        if target_channel_id == source_channel_id:
            return target_channel_id, target_thread_id, None

        target_namespace = (
            await session.execute(
                select(col(Channel.namespace)).where(col(Channel.channel_id) == target_channel_id)
            )
        ).scalar_one_or_none()
        if target_namespace is None:
            raise NotFoundError(
                f"Target Channel '{target_channel_id}' not found",
                details={"channel_id": target_channel_id},
            )
        if target_namespace != sender_namespace:
            raise ForbiddenError(
                f"Thread '{thread_id}' cannot send across namespaces "
                f"('{sender_namespace}' -> '{target_namespace}')",
                code="cross_namespace_forbidden",
                details={
                    "thread_id": thread_id,
                    "source_namespace": sender_namespace,
                    "target_namespace": target_namespace,
                },
            )

        edge_exists = (
            await session.execute(
                select(col(ChannelMember.channel_id)).where(
                    col(ChannelMember.channel_id) == target_channel_id,
                    col(ChannelMember.actor_kind) == "thread",
                    col(ChannelMember.actor_id) == thread_id,
                    col(ChannelMember.role) == "external_sender",
                )
            )
        ).scalar_one_or_none()
        if edge_exists is None:
            raise ForbiddenError(
                f"Thread '{thread_id}' lacks external_sender authorization on "
                f"Channel '{target_channel_id}'",
                code="cross_channel_forbidden",
                details={
                    "thread_id": thread_id,
                    "source_channel_id": source_channel_id,
                    "target_channel_id": target_channel_id,
                },
            )

        return target_channel_id, target_thread_id, source_channel_id


def _normalize_content(
    content: str | MessageContent,
    attachments: Sequence[Mapping[str, Any]] | None,
) -> MessageContent:
    if isinstance(content, MessageContent):
        if attachments is not None:
            merged = [*content.attachments, *attachments]
            return MessageContent(text=content.text, attachments=merged)
        return content
    return MessageContent(text=content, attachments=attachments or ())


__all__ = [
    "EgressGate",
    "ExecutionStepResult",
    "FirstLineFilterState",
    "StagedDraft",
    "TurnEgressState",
    "TurnStreamFilter",
    "is_implicit_default_eligible",
]
