"""``SwitchboardEgressGate``, 4-state ``SourceStreamFilter``, and ``DirectSwitchboardSink``.

Isolation invariant:
- Zero imports of ``kaly.loop``, ``kaly.member``, ``kaly.egress``, or ``Channel``
  models. Downstream sinks (such as ``DirectSwitchboardSink`` and external
  ``ChannelSwitchboardSink``) plug in via ``SwitchboardReplySink``.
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

from kaly.spi.protocols import ActorCallbackSink
from kaly.storage.errors import ConflictError, ForbiddenError, NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import SwitchboardSource
from kaly.storage.redis import (
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
    thread_events_key,
)

from .models import (
    ExecutionStepSink,
    PostCommitCallback,
    SwitchboardDeltaKind,
    SwitchboardMessageContent,
    SwitchboardReplyReceipt,
    SwitchboardReplySink,
)

logger = logging.getLogger(__name__)

_HEADER_PREFIX = "@to:"
_DONE_TOKEN = "DONE"
_ADDRESS_HEADER_RE = re.compile(r"^@to:\s*(\S+)\s*$")
_DEFAULT_MAX_HEADER_BYTES = 128


class TurnEgressState(StrEnum):
    """Four-state lifecycle governing egress streaming and commits for a single stream/turn."""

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


@dataclass
class _StreamRecord:
    """Consolidated per-stream egress state stored inside ``SwitchboardEgressGate``'s LRU."""

    state: TurnEgressState
    staged_drafts: dict[str, StagedDraft] = field(default_factory=dict)
    draft_delivery_count: int = 0
    streamed_sources: dict[str, SwitchboardSource] = field(default_factory=dict)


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


