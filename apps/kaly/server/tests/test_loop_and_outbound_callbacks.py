"""Contract tests for Scheme-2 Agent Loop, Checkpoint/Reset, and OutboundCallbackWorker."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx2
import pytest

from kaly.loop.checkpoint import (
    ContinuableSnapshot,
    TieredCompaction,
    is_provider_valid,
    make_text_message,
    make_tool_call_part,
    make_tool_return_part,
    repair_interrupted_history,
    reset_context_from_events,
)
from kaly.loop.runner import ThreadLoopRunner
from kaly.loop.tools import (
    KalyRuntimeToolExecutor,
    build_effective_tool_policies,
    get_active_tool_definitions,
)
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.service import MachineService
from kaly.spi.plumbing import AdmissionGuard, verify_webhook_signature
from kaly.spi.protocols import AdmissionRequest, AdmissionResult, ModelStreamChunk
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.redis import thread_events_key
from kaly.switchboard.models import SwitchboardEnqueueInput
from kaly.switchboard.service import SwitchboardService
from kaly.worker.outbound_callbacks import OutboundCallbackWorker


class _StaticAdmission:
    def __init__(self, runtime_config: dict[str, Any]) -> None:
        self._cfg = runtime_config

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash="cfg_test_v1",
            runtime_config=dict(self._cfg),
            ephemeral_credentials={"api_key": "ephemeral-k"},
        )


class _ScriptedStreamingGateway:
    """Deterministic StreamingModelGateway emitting scripted steps."""

    def __init__(self, steps: list[list[ModelStreamChunk]]) -> None:
        self._steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        raise NotImplementedError

    async def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        self.calls.append({"provider_config": dict(provider_config), "payload": dict(payload)})
        chunks = self._steps.pop(0)
        for ch in chunks:
            yield ch


@pytest.mark.asyncio
async def test_scheme2_streaming_tool_step_no_retraction_and_sole_source_commit(
    sqlite_db: Database,
    fake_redis: Any,
) -> None:
    sb = SwitchboardService(redis=fake_redis)
    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session)
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            initial_sources=[{"source_id": "room:r1", "writable": True}],
        )
        await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="List bound sources and reply.",
            ),
        )
        await session.commit()

    # Step 1 emits thinking + intermediate commentary + tool call (list_sources).
    # Step 2 emits final answer text -> auto-committed to sole writable source room:r1!
    gateway = _ScriptedStreamingGateway(
        [
            [
                ModelStreamChunk(kind="thinking_delta", text="Checking sources..."),
                ModelStreamChunk(kind="text_delta", text="Let me inspect your sources."),
                ModelStreamChunk(
                    kind="tool_call_delta",
                    tool_call_index=0,
                    tool_call_id="call_1",
                    tool_name="list_sources",
                    arguments_delta="{}",
                ),
                ModelStreamChunk(
                    kind="usage", usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
                ),
                ModelStreamChunk(kind="done", finish_reason="tool_calls"),
            ],
            [
                ModelStreamChunk(kind="text_delta", text="You are connected to room:r1."),
                ModelStreamChunk(
                    kind="usage", usage={"input_tokens": 20, "output_tokens": 8, "total_tokens": 28}
                ),
                ModelStreamChunk(kind="done", finish_reason="stop"),
            ],
        ]
    )

    registry = MachineBackendRegistry()
    ka = KeepAwakeManager()
    machine_svc = MachineService(registry=registry, keep_awake_manager=ka)
    tool_exec = KalyRuntimeToolExecutor(
        database=sqlite_db,
        switchboard=sb,
        machine_service=machine_svc,
        redis=fake_redis,
    )
    runner = ThreadLoopRunner(
        database=sqlite_db,
        redis=fake_redis,
        switchboard=sb,
        admission_guard=AdmissionGuard(_StaticAdmission({"provider_type": "openai"})),
        model_gateway=gateway,
        tool_executor=tool_exec,
        enqueue_callbacks=True,
    )

    async with sqlite_db.session() as session:
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1")
        await session.commit()
        token = claimed[0].fencing_token

    outcome = await runner.run_turn(th.thread_id, token)
    assert outcome.status == "completed"
    assert outcome.steps_executed == 2
    assert outcome.committed_reply_event_id is not None

    # Verify Scheme-2 delta frames published with (turn_id, step, kind) and ZERO reset_draft.
    topic = thread_events_key(th.thread_id)
    delta_frames = [
        payload
        for ch, payload in fake_redis.published
        if ch == topic and payload["type"] == "delta"
    ]
    assert any(d["step"] == 1 and d["kind"] == "thinking" for d in delta_frames)
    assert any(
        d["step"] == 1 and d["kind"] == "text" and "inspect" in d["text"] for d in delta_frames
    )
    assert any(
        d["step"] == 2 and d["kind"] == "text" and "room:r1" in d["text"] for d in delta_frames
    )
    assert not any(
        payload.get("type") in ("reset_draft", "abort_turn") for _, payload in fake_redis.published
    )

    # Verify durable trajectory ledger & committed reply event.
    async with sqlite_db.session() as session:
        events = await repositories.list_thread_events(session, thread_id=th.thread_id)
        types = [e.event_type for e in events]
        assert "input_ingested" in types
        assert "assistant_step" in types
        assert "tool_call" in types
        assert "tool_result" in types
        assert "reply_committed" in types
        assert "turn_ended" in types
        reply_ev = next(e for e in events if e.event_type == "reply_committed")
        assert reply_ev.payload_json["source_id"] == "room:r1"
        assert reply_ev.payload_json["method"] == "direct_text"
        assert reply_ev.payload_json["text"] == "You are connected to room:r1."

        # Verify OutboundCallbackWorker delivers HMAC-signed webhook with X-Kaly-Event-Id.
        received_requests: list[httpx2.Request] = []

        def _webhook_handler(req: httpx2.Request) -> httpx2.Response:
            received_requests.append(req)
            return httpx2.Response(200, json={"ok": True})

        client = httpx2.AsyncClient(transport=httpx2.MockTransport(_webhook_handler))
        cb_worker = OutboundCallbackWorker(
            database=sqlite_db,
            callback_url="http://kapy.local/internal/kaly/callbacks",
            callback_secret="super-secret",
            allowed_hosts=("kapy.local",),
            http_client=client,
        )
        dispatched = await cb_worker.process_once()
        await client.aclose()
        assert dispatched >= 2  # reply_committed + turn_ended
        reply_req = next(
            r for r in received_requests if json.loads(r.content)["event_type"] == "reply_committed"
        )
        assert reply_req.headers["x-kaly-event-id"] == reply_ev.event_id
        assert verify_webhook_signature(
            "super-secret",
            reply_req.headers["x-kaly-timestamp"],
            reply_req.content,
            reply_req.headers["x-kaly-signature"],
        )

    await tool_exec.aclose()
    await ka.aclose()


@pytest.mark.asyncio
async def test_binary_policy_denial_and_multisource_explicit_reply(
    sqlite_db: Database,
    fake_redis: Any,
) -> None:
    sb = SwitchboardService(redis=fake_redis)
    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session)
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            initial_sources=[
                {"source_id": "room:r1", "writable": True},
                {"source_id": "room:r2", "writable": True},
            ],
        )
        await sb.enqueue(
            session,
            SwitchboardEnqueueInput(thread_id=th.thread_id, source_id="room:r2", body_text="hi"),
        )
        await session.commit()

    # Step 1 tries default-denied create_machine -> fails closed policy_denied;
    # Step 2 calls reply(room:r2, "done") explicitly -> commits cleanly.
    gateway = _ScriptedStreamingGateway(
        [
            [
                ModelStreamChunk(
                    kind="tool_call_delta",
                    tool_call_index=0,
                    tool_call_id="call_deny",
                    tool_name="create_machine",
                    arguments_delta='{"backend_type":"local"}',
                ),
                ModelStreamChunk(kind="done", finish_reason="tool_calls"),
            ],
            [
                ModelStreamChunk(
                    kind="tool_call_delta",
                    tool_call_index=0,
                    tool_call_id="call_rep",
                    tool_name="reply",
                    arguments_delta='{"source_id":"room:r2","content":"handled"}',
                ),
                ModelStreamChunk(kind="done", finish_reason="tool_calls"),
            ],
            [
                ModelStreamChunk(kind="text_delta", text="Internal wrap-up note"),
                ModelStreamChunk(kind="done", finish_reason="stop"),
            ],
        ]
    )

    machine_svc = MachineService(
        registry=MachineBackendRegistry(), keep_awake_manager=KeepAwakeManager()
    )
    tool_exec = KalyRuntimeToolExecutor(
        database=sqlite_db, switchboard=sb, machine_service=machine_svc, redis=fake_redis
    )
    runner = ThreadLoopRunner(
        database=sqlite_db,
        redis=fake_redis,
        switchboard=sb,
        admission_guard=AdmissionGuard(_StaticAdmission({"provider_type": "openai"})),
        model_gateway=gateway,
        tool_executor=tool_exec,
        enqueue_callbacks=False,
    )

    async with sqlite_db.session() as session:
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1")
        await session.commit()
        token = claimed[0].fencing_token

    outcome = await runner.run_turn(th.thread_id, token)
    assert outcome.status == "completed"

    async with sqlite_db.session() as session:
        events = await repositories.list_thread_events(session, thread_id=th.thread_id)
        denied_results = [
            e
            for e in events
            if e.event_type == "tool_result" and e.payload_json.get("status") == "policy_denied"
        ]
        assert len(denied_results) == 1
        assert denied_results[0].payload_json["tool_name"] == "create_machine"

        # Only explicit reply() committed (plain text on 2-source thread did NOT commit).
        replies = [e for e in events if e.event_type == "reply_committed"]
        assert len(replies) == 1
        assert replies[0].payload_json["source_id"] == "room:r2"
        assert replies[0].payload_json["method"] == "reply_tool"
    await tool_exec.aclose()


@pytest.mark.asyncio
async def test_interruption_repair_lightweight_reset_and_compaction(
    sqlite_db: Database,
) -> None:
    # 1. Dangling tool-call repair produces strictly provider-valid history.
    dangling = ContinuableSnapshot(
        provider_family="openai",
        messages=[
            make_text_message("user", "run build"),
            {
                "role": "assistant",
                "parts": [
                    make_tool_call_part(
                        tool_call_id="tc_crash", tool_name="machine_exec", args={"cmd": "make"}
                    )
                ],
            },
        ],
    )
    assert is_provider_valid(dangling.messages) is False
    repaired, notices = await repair_interrupted_history(
        None,
        thread_id="th_demo",
        expected_token=1,
        snapshot=dangling,
        unresolved_effects=(),
        interrupted_reason="worker_crash",
    )
    assert is_provider_valid(repaired.messages) is True
    assert "[system:recovery]" in notices[0]

    # 2. TieredCompaction protects `reply` tool returns while clearing bulky exec outputs.
    big_output = "x" * 5000
    history = [
        make_text_message("user", "start"),
        {
            "role": "assistant",
            "parts": [
                make_tool_call_part(tool_call_id="c1", tool_name="machine_exec", args={}),
                make_tool_call_part(tool_call_id="c2", tool_name="reply", args={}),
            ],
        },
        {
            "role": "user",
            "parts": [
                make_tool_return_part(
                    tool_call_id="c1", tool_name="machine_exec", content=big_output
                ),
                make_tool_return_part(tool_call_id="c2", tool_name="reply", content=big_output),
            ],
        },
        make_text_message("assistant", "ok"),
        make_text_message("user", "next"),
        make_text_message("assistant", "done"),
    ]
    comp = TieredCompaction(
        tier1_threshold_chars=100, tier2_threshold_chars=100_000, tier1_keep_recent_messages=2
    )
    comp_res = await comp.compact(history)
    assert comp_res.tier1_applied is True
    assert comp_res.cleared_tool_results == 1
    ret_parts = comp_res.messages[2]["parts"]
    assert ret_parts[0]["content"]["cleared"] is True
    assert ret_parts[1]["content"] == big_output  # reply protected!

    # 3. Lightweight reset_context_from_events seeds clean baseline from input/reply facts.
    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session)
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        th.has_pending_work = True
        await session.flush()
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1")
        token = claimed[0].fencing_token
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="input_ingested",
            payload_json={"rendered_text": "hello"},
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="reply_committed",
            payload_json={"source_id": "room:r1", "text": "hi there"},
        )
        reset_res = await reset_context_from_events(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            reason="manual_reset",
        )
        await session.commit()
        assert reset_res.event.event_type == "context_reset"
        assert len(reset_res.snapshot.messages) >= 2


def test_frozen_tool_catalog_policies_exclude_removed_tools() -> None:
    policies = build_effective_tool_policies({"enabled_capability_families": ["processes"]})
    active = {d["name"] for d in get_active_tool_definitions(policies)}
    assert "reply" in active
    assert "machine_exec" in active
    assert "machine_keep_awake" in active
    assert "machine_process_spawn" in active
    assert "create_machine" not in active  # default deny
    assert "deliver_draft" not in active
    assert "machine_files_list" not in active
    assert "spawn_subagent" not in active
