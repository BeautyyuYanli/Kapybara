"""Local unit tests for ``voltagent.egress`` (zero external services required).

Covers:
- 4-state ``TurnStreamFilter`` (``HEADER_BUFFERING``, ``STREAMING_AUTHORIZED``,
  ``SILENT_SUPPRESS``, ``VIOLATION_HOLD``), newline preservation across chunk
  boundaries on ``VIOLATION_HOLD``, 128-byte UTF-8 header bound,
  ``implicit_default_recipient`` strict eligibility and fast release, and
  ``StagedDraft`` zero-rewrite recovery capture.
- ``EgressGate`` 4-state ``TurnEgressState`` lifecycle, ``router.redis``
  fallback inheritance, bounded LRU eviction (including staged draft cleanup),
  ephemeral-only text deltas, draft staging/discard/validation/size limits, and
  idempotent ``abort_turn`` broadcasting.
- Mention token extraction and ``ChannelMessage`` / ``ThreadEvent`` wire
  serializers.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from voltagent.egress import (
    ActorRef,
    EgressGate,
    FirstLineFilterState,
    MessageRouter,
    TurnEgressState,
    TurnStreamFilter,
    is_implicit_default_eligible,
    serialize_channel_message,
    serialize_thread_event,
)
from voltagent.egress.router import _extract_mentions
from voltagent.storage.errors import ConflictError, NotFoundError
from voltagent.storage.models import ChannelMember, ChannelMessage, Thread, ThreadEvent
from voltagent.storage.redis import channel_stream_key, thread_events_key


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
# 1. TurnStreamFilter (4-state first-line addressing filter)
# ---------------------------------------------------------------------------


def test_stream_filter_strict_addressed_strips_header_and_streams_body() -> None:
    target = ActorRef(kind="channel", id="ch_1")
    flt = TurnStreamFilter(
        turn_id="turn_1",
        authorized_targets=[target],
        addressing_mode="strict_addressed",
    )

    # Leading whitespace and partial header chunks must buffer silently.
    assert flt.feed("  \n ") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt.feed("@to: ch") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING

    # Once newline arrives with authorized target, header is stripped and body emits.
    out = flt.feed("annel:ch_1\nHello ")
    assert out == "Hello "
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target == target

    assert flt.feed("world!") == "world!"
    assert flt.finish() == ""
    assert flt.body == "Hello world!"
    assert flt.staged_draft is None


def test_stream_filter_done_suppresses_and_detects_unexpected_trailing_body() -> None:
    flt_clean = TurnStreamFilter(
        turn_id="turn_done_ok",
        authorized_targets=["channel:ch_1"],
    )
    assert flt_clean.feed("  DONE  \n   \t ") == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.finish() == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.staged_draft is None

    # DONE without trailing newline also suppresses cleanly at turn end.
    flt_eof = TurnStreamFilter(turn_id="turn_done_eof", authorized_targets=["channel:ch_1"])
    assert flt_eof.feed("DONE") == ""
    assert flt_eof.finish() == ""
    assert flt_eof.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_eof.staged_draft is None

    # Unexpected non-whitespace content after DONE escalates to VIOLATION_HOLD on finish.
    flt_dirty = TurnStreamFilter(turn_id="turn_done_dirty", authorized_targets=["channel:ch_1"])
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
        authorized_targets=["channel:ch_allowed"],
        addressing_mode="strict_addressed",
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


def test_stream_filter_implicit_default_recipient_fast_release_and_safety() -> None:
    default_target = ActorRef(kind="channel", id="ch_1on1")

    # 1. Plain response cannot start with @to: or DONE -> releases immediately without newline.
    flt = TurnStreamFilter(
        turn_id="t_imp_1",
        authorized_targets=[default_target],
        addressing_mode="implicit_default_recipient",
        default_target=default_target,
        implicit_default_eligible=True,
    )
    assert flt.feed("H") == "H"
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target == default_target
    assert flt.feed("ello!") == "ello!"
    assert flt.finish() == ""
    assert flt.body == "Hello!"

    # 2. Ambiguous prefix "DO" buffers until third char disproves "DONE".
    flt_prefix = TurnStreamFilter(
        turn_id="t_imp_2",
        authorized_targets=[default_target],
        addressing_mode="implicit_default_recipient",
        default_target=default_target,
        implicit_default_eligible=True,
    )
    assert flt_prefix.feed("DO") == ""
    assert flt_prefix.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt_prefix.feed("g") == "DOg"
    assert flt_prefix.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt_prefix.target == default_target

    # 3. "DONE with task" disproves exact DONE on 'w' and streams to default_target.
    flt_done_sentence = TurnStreamFilter(
        turn_id="t_imp_3",
        authorized_targets=[default_target],
        addressing_mode="implicit_default_recipient",
        default_target=default_target,
        implicit_default_eligible=True,
    )
    assert flt_done_sentence.feed("DONE ") == ""
    assert flt_done_sentence.feed("with task") == "DONE with task"
    assert flt_done_sentence.state == FirstLineFilterState.STREAMING_AUTHORIZED

    # 4. Explicit unauthorized @to: MUST still enter VIOLATION_HOLD (never leak to human!).
    flt_unauth = TurnStreamFilter(
        turn_id="t_imp_4",
        authorized_targets=[default_target],
        addressing_mode="implicit_default_recipient",
        default_target=default_target,
        implicit_default_eligible=True,
    )
    assert flt_unauth.feed("@to: thread:secret_sub\nInternal report") == ""
    assert flt_unauth.finish() == ""
    assert flt_unauth.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_unauth.violation_reason == "unauthorized_target"

    # 5. If channel is NOT eligible (e.g. second thread joined), falls back to strict_addressed.
    flt_escalated = TurnStreamFilter(
        turn_id="t_imp_5",
        authorized_targets=[default_target],
        addressing_mode="implicit_default_recipient",
        default_target=default_target,
        implicit_default_eligible=False,
    )
    assert flt_escalated.feed("Hello without header") == ""
    assert flt_escalated.finish() == ""
    assert flt_escalated.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_escalated.violation_reason == "missing_addressing_header"


def test_is_implicit_default_eligible_strict_topology_matrix() -> None:
    def _m(kind: str, actor_id: str, role: str) -> ChannelMember:
        return ChannelMember(channel_id="ch_1", actor_kind=kind, actor_id=actor_id, role=role)

    # Pure 1:1: 1 active member Thread + 1 chat_user (+ optional observer / archived thread).
    assert is_implicit_default_eligible(
        [_m("thread", "th_1", "member"), _m("user", "u_1", "chat_user")],
        active_thread_ids={"th_1"},
    )
    assert is_implicit_default_eligible(
        [
            _m("thread", "th_1", "member"),
            _m("thread", "th_archived", "member"),
            _m("user", "u_1", "chat_user"),
            _m("user", "obs_1", "observer"),
        ],
        active_thread_ids={"th_1"},
    )

    # Any extra active Thread (member or direct subagent) disqualifies.
    assert not is_implicit_default_eligible(
        [
            _m("thread", "th_1", "member"),
            _m("thread", "th_sub", "direct"),
            _m("user", "u_1", "chat_user"),
        ],
        active_thread_ids={"th_1", "th_sub"},
    )
    # external_sender edge disqualifies.
    assert not is_implicit_default_eligible(
        [
            _m("thread", "th_1", "member"),
            _m("user", "u_1", "chat_user"),
            _m("thread", "th_ext", "external_sender"),
        ],
        active_thread_ids={"th_1"},
    )
    # 0 or 2 chat_users disqualifies.
    assert not is_implicit_default_eligible(
        [_m("thread", "th_1", "member")],
        active_thread_ids={"th_1"},
    )
    assert not is_implicit_default_eligible(
        [
            _m("thread", "th_1", "member"),
            _m("user", "u_1", "chat_user"),
            _m("user", "u_2", "chat_user"),
        ],
        active_thread_ids={"th_1"},
    )
    # direct or moderator role for sole thread disqualifies.
    assert not is_implicit_default_eligible(
        [_m("thread", "th_1", "direct"), _m("user", "u_1", "chat_user")],
        active_thread_ids={"th_1"},
    )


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
                "thread_id": "th_1",
                "turn_id": "turn_1",
                "part_index": 1,
                "delta": {"kind": "text_delta", "text": "Hello"},
            },
        )
    ]

    assert gate.hold_for_tool("turn_1") == TurnEgressState.HOLDING_FOR_TOOL
    draft = gate.stage_draft("turn_1", "staged text", reason="missing_header")
    assert gate.get_staged_draft("turn_1", draft.draft_id) == draft

    # Oversized draft rejected before staging.
    with pytest.raises(ValueError, match="max_draft_bytes"):
        gate.stage_draft("turn_1", "x" * 64)

    # Can resume streaming after holding for tool.
    assert await gate.emit_text_delta("ch_1", "th_1", "turn_1", " more") is True
    assert gate.get_turn_state("turn_1") == TurnEgressState.STREAMING_TEXT

    # Abort clears staged drafts, publishes turn_aborted to channel & thread, and is idempotent.
    fake_redis.published.clear()
    assert await gate.abort_turn("ch_1", "th_1", "turn_1", "cancelled_by_user") == (
        TurnEgressState.ABORTED
    )
    assert gate.get_staged_draft("turn_1", draft.draft_id) is None
    assert [topic for topic, _ in fake_redis.published] == [
        channel_stream_key("ch_1"),
        thread_events_key("th_1"),
    ]
    assert fake_redis.published[0][1]["delta"] == {
        "kind": "turn_aborted",
        "reason": "cancelled_by_user",
    }

    # Idempotent second abort does not republish.
    fake_redis.published.clear()
    assert await gate.abort_turn("ch_1", "th_1", "turn_1", "duplicate") == TurnEgressState.ABORTED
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
            channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            draft_id="drf_1",
            content="conflict",
        )

    with pytest.raises(ValueError, match="requires either draft_id or content"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
        )

    with pytest.raises(NotFoundError) as exc_missing:
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            draft_id="drf_missing",
        )
    assert exc_missing.value.code == "not_found"

    with pytest.raises(ValueError, match="max_draft_bytes"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            channel_id="ch_1",
            thread_id="th_1",
            turn_id="turn_val",
            content="x" * 32,
        )


async def test_egress_gate_redis_publish_error_returns_false_without_raising() -> None:
    failing_redis = _FakeRedis(fail_publish=True)
    gate = EgressGate(
        router=MessageRouter(failing_redis),  # type: ignore[arg-type]
    )
    assert await gate.emit_text_delta("ch_1", "th_1", "turn_err", "hi") is False
    assert await gate.abort_turn("ch_1", "th_1", "turn_err") == TurnEgressState.ABORTED


# ---------------------------------------------------------------------------
# 3. Mention extraction & wire serializers
# ---------------------------------------------------------------------------


def test_extract_mentions_handles_profiles_emails_punctuation_and_self_echo() -> None:
    def _thread(tid: str, profile: str | None) -> Thread:
        return Thread(
            thread_id=tid,
            resource_group_id="rg_1",
            channel_id="ch_1",
            profile_id=profile,
        )

    eligible = {
        "th_1": _thread("th_1", "planner"),
        "th_2": _thread("th_2", "worker"),
        "th_3": _thread("th_3", "worker"),  # duplicate profile_id -> ambiguous
        "th_4": _thread("th_4", "reviewer"),
        "th_5": _thread("th_5", "design"),  # non-self unique profile_id
        "th_6": _thread("th_6", "ops"),  # non-self unique profile_id used only in email
    }
    found = _extract_mentions(
        explicit_mentions=["@thread:th_4"],
        body_text=(
            "Email user@ops and user@ops.example.com should NOT match ops; "
            "ping @design, @worker, @thread:th_2! Also self @planner and @th_1."
        ),
        eligible_threads=eligible,
        self_thread_id="th_1",
    )
    # th_4 from explicit mention; th_5 matched via unique @design (with trailing comma);
    # th_2 matched via @thread:th_2; th_6 NOT matched inside email; worker ambiguous; th_1 self.
    assert found == ["th_4", "th_5", "th_2"]


def test_serialize_channel_message_and_thread_event_wire_shapes() -> None:
    ts = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    msg = ChannelMessage(
        message_id="msg_1",
        channel_id="ch_1",
        seq=7,
        idempotency_key="idem_1",
        message_kind="chat",
        from_kind="thread",
        from_id="th_1",
        from_display_name="Elysia",
        to_kind="channel",
        to_id="ch_1",
        origin="automation",
        causation_id="msg_0",
        correlation_id="corr_1",
        body_text="Done!",
        attachments_json=[{"artifact_uri": "artifact://1"}],
        metadata_json={"turn_id": "turn_9", "custom": True},
        created_at=ts,
    )
    wire_msg = serialize_channel_message(msg)
    assert wire_msg["message_id"] == "msg_1"
    assert wire_msg["seq"] == 7
    assert wire_msg["from"] == {"kind": "thread", "id": "th_1", "display_name": "Elysia"}
    assert wire_msg["to"] == {"kind": "channel", "id": "ch_1"}
    assert wire_msg["content"] == {
        "text": "Done!",
        "attachments": [{"artifact_uri": "artifact://1"}],
    }
    assert wire_msg["turn_id"] == "turn_9"
    assert wire_msg["metadata"] == {"turn_id": "turn_9", "custom": True}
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
