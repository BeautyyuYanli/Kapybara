"""Harness-agnostic standalone ``EgressGate`` and 4-state first-line stream filter.

Implements Design 03 §1–3 between Thread Loops (Pydantic AI or Machine-hosted
OAR harnesses) and ``MessageRouter``:

- **4-state turn lifecycle (``TurnEgressState``)**: Tracks per-turn state,
  staged drafts, draft delivery counts, and ``streamed_channel_ids`` in a single
  bounded LRU ``OrderedDict`` (``max_tracked_turns``, default 1024) across
  ``STREAMING_TEXT``, ``HOLDING_FOR_TOOL``, ``FLUSHED`` (terminal), and
  ``ABORTED`` (terminal).
- **4-state first-line addressing filter (``TurnStreamFilter``)**: Governs
  direct plain-text output strictly to authorized Channels
  (``authorized_channel_ids``) with an optional turn-scoped
  ``default_channel_id``. Transitions across ``HEADER_BUFFERING``,
  ``STREAMING_AUTHORIZED``, ``SILENT_SUPPRESS``, and ``VIOLATION_HOLD`` with a
  128-byte UTF-8 header bound, ``@to: channel:<id>`` verification and header
  stripping, exact ``DONE`` suppression, and verbatim ``StagedDraft`` capture
  on violations.
- **Write-ahead transaction discipline**: ``emit_text_delta`` writes strictly to
  Redis (both ``channel_stream_key`` and ``thread_events_key``) with zero PG
  writes and zero ``seq`` allocation. Every PG-writing method
  (``emit_execution_step``, ``deliver_draft``, ``reply_to``,
  ``commit_chat_message``) requires non-optional ``expected_token: int`` and
  accepts ``auto_commit: bool = True``: when ``True``, PostgreSQL commits
  BEFORE in-memory turn state advances and BEFORE Redis notifications publish.
- **Pure-Channel Thread egress & atomic transcript**: All Thread outbound
  messages target a joined writable ``Channel`` via ``MessageRouter.deliver``
  and atomically persist a fenced ``transcript_output`` ``ThreadEvent`` (plus
  an ``auto_wake_blocked`` ``ThreadEvent`` when any wake target is blocked by
  anti-loop credits/pause) inside the same transaction.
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

from kaly.storage import repositories
from kaly.storage.errors import ConflictError, NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import DeliveryWhen, MessageOrigin, ThreadEvent
from kaly.storage.redis import (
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
    build_thread_event_notifications,
    publish_notifications_best_effort,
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
    streamed_channel_ids: set[str] = field(default_factory=set)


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
        return all(ch in (" ", "\t", "\r", "\n") for ch in rest)
    return False


class TurnStreamFilter:
    """Standalone 4-state first-line addressing filter for direct plain-text harness output.

    Accepts strictly ``authorized_channel_ids`` and an optional
    ``default_channel_id`` (which must belong to ``authorized_channel_ids`` when
    set):
    - When ``default_channel_id is not None``, transitions to
      ``STREAMING_AUTHORIZED(default_channel_id)`` as soon as leading tokens
      cannot form ``@to:`` or ``DONE``.
    - When ``default_channel_id is None``, requires explicit
      ``@to: channel:<id>`` (with ``<id> in authorized_channel_ids``) or exact
      ``DONE``.
    - Exposes ``target_channel_id: str | None`` once authorized.
    """

    def __init__(
        self,
        *,
        turn_id: str,
        authorized_channel_ids: Collection[str],
        default_channel_id: str | None = None,
        max_header_bytes: int = _DEFAULT_MAX_HEADER_BYTES,
    ) -> None:
        authorized = frozenset(authorized_channel_ids)
        if default_channel_id is not None and default_channel_id not in authorized:
            raise ValueError(
                f"default_channel_id '{default_channel_id}' must be in authorized_channel_ids"
            )
        self._turn_id = turn_id
        self._authorized_channel_ids = authorized
        self._default_channel_id = default_channel_id
        self._max_header_bytes = max(1, max_header_bytes)

        self._state: FirstLineFilterState = FirstLineFilterState.HEADER_BUFFERING
        self._target_channel_id: str | None = None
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
    def target_channel_id(self) -> str | None:
        """Authorized target ``channel_id`` once in ``STREAMING_AUTHORIZED``, else ``None``."""
        return self._target_channel_id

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

        if self._default_channel_id is not None and not _could_be_header_or_done_prefix(
            self._buffer
        ):
            released = self._buffer
            self._buffer = ""
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_channel_id = self._default_channel_id
            self._authorized_parts.append(released)
            return released

        if len(self._buffer.encode("utf-8")) > self._max_header_bytes:
            return self._enter_violation("header_exceeded_max_bytes", self._buffer)

        return ""

    def finish(self) -> str:
        """Finalize stream processing at turn end and return any remaining authorized text."""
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
            elif self._default_channel_id is not None:
                self._state = FirstLineFilterState.STREAMING_AUTHORIZED
                self._target_channel_id = self._default_channel_id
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
            if not raw_target.startswith("channel:"):
                return self._enter_violation("unauthorized_target", full)
            channel_id = raw_target.removeprefix("channel:")
            if not channel_id or channel_id not in self._authorized_channel_ids:
                return self._enter_violation("unauthorized_target", full)
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_channel_id = channel_id
            if remainder:
                self._authorized_parts.append(remainder)
            return remainder

        if stripped.startswith(_HEADER_PREFIX):
            return self._enter_violation("invalid_addressing_header", full)

        if self._default_channel_id is not None:
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_channel_id = self._default_channel_id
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
      tracking each ``turn_id``'s ``TurnEgressState``, staged drafts, draft
      delivery count, and ``streamed_channel_ids``.
    - All PG-writing methods require non-optional ``expected_token: int`` and
      follow a strict ``auto_commit: bool = True`` contract: when ``True``,
      PostgreSQL commits BEFORE in-memory turn state transitions and BEFORE
      Redis notifications publish.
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
        """Underlying homogeneous ``MessageRouter``."""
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
        """Emit an ephemeral authorized text delta to both channel and thread Redis streams.

        Records ``channel_id`` in ``_TurnRecord.streamed_channel_ids`` so
        ``reset_draft`` and ``abort_turn`` automatically clean up all streamed
        targets. Performs zero PostgreSQL writes and allocates zero ``seq``.
        """
        self._ensure_not_terminal(turn_id, "emit text delta")
        rec = self._touch_or_create_turn(turn_id, state=TurnEgressState.STREAMING_TEXT)
        rec.streamed_channel_ids.add(channel_id)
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
        published_any = False
        for topic in (channel_stream_key(channel_id), thread_events_key(thread_id)):
            try:
                await self._redis.publish_json(topic, frame)
                published_any = True
            except Exception:
                logger.warning(
                    "Failed to publish ephemeral text delta for turn %s to %s",
                    turn_id,
                    topic,
                    exc_info=True,
                )
        return published_any

    def hold_for_tool(self, turn_id: str) -> TurnEgressState:
        """Transition a non-terminal turn into ``HOLDING_FOR_TOOL`` during tool execution."""
        self._ensure_not_terminal(turn_id, "hold for tool")
        return self._touch_or_create_turn(turn_id, state=TurnEgressState.HOLDING_FOR_TOOL).state

    async def emit_execution_step(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        expected_token: int,
        turn_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        origin_channel_id: str | None = None,
        causation_message_id: str | None = None,
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> ExecutionStepResult:
        """Persist a fenced ``ThreadEvent`` and schedule live Redis fan-out.

        Always publishes ``live_event`` to ``thread_events_key(thread_id)``.
        Fans out ``execution_step`` to ``channel_stream_key(origin_channel_id)``
        ONLY when ``origin_channel_id is not None`` and ``event_type`` is not a
        ``transcript_*`` event.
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
        notes = build_thread_event_notifications(
            event,
            channel_id=origin_channel_id,
            causation_message_id=causation_message_id,
            turn_id=turn_id,
        )

        if auto_commit:
            await session.commit()
        state = self._touch_or_create_turn(turn_id, state=TurnEgressState.HOLDING_FOR_TOOL).state
        result = ExecutionStepResult(
            event=event,
            state=state,
            post_commit_events=tuple(notes),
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
        target_channel_id: str,
        thread_id: str,
        turn_id: str,
        expected_token: int,
        content: str | None = None,
        draft_id: str | None = None,
        mentions: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        origin: MessageOrigin = "automation",
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Promote a staged ``draft_id`` or publish direct draft ``content`` to a Channel."""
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
            target_channel_id=target_channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            expected_token=expected_token,
            content=MessageContent(text=body_text, attachments=attachments or ()),
            mentions=mentions,
            metadata=extra_meta,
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
        target_channel_id: str,
        thread_id: str,
        turn_id: str,
        expected_token: int,
        content: str | MessageContent,
        mentions: Sequence[str] = (),
        attachments: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        origin: MessageOrigin = "automation",
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Synchronous tool egress posting strictly to a joined writable ``Channel``."""
        self._ensure_not_terminal(turn_id, "reply_to")
        result = await self._deliver_from_thread(
            session,
            target_channel_id=target_channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            expected_token=expected_token,
            content=_normalize_content(content, attachments),
            mentions=mentions,
            metadata=metadata,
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
        target_channel_id: str,
        thread_id: str,
        turn_id: str,
        expected_token: int,
        content: str | MessageContent,
        mentions: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        origin: MessageOrigin = "automation",
        causation_id: str | None = None,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        when: DeliveryWhen = "now",
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> DeliveryResult:
        """Persist the turn's final message, record transcript, and transition to ``FLUSHED``."""
        self._ensure_not_terminal(turn_id, "commit chat message")
        result = await self._deliver_from_thread(
            session,
            target_channel_id=target_channel_id,
            thread_id=thread_id,
            turn_id=turn_id,
            expected_token=expected_token,
            content=_normalize_content(content, attachments),
            mentions=mentions,
            metadata=metadata,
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
        rec.streamed_channel_ids.clear()

        if auto_commit:
            await self.publish(result)
        return result

    async def _broadcast_ephemeral_delta(
        self,
        *,
        thread_id: str,
        turn_id: str,
        channel_ids: Sequence[str],
        delta: Mapping[str, Any],
    ) -> None:
        delta_payload = dict(delta)
        notifications: list[PostCommitNotification] = [
            PostCommitNotification(
                topic=thread_events_key(thread_id),
                payload={
                    "type": "ephemeral_delta",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "part_index": 0,
                    "delta": delta_payload,
                },
            )
        ]
        for cid in channel_ids:
            notifications.append(
                PostCommitNotification(
                    topic=channel_stream_key(cid),
                    payload={
                        "type": "ephemeral_delta",
                        "channel_id": cid,
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "part_index": 0,
                        "delta": delta_payload,
                    },
                )
            )
        await publish_notifications_best_effort(self._redis, notifications)

    async def reset_draft(
        self,
        thread_id: str,
        turn_id: str,
        *,
        reason: str = "tool_call",
    ) -> None:
        """Broadcast ``draft_reset`` to the Thread stream and every streamed Channel this turn."""
        rec = self._turns.get(turn_id)
        streamed_channels = sorted(rec.streamed_channel_ids) if rec is not None else []
        if rec is not None:
            rec.streamed_channel_ids.clear()

        await self._broadcast_ephemeral_delta(
            thread_id=thread_id,
            turn_id=turn_id,
            channel_ids=streamed_channels,
            delta={"kind": "draft_reset", "reason": reason},
        )

    async def abort_turn(
        self,
        thread_id: str,
        turn_id: str,
        reason: str = "aborted",
    ) -> TurnEgressState:
        """Idempotently abort a non-flushed turn and broadcast ``turn_aborted`` deltas.

        Publishes to ``thread_events_key(thread_id)`` and every ``channel_id``
        recorded in ``_TurnRecord.streamed_channel_ids``.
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

        streamed_channels = sorted(rec.streamed_channel_ids) if rec is not None else []
        updated = self._touch_or_create_turn(turn_id, state=TurnEgressState.ABORTED)
        updated.staged_drafts.clear()
        updated.streamed_channel_ids.clear()

        await self._broadcast_ephemeral_delta(
            thread_id=thread_id,
            turn_id=turn_id,
            channel_ids=streamed_channels,
            delta={"kind": "turn_aborted", "reason": reason},
        )
        return TurnEgressState.ABORTED

    async def _deliver_from_thread(
        self,
        session: AsyncSession,
        *,
        target_channel_id: str,
        thread_id: str,
        turn_id: str,
        expected_token: int,
        content: MessageContent,
        mentions: Sequence[str],
        metadata: Mapping[str, Any] | None,
        origin: MessageOrigin,
        causation_id: str | None,
        correlation_id: str | None,
        idempotency_key: str | None,
        when: DeliveryWhen,
        now: datetime | None,
    ) -> DeliveryResult:
        merged_meta = dict(metadata) if metadata is not None else {}
        merged_meta["turn_id"] = turn_id

        result = await self._router.deliver(
            session,
            DeliverInput(
                channel_id=target_channel_id,
                from_actor=ActorRef(kind="thread", id=thread_id),
                content=content,
                origin=origin,
                when=when,
                idempotency_key=idempotency_key,
                causation_id=causation_id,
                correlation_id=correlation_id,
                metadata=merged_meta,
                mentions=mentions,
                expected_thread_fencing=(thread_id, expected_token),
            ),
            now=now,
        )
        if not result.created:
            return result

        msg = result.message
        extra_notifications: list[PostCommitNotification] = []

        transcript_event = await repositories.append_thread_event(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            event_type="transcript_output",
            turn_id=turn_id,
            causation_message_id=msg.message_id,
            payload_json={
                "channel_id": msg.channel_id,
                "channel_message_id": msg.message_id,
                "channel_seq": msg.seq,
                "mentions": list(msg.mentions),
                "text": msg.body_text,
                "attachments": [dict(a) for a in msg.attachments_json],
            },
            now=now,
        )
        extra_notifications.extend(
            build_thread_event_notifications(transcript_event, turn_id=turn_id)
        )

        if result.blocked_threads:
            blocked_event = await repositories.append_thread_event(
                session,
                thread_id=thread_id,
                expected_token=expected_token,
                event_type="auto_wake_blocked",
                turn_id=turn_id,
                causation_message_id=msg.message_id,
                payload_json={
                    "channel_id": target_channel_id,
                    "blocked_threads": [b.to_dict() for b in result.blocked_threads],
                },
                now=now,
            )
            extra_notifications.extend(
                build_thread_event_notifications(
                    blocked_event,
                    channel_id=target_channel_id,
                    causation_message_id=msg.message_id,
                    turn_id=turn_id,
                )
            )

        return DeliveryResult(
            message=result.message,
            created=result.created,
            deliveries=result.deliveries,
            woken_thread_ids=result.woken_thread_ids,
            blocked_threads=result.blocked_threads,
            budget_hints=result.budget_hints,
            post_commit_events=(*result.post_commit_events, *extra_notifications),
        )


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
]
