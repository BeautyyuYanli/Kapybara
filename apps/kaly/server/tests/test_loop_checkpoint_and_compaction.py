"""Unit and PostgreSQL integration tests for loop checkpoints, repair, rebuild, and compaction.

Covers Proposal §3.1 & Required Test Coverage #2:
- ``ContinuableSnapshot`` strict Pydantic schema validation and corruption handling.
- Two-phase ``ToolEffect`` persistence and recovery of dangling ``started`` effects.
- ``repair_interrupted_history`` (synthetic ``ToolReturnPart``, ``[system:recovery]``,
  preserved ``mounted_machines``/``last_machine_state_digest``, and ``is_provider_valid`` gating).
- 4-step ``rebuild_context_from_thread`` (Thread Transcript Projection over
  ``kaly_thread_events``) surviving Channel leave / archive / tombstone,
  ``max_verbatim_messages`` Tier 2 compaction, and persisted PG state assertions.
- ``TieredCompaction`` (Tier 1 excluding ``reply_to``/``deliver_draft``, Tier 2 normalizing
  egress tool pairs ONLY on trigger, and extractive fallback).
- Single normalized ``build_effective_tool_policies`` (``allow | deny``), multi-provider
  schema translation, and ``_build_provider_payload`` for Anthropic and Gemini wire formats.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from kaly.loop.checkpoint import (
    ContinuableSnapshot,
    TieredCompaction,
    clear_tool_results,
    ingest_inbox_deliveries,
    is_provider_valid,
    list_pending_inbox_deliveries,
    make_text_message,
    make_tool_call_part,
    make_tool_return_part,
    normalize_egress_tool_pairs,
    project_transcript_event,
    rebuild_context_from_thread,
    record_tool_effect_finished,
    record_tool_effect_started,
    repair_interrupted_history,
)
from kaly.loop.runner import ThreadLoopRunner, _build_provider_payload
from kaly.loop.tools import (
    build_effective_tool_policies,
    build_provider_tools,
    get_active_tool_definitions,
)
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.models import ChannelMember, ThreadEvent, ThreadMachine

# ---------------------------------------------------------------------------
# Unit Tests (No External Services Required)
# ---------------------------------------------------------------------------


def test_continuable_snapshot_roundtrip_and_corruption_detection() -> None:
    snap = ContinuableSnapshot(
        messages=[
            make_text_message("user", "Hello"),
            make_text_message("assistant", "Hi there"),
        ],
        mounted_machines=[{"alias": "workspace", "machine_id": "mc_1", "permissions": "rw"}],
        provider_family="openai",
    )
    raw = snap.to_dict()
    loaded = ContinuableSnapshot.from_dict(raw)
    assert loaded is not None
    assert loaded.provider_family == "openai"
    assert len(loaded.messages) == 2
    assert loaded.mounted_machines[0]["machine_id"] == "mc_1"

    # Corrupt payloads (including strict type mismatches) must return None.
    assert ContinuableSnapshot.from_dict(None) is None
    assert ContinuableSnapshot.from_dict({"version": 999, "messages": []}) is None
    assert ContinuableSnapshot.from_dict({"version": True, "messages": []}) is None
    assert ContinuableSnapshot.from_dict({"version": 1, "messages": "not-a-list"}) is None
    assert ContinuableSnapshot.from_dict({"version": 1, "messages": [123]}) is None
    assert ContinuableSnapshot.from_dict({"version": 1, "messages": [{"role": "user"}]}) is None
    assert (
        ContinuableSnapshot.from_dict(
            {
                "version": 1,
                "messages": [{"role": "user", "parts": [{"part_kind": "bogus"}]}],
            }
        )
        is None
    )


def test_build_provider_payload_anthropic_and_gemini_wire_formats() -> None:
    messages: list[dict[str, Any]] = [
        make_text_message("system", "Ignored inline system"),
        make_text_message("user", "Check status"),
        {
            "role": "assistant",
            "parts": [
                {"part_kind": "thinking", "content": "Need to run tool"},
                {"part_kind": "text", "content": "Running tool now."},
                make_tool_call_part(
                    tool_call_id="tc_1", tool_name="reply_to", args={"to": "channel:ch_1"}
                ),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="tc_1", tool_name="reply_to", content={"ok": True}
                ),
                {"part_kind": "text", "content": "Follow-up"},
            ],
        },
    ]
    tool_defs = [
        {
            "name": "reply_to",
            "description": "Send message",
            "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}},
        }
    ]

    anth = _build_provider_payload(
        provider_family="anthropic",
        provider_config={"type": "anthropic", "model": "claude-sonnet-4", "max_tokens": 2048},
        system_prompt="Top-level system",
        messages=messages,
        tool_definitions=tool_defs,
    )
    assert anth["system"] == "Top-level system"
    assert anth["model"] == "claude-sonnet-4"
    assert anth["max_tokens"] == 2048
    assert len(anth["messages"]) == 3
    assert anth["messages"][1]["role"] == "assistant"
    block_types = [b["type"] for b in anth["messages"][1]["content"]]
    assert block_types == ["thinking", "text", "tool_use"]
    assert anth["messages"][2]["content"][0]["type"] == "tool_result"
    assert anth["messages"][2]["content"][0]["tool_use_id"] == "tc_1"
    assert anth["tools"][0]["name"] == "reply_to"
    assert "input_schema" in anth["tools"][0]

    gem = _build_provider_payload(
        provider_family="gemini",
        provider_config={"type": "gemini", "model": "gemini-3.5-flash"},
        system_prompt="Gemini system",
        messages=messages,
        tool_definitions=tool_defs,
    )
    assert gem["systemInstruction"] == {"parts": [{"text": "Gemini system"}]}
    assert len(gem["contents"]) == 3
    assert gem["contents"][1]["role"] == "model"
    assert gem["contents"][1]["parts"][0] == {"text": "Running tool now."}
    assert gem["contents"][1]["parts"][1]["functionCall"]["name"] == "reply_to"
    assert gem["contents"][1]["parts"][1]["functionCall"]["id"] == "tc_1"
    assert gem["contents"][1]["parts"][1]["thoughtSignature"] == "skip_thought_signature_validator"
    assert gem["contents"][2]["parts"][0]["functionResponse"]["name"] == "reply_to"
    assert gem["contents"][2]["parts"][0]["functionResponse"]["id"] == "tc_1"
    assert gem["contents"][2]["parts"][0]["functionResponse"]["response"] == {"ok": True}
    assert gem["tools"][0]["functionDeclarations"][0]["name"] == "reply_to"
    assert "parametersJsonSchema" in gem["tools"][0]["functionDeclarations"][0]

    signed_messages = [
        make_text_message("user", "Run signed tool"),
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(
                    tool_call_id="tc_signed",
                    tool_name="reply_to",
                    args={"to": "channel:ch_1"},
                    thought_signature="sig_abc123",
                ),
            ],
        },
    ]
    gem_signed = _build_provider_payload(
        provider_family="gemini",
        provider_config={"kind": "gemini", "model": "gemini-3.5-flash"},
        system_prompt="",
        messages=signed_messages,
        tool_definitions=tool_defs,
    )
    assert gem_signed["contents"][1]["parts"][0]["thoughtSignature"] == "sig_abc123"


def test_project_transcript_event_formats_input_and_output() -> None:
    ev_in = ThreadEvent(
        event_id="ev_1",
        thread_id="th_1",
        seq=1,
        event_type="transcript_input",
        payload_json={
            "channel_id": "ch_1",
            "channel_message_id": "msg_1",
            "channel_seq": 42,
            "from": {"kind": "user", "id": "alice", "display_name": "Alice"},
            "to": ["thread:th_1"],
            "reply_to": "msg_0",
            "text": "Please inspect logs",
            "attachments": [],
        },
    )
    projected_in = project_transcript_event(ev_in)
    assert projected_in is not None
    assert projected_in["role"] == "user"
    assert projected_in["parts"][0]["content"] == (
        "[from: user:alice | channel: ch_1 | seq: 42 | message_id: msg_1"
        " | reply_to: msg_0 | to: thread:th_1]\nPlease inspect logs"
    )

    ev_out = ThreadEvent(
        event_id="ev_2",
        thread_id="th_1",
        seq=2,
        event_type="transcript_output",
        payload_json={
            "channel_id": "ch_1",
            "channel_message_id": "msg_2",
            "channel_seq": 43,
            "to": ["user:alice"],
            "text": "Logs look clean.",
            "attachments": [],
        },
    )
    projected_out = project_transcript_event(ev_out)
    assert projected_out is not None
    assert projected_out["role"] == "assistant"
    assert projected_out["parts"][0]["content"] == "@to: channel:ch_1\nLogs look clean."

    ev_other = ThreadEvent(
        event_id="ev_3",
        thread_id="th_1",
        seq=3,
        event_type="tool_call",
        payload_json={"tool_name": "machine_exec"},
    )
    assert project_transcript_event(ev_other) is None


@pytest.mark.asyncio
async def test_repair_interrupted_history_injects_synthetic_tool_return_and_notices() -> None:
    messages: list[dict[str, Any]] = [
        make_text_message("user", "Run build"),
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(
                    tool_call_id="tc_dangling",
                    tool_name="machine_exec",
                    args={"cmd": "make test"},
                ),
                make_tool_call_part(
                    tool_call_id="tc_done",
                    tool_name="machine_list_files",
                    args={"path": "."},
                ),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="tc_done",
                    tool_name="machine_list_files",
                    content={"entries": []},
                ),
            ],
        },
    ]

    assert is_provider_valid(messages) is False

    prev_mounts = [
        {"alias": "dev", "machine_id": "mc_old"},
        {"alias": "gpu", "machine_id": "mc_gpu_1"},
    ]
    snap = ContinuableSnapshot(
        messages=messages,
        mounted_machines=list(prev_mounts),
        last_machine_state_digest="sha256:prev_digest",
        provider_family="openai",
    )
    current_mount = ThreadMachine(
        thread_id="th_1",
        machine_id="mc_gpu_2",
        alias="gpu",
        permissions="rw",
    )
    repaired_snap, notices = await repair_interrupted_history(
        None,
        thread_id="th_1",
        expected_token=1,
        snapshot=snap,
        unresolved_effects=[],
        current_mounts=[current_mount],
        interrupted_reason="worker_lease_expired",
    )

    assert any("[system:recovery]" in n for n in notices)
    assert is_provider_valid(repaired_snap.messages) is True
    # P1-13: repair preserves previous mounted_machines & last_machine_state_digest so the
    # single <machine_state_update> delta path detects both mc_old removal & same-alias rebind!
    assert repaired_snap.mounted_machines == prev_mounts
    assert repaired_snap.last_machine_state_digest == "sha256:prev_digest"

    synthetic_returns = [
        part
        for msg in repaired_snap.messages
        for part in msg.get("parts", [])
        if part.get("part_kind") == "tool-return" and part.get("tool_call_id") == "tc_dangling"
    ]
    assert len(synthetic_returns) == 1
    assert synthetic_returns[0]["content"]["status"] == "interrupted_without_observed_result"

    all_user_text = "\n".join(
        str(part.get("content") or "")
        for msg in repaired_snap.messages
        if msg.get("role") == "user"
        for part in msg.get("parts", [])
        if part.get("part_kind") == "text"
    )
    assert "[system:recovery]" in all_user_text
    assert "worker_lease_expired" in all_user_text
    assert "[system:machine_detached]" not in all_user_text


@pytest.mark.asyncio
async def test_tiered_compaction_tier1_excludes_egress_tools_and_tier2_normalizes() -> None:
    large_blob = "X" * 4000
    history: list[dict[str, Any]] = [
        make_text_message("user", "Inspect workspace and report."),
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(
                    tool_call_id="tc_1",
                    tool_name="machine_read_file",
                    args={"path": "big.log"},
                ),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="tc_1",
                    tool_name="machine_read_file",
                    content={"content": large_blob},
                ),
            ],
        },
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(
                    tool_call_id="tc_2",
                    tool_name="reply_to",
                    args={"channel_id": "ch_1", "content": "Important status update"},
                ),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="tc_2",
                    tool_name="reply_to",
                    content={"status": "delivered", "message_id": "msg_1", "detail": "Y" * 2500},
                ),
            ],
        },
        make_text_message("assistant", "Unaddressed draft content"),
        make_text_message(
            "user",
            "[system:egress_violation] Please use deliver_draft with draft_id=dr_1",
        ),
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(
                    tool_call_id="tc_3",
                    tool_name="deliver_draft",
                    args={"draft_id": "dr_1", "channel_id": "ch_1"},
                ),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="tc_3",
                    tool_name="deliver_draft",
                    content={"status": "delivered", "draft_id": "dr_1", "content": "Z" * 2500},
                ),
            ],
        },
        make_text_message("user", "Recent message 1"),
        make_text_message("assistant", "Recent reply 1"),
        make_text_message("user", "Recent message 2"),
        make_text_message("assistant", "Recent reply 2"),
    ]

    cleared, cleared_count = clear_tool_results(history, keep_recent_messages=4)
    assert cleared_count == 1
    assert any(
        part.get("tool_name") == "machine_read_file"
        and part.get("content", {}).get("cleared") is True
        for msg in cleared
        for part in msg.get("parts", [])
    )
    reply_to_returns = [
        part
        for msg in cleared
        for part in msg.get("parts", [])
        if part.get("part_kind") == "tool-return" and part.get("tool_name") == "reply_to"
    ]
    deliver_draft_returns = [
        part
        for msg in cleared
        for part in msg.get("parts", [])
        if part.get("part_kind") == "tool-return" and part.get("tool_name") == "deliver_draft"
    ]
    assert reply_to_returns[0]["content"]["detail"] == "Y" * 2500
    assert deliver_draft_returns[0]["content"]["content"] == "Z" * 2500

    comp_tier1_only = TieredCompaction(
        tier1_threshold_chars=5000,
        tier2_threshold_chars=50_000,
        tier1_keep_recent_messages=4,
    )
    res1 = await comp_tier1_only.compact(history)
    assert res1.tier1_applied is True
    assert res1.tier2_applied is False
    assert res1.cleared_tool_results == 1
    assert any(
        part.get("part_kind") == "tool-call" and part.get("tool_name") == "reply_to"
        for msg in res1.messages
        for part in msg.get("parts", [])
    )

    normalized = normalize_egress_tool_pairs(history)
    assert not any(
        part.get("part_kind") == "tool-call"
        and part.get("tool_name") in ("reply_to", "deliver_draft")
        for msg in normalized
        for part in msg.get("parts", [])
    )
    assistant_texts = [
        part.get("content")
        for msg in normalized
        if msg.get("role") == "assistant"
        for part in msg.get("parts", [])
        if part.get("part_kind") == "text"
    ]
    assert any("Important status update" in str(t) for t in assistant_texts)
    assert any("Unaddressed draft content" in str(t) for t in assistant_texts)

    seen_summary_inputs: list[list[dict[str, Any]]] = []

    async def fake_summarizer(older: Sequence[Mapping[str, Any]]) -> str:
        seen_summary_inputs.append([dict(m) for m in older])
        return "Summary of earlier conversation and delivered updates."

    comp_tier2 = TieredCompaction(
        tier1_threshold_chars=500,
        tier2_threshold_chars=1000,
        tier1_keep_recent_messages=4,
        tier2_keep_recent_messages=4,
        summarizer=fake_summarizer,
    )
    res2 = await comp_tier2.compact(history)
    assert res2.tier2_applied is True
    assert len(seen_summary_inputs) == 1
    assert any(
        "[system:compacted_summary]" in str(part.get("content") or "")
        for msg in res2.messages
        for part in msg.get("parts", [])
    )
    assert not any(
        part.get("part_kind") == "tool-call"
        and part.get("tool_name") in ("reply_to", "deliver_draft")
        for msg in seen_summary_inputs[0]
        for part in msg.get("parts", [])
    )

    async def failing_summarizer(_msgs: Sequence[Mapping[str, Any]]) -> str:
        raise RuntimeError("boom")

    comp_fallback = TieredCompaction(
        tier1_threshold_chars=500,
        tier2_threshold_chars=1000,
        tier1_keep_recent_messages=4,
        tier2_keep_recent_messages=4,
        summarizer=failing_summarizer,
    )
    res_fb = await comp_fallback.compact(history)
    assert res_fb.tier2_applied is True
    assert "[system:compacted_summary]" in str(res_fb.messages[0]["parts"][0]["content"])


def test_tool_policy_resolution_and_provider_schemas() -> None:
    # Per-session tool catalog is frozen independent of live mount count (Overlay §6.2).
    pol_default = build_effective_tool_policies(None, harness_type="pydantic_ai")
    assert pol_default["reply_to"] == "allow"
    assert pol_default["machine_exec"] == "allow"
    assert pol_default["machine_files_list"] == "allow"
    assert pol_default["remote_machine_exec"] == "deny"
    assert pol_default["create_machine"] == "deny"
    assert pol_default["machine_fork"] == "deny"
    assert pol_default["machine_snapshot"] == "deny"
    assert pol_default["machine_process_spawn"] == "deny"

    pol_custom = build_effective_tool_policies(
        {
            "enabled_capability_families": ["processes"],
            "tool_policies": {
                "create_machine": "allow",
                "machine_fork": "allow",
                "machine_snapshot": "allow",
                "machine_exec": True,
                "list_channel_members": False,
            },
        },
        harness_type="pydantic_ai",
        artifact_store_enabled=True,
    )
    assert pol_custom["machine_exec"] == "allow"
    assert pol_custom["remote_machine_exec"] == "deny"
    assert pol_custom["create_machine"] == "allow"
    assert pol_custom["machine_fork"] == "allow"
    assert pol_custom["machine_snapshot"] == "allow"
    assert pol_custom["machine_process_spawn"] == "allow"
    assert pol_custom["machine_terminal_screen"] == "allow"
    assert pol_custom["list_channel_members"] == "deny"
    assert pol_custom["list_joined_channels"] == "allow"
    assert pol_custom["upload_artifact"] == "allow"

    pol_oar = build_effective_tool_policies(None, harness_type="oar")
    assert pol_oar["machine_exec"] == "deny"
    assert pol_oar["remote_machine_exec"] == "allow"

    defs = get_active_tool_definitions(pol_custom)
    assert any(d["name"] == "machine_exec" for d in defs)
    assert any(d["name"] == "list_joined_channels" for d in defs)
    assert any(d["name"] == "create_machine" for d in defs)
    assert any(d["name"] == "machine_fork" for d in defs)
    assert any(d["name"] == "machine_snapshot" for d in defs)
    assert any(d["name"] == "machine_process_spawn" for d in defs)
    assert not any(d["name"] == "remote_machine_exec" for d in defs)
    assert not any(d["name"] == "list_channel_members" for d in defs)
    assert not any(d["name"] == "request_user_approval" for d in defs)
    assert not any(d["name"] == "send_to_channel" for d in defs)
    assert not any(d["name"] == "update_channel_members" for d in defs)

    openai_tools = build_provider_tools(defs, "openai")
    anthropic_tools = build_provider_tools(defs, "anthropic")
    gemini_tools = build_provider_tools(defs, "gemini")
    assert openai_tools[0]["type"] == "function"
    assert "input_schema" in anthropic_tools[0]
    assert "functionDeclarations" in gemini_tools[0]
    assert "parametersJsonSchema" in gemini_tools[0]["functionDeclarations"][0]


# ---------------------------------------------------------------------------
# PostgreSQL Integration Tests (Thread Transcript Projection & ToolEffect)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pg_two_phase_tool_effect_and_thread_transcript_rebuild_survives_archive(
    pg_database: Database,
) -> None:
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_test")
        ch_a = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        ch_b = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        t_main = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch_a.channel_id, role="member"),
                repositories.ChannelMembershipSpec(channel_id=ch_b.channel_id, role="member"),
            ],
        )
        t_main.has_pending_work = True
        await session.commit()

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_test", batch_size=1, lease_ttl_seconds=30
        )
        assert len(claimed) == 1
        token = claimed[0].fencing_token

        # Record multi-channel transcript_input / transcript_output + observation events.
        await repositories.append_thread_event(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            event_type="transcript_input",
            causation_message_id="msg_a1",
            payload_json={
                "channel_id": ch_a.channel_id,
                "channel_message_id": "msg_a1",
                "channel_seq": 1,
                "from": {"kind": "user", "id": "alice", "display_name": "Alice"},
                "to": [f"thread:{t_main.thread_id}"],
                "text": "Investigate issue from channel A",
                "attachments": [],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            event_type="tool_call",
            payload_json={"tool_name": "machine_exec"},
        )
        await repositories.append_thread_event(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            event_type="transcript_output",
            causation_message_id="msg_a2",
            payload_json={
                "channel_id": ch_a.channel_id,
                "channel_message_id": "msg_a2",
                "channel_seq": 2,
                "to": ["user:alice"],
                "text": "Replied on channel A",
                "attachments": [],
            },
        )
        last_tx_ev = await repositories.append_thread_event(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            event_type="transcript_input",
            causation_message_id="msg_b1",
            payload_json={
                "channel_id": ch_b.channel_id,
                "channel_message_id": "msg_b1",
                "channel_seq": 1,
                "from": {"kind": "external_actor", "id": "ci_bot", "display_name": None},
                "to": [],
                "text": "Build green on channel B",
                "attachments": [],
            },
        )

        # Archive ch_a and leave ch_b BEFORE rebuilding: transcript remains 100% self-contained!
        await repositories.archive_channel(session, ch_a.channel_id)
        await repositories.remove_channel_member(
            session,
            channel_id=ch_b.channel_id,
            actor_kind="thread",
            actor_id=t_main.thread_id,
        )

        eff_started = await record_tool_effect_started(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            tool_call_id="tc_unfinished",
            tool_name="machine_exec",
            turn_id="turn_prev",
        )
        assert eff_started.status == "started"

        eff_finished = await record_tool_effect_started(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            tool_call_id="tc_finished",
            tool_name="machine_read_file",
            turn_id="turn_prev",
        )
        eff_finished = await record_tool_effect_finished(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            tool_call_id="tc_finished",
            tool_name="machine_read_file",
            status="completed",
            result_summary={"ok": True},
        )
        assert eff_finished.status == "completed"

        # Step 1-4 rebuild with max_verbatim_messages=2 triggers Tier 2 summary over oldest entry.
        rebuild_res = await rebuild_context_from_thread(
            session,
            thread_id=t_main.thread_id,
            expected_token=token,
            reason="checkpoint_corrupted",
            max_verbatim_messages=2,
            provider_family="openai",
            config_hash="cfg_v1",
        )
        await session.commit()

        assert rebuild_res.transcript_event_count == 3
        assert rebuild_res.last_transcript_event_seq == last_tx_ev.seq
        assert rebuild_res.repaired_effect_ids == ("tc_unfinished",)
        joined = json.dumps(rebuild_res.snapshot.messages)
        assert "[system:compacted_summary]" in joined
        assert "Replied on channel A" in joined
        assert "Build green on channel B" in joined
        assert "[system:context_rebuilt]" in joined
        assert "tc_unfinished" in joined

        # Reload persisted PostgreSQL state to verify checkpoint, event, & tool effects.
        persisted_ckpt = await repositories.get_latest_checkpoint(session, t_main.thread_id)
        assert persisted_ckpt is not None
        assert persisted_ckpt.state == "complete"
        assert persisted_ckpt.config_hash == "cfg_v1"
        assert persisted_ckpt.last_transcript_event_seq == last_tx_ev.seq

        evs = await repositories.list_thread_events(session, t_main.thread_id, after_seq=0)
        assert any(
            e.event_type == "context_rebuilt"
            and e.payload_json.get("reason") == "checkpoint_corrupted"
            and e.payload_json.get("last_transcript_event_seq") == last_tx_ev.seq
            for e in evs
        )

        # Verify event_types filter uses ix_kaly_tev_thread_transcript_seq cleanly.
        tx_only = await repositories.list_thread_events(
            session,
            t_main.thread_id,
            event_types=("transcript_input", "transcript_output"),
        )
        assert len(tx_only) == 3

        remaining_started = await repositories.list_tool_effects(
            session, t_main.thread_id, status="started"
        )
        assert remaining_started == []


@pytest.mark.asyncio
async def test_pg_ingest_inbox_deliveries_multi_channel_detached_skip_and_barrier(
    pg_database: Database,
) -> None:
    """Verify multi-channel ingest isolation, detached skip, preview filter, and barrier dedup."""
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_ingest_multi")
        ch_woken = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        ch_sibling = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        ch_detached = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch_woken.channel_id, role="member"),
                repositories.ChannelMembershipSpec(channel_id=ch_sibling.channel_id, role="member"),
                repositories.ChannelMembershipSpec(
                    channel_id=ch_detached.channel_id, role="member"
                ),
            ],
        )

        # Unwoken sibling channel has 2 unread messages (must NOT be ingested or advance cursor).
        await repositories.append_channel_message(
            session,
            channel_id=ch_sibling.channel_id,
            from_kind="user",
            from_id="u_sib",
            body_text="sibling unread 1",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_sibling.channel_id,
            from_kind="user",
            from_id="u_sib",
            body_text="sibling unread 2",
        )

        # Detached channel had a pending delivery before the thread left it.
        m_det = await repositories.append_channel_message(
            session,
            channel_id=ch_detached.channel_id,
            from_kind="user",
            from_id="u_det",
            body_text="stale detached message",
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th.thread_id,
            channel_message_id=m_det.message.message_id,
        )
        await repositories.remove_channel_member(
            session,
            channel_id=ch_detached.channel_id,
            actor_kind="thread",
            actor_id=th.thread_id,
        )

        # Woken channel: m1..m4 (multi-batch catch-up with batch_size=2), then m5..m6 on Turn 2.
        woken_msgs = []
        for idx in range(1, 5):
            res = await repositories.append_channel_message(
                session,
                channel_id=ch_woken.channel_id,
                from_kind="user",
                from_id="u_1",
                body_text=f"woken_msg_{idx}",
            )
            woken_msgs.append(res.message)
        m1, m2, m3, m4 = woken_msgs

        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th.thread_id,
            channel_message_id=m4.message_id,
        )
        await session.commit()

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_ingest", batch_size=1, lease_ttl_seconds=30
        )
        assert len(claimed) == 1
        th_claimed = claimed[0]
        token = th_claimed.fencing_token

        # _resolve_preview_origin_channel_id filters detached ch_detached via ChannelMember JOIN.
        preview = await list_pending_inbox_deliveries(session, th_claimed.thread_id)
        preview_origin = await ThreadLoopRunner._resolve_preview_origin_channel_id(
            session, th_claimed.thread_id, preview
        )
        assert preview_origin == ch_woken.channel_id

        # Turn 1 ingest (batch_size=2): skips ch_detached, ignores ch_sibling, catches up m1..m4
        # cleanly across paginated batches, and advances watermark monotonically to m4.seq!
        res1 = await ingest_inbox_deliveries(
            session,
            thread=th_claimed,
            expected_token=token,
            turn_id="turn_ing_1",
            batch_size=2,
        )
        assert res1.touched_channel_ids == (ch_woken.channel_id,)
        assert res1.causation_message_id == m4.message_id
        assert [m.message_id for m in res1.ingested_messages] == [
            m1.message_id,
            m2.message_id,
            m3.message_id,
            m4.message_id,
        ]

        mem_woken_1 = await session.get(
            ChannelMember, (ch_woken.channel_id, "thread", th_claimed.thread_id)
        )
        mem_sib_1 = await session.get(
            ChannelMember, (ch_sibling.channel_id, "thread", th_claimed.thread_id)
        )
        assert mem_woken_1 is not None and mem_woken_1.last_consumed_seq == m4.seq
        assert mem_sib_1 is not None and mem_sib_1.last_consumed_seq == 0

        # Enqueue m5..m6 for Turn 2 and verify deduplication & watermark advancement to m6.seq.
        m5 = (
            await repositories.append_channel_message(
                session,
                channel_id=ch_woken.channel_id,
                from_kind="user",
                from_id="u_1",
                body_text="woken_msg_5",
            )
        ).message
        m6 = (
            await repositories.append_channel_message(
                session,
                channel_id=ch_woken.channel_id,
                from_kind="user",
                from_id="u_1",
                body_text="woken_msg_6",
            )
        ).message
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th.thread_id,
            channel_message_id=m6.message_id,
        )

        res2 = await ingest_inbox_deliveries(
            session,
            thread=th_claimed,
            expected_token=token,
            turn_id="turn_ing_2",
            batch_size=2,
        )
        assert res2.touched_channel_ids == (ch_woken.channel_id,)
        assert res2.causation_message_id == m6.message_id
        assert [m.message_id for m in res2.ingested_messages] == [m5.message_id, m6.message_id]

        mem_woken_2 = await session.get(
            ChannelMember, (ch_woken.channel_id, "thread", th_claimed.thread_id)
        )
        mem_sib_2 = await session.get(
            ChannelMember, (ch_sibling.channel_id, "thread", th_claimed.thread_id)
        )
        assert mem_woken_2 is not None and mem_woken_2.last_consumed_seq == m6.seq
        assert mem_sib_2 is not None and mem_sib_2.last_consumed_seq == 0
        await session.commit()