class SourceStreamFilter:
    """Standalone 4-state first-line addressing filter over ``Switchboard v1`` ``source_id``s.

    Accepts strictly ``authorized_source_ids`` (writable bound sources on the
    Endpoint) and an optional ``default_source_id`` (present ONLY when the
    Endpoint has a sole writable source):
    - When ``default_source_id is not None``, transitions to
      ``STREAMING_AUTHORIZED(default_source_id)`` as soon as leading bytes cannot
      form ``@to:`` or ``DONE``.
    - When ``default_source_id is None``, requires explicit ``@to: <source_id>``
      matching an authorized writable source or standalone ``DONE``.
    """

    def __init__(
        self,
        *,
        turn_id: str,
        authorized_source_ids: Collection[str],
        default_source_id: str | None = None,
        max_header_bytes: int = _DEFAULT_MAX_HEADER_BYTES,
    ) -> None:
        authorized = frozenset(authorized_source_ids)
        if default_source_id is not None and default_source_id not in authorized:
            raise ValueError(
                f"default_source_id '{default_source_id}' must be in authorized_source_ids"
            )
        self._turn_id = turn_id
        self._authorized_source_ids = authorized
        self._default_source_id = default_source_id
        self._max_header_bytes = max(1, max_header_bytes)

        self._state: FirstLineFilterState = FirstLineFilterState.HEADER_BUFFERING
        self._target_source_id: str | None = None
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
    def target_source_id(self) -> str | None:
        """Authorized target ``source_id`` once in ``STREAMING_AUTHORIZED``, else ``None``."""
        return self._target_source_id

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
        """Ingest one incremental text delta and return authorized output text to stream."""
        if self._finished:
            raise ConflictError(
                f"SourceStreamFilter for turn '{self._turn_id}' is already finished",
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

        if self._default_source_id is not None and not _could_be_header_or_done_prefix(
            self._buffer
        ):
            released = self._buffer
            self._buffer = ""
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_source_id = self._default_source_id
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
            elif self._default_source_id is not None:
                self._state = FirstLineFilterState.STREAMING_AUTHORIZED
                self._target_source_id = self._default_source_id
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
            target_source = match.group(1)
            if not target_source or target_source not in self._authorized_source_ids:
                return self._enter_violation("unauthorized_target", full)
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_source_id = target_source
            if remainder:
                self._authorized_parts.append(remainder)
            return remainder

        if stripped.startswith(_HEADER_PREFIX):
            return self._enter_violation("invalid_addressing_header", full)

        if self._default_source_id is not None:
            self._state = FirstLineFilterState.STREAMING_AUTHORIZED
            self._target_source_id = self._default_source_id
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


def _endpoint_thread_topic(endpoint_id: str) -> tuple[str | None, str | None]:
    """Return ``(thread_id, thread_events_key(thread_id))`` for ``thread:<id>`` endpoints."""
    kind, sep, cid = endpoint_id.partition(":")
    if sep and kind == "thread" and cid:
        return cid, thread_events_key(cid)
    return None, None


async def _publish_endpoint_ephemeral_delta(
    redis: RedisClient | None,
    endpoint_id: str,
    *,
    stream_id: str,
    part_index: int,
    kind: SwitchboardDeltaKind,
    source_id: str | None = None,
    text: str | None = None,
    reason: str | None = None,
) -> bool:
    """Publish one ``ephemeral_delta`` frame onto ``thread_events_key`` (zero PG writes)."""
    if redis is None:
        return False
    thread_id, topic = _endpoint_thread_topic(endpoint_id)
    if topic is None:
        return False
    delta_obj: dict[str, Any] = {"kind": kind}
    if text is not None:
        delta_obj["text"] = text
    if reason is not None:
        delta_obj["reason"] = reason
    frame: dict[str, Any] = {
        "type": "ephemeral_delta",
        "endpoint_id": endpoint_id,
        "thread_id": thread_id,
        "turn_id": stream_id,
        "stream_id": stream_id,
        "part_index": part_index,
        "delta": delta_obj,
    }
    if source_id is not None:
        frame["source_id"] = source_id
    return (
        await publish_notifications_best_effort(
            redis,
            [PostCommitNotification(topic=topic, payload=frame)],
        )
        > 0
    )


class DirectSwitchboardSink:
    """Built-in ``SwitchboardReplySink`` for ``sink_kind="direct"`` (zero ``Channel`` involvement).

    Publishes ``ephemeral_delta`` frames carrying ``(endpoint_id, source_id,
    stream_id, delta)`` onto ``thread_events_key`` and emits durable
    ``switchboard_reply`` notifications onto ``thread_events_key`` plus any
    configured ``ActorCallbackSink`` (executed via ``post_commit_callbacks``
    after PostgreSQL commit).
    """

    def __init__(
        self,
        *,
        redis: RedisClient | None = None,
        actor_callbacks: ActorCallbackSink | None = None,
    ) -> None:
        self._redis = redis
        self._actor_callbacks = actor_callbacks

    async def on_delta(
        self,
        endpoint_id: str,
        source: SwitchboardSource,
        *,
        stream_id: str,
        part_index: int,
        kind: SwitchboardDeltaKind,
        text: str | None = None,
        reason: str | None = None,
    ) -> bool:
        return await _publish_endpoint_ephemeral_delta(
            self._redis,
            endpoint_id,
            stream_id=stream_id,
            part_index=part_index,
            kind=kind,
            source_id=source.source_id,
            text=text,
            reason=reason,
        )

    async def on_reply(
        self,
        session: AsyncSession,
        endpoint_id: str,
        source: SwitchboardSource,
        *,
        stream_id: str,
        content: SwitchboardMessageContent,
        sink_context: Mapping[str, Any],
        idempotency_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        expected_fencing_token: int | None = None,
        now: datetime | None = None,
    ) -> SwitchboardReplyReceipt:
        del session, sink_context, expected_fencing_token
        ts = now if now is not None else datetime.now(UTC)
        reply_id = new_id("srep")
        payload_dict: dict[str, Any] = {
            "type": "switchboard_reply",
            "reply_id": reply_id,
            "endpoint_id": endpoint_id,
            "source_id": source.source_id,
            "stream_id": stream_id,
            "idempotency_key": idempotency_key,
            "content": {
                "text": content.text,
                "attachments": [dict(a) for a in content.attachments],
            },
            "metadata": dict(metadata) if metadata is not None else {},
            "created_at": ts.isoformat(),
        }
        notifications: list[PostCommitNotification] = []
        thread_id, topic = _endpoint_thread_topic(endpoint_id)
        if topic is not None:
            payload_dict["thread_id"] = thread_id
            notifications.append(PostCommitNotification(topic=topic, payload=payload_dict))

        callbacks: list[PostCommitCallback] = []
        if self._actor_callbacks is not None:
            sink = self._actor_callbacks
            cb_payload = dict(payload_dict)

            async def _emit_cb() -> None:
                await sink.emit(
                    event_type="switchboard_reply",
                    payload=cb_payload,
                )

            callbacks.append(_emit_cb)

        return SwitchboardReplyReceipt(
            source_id=source.source_id,
            sink_kind="direct",
            committed_text=content.text,
            external_message_id=reply_id,
            created=True,
            details={"reply_id": reply_id, "source_id": source.source_id},
            post_commit_events=tuple(notifications),
            post_commit_callbacks=tuple(callbacks),
        )


def _normalize_content(
    content: str | SwitchboardMessageContent,
    attachments: Sequence[Mapping[str, Any]] | None,
) -> SwitchboardMessageContent:
    if isinstance(content, SwitchboardMessageContent):
        if attachments is not None:
            return SwitchboardMessageContent(
                text=content.text,
                attachments=[*content.attachments, *attachments],
            )
        return content
    return SwitchboardMessageContent(text=content, attachments=attachments or ())


class SwitchboardEgressGate:
    """Standalone egress gate mediating deltas, drafts, and replies across registered sinks.

    Contracts:
    - **Transaction discipline (`auto_commit`)**: ``reply``, ``deliver_draft``,
      and ``commit_chat_message`` default to ``auto_commit=True`` (committing
      ``session`` and immediately calling ``publish_receipt``). When callers
      pass ``auto_commit=False`` to bundle extra writes (such as
      ``reply_committed`` ``ThreadEvent`` rows) into the same transaction, they
      MUST commit ``session`` first and then call ``await gate.publish_receipt(receipt)``
      so uncommitted ghost events never leak to Redis or callbacks.
    - **Bounded per-stream state**: Active stream records are retained in an
      ``OrderedDict`` LRU bounded by ``max_tracked_turns``; per-turn draft
      deliveries are capped by ``max_drafts_per_turn`` (``409 draft_limit_exceeded``)
      and ``max_draft_bytes`` (UTF-8 byte length).
    - **Dual delta publication**: For non-``direct`` sinks (e.g. ``channel``),
      ``emit_text_delta`` / ``reset_draft`` / ``abort_turn`` forward to the
      registered sink AND mirror one ``ephemeral_delta`` frame onto the
      endpoint's ``thread_events_key`` without double-emitting when a
      ``DirectSwitchboardSink`` already published to that topic.
    """

    def __init__(
        self,
        *,
        redis: RedisClient | None = None,
        sinks: Mapping[str, SwitchboardReplySink] | None = None,
        actor_callbacks: ActorCallbackSink | None = None,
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

        self._redis = redis
        self._sinks: dict[str, SwitchboardReplySink] = {
            "direct": DirectSwitchboardSink(redis=redis, actor_callbacks=actor_callbacks),
        }
        if sinks is not None:
            self._sinks.update(sinks)
        self._max_tracked_turns = max_tracked_turns
        self._max_drafts_per_turn = max_drafts_per_turn
        self._max_draft_bytes = max_draft_bytes
        self._turns: OrderedDict[str, _StreamRecord] = OrderedDict()

    @property
    def redis(self) -> RedisClient | None:
        """Optional ``RedisClient`` used for post-commit Pub/Sub fan-out."""
        return self._redis

    def register_sink(self, sink_kind: str, sink: SwitchboardReplySink) -> None:
        """Register or replace a ``SwitchboardReplySink`` for ``sink_kind``."""
        self._sinks[sink_kind] = sink

    def get_sink(self, sink_kind: str) -> SwitchboardReplySink | None:
        """Look up the registered ``SwitchboardReplySink`` for ``sink_kind``, or ``None``."""
        return self._sinks.get(sink_kind)

    def get_turn_state(self, stream_id: str) -> TurnEgressState | None:
        """Return the tracked ``TurnEgressState`` for ``stream_id``, or ``None``."""
        rec = self._turns.get(stream_id)
        if rec is not None:
            self._turns.move_to_end(stream_id)
            return rec.state
        return None

    def _touch_or_create(
        self,
        stream_id: str,
        *,
        state: TurnEgressState | None = None,
        default_state: TurnEgressState = TurnEgressState.HOLDING_FOR_TOOL,
    ) -> _StreamRecord:
        rec = self._turns.get(stream_id)
        if rec is None:
            rec = _StreamRecord(state=state if state is not None else default_state)
            self._turns[stream_id] = rec
        elif state is not None:
            rec.state = state
        self._turns.move_to_end(stream_id)
        while len(self._turns) > self._max_tracked_turns:
            self._turns.popitem(last=False)
        return rec

    def _ensure_not_terminal(self, stream_id: str, action: str) -> None:
        rec = self._turns.get(stream_id)
        if rec is not None and rec.state in (TurnEgressState.FLUSHED, TurnEgressState.ABORTED):
            raise ConflictError(
                f"Cannot {action} for stream '{stream_id}' in terminal state '{rec.state.value}'",
                code="invalid_state",
                details={"stream_id": stream_id, "state": rec.state.value},
            )

    async def publish_receipt(self, receipt: SwitchboardReplyReceipt) -> None:
        """Publish queued post-commit Redis notifications and callbacks for a committed receipt."""
        await publish_notifications_best_effort(self._redis, receipt.post_commit_events)
        for cb in receipt.post_commit_callbacks:
            try:
                await cb()
            except Exception:
                logger.warning(
                    "Post-commit callback failed for Switchboard reply on %s",
                    receipt.source_id,
                    exc_info=True,
                )

    def build_execution_step_notifications(
        self,
        endpoint_id: str,
        source: SwitchboardSource | None,
        *,
        event_dict: Mapping[str, Any],
        thread_seq: int,
        turn_id: str | None,
        causation_message_id: str | None,
    ) -> tuple[PostCommitNotification, ...]:
        """Delegate optional downstream execution-step fan-out to ``ExecutionStepSink``."""
        if source is None:
            return ()
        sink = self._sinks.get(source.sink_kind)
        if not isinstance(sink, ExecutionStepSink):
            return ()
        notes = sink.build_execution_step_notifications(
            endpoint_id=endpoint_id,
            source=source,
            event_dict=event_dict,
            thread_seq=thread_seq,
            turn_id=turn_id,
            causation_message_id=causation_message_id,
        )
        return tuple(notes)

    async def emit_text_delta(
        self,
        endpoint_id: str,
        source: SwitchboardSource,
        stream_id: str,
        delta: str,
        *,
        part_index: int = 0,
    ) -> bool:
        """Emit an ephemeral ``text_delta`` to ``source``'s registered sink (zero PG writes)."""
        self._ensure_not_terminal(stream_id, "emit text delta")
        rec = self._touch_or_create(stream_id, state=TurnEgressState.STREAMING_TEXT)
        rec.streamed_sources[source.source_id] = source

        sink = self._sinks.get(source.sink_kind)
        published_sink = False
        if sink is not None:
            published_sink = await sink.on_delta(
                endpoint_id,
                source,
                stream_id=stream_id,
                part_index=part_index,
                kind="text_delta",
                text=delta,
            )

        published_endpoint = False
        if source.sink_kind != "direct":
            published_endpoint = await _publish_endpoint_ephemeral_delta(
                self._redis,
                endpoint_id,
                stream_id=stream_id,
                part_index=part_index,
                kind="text_delta",
                source_id=source.source_id,
                text=delta,
            )
        return published_sink or published_endpoint

    def hold_for_tool(self, stream_id: str) -> TurnEgressState:
        """Transition a non-terminal stream into ``HOLDING_FOR_TOOL`` during tool execution."""
        self._ensure_not_terminal(stream_id, "hold for tool")
        return self._touch_or_create(stream_id, state=TurnEgressState.HOLDING_FOR_TOOL).state

    def stage_draft(
        self,
        stream_id: str,
        content: str,
        *,
        draft_id: str | None = None,
        reason: str | None = None,
    ) -> StagedDraft:
        """Stage a bounded turn-scoped draft for zero-rewrite ``deliver_draft`` recovery."""
        self._ensure_not_terminal(stream_id, "stage draft")
        if len(content.encode("utf-8")) > self._max_draft_bytes:
            raise ValueError(
                f"Staged draft exceeds max_draft_bytes ({self._max_draft_bytes} bytes)"
            )
        rec = self._touch_or_create(stream_id, default_state=TurnEgressState.HOLDING_FOR_TOOL)
        draft = StagedDraft(
            draft_id=draft_id or new_id("drf"),
            turn_id=stream_id,
            content=content,
            reason=reason,
        )
        rec.staged_drafts[draft.draft_id] = draft
        return draft

    def get_staged_draft(self, stream_id: str, draft_id: str) -> StagedDraft | None:
        """Look up a staged draft by ``(stream_id, draft_id)``, or ``None``."""
        rec = self._turns.get(stream_id)
        if rec is None:
            return None
        return rec.staged_drafts.get(draft_id)

    def discard_draft(self, stream_id: str, draft_id: str) -> bool:
        """Discard a previously staged draft; returns ``True`` if it existed."""
        rec = self._turns.get(stream_id)
        if rec is None or draft_id not in rec.staged_drafts:
            return False
        del rec.staged_drafts[draft_id]
        return True

    async def _dispatch_reply(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        stream_id: str,
        content: SwitchboardMessageContent,
        sink_context: Mapping[str, Any] | None,
        idempotency_key: str | None,
        metadata: Mapping[str, Any] | None,
        expected_fencing_token: int | None,
        now: datetime | None,
    ) -> SwitchboardReplyReceipt:
        source = await session.get(SwitchboardSource, (endpoint_id, source_id))
        if source is None:
            raise ForbiddenError(
                f"Source '{source_id}' is not bound on endpoint '{endpoint_id}'",
                code="source_not_bound",
                details={"endpoint_id": endpoint_id, "source_id": source_id},
            )
        if not source.writable:
            raise ForbiddenError(
                f"Source '{source_id}' is read-only on endpoint '{endpoint_id}'",
                code="source_write_forbidden",
                details={"endpoint_id": endpoint_id, "source_id": source_id},
            )
        sink = self._sinks.get(source.sink_kind)
        if sink is None:
            raise NotFoundError(
                f"No SwitchboardReplySink registered for sink_kind '{source.sink_kind}'",
                code="sink_not_configured",
                details={"sink_kind": source.sink_kind, "source_id": source_id},
            )
        return await sink.on_reply(
            session,
            endpoint_id,
            source,
            stream_id=stream_id,
            content=content,
            sink_context=sink_context or {},
            idempotency_key=idempotency_key,
            metadata=metadata,
            expected_fencing_token=expected_fencing_token,
            now=now,
        )

    async def reply(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        stream_id: str,
        content: str | SwitchboardMessageContent,
        sink_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        expected_fencing_token: int | None = None,
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> SwitchboardReplyReceipt:
        """Commit an explicit reply to a writable ``source_id`` via its registered sink."""
        self._ensure_not_terminal(stream_id, "reply")
        receipt = await self._dispatch_reply(
            session,
            endpoint_id=endpoint_id,
            source_id=source_id,
            stream_id=stream_id,
            content=_normalize_content(content, attachments),
            sink_context=sink_context,
            idempotency_key=idempotency_key,
            metadata=metadata,
            expected_fencing_token=expected_fencing_token,
            now=now,
        )
        if auto_commit:
            await session.commit()
            await self.publish_receipt(receipt)
        return receipt

    async def deliver_draft(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        stream_id: str,
        draft_id: str | None = None,
        content: str | None = None,
        sink_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        expected_fencing_token: int | None = None,
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> SwitchboardReplyReceipt:
        """Promote a staged ``draft_id`` or direct ``content`` to a writable ``source_id``."""
        self._ensure_not_terminal(stream_id, "deliver draft")
        existing_rec = self._turns.get(stream_id)
        delivered_so_far = existing_rec.draft_delivery_count if existing_rec is not None else 0
        if delivered_so_far >= self._max_drafts_per_turn:
            raise ConflictError(
                f"Stream '{stream_id}' exceeded max_drafts_per_turn ({self._max_drafts_per_turn})",
                code="draft_limit_exceeded",
                details={
                    "stream_id": stream_id,
                    "max_drafts_per_turn": self._max_drafts_per_turn,
                },
            )

        if draft_id is not None and content is not None:
            raise ValueError("Specify either draft_id or content, not both")
        if draft_id is not None:
            staged = self.get_staged_draft(stream_id, draft_id)
            if staged is None:
                raise NotFoundError(
                    f"Staged draft '{draft_id}' not found for stream '{stream_id}'",
                    details={"stream_id": stream_id, "draft_id": draft_id},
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

        receipt = await self._dispatch_reply(
            session,
            endpoint_id=endpoint_id,
            source_id=source_id,
            stream_id=stream_id,
            content=SwitchboardMessageContent(text=body_text, attachments=attachments or ()),
            sink_context=sink_context,
            idempotency_key=idempotency_key,
            metadata=extra_meta,
            expected_fencing_token=expected_fencing_token,
            now=now,
        )

        if auto_commit:
            await session.commit()

        rec = self._touch_or_create(stream_id, default_state=TurnEgressState.HOLDING_FOR_TOOL)
        rec.draft_delivery_count += 1
        if draft_id is not None:
            rec.staged_drafts.pop(draft_id, None)

        if auto_commit:
            await self.publish_receipt(receipt)
        return receipt

    async def commit_chat_message(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        stream_id: str,
        content: str | SwitchboardMessageContent,
        sink_context: Mapping[str, Any] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        metadata: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        expected_fencing_token: int | None = None,
        auto_commit: bool = True,
        now: datetime | None = None,
    ) -> SwitchboardReplyReceipt:
        """Persist the stream's final reply and transition to terminal ``FLUSHED`` state."""
        self._ensure_not_terminal(stream_id, "commit chat message")
        receipt = await self._dispatch_reply(
            session,
            endpoint_id=endpoint_id,
            source_id=source_id,
            stream_id=stream_id,
            content=_normalize_content(content, attachments),
            sink_context=sink_context,
            idempotency_key=idempotency_key,
            metadata=metadata,
            expected_fencing_token=expected_fencing_token,
            now=now,
        )
        if auto_commit:
            await session.commit()

        rec = self._touch_or_create(stream_id, state=TurnEgressState.FLUSHED)
        rec.staged_drafts.clear()
        rec.streamed_sources.clear()

        if auto_commit:
            await self.publish_receipt(receipt)
        return receipt

    async def _broadcast_stream_control(
        self,
        *,
        endpoint_id: str,
        stream_id: str,
        sources: Sequence[SwitchboardSource],
        kind: SwitchboardDeltaKind,
        reason: str,
    ) -> None:
        had_direct = False
        for src in sources:
            if src.sink_kind == "direct":
                had_direct = True
            sink = self._sinks.get(src.sink_kind)
            if sink is not None:
                await sink.on_delta(
                    endpoint_id,
                    src,
                    stream_id=stream_id,
                    part_index=0,
                    kind=kind,
                    reason=reason,
                )
        if not had_direct:
            await _publish_endpoint_ephemeral_delta(
                self._redis,
                endpoint_id,
                stream_id=stream_id,
                part_index=0,
                kind=kind,
                reason=reason,
            )

    async def reset_draft(
        self,
        endpoint_id: str,
        stream_id: str,
        *,
        reason: str = "tool_call",
    ) -> None:
        """Broadcast ``reset`` to every source streamed during ``stream_id``."""
        rec = self._turns.get(stream_id)
        sources = list(rec.streamed_sources.values()) if rec is not None else []
        if rec is not None:
            rec.streamed_sources.clear()
        await self._broadcast_stream_control(
            endpoint_id=endpoint_id,
            stream_id=stream_id,
            sources=sources,
            kind="reset",
            reason=reason,
        )

    async def abort_turn(
        self,
        endpoint_id: str,
        stream_id: str,
        reason: str = "aborted",
    ) -> TurnEgressState:
        """Idempotently abort a non-flushed stream and broadcast ``abort`` deltas."""
        rec = self._turns.get(stream_id)
        if rec is not None and rec.state == TurnEgressState.FLUSHED:
            raise ConflictError(
                f"Cannot abort already-flushed stream '{stream_id}'",
                code="invalid_state",
                details={"stream_id": stream_id, "state": rec.state.value},
            )
        if rec is not None and rec.state == TurnEgressState.ABORTED:
            self._turns.move_to_end(stream_id)
            return TurnEgressState.ABORTED

        sources = list(rec.streamed_sources.values()) if rec is not None else []
        updated = self._touch_or_create(stream_id, state=TurnEgressState.ABORTED)
        updated.staged_drafts.clear()
        updated.streamed_sources.clear()

        await self._broadcast_stream_control(
            endpoint_id=endpoint_id,
            stream_id=stream_id,
            sources=sources,
            kind="abort",
            reason=reason,
        )
        return TurnEgressState.ABORTED


__all__ = [
    "DirectSwitchboardSink",
    "FirstLineFilterState",
    "SourceStreamFilter",
    "StagedDraft",
    "SwitchboardEgressGate",
    "TurnEgressState",
]
