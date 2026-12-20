"""Local unit tests for ``kaly.egress`` (zero external services required).

Covers:
- 4-state ``TurnStreamFilter`` (``HEADER_BUFFERING``, ``STREAMING_AUTHORIZED``,
  ``SILENT_SUPPRESS``, ``VIOLATION_HOLD``), newline preservation across chunk
  boundaries on ``VIOLATION_HOLD``, 128-byte UTF-8 header bound, optional
  single-channel ``default_channel_id`` fast release, rejection of non-channel
  ``@to:`` targets, and ``StagedDraft`` zero-rewrite recovery capture.
- ``EgressGate`` 4-state ``TurnEgressState`` lifecycle, ``router.redis``
  fallback inheritance, bounded LRU eviction (including staged draft cleanup),
  Member-pure channel + Thread-plane ephemeral text deltas, ``reset_draft`` /
  ``abort_turn`` fan-out across ``streamed_channel_ids``, draft staging/discard/
  validation/size limits, and idempotent ``abort_turn`` broadcasting.
- Structured canonical ``kind:id`` recipient validation (``invalid_recipient``)
  and Member-pure ``ChannelMessage`` / ``ThreadEvent`` wire serializers.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from kaly.egress import (
    EgressGate,
    FirstLineFilterState,
    MessageRouter,
    TurnEgressState,
    TurnStreamFilter,
    serialize_channel_message,
    serialize_thread_event,
)
from kaly.egress.router import _validate_structured_recipients
from kaly.storage.errors import BadRequestError, ConflictError, NotFoundError
from kaly.storage.models import ChannelMember, ChannelMessage, ThreadEvent
from kaly.storage.redis import channel_stream_key, thread_events_key


class _FakeRedis:
    """In-memory recorder implementing ``RedisClient.publish_json``."""

    def __init__(self, *, fail_publish: bool = False) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self._fail_publish = fail_publish

    async def publish_json(self, channel: str, payload: Mapping[str, Any]) -> int:
        if self._fail_publish:
            raise RuntimeError("redis unavailable")
        self.published.append((channel, dict(payload)))
        return 1


# ---------------------------------------------------------------------------
# 1. TurnStreamFilter (4-state first-line channel-only addressing filter)
# ---------------------------------------------------------------------------


def test_stream_filter_explicit_header_strips_header_and_streams_body() -> None:
    flt = TurnStreamFilter(
        turn_id="turn_1",
        authorized_channel_ids=["ch_1"],
        default_channel_id=None,
    )

    # Leading whitespace and partial header chunks must buffer silently.
    assert flt.feed("  \n ") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt.feed("@to: ch") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING

    # Once newline arrives with authorized channel, header is stripped and body emits.
    out = flt.feed("annel:ch_1\nHello ")
    assert out == "Hello "
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target_channel_id == "ch_1"

    assert flt.feed("world!") == "world!"
    assert flt.finish() == ""
    assert flt.body == "Hello world!"
    assert flt.staged_draft is None


def test_stream_filter_done_suppresses_and_detects_unexpected_trailing_body() -> None:
    flt_clean = TurnStreamFilter(
        turn_id="turn_done_ok",
        authorized_channel_ids=["ch_1"],
    )
    assert flt_clean.feed("  DONE  \n   \t ") == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.finish() == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.staged_draft is None

    # DONE without trailing newline also suppresses cleanly at turn end.
    flt_eof = TurnStreamFilter(turn_id="turn_done_eof", authorized_channel_ids=["ch_1"])
    assert flt_eof.feed("DONE") == ""
    assert flt_eof.finish() == ""
    assert flt_eof.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_eof.staged_draft is None

    # Unexpected non-whitespace content after DONE escalates to VIOLATION_HOLD on finish.
    flt_dirty = TurnStreamFilter(turn_id="turn_done_dirty", authorized_channel_ids=["ch_1"])
    assert flt_dirty.feed("DONE\nActually wait") == ""
    assert flt_dirty.feed(" here is more") == ""
    assert flt_dirty.finish() == ""
    assert flt_dirty.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_dirty.violation_reason == "trailing_content_after_done"
    assert flt_dirty.staged_draft is not None
    assert flt_dirty.staged_draft.content == "Actually wait here is more"


@pytest.mark.parametrize(
    ("chunks", "expected_reason"),
    [
        (["Hello without header\nBody"], "missing_addressing_header"),
        (["Summary:\n", "- item 1\n"], "missing_addressing_header"),
        (["@to: channel:unauth\n", "Secret line\n"], "unauthorized_target"),
        (["@to: thread:th_2\n", "No direct thread egress\n"], "unauthorized_target"),
        (["@to:   \nEmpty target"], "invalid_addressing_header"),
        (["A" * 130, " more"], "header_exceeded_max_bytes"),
        # Multi-byte UTF-8: 45 * 3 bytes = 135 UTF-8 bytes > 128 bytes
        (["你" * 45, "\nLater"], "header_exceeded_max_bytes"),
    ],
)
def test_stream_filter_violation_hold_emits_zero_deltas_and_preserves_newlines(
    chunks: list[str],
    expected_reason: str,
) -> None:
    flt = TurnStreamFilter(
        turn_id="turn_v",
        authorized_channel_ids=["ch_allowed"],
        default_channel_id=None,
    )
    emitted = "".join(flt.feed(chunk) for chunk in chunks)
    emitted += flt.finish()

    assert emitted == ""
    assert flt.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt.violation_reason == expected_reason
    assert flt.staged_draft is not None
    assert flt.staged_draft.turn_id == "turn_v"
    assert flt.held_content == "".join(chunks)
    assert flt.staged_draft.content == "".join(chunks)


def test_stream_filter_default_channel_fast_release_and_safety() -> None:
    # 1. Plain response cannot start with @to: or DONE -> releases immediately without newline.
    flt = TurnStreamFilter(
        turn_id="t_imp_1",
        authorized_channel_ids=["ch_1on1"],
        default_channel_id="ch_1on1",
    )
    assert flt.feed("H") == "H"
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target_channel_id == "ch_1on1"
    assert flt.feed("ello!") == "ello!"
    assert flt.finish() == ""
    assert flt.body == "Hello!"

    # 2. Ambiguous prefix "DO" buffers until third char disproves "DONE".
    flt_prefix = TurnStreamFilter(
        turn_id="t_imp_2",
        authorized_channel_ids=["ch_1on1"],
        default_channel_id="ch_1on1",
    )
    assert flt_prefix.feed("DO") == ""
    assert flt_prefix.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt_prefix.feed("g") == "DOg"
    assert flt_prefix.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt_prefix.target_channel_id == "ch_1on1"

    # 3. "DONE with task" disproves exact DONE on 'w' and streams to default_channel_id.
    flt_done_sentence = TurnStreamFilter(
        turn_id="t_imp_3",
        authorized_channel_ids=["ch_1on1"],
        default_channel_id="ch_1on1",
    )
    assert flt_done_sentence.feed("DONE ") == ""
    assert flt_done_sentence.feed("with task") == "DONE with task"
    assert flt_done_sentence.state == FirstLineFilterState.STREAMING_AUTHORIZED

    # 4. Explicit unauthorized @to: MUST still enter VIOLATION_HOLD (never leak to default!).
    flt_unauth = TurnStreamFilter(
        turn_id="t_imp_4",
        authorized_channel_ids=["ch_1on1"],
        default_channel_id="ch_1on1",
    )
    assert flt_unauth.feed("@to: thread:secret_sub\nInternal report") == ""
    assert flt_unauth.finish() == ""
    assert flt_unauth.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_unauth.violation_reason == "unauthorized_target"

    # 5. Multi-channel turns set default_channel_id=None -> explicit header required.
    flt_multi = TurnStreamFilter(
        turn_id="t_imp_5",
        authorized_channel_ids=["ch_1", "ch_2"],
        default_channel_id=None,
    )
    assert flt_multi.feed("Hello without header") == ""
    assert flt_multi.finish() == ""
    assert flt_multi.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_multi.violation_reason == "missing_addressing_header"


# ---------------------------------------------------------------------------
# 2. EgressGate 4-state lifecycle, router.redis fallback, LRU eviction & drafts
# ---------------------------------------------------------------------------


async def test_egress_gate_inherits_router_redis_and_tracks_lru_eviction() -> None:
    fake_redis = _FakeRedis()
    # Deliberately omit `redis=` on EgressGate to verify inheritance from router.redis.
    gate = EgressGate(
        router=MessageRouter(fake_redis),  # type: ignore[arg-type]
        max_tracked_turns=3,
        max_draft_bytes=32,
    )

    ok = await gate.emit_text_delta("ch_1", "th_1", "turn_1", "Hello", part_index=1)
    assert ok is True
    assert gate.get_turn_state("turn_1") == TurnEgressState.STREAMING_TEXT
    assert fake_redis.published == [
        (
            channel_stream_key("ch_1"),
            {
                "type": "ephemeral_delta",
                "channel_id": "ch_1",
                "from": {"kind": "thread", "id": "th_1"},
                "stream_id": "turn_1",
                "part_index": 1,
                "delta": {"kind": "text_delta", "text": "Hello"},
            },
        ),
        (
            thread_events_key("th_1"),
            {
                "type": "ephemeral_delta",
                "channel_id": "ch_1",
                "thread_id": "th_1",
                "turn_id": "turn_1",
                "part_index": 1,
                "delta": {"kind": "text_delta", "text": "Hello"},
            },
        ),
    ]

    # reset_draft fans out to every streamed channel and the thread stream for this turn.
    fake_redis.published.clear()
    await gate.reset_draft("th_1", "turn_1", reason="tool_call_superseded")
    assert [topic for topic, _ in fake_redis.published] == [
        channel_stream_key("ch_1"),
        thread_events_key("th_1"),
    ]
    assert fake_redis.published[0][1] == {
        "type": "ephemeral_delta",
        "channel_id": "ch_1",
        "from": {"kind": "thread", "id": "th_1"},
        "stream_id": "turn_1",
        "part_index": 0,
        "delta": {"kind": "reset", "reason": "tool_call_superseded"},
    }
    assert fake_redis.published[1][1]["delta"] == {
        "kind": "reset",
        "reason": "tool_call_superseded",
    }

    assert gate.hold_for_tool("turn_1") == TurnEgressState.HOLDING_FOR_TOOL
    draft = gate.stage_draft("turn_1", "staged text", reason="missing_header")
    assert gate.get_staged_draft("turn_1", draft.draft_id) == draft

    # Oversized draft rejected before staging.
    with pytest.raises(ValueError, match="max_draft_bytes"):
        gate.stage_draft("turn_1", "x" * 64)

    # Can resume streaming to another channel after holding for tool.
    assert await gate.emit_text_delta("ch_2", "th_1", "turn_1", " more") is True
    assert gate.get_turn_state("turn_1") == TurnEgressState.STREAMING_TEXT

    # Abort clears staged drafts, publishes abort to thread & streamed channels, idempotent.
    fake_redis.published.clear()
    assert await gate.abort_turn("th_1", "turn_1", "cancelled_by_user") == (
        TurnEgressState.ABORTED
    )
    assert gate.get_staged_draft("turn_1", draft.draft_id) is None
    assert [topic for topic, _ in fake_redis.published] == [
        channel_stream_key("ch_2"),
        thread_events_key("th_1"),
    ]
    assert fake_redis.published[0][1] == {
        "type": "ephemeral_delta",
        "channel_id": "ch_2",
        "from": {"kind": "thread", "id": "th_1"},
        "stream_id": "turn_1",
        "part_index": 0,
        "delta": {"kind": "abort", "reason": "cancelled_by_user"},
    }
    assert fake_redis.published[1][1]["delta"] == {
        "kind": "abort",
        "reason": "cancelled_by_user",
    }

    # Idempotent second abort does not republish.
    fake_redis.published.clear()
    assert await gate.abort_turn("th_1", "turn_1", "duplicate") == TurnEgressState.ABORTED
    assert fake_redis.published == []

    # Terminal ABORTED turn rejects further deltas and tool holds.
    with pytest.raises(ConflictError) as exc_delta:
        await gate.emit_text_delta("ch_1", "th_1", "turn_1", "too late")
    assert exc_delta.value.code == "invalid_state"
    with pytest.raises(ConflictError) as exc_hold:
        gate.hold_for_tool("turn_1")
    assert exc_hold.value.code == "invalid_state"

    # Bounded LRU eviction (max_tracked_turns=3): add turn_2 (with staged draft),
    # add turn_3, touch turn_1, then add turn_4 -> evicts turn_2 AND its staged draft.
    gate.hold_for_tool("turn_2")
    draft_t2 = gate.stage_draft("turn_2", "temp draft")
    assert gate.get_staged_draft("turn_2", draft_t2.draft_id) == draft_t2
    gate.hold_for_tool("turn_3")
    assert gate.get_turn_state("turn_1") == TurnEgressState.ABORTED  # refreshes turn_1
    gate.hold_for_tool("turn_4")  # evicts turn_2 (least recently used)

    assert gate.get_turn_state("turn_2") is None
    assert gate.get_staged_draft("turn_2", draft_t2.draft_id) is None
    assert gate.get_turn_state("turn_1") == TurnEgressState.ABORTED
    assert gate.get_turn_state("turn_3") == TurnEgressState.HOLDING_FOR_TOOL
    assert gate.get_turn_state("turn_4") == TurnEgressState.HOLDING_FOR_TOOL


async def test_egress_gate_deliver_draft_validation_errors() -> None:
    gate = EgressGate(router=MessageRouter(), max_draft_bytes=16)

    with pytest.raises(ValueError, match="either draft_id or content, not both"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            target_channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            expected_token=1,
            draft_id="drf_1",
            content="conflict",
        )

    with pytest.raises(ValueError, match="requires either draft_id or content"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            target_channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            expected_token=1,
        )

    with pytest.raises(NotFoundError) as exc_missing:
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            target_channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            expected_token=1,
            draft_id="drf_missing",
        )
    assert exc_missing.value.code == "not_found"

    with pytest.raises(ValueError, match="max_draft_bytes"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            target_channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            expected_token=1,
            content="x" * 32,
        )


async def test_egress_gate_redis_publish_error_returns_false_without_raising() -> None:
    failing_redis = _FakeRedis(fail_publish=True)
    gate = EgressGate(
        router=MessageRouter(failing_redis),  # type: ignore[arg-type]
    )
    assert await gate.emit_text_delta("ch_1", "th_1", "turn_err", "hi") is False
    assert await gate.abort_turn("th_1", "turn_err") == TurnEgressState.ABORTED


# ---------------------------------------------------------------------------
# 3. Structured recipient validation & Member-pure wire serializers
# ---------------------------------------------------------------------------


def test_validate_structured_recipients_dedups_and_rejects_unknown_or_bare() -> None:
    members = [
        ChannelMember(channel_id="ch_1", actor_kind="thread", actor_id="th_1", thread_id="th_1"),
        ChannelMember(channel_id="ch_1", actor_kind="user", actor_id="alice"),
        ChannelMember(channel_id="ch_1", actor_kind="bot", actor_id="reviewer"),
    ]
    active_by_compact = {f"{m.actor_kind}:{m.actor_id}": m for m in members}

    validated = _validate_structured_recipients(
        channel_id="ch_1",
        raw_recipients=["thread:th_1", "bot:reviewer", "thread:th_1", "user:alice"],
        active_by_compact=active_by_compact,
    )
    assert validated == ["thread:th_1", "bot:reviewer", "user:alice"]

    for bad in ("th_1", "@thread:th_1", "bot:unknown", "user:", ":alice"):
        with pytest.raises(BadRequestError) as exc_info:
            _validate_structured_recipients(
                channel_id="ch_1",
                raw_recipients=[bad],
                active_by_compact=active_by_compact,
            )
        assert exc_info.value.code == "invalid_recipient"


def test_serialize_channel_message_and_thread_event_wire_shapes() -> None:
    ts = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    msg = ChannelMessage(
        message_id="msg_1",
        channel_id="ch_1",
        seq=7,
        idempotency_key="idem_1",
        from_kind="thread",
        from_id="th_1",
        from_display_name="Elysia",
        to_members=["user:alice", "bot:reviewer"],
        reply_to="msg_0",
        stream_id="turn_9",
        hop_count=1,
        woken_members=["bot:reviewer"],
        body_text="Done!",
        attachments_json=[{"artifact_uri": "artifact://1"}],
        metadata_json={"custom": True},
        created_at=ts,
    )
    wire_msg = serialize_channel_message(msg)
    assert wire_msg["message_id"] == "msg_1"
    assert wire_msg["seq"] == 7
    assert wire_msg["from"] == {"kind": "thread", "id": "th_1", "display_name": "Elysia"}
    assert wire_msg["to"] == ["user:alice", "bot:reviewer"]
    assert wire_msg["reply_to"] == "msg_0"
    assert wire_msg["stream_id"] == "turn_9"
    assert wire_msg["hop_count"] == 1
    assert wire_msg["woken_members"] == ["bot:reviewer"]
    for removed in (
        "message_kind",
        "mentions",
        "origin",
        "causation_id",
        "correlation_id",
        "turn_id",
    ):
        assert removed not in wire_msg
    assert wire_msg["content"] == {
        "text": "Done!",
        "attachments": [{"artifact_uri": "artifact://1"}],
    }
    assert wire_msg["metadata"] == {"custom": True}
    assert wire_msg["created_at"] == ts.isoformat()

    evt = ThreadEvent(
        event_id="evt_1",
        thread_id="th_1",
        seq=3,
        turn_id="turn_9",
        causation_message_id="msg_0",
        event_type="tool_call",
        payload_json={"tool": "shell", "cmd": "ls"},
        created_at=ts,
    )
    wire_evt = serialize_thread_event(evt)
    assert wire_evt == {
        "event_id": "evt_1",
        "thread_id": "th_1",
        "seq": 3,
        "turn_id": "turn_9",
        "causation_message_id": "msg_0",
        "event_type": "tool_call",
        "payload": {"tool": "shell", "cmd": "ls"},
        "created_at": ts.isoformat(),
    }
