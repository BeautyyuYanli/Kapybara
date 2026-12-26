"""Local unit tests for ``kaly.switchboard`` egress and ``kaly.egress.router``.

Zero external services required. Covers:
- 4-state ``SourceStreamFilter`` (``HEADER_BUFFERING``, ``STREAMING_AUTHORIZED``,
  ``SILENT_SUPPRESS``, ``VIOLATION_HOLD``), chunk-split ``@to: <source_id>\\n``,
  newline preservation across chunk boundaries on ``VIOLATION_HOLD``, 128-byte
  UTF-8 header bound, ``DONE`` + trailing content rejection, optional single-source
  ``default_source_id`` fast release & ambiguity handling, explicit unauthorized
  ``@to:`` override safety, and ``StagedDraft`` zero-rewrite recovery capture.
- ``SwitchboardEgressGate`` 4-state ``TurnEgressState`` lifecycle, bounded LRU
  eviction (including staged draft cleanup), direct vs channel delta publication
  (zero duplicate ``thread_events_key`` emission), ``reset_draft`` / ``abort_turn``
  fan-out across mixed direct + channel sources, draft staging/discard/validation/
  size limits, idempotent ``abort_turn``, ``DirectSwitchboardSink``
  ``actor_callbacks`` + callback error isolation, and typed ``ExecutionStepSink``
  fan-out with private trajectory suppression.
- Structured canonical ``kind:id`` recipient validation (``invalid_recipient``)
  and canonical ``ChannelMessage`` / 8-key ``ThreadEvent`` wire serializers.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from kaly.channel_switchboard import ChannelSwitchboardSink
from kaly.egress import (
    MessageRouter,
    build_thread_event_notifications,
    serialize_channel_message,
    serialize_thread_event,
)
from kaly.egress.router import _validate_structured_recipients
from kaly.member.service import ChannelMemberService
from kaly.storage.errors import BadRequestError, ConflictError, NotFoundError
from kaly.storage.models import (
    ChannelMember,
    ChannelMessage,
    SwitchboardSource,
    ThreadEvent,
)
from kaly.storage.redis import channel_stream_key, thread_events_key
from kaly.switchboard.egress import (
    DirectSwitchboardSink,
    FirstLineFilterState,
    SourceStreamFilter,
    SwitchboardEgressGate,
    TurnEgressState,
)
from kaly.switchboard.models import ExecutionStepSink, SwitchboardMessageContent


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


class _RecordingCallbacks:
    """In-memory ``ActorCallbackSink`` recorder with optional failure injection."""

    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._fail = fail

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        if self._fail:
            raise RuntimeError("callback sink failed")
        self.events.append((event_type, dict(payload)))


def _make_source(
    endpoint_id: str,
    source_id: str,
    *,
    sink_kind: str = "direct",
    writable: bool = True,
) -> SwitchboardSource:
    cfg = {"channel_id": source_id.removeprefix("channel:")} if sink_kind == "channel" else {}
    return SwitchboardSource(
        endpoint_id=endpoint_id,
        source_id=source_id,
        writable=writable,
        coalesce_low=True,
        sink_kind=sink_kind,  # type: ignore[arg-type]
        sink_config_json=cfg,
    )


# ---------------------------------------------------------------------------
# 1. SourceStreamFilter (4-state first-line source_id addressing filter)
# ---------------------------------------------------------------------------


def test_source_stream_filter_explicit_header_strips_header_and_streams_body() -> None:
    flt = SourceStreamFilter(
        turn_id="turn_1",
        authorized_source_ids=["channel:ch_1", "direct:cli"],
        default_source_id=None,
    )

    # Leading whitespace and partial header chunks must buffer silently.
    assert flt.feed("  \n ") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt.feed("@to: ch") == ""
    assert flt.state == FirstLineFilterState.HEADER_BUFFERING

    # Once newline arrives with authorized source_id, header is stripped and body emits.
    out = flt.feed("annel:ch_1\nHello ")
    assert out == "Hello "
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target_source_id == "channel:ch_1"

    assert flt.feed("world!") == "world!"
    assert flt.finish() == ""
    assert flt.body == "Hello world!"
    assert flt.staged_draft is None

    # Finished filter rejects further feed() calls.
    with pytest.raises(ConflictError) as exc_fin:
        flt.feed("extra")
    assert exc_fin.value.code == "invalid_state"


def test_source_stream_filter_rejects_unauthorized_default_source_id() -> None:
    with pytest.raises(ValueError, match="default_source_id"):
        SourceStreamFilter(
            turn_id="turn_bad_default",
            authorized_source_ids=["direct:a"],
            default_source_id="direct:other",
        )


def test_source_stream_filter_done_suppresses_and_detects_unexpected_trailing_body() -> None:
    flt_clean = SourceStreamFilter(
        turn_id="turn_done_ok",
        authorized_source_ids=["channel:ch_1"],
    )
    assert flt_clean.feed("  DONE  \n   \t ") == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.finish() == ""
    assert flt_clean.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_clean.staged_draft is None

    # DONE without trailing newline also suppresses cleanly at turn end.
    flt_eof = SourceStreamFilter(turn_id="turn_done_eof", authorized_source_ids=["channel:ch_1"])
    assert flt_eof.feed("DONE") == ""
    assert flt_eof.finish() == ""
    assert flt_eof.state == FirstLineFilterState.SILENT_SUPPRESS
    assert flt_eof.staged_draft is None

    # Unexpected non-whitespace content after DONE escalates to VIOLATION_HOLD on finish.
    flt_dirty = SourceStreamFilter(
        turn_id="turn_done_dirty", authorized_source_ids=["channel:ch_1"]
    )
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
        (["@to: direct:readonly\n", "Blocked direct\n"], "unauthorized_target"),
        (["@to:   \nEmpty target"], "invalid_addressing_header"),
        (["A" * 130, " more"], "header_exceeded_max_bytes"),
        # Multi-byte UTF-8: 45 * 3 bytes = 135 UTF-8 bytes > 128 bytes
        (["你" * 45, "\nLater"], "header_exceeded_max_bytes"),
    ],
)
def test_source_stream_filter_violation_hold_emits_zero_deltas_and_preserves_newlines(
    chunks: list[str],
    expected_reason: str,
) -> None:
    flt = SourceStreamFilter(
        turn_id="turn_v",
        authorized_source_ids=["channel:ch_allowed", "direct:cli"],
        default_source_id=None,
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


def test_source_stream_filter_default_source_fast_release_and_override_safety() -> None:
    # 1. Plain response cannot start with @to: or DONE -> releases immediately without newline.
    flt = SourceStreamFilter(
        turn_id="t_imp_1",
        authorized_source_ids=["direct:cli"],
        default_source_id="direct:cli",
    )
    assert flt.feed("H") == "H"
    assert flt.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt.target_source_id == "direct:cli"
    assert flt.feed("ello!") == "ello!"
    assert flt.finish() == ""
    assert flt.body == "Hello!"

    # 2. Ambiguous prefix "DO" buffers until third char disproves "DONE".
    flt_prefix = SourceStreamFilter(
        turn_id="t_imp_2",
        authorized_source_ids=["channel:ch_1on1"],
        default_source_id="channel:ch_1on1",
    )
    assert flt_prefix.feed("DO") == ""
    assert flt_prefix.state == FirstLineFilterState.HEADER_BUFFERING
    assert flt_prefix.feed("g") == "DOg"
    assert flt_prefix.state == FirstLineFilterState.STREAMING_AUTHORIZED
    assert flt_prefix.target_source_id == "channel:ch_1on1"

    # 3. "DONE with task" disproves exact DONE on 'w' and streams to default_source_id.
    flt_done_sentence = SourceStreamFilter(
        turn_id="t_imp_3",
        authorized_source_ids=["channel:ch_1on1"],
        default_source_id="channel:ch_1on1",
    )
    assert flt_done_sentence.feed("DONE ") == ""
    assert flt_done_sentence.feed("with task") == "DONE with task"
    assert flt_done_sentence.state == FirstLineFilterState.STREAMING_AUTHORIZED

    # 4. Explicit unauthorized @to: MUST enter VIOLATION_HOLD (never leak to default!).
    flt_unauth = SourceStreamFilter(
        turn_id="t_imp_4",
        authorized_source_ids=["channel:ch_1on1"],
        default_source_id="channel:ch_1on1",
    )
    assert flt_unauth.feed("@to: direct:secret\nInternal report") == ""
    assert flt_unauth.finish() == ""
    assert flt_unauth.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_unauth.violation_reason == "unauthorized_target"

    # 5. Multi-source turns set default_source_id=None -> explicit header required.
    flt_multi = SourceStreamFilter(
        turn_id="t_imp_5",
        authorized_source_ids=["channel:ch_1", "direct:cli"],
        default_source_id=None,
    )
    assert flt_multi.feed("Hello without header") == ""
    assert flt_multi.finish() == ""
    assert flt_multi.state == FirstLineFilterState.VIOLATION_HOLD
    assert flt_multi.violation_reason == "missing_addressing_header"


# ---------------------------------------------------------------------------
# 2. SwitchboardEgressGate 4-state lifecycle, dual vs direct publication & LRU
# ---------------------------------------------------------------------------


async def test_switchboard_egress_gate_mixed_sinks_no_duplicate_thread_frames_and_lru() -> None:
    fake_redis = _FakeRedis()
    router = MessageRouter(fake_redis)  # type: ignore[arg-type]
    member_service = ChannelMemberService(router=router, redis=fake_redis)  # type: ignore[arg-type]
    channel_sink = ChannelSwitchboardSink(member_service=member_service, redis=fake_redis)  # type: ignore[arg-type]
    gate = SwitchboardEgressGate(
        redis=fake_redis,  # type: ignore[arg-type]
        sinks={"channel": channel_sink},
        max_tracked_turns=3,
        max_draft_bytes=32,
    )

    ep_id = "thread:th_1"
    src_ch1 = _make_source(ep_id, "channel:ch_1", sink_kind="channel")
    src_ch2 = _make_source(ep_id, "channel:ch_2", sink_kind="channel")
    src_direct = _make_source(ep_id, "direct:cli", sink_kind="direct")

    # 1. Channel source emits Member-pure channel frame + 1 thread mirror frame.
    ok = await gate.emit_text_delta(ep_id, src_ch1, "turn_1", "Hello", part_index=1)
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
                "endpoint_id": ep_id,
                "source_id": "channel:ch_1",
                "thread_id": "th_1",
                "turn_id": "turn_1",
                "stream_id": "turn_1",
                "part_index": 1,
                "delta": {"kind": "text_delta", "text": "Hello"},
            },
        ),
    ]

    # 2. Direct source emits ONLY 1 thread frame (ZERO duplicate thread_events_key frames!).
    fake_redis.published.clear()
    assert await gate.emit_text_delta(ep_id, src_direct, "turn_1", "Direct chunk") is True
    assert len(fake_redis.published) == 1
    assert fake_redis.published[0] == (
        thread_events_key("th_1"),
        {
            "type": "ephemeral_delta",
            "endpoint_id": ep_id,
            "source_id": "direct:cli",
            "thread_id": "th_1",
            "turn_id": "turn_1",
            "stream_id": "turn_1",
            "part_index": 0,
            "delta": {"kind": "text_delta", "text": "Direct chunk"},
        },
    )

    # 3. reset_draft across BOTH channel:ch_1 and direct:cli emits 1 channel frame + 1 thread frame!
    fake_redis.published.clear()
    await gate.reset_draft(ep_id, "turn_1", reason="tool_call_superseded")
    topics = [topic for topic, _ in fake_redis.published]
    assert topics == [channel_stream_key("ch_1"), thread_events_key("th_1")]
    assert fake_redis.published[0][1]["delta"] == {
        "kind": "reset",
        "reason": "tool_call_superseded",
    }
    assert fake_redis.published[1][1]["source_id"] == "direct:cli"
    assert fake_redis.published[1][1]["delta"] == {
        "kind": "reset",
        "reason": "tool_call_superseded",
    }

    # 4. hold_for_tool, draft staging, discard, and max_draft_bytes enforcement.
    assert gate.hold_for_tool("turn_1") == TurnEgressState.HOLDING_FOR_TOOL
    draft = gate.stage_draft("turn_1", "staged text", reason="missing_header")
    assert gate.get_staged_draft("turn_1", draft.draft_id) == draft
    assert gate.discard_draft("turn_1", "drf_missing") is False
    draft2 = gate.stage_draft("turn_1", "temp")
    assert gate.discard_draft("turn_1", draft2.draft_id) is True
    assert gate.get_staged_draft("turn_1", draft2.draft_id) is None

    with pytest.raises(ValueError, match="max_draft_bytes"):
        gate.stage_draft("turn_1", "x" * 64)

    # 5. Stream to ch_2 only, then abort_turn fans out to ch_2 + thread stream (1 each).
    assert await gate.emit_text_delta(ep_id, src_ch2, "turn_1", " more") is True
    assert gate.get_turn_state("turn_1") == TurnEgressState.STREAMING_TEXT
    fake_redis.published.clear()
    assert await gate.abort_turn(ep_id, "turn_1", "cancelled_by_user") == TurnEgressState.ABORTED
    assert gate.get_staged_draft("turn_1", draft.draft_id) is None
    assert [topic for topic, _ in fake_redis.published] == [
        channel_stream_key("ch_2"),
        thread_events_key("th_1"),
    ]
    assert fake_redis.published[0][1]["delta"] == {
        "kind": "abort",
        "reason": "cancelled_by_user",
    }
    assert fake_redis.published[1][1]["delta"] == {
        "kind": "abort",
        "reason": "cancelled_by_user",
    }

    # Idempotent second abort publishes zero frames.
    fake_redis.published.clear()
    assert await gate.abort_turn(ep_id, "turn_1", "duplicate") == TurnEgressState.ABORTED
    assert fake_redis.published == []

    # Terminal ABORTED state rejects further deltas, holds, and drafts.
    with pytest.raises(ConflictError) as exc_delta:
        await gate.emit_text_delta(ep_id, src_ch1, "turn_1", "too late")
    assert exc_delta.value.code == "invalid_state"
    with pytest.raises(ConflictError) as exc_hold:
        gate.hold_for_tool("turn_1")
    assert exc_hold.value.code == "invalid_state"
    with pytest.raises(ConflictError) as exc_stage:
        gate.stage_draft("turn_1", "late draft")
    assert exc_stage.value.code == "invalid_state"

    # 6. Bounded LRU eviction (max_tracked_turns=3): add turn_2 (with draft), turn_3,
    #    refresh turn_1, add turn_4 -> evicts turn_2 AND its staged draft.
    gate.hold_for_tool("turn_2")
    draft_t2 = gate.stage_draft("turn_2", "temp draft")
    assert gate.get_staged_draft("turn_2", draft_t2.draft_id) == draft_t2
    gate.hold_for_tool("turn_3")
    assert gate.get_turn_state("turn_1") == TurnEgressState.ABORTED
    gate.hold_for_tool("turn_4")

    assert gate.get_turn_state("turn_2") is None
    assert gate.get_staged_draft("turn_2", draft_t2.draft_id) is None
    assert gate.get_turn_state("turn_1") == TurnEgressState.ABORTED
    assert gate.get_turn_state("turn_3") == TurnEgressState.HOLDING_FOR_TOOL
    assert gate.get_turn_state("turn_4") == TurnEgressState.HOLDING_FOR_TOOL


async def test_direct_sink_callbacks_and_error_isolation_plus_execution_step_protocol() -> None:
    fake_redis = _FakeRedis()
    callbacks_ok = _RecordingCallbacks()
    sink_ok = DirectSwitchboardSink(
        redis=fake_redis,  # type: ignore[arg-type]
        actor_callbacks=callbacks_ok,  # type: ignore[arg-type]
    )
    gate_ok = SwitchboardEgressGate(
        redis=fake_redis,  # type: ignore[arg-type]
        sinks={"direct": sink_ok},
    )
    src_direct = _make_source("thread:th_cb", "direct:cli", sink_kind="direct")
    receipt = await sink_ok.on_reply(
        None,  # type: ignore[arg-type]
        "thread:th_cb",
        src_direct,
        stream_id="turn_cb",
        content=SwitchboardMessageContent(text="Direct reply!"),
        sink_context={},
        idempotency_key="idem_direct",
    )
    assert receipt.committed_text == "Direct reply!"
    assert receipt.sink_kind == "direct"
    assert len(receipt.post_commit_events) == 1
    assert len(receipt.post_commit_callbacks) == 1

    await gate_ok.publish_receipt(receipt)
    assert len(fake_redis.published) == 1
    topic, frame = fake_redis.published[0]
    assert topic == thread_events_key("th_cb")
    assert frame["type"] == "switchboard_reply"
    assert frame["source_id"] == "direct:cli"
    assert frame["content"]["text"] == "Direct reply!"
    assert len(callbacks_ok.events) == 1
    assert callbacks_ok.events[0][0] == "switchboard_reply"
    assert callbacks_ok.events[0][1]["reply_id"] == receipt.external_message_id

    # Failing actor_callbacks in publish_receipt is isolated (logs warning, does not raise).
    failing_sink = DirectSwitchboardSink(
        redis=fake_redis,  # type: ignore[arg-type]
        actor_callbacks=_RecordingCallbacks(fail=True),  # type: ignore[arg-type]
    )
    gate_fail_cb = SwitchboardEgressGate(
        redis=fake_redis,  # type: ignore[arg-type]
        sinks={"direct": failing_sink},
    )
    receipt_fail = await failing_sink.on_reply(
        None,  # type: ignore[arg-type]
        "thread:th_cb",
        src_direct,
        stream_id="turn_cb_fail",
        content=SwitchboardMessageContent(text="Still publishes"),
        sink_context={},
    )
    await gate_fail_cb.publish_receipt(receipt_fail)

    # Typed ExecutionStepSink protocol: ChannelSwitchboardSink satisfies it, DirectSink does not.
    member_svc = ChannelMemberService(router=MessageRouter(), redis=None)
    ch_sink = ChannelSwitchboardSink(member_service=member_svc, redis=None)
    assert isinstance(ch_sink, ExecutionStepSink)
    assert not isinstance(sink_ok, ExecutionStepSink)

    gate_proto = SwitchboardEgressGate(sinks={"channel": ch_sink, "direct": sink_ok})
    src_ch = _make_source("thread:th_cb", "channel:ch_proto", sink_kind="channel")

    step_notes = gate_proto.build_execution_step_notifications(
        "thread:th_cb",
        src_ch,
        event_dict={"event_type": "tool_call", "seq": 1},
        thread_seq=1,
        turn_id="turn_p",
        causation_message_id="msg_0",
    )
    assert len(step_notes) == 1
    assert step_notes[0].topic == channel_stream_key("ch_proto")
    assert step_notes[0].payload["type"] == "execution_step"

    for private_type in ("input_ingested", "reply_committed", "transcript_input"):
        assert (
            gate_proto.build_execution_step_notifications(
                "thread:th_cb",
                src_ch,
                event_dict={"event_type": private_type, "seq": 2},
                thread_seq=2,
                turn_id="turn_p",
                causation_message_id=None,
            )
            == ()
        )
    assert (
        gate_proto.build_execution_step_notifications(
            "thread:th_cb",
            src_direct,
            event_dict={"event_type": "tool_call", "seq": 3},
            thread_seq=3,
            turn_id="turn_p",
            causation_message_id=None,
        )
        == ()
    )


async def test_switchboard_egress_gate_deliver_draft_validation_and_redis_errors() -> None:
    gate = SwitchboardEgressGate(max_draft_bytes=16)

    with pytest.raises(ValueError, match="either draft_id or content, not both"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            endpoint_id="thread:th_1",
            source_id="direct:cli",
            stream_id="turn_val",
            draft_id="drf_1",
            content="conflict",
        )

    with pytest.raises(ValueError, match="requires either draft_id or content"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            endpoint_id="thread:th_1",
            source_id="direct:cli",
            stream_id="turn_val",
        )

    with pytest.raises(NotFoundError) as exc_missing:
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            endpoint_id="thread:th_1",
            source_id="direct:cli",
            stream_id="turn_val",
            draft_id="drf_missing",
        )
    assert exc_missing.value.code == "not_found"

    with pytest.raises(ValueError, match="max_draft_bytes"):
        await gate.deliver_draft(
            None,  # type: ignore[arg-type]
            endpoint_id="thread:th_1",
            source_id="direct:cli",
            stream_id="turn_val",
            content="x" * 32,
        )

    failing_redis = _FakeRedis(fail_publish=True)
    failing_gate = SwitchboardEgressGate(redis=failing_redis)  # type: ignore[arg-type]
    src = _make_source("thread:th_1", "direct:cli", sink_kind="direct")
    assert await failing_gate.emit_text_delta("thread:th_1", src, "turn_err", "hi") is False
    assert await failing_gate.abort_turn("thread:th_1", "turn_err") == TurnEgressState.ABORTED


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

    notes = build_thread_event_notifications(evt, channel_id="ch_1", turn_id="turn_9")
    assert len(notes) == 2
    assert notes[0].payload["event"] == wire_evt
    assert notes[1].payload["event"] == wire_evt
