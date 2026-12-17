"""Integration tests for ``ThreadLoopRunner``, ``PendingActionGate``, and runtime tools.

Covers Required Test Coverage #1, #2 (runner paths), #3, #4, and all Rework P1/P2 findings
against live PostgreSQL + Redis:
1. Full ``ThreadLoopRunner`` turn lifecycle (deliver -> claim -> admission -> streaming
   ``ephemeral_delta`` -> tool call with two-phase ``ToolEffect`` -> final
   ``ChannelMessage`` commit -> telemetry + callback -> ``idle``).
2. Interruption recovery via real DB state (both with control-plane checkpoint AND with
   ``latest_checkpoint is None``), ``config_changed``, cross-provider history sanitization
   (verified directly on persisted PG ``ThreadCheckpoint`` and wire payload), standalone &
   mid-turn ``compact``, explicit ``rebuild_context``, and corrupted-checkpoint self-healing.
3. Non-blocking ``PendingAction`` deduplication -> single ``action_card`` (never waking
   peer threads or deducting credits) -> ``approve`` with & without ``override_args`` ->
   in-lease execution (`purpose="approved_action"`), ``rejected_by_config_change``,
   ``action_denied``, ``yield_turn_on_pending``, ``policy="deny"``, and
   ``request_user_approval`` end-to-end.
4. Deferred deliveries (``when="when_idle"`` & mid-turn ``when="after_turn"`` never
   leaked prematurely or double-injected), low-budget auto-wake convergence hint,
   dual-mode ``cooperative`` (including grace degradation & pending-work preservation)
   & ``force`` cancel (with deterministic pub/sub readiness & telemetry/callbacks),
   mid-turn ``steer``/``interrupt`` (with draft reset + preserved ``reply_to``),
   ``withdraw``, ``input_dropped``, ``revocation_check -> denied``, ``admission_denied`` /
   ``AdmissionTransientError`` backoff, separate ``loop_detected`` & ``request_limit_exceeded``
   & timeout guardrails, and ``VIOLATION_HOLD`` recovery/exhaustion + ``DONE`` suppression.
5. Complete runtime tool suite coverage (``create_machine`` + compensating destroy,
   ``attach_machine``, ``detach_machine``, ``retire_machine``, ``list_attached_machines``,
   ``machine_exec``, ``machine_files_{list,read,write}``, ``machine_keep_awake``,
   ``create_snapshot``, ``reply_to``, ``send_to_channel`` + ``outbound_mirror``,
   ``update_channel_members``, ``discard_draft``, ``upload_artifact``/``download_artifact``,
   ``read_channel_messages``, ``search_channel_messages``, and ``machine_lost``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kaly.egress.gate import EgressGate
from kaly.egress.router import ActorRef, DeliverInput, MessageContent, MessageRouter
from kaly.gateway.errors import GatewayHTTPError
from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from kaly.loop.checkpoint import (
    ContinuableSnapshot,
    make_text_message,
    make_tool_call_part,
    record_tool_effect_started,
)
from kaly.loop.pending_actions import PendingActionGate
from kaly.loop.runner import ThreadLoopRunner
from kaly.loop.tools import KalyRuntimeToolExecutor
from kaly.machine.backend import DaemonDialConfig, MachineBackendProfile
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.opensol_runtime import OpenSolMachineRuntime
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.snapshots import PortableSnapshotBackend
from kaly.spi.plumbing import AdmissionGuard
from kaly.spi.protocols import (
    AdmissionDeniedError,
    AdmissionRequest,
    AdmissionResult,
    AdmissionTransientError,
    ArtifactStore,
    ModelStreamChunk,
)
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, ForbiddenError
from kaly.storage.redis import (
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)
from kaly.transport.context import TunnelContext
from kaly.worker.machine_rpc import LocalMachineCommandDispatcher

# ---------------------------------------------------------------------------
# Deterministic Test Doubles & Pub/Sub Readiness Helpers
# ---------------------------------------------------------------------------


async def _wait_for_control_listener(
    redis: RedisClient, thread_id: str, *, max_wait_seconds: float = 5.0
) -> None:
    topic = thread_control_key(thread_id)
    deadline = asyncio.get_running_loop().time() + max_wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        counts = await redis.raw.pubsub_numsub(topic)
        if counts and counts[0][1] >= 1:
            return
        await asyncio.sleep(0.02)
    pytest.fail(
        f"Control listener for {thread_id} did not subscribe within {max_wait_seconds}s"
    )


class ScriptedAdmissionProvider:
    """Scripted ``AdmissionProvider`` returning configurable ``AdmissionResult`` or errors."""

    def __init__(self, handler: Callable[[AdmissionRequest], AdmissionResult | Exception]) -> None:
        self._handler = handler
        self.requests: list[AdmissionRequest] = []

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        self.requests.append(request)
        outcome = self._handler(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


StreamStepFn = Callable[
    [Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]],
    AsyncIterator[ModelStreamChunk],
]


class ScriptedStreamingGateway:
    """Deterministic ``StreamingModelGateway`` recording every request payload."""

    def __init__(self, steps: list[StreamStepFn]) -> None:
        self._steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        idx = len(self.calls)
        self.calls.append(
            {
                "provider_config": dict(provider_config),
                "credentials": dict(credentials),
                "payload": json.loads(json.dumps(payload)),
            }
        )
        fn = self._steps[min(idx, len(self._steps) - 1)]
        return fn(provider_config, credentials, payload)

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        text_parts: list[str] = []
        async for chunk in self.stream(
            provider_config=provider_config, credentials=credentials, payload=payload
        ):
            if chunk.kind == "text_delta" and chunk.text:
                text_parts.append(chunk.text)
        return {
            "content": "".join(text_parts),
            "tool_calls": [],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            "finish_reason": "stop",
        }


class RecordingTelemetry:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        self.records.append(dict(metrics))


class RecordingCallbacks:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        self.events.append((event_type, dict(payload)))


def _text_step(
    *chunks: str,
    thinking: str | None = None,
    delay_seconds: float = 0.0,
    usage: dict[str, int] | None = None,
) -> StreamStepFn:
    async def _gen(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        if thinking:
            yield ModelStreamChunk(kind="thinking_delta", text=thinking)
        for piece in chunks:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            yield ModelStreamChunk(kind="text_delta", text=piece)
        yield ModelStreamChunk(
            kind="usage",
            usage=usage or {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        )
        yield ModelStreamChunk(kind="done", finish_reason="stop")

    return _gen


def _tool_step(
    *calls: tuple[str, str, dict[str, Any]],
    usage: dict[str, int] | None = None,
) -> StreamStepFn:
    async def _gen(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        for idx, (call_id, name, args) in enumerate(calls):
            yield ModelStreamChunk(
                kind="tool_call_delta",
                tool_call_index=idx,
                tool_call_id=call_id,
                tool_name=name,
                arguments_delta=json.dumps(args),
            )
        yield ModelStreamChunk(
            kind="usage",
            usage=usage or {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")

    return _gen


async def _setup_thread(
    db: Database,
    *,
    addressing_mode: str = "implicit_default_recipient",
    role: str = "member",
    auto_wake_credit_limit: int | None = None,
) -> tuple[str, str, str]:
    async with db.session() as session:
        rg = await repositories.create_resource_group(
            session,
            namespace="ns_loop",
            auto_wake_credit_limit=auto_wake_credit_limit,
        )
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[("user", "user_1", "chat_user")],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            channel_role=role,  # type: ignore[arg-type]
            addressing_mode=addressing_mode,  # type: ignore[arg-type]
        )
        await session.commit()
        return rg.resource_group_id, ch.channel_id, th.thread_id


async def _deliver_text(
    db: Database,
    router: MessageRouter,
    *,
    channel_id: str,
    thread_id: str,
    content: str,
    when: str = "now",
    input_id: str | None = None,
    from_actor: ActorRef | None = None,
    origin: str = "user",
) -> str:
    async with db.session() as session:
        res = await router.deliver(
            session,
            DeliverInput(
                channel_id=channel_id,
                from_actor=from_actor or ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=thread_id),
                content=MessageContent(text=content),
                when=when,  # type: ignore[arg-type]
                input_id=input_id,
                origin=origin,  # type: ignore[arg-type]
            ),
        )
        await session.commit()
    await router.publish_notifications(res)
    return res.message.message_id


async def _deliver_and_claim(
    db: Database,
    router: MessageRouter,
    *,
    channel_id: str,
    thread_id: str,
    content: str,
    when: str = "now",
    input_id: str | None = None,
) -> tuple[str, int]:
    msg_id = await _deliver_text(
        db,
        router,
        channel_id=channel_id,
        thread_id=thread_id,
        content=content,
        when=when,
        input_id=input_id,
    )
    async with db.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_test", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        assert len(claimed) == 1
        assert claimed[0].thread_id == thread_id
        return msg_id, claimed[0].fencing_token


def _build_runner(
    db: Database,
    redis: RedisClient,
    *,
    admission_handler: Callable[[AdmissionRequest], AdmissionResult | Exception],
    steps: list[StreamStepFn],
    custom_handlers: Mapping[str, Callable[[TunnelContext, Mapping[str, Any]], Awaitable[Any]]]
    | None = None,
    custom_schemas: list[dict[str, Any]] | None = None,
    machine_dispatcher: Any = None,
    artifact_store: ArtifactStore | None = None,
    cooperative_cancel_grace_seconds: float = 0.4,
    default_request_limit: int = 20,
    default_turn_timeout_seconds: float = 30.0,
    default_max_identical_tool_repeats: int = 3,
    default_max_egress_retries: int = 2,
) -> tuple[
    ThreadLoopRunner,
    MessageRouter,
    ScriptedAdmissionProvider,
    ScriptedStreamingGateway,
    RecordingTelemetry,
    RecordingCallbacks,
]:
    router = MessageRouter(redis)
    egress_gate = EgressGate(router=router, redis=redis)
    pending_gate = PendingActionGate(database=db, router=router)
    admission_provider = ScriptedAdmissionProvider(admission_handler)
    admission_guard = AdmissionGuard(admission_provider)
    model_gateway = ScriptedStreamingGateway(steps)
    telemetry = RecordingTelemetry()
    callbacks = RecordingCallbacks()
    tool_executor = KalyRuntimeToolExecutor(
        database=db,
        egress_gate=egress_gate,
        pending_action_gate=pending_gate,
        machine_dispatcher=machine_dispatcher or UnconfiguredMachineCommandDispatcher(),
        artifact_store=artifact_store,
        telemetry=telemetry,
        custom_handlers=custom_handlers,
        custom_schemas=custom_schemas or (),
    )
    runner = ThreadLoopRunner(
        database=db,
        redis=redis,
        admission_guard=admission_guard,
        model_gateway=model_gateway,
        egress_gate=egress_gate,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
        telemetry=telemetry,
        actor_callbacks=callbacks,
        cooperative_cancel_grace_seconds=cooperative_cancel_grace_seconds,
        default_request_limit=default_request_limit,
        default_turn_timeout_seconds=default_turn_timeout_seconds,
        default_max_identical_tool_repeats=default_max_identical_tool_repeats,
        default_max_egress_retries=default_max_egress_retries,
        delta_flush_interval_seconds=0.01,
    )
    return runner, router, admission_provider, model_gateway, telemetry, callbacks


# ---------------------------------------------------------------------------
# 1. Full Turn Lifecycle (Streaming + Two-Phase ToolEffect + Commit + Idle)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_turn_lifecycle_streaming_tool_effect_and_commit(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    tool_invocations: list[dict[str, Any]] = []

    async def echo_tool(_ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        tool_invocations.append(dict(args))
        return {"echoed": args.get("value", "")}

    runner, router, _, _, telemetry, callbacks = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _req: AdmissionResult(
            config_hash="cfg_v1",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"echo_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-ephemeral"},
        ),
        steps=[
            _tool_step(("tc_1", "echo_tool", {"value": "hello-world"})),
            _text_step("Hello ", "from Kaly!", thinking="Checking echo output."),
        ],
        custom_handlers={"echo_tool": echo_tool},
        custom_schemas=[
            {
                "name": "echo_tool",
                "description": "Echo value",
                "inputSchema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                },
            }
        ],
    )

    channel_frames: list[dict[str, Any]] = []
    thread_frames: list[dict[str, Any]] = []
    sub_ready = asyncio.Event()

    async def _collect_live() -> None:
        pubsub = redis_client.raw.pubsub()
        await pubsub.subscribe(channel_stream_key(ch_id), thread_events_key(th_id))
        sub_ready.set()
        try:
            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                data = json.loads(str(msg["data"]))
                ch_name = str(msg["channel"])
                if ch_name == channel_stream_key(ch_id):
                    channel_frames.append(data)
                else:
                    thread_frames.append(data)
        finally:
            await pubsub.unsubscribe()
            await pubsub.aclose()

    sub_task = asyncio.create_task(_collect_live())
    await sub_ready.wait()

    try:
        _, token = await _deliver_and_claim(
            pg_database, router, channel_id=ch_id, thread_id=th_id, content="Ping!"
        )
        outcome = await runner.run_turn(th_id, token)
        await asyncio.sleep(0.05)
    finally:
        sub_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sub_task

    assert outcome.status == "completed"
    assert outcome.committed_message_id is not None
    assert tool_invocations == [{"value": "hello-world"}]

    assert any(f.get("type") == "ephemeral_delta" for f in channel_frames)
    assert any(
        f.get("type") == "ephemeral_delta"
        and isinstance(f.get("delta"), dict)
        and f["delta"].get("kind") == "thinking_delta"
        for f in thread_frames
    )
    # Regression (Finding #1): auto_commit=True execution_step frames must never double-publish.
    exec_step_frames = [f for f in channel_frames if f.get("type") == "execution_step"]
    seen_step_keys = [
        (f["event"]["event_type"], f["thread_seq"])
        for f in exec_step_frames
        if isinstance(f.get("event"), dict)
    ]
    assert len(seen_step_keys) == len(set(seen_step_keys)), (
        f"Duplicate execution_step WS frames published: {seen_step_keys}"
    )
    assert [et for et, _ in seen_step_keys].count("turn_started") == 1
    assert [et for et, _ in seen_step_keys].count("model_response") == 2

    async with pg_database.session() as session:
        msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=20)
        assert len(msgs) == 2
        assert msgs[1].from_id == th_id
        assert msgs[1].body_text == "Hello from Kaly!"

        effects = await repositories.list_tool_effects(session, th_id)
        assert len(effects) == 1
        assert effects[0].tool_call_id == "tc_1"
        assert effects[0].status == "completed"

        ckpt = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt is not None
        assert ckpt.state == "complete"
        assert ckpt.config_hash == "cfg_v1"

        thread = await repositories.get_thread(session, th_id)
        assert thread is not None
        assert thread.status == "idle"
        assert thread.lease_owner is None
        assert thread.has_pending_work is False
        assert thread.last_consumed_channel_seq >= msgs[0].seq

    assert any(
        r.get("event") == "turn_usage" and r["total_tokens"] == 35 for r in telemetry.records
    )
    assert any(
        ev == "turn_ended" and payload["status"] == "completed" for ev, payload in callbacks.events
    )


# ---------------------------------------------------------------------------
# 2. Deferred Deliveries (when_idle & mid-turn after_turn) & Low-Budget Hint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deferred_deliveries_when_idle_and_after_turn_no_leak_or_double_inject(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    rg_id, ch_id, th_id = await _setup_thread(pg_database, auto_wake_credit_limit=2)

    # Case 1: when_idle (seq 1) alongside when="now" (seq 2).
    runner1, router, _, gw1, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_def",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-d"},
        ),
        steps=[_text_step("Handled now first.")],
    )
    await _deliver_text(
        pg_database,
        router,
        channel_id=ch_id,
        thread_id=th_id,
        content="DEFERRED_IDLE_MSG",
        when="when_idle",
    )
    await _deliver_text(
        pg_database,
        router,
        channel_id=ch_id,
        thread_id=th_id,
        content="IMMEDIATE_NOW_MSG",
        when="now",
    )
    async with pg_database.session() as s:
        c1 = await repositories.claim_pending_threads(
            s, worker_id="wk_def1", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out1 = await runner1.run_turn(th_id, c1[0].fencing_token)
    assert out1.status == "completed"
    turn1_payload = json.dumps(gw1.calls[0]["payload"])
    assert "IMMEDIATE_NOW_MSG" in turn1_payload
    assert "DEFERRED_IDLE_MSG" not in turn1_payload

    async with pg_database.session() as s:
        th1 = await repositories.get_thread(s, th_id)
        assert th1 is not None and th1.has_pending_work is True

    # Turn 2 consumes DEFERRED_IDLE_MSG once and must NOT re-inject IMMEDIATE_NOW_MSG!
    runner2, _, _, gw2, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_def",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-d"},
        ),
        steps=[_text_step("Handled idle message now.")],
    )
    async with pg_database.session() as s:
        c2 = await repositories.claim_pending_threads(
            s, worker_id="wk_def2", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out2 = await runner2.run_turn(th_id, c2[0].fencing_token)
    assert out2.status == "completed"
    # Check only the newly appended final user message in Turn 2!
    last_user_msgs_2 = [
        m["content"] for m in gw2.calls[0]["payload"]["messages"] if m["role"] == "user"
    ]
    assert "DEFERRED_IDLE_MSG" in last_user_msgs_2[-1]
    assert "IMMEDIATE_NOW_MSG" not in last_user_msgs_2[-1]

    # Case 2: Mid-turn after_turn + mid-turn now steer (plus low-budget hint on non-user message).
    tool_entered = asyncio.Event()
    tool_release = asyncio.Event()

    async def hold_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool_entered.set()
        await tool_release.wait()
        return {"ok": True}

    runner3, router3, _, gw3, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_def3",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"hold_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-d"},
        ),
        steps=[
            _tool_step(("tc_h", "hold_tool", {})),
            _text_step("Finished after mid-turn steer."),
        ],
        custom_handlers={"hold_tool": hold_tool},
        custom_schemas=[
            {"name": "hold_tool", "description": "Hold", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok3 = await _deliver_and_claim(
        pg_database, router3, channel_id=ch_id, thread_id=th_id, content="Start mid-turn test"
    )
    task3 = asyncio.create_task(runner3.run_turn(th_id, tok3))
    await asyncio.wait_for(tool_entered.wait(), timeout=5.0)

    # Deliver after_turn BEFORE steer_now so after_turn has LOWER seq than steer_now!
    await _deliver_text(
        pg_database,
        router3,
        channel_id=ch_id,
        thread_id=th_id,
        content="MIDTURN_AFTER_TURN_MSG",
        when="after_turn",
        origin="automation",
    )
    await _deliver_text(
        pg_database,
        router3,
        channel_id=ch_id,
        thread_id=th_id,
        content="MIDTURN_STEER_NOW_MSG",
        when="now",
    )
    tool_release.set()
    out3 = await asyncio.wait_for(task3, timeout=5.0)
    assert out3.status == "completed"

    step2_user_msgs = [
        m["content"] for m in gw3.calls[1]["payload"]["messages"] if m["role"] == "user"
    ]
    assert "MIDTURN_STEER_NOW_MSG" in step2_user_msgs[-1]
    assert "MIDTURN_AFTER_TURN_MSG" not in json.dumps(gw3.calls[1]["payload"])

    # Turn 4 runs MIDTURN_AFTER_TURN_MSG once (with low-budget hint!) without duplicating steer!
    runner4, _, _, gw4, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_def3",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-d"},
        ),
        steps=[_text_step("Handled after_turn message.")],
    )
    async with pg_database.session() as s:
        rg = await repositories.get_resource_group(s, rg_id)
        assert rg is not None and rg.auto_wake_credits is not None and rg.auto_wake_credits <= 2
        c4 = await repositories.claim_pending_threads(
            s, worker_id="wk_def4", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out4 = await runner4.run_turn(th_id, c4[0].fencing_token)
    assert out4.status == "completed"
    last_user_4 = [
        m["content"] for m in gw4.calls[0]["payload"]["messages"] if m["role"] == "user"
    ][-1]
    assert "MIDTURN_AFTER_TURN_MSG" in last_user_4
    assert "MIDTURN_STEER_NOW_MSG" not in last_user_4
    assert "[budget:" in last_user_4


# ---------------------------------------------------------------------------
# 3. Interruption Recovery (With & Without Checkpoint) + Provider Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interruption_recovery_config_change_and_provider_sanitization(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    async with pg_database.session() as session:
        th = await repositories.get_thread(session, th_id)
        assert th is not None
        th.has_pending_work = True
        await session.commit()

    async with pg_database.session() as session:
        claimed_seed = await repositories.claim_pending_threads(
            session, worker_id="wk_crashed", batch_size=1, lease_ttl_seconds=30
        )
        seed_tok = claimed_seed[0].fencing_token
        await record_tool_effect_started(
            session,
            thread_id=th_id,
            expected_token=seed_tok,
            tool_call_id="tc_crashed_1",
            tool_name="machine_exec",
            turn_id="turn_crashed",
        )
        snap = ContinuableSnapshot(
            messages=[
                make_text_message("user", "Start task"),
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "part_kind": "thinking",
                            "content": "deep thought",
                            "signature": "anthropic_opaque_sig_xyz",
                            "provider": "anthropic",
                        },
                        {
                            "part_kind": "thinking",
                            "content": "",
                            "redacted_thinking": "encrypted_blob_secret",
                            "provider": "anthropic",
                        },
                        make_tool_call_part(
                            tool_call_id="tc_crashed_1",
                            tool_name="machine_exec",
                            args={"cmd": "sleep 60"},
                        ),
                    ],
                },
            ],
            mounted_machines=[{"alias": "dev", "machine_id": "mc_detached_1", "permissions": "rw"}],
            provider_family="anthropic",
        )
        await repositories.save_checkpoint(
            session,
            thread_id=th_id,
            expected_token=seed_tok,
            state="interrupted",
            locality="control_plane",
            snapshot_payload=snap.to_dict(),
            last_consumed_channel_seq=0,
            config_hash="cfg_anthropic_v1",
        )
        await repositories.release_lease(
            session,
            thread_id=th_id,
            expected_token=seed_tok,
            status="interrupted",
            has_pending_work=True,
            last_config_hash="cfg_anthropic_v1",
        )
        await session.commit()

    runner, router, _, gateway, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _req: AdmissionResult(
            config_hash="cfg_openai_v2",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o"}},
            ephemeral_credentials={"api_key": "sk-new"},
        ),
        steps=[_text_step("Recovered cleanly on OpenAI."), _text_step("Normal follow-up.")],
    )

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_recovery", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        assert len(claimed) == 1
        token = claimed[0].fencing_token

    # No test-only prior_status seam: detected strictly from real DB state!
    outcome = await runner.run_turn(th_id, token)
    assert outcome.status == "completed"
    assert len(gateway.calls) == 1

    sent_payload = gateway.calls[0]["payload"]
    serialized = json.dumps(sent_payload)
    assert "[system:recovery]" in serialized
    assert "<machine_state_update" in serialized
    assert "Removed since last turn:" in serialized
    assert 'alias=\\"dev\\"' in serialized
    # Verify actual paired role="tool" synthetic ToolReturnPart in OpenAI payload!
    tool_msgs = [m for m in sent_payload["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "tc_crashed_1"
    assert "interrupted_without_observed_result" in tool_msgs[0]["content"]

    # Reload persisted PG ThreadCheckpoint & ToolEffect to prove real sanitization & repair!
    async with pg_database.session() as session:
        effs = await repositories.list_tool_effects(session, th_id)
        assert len(effs) == 1
        assert effs[0].tool_call_id == "tc_crashed_1"
        assert effs[0].status == "interrupted"

        ckpt = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt is not None
        assert ckpt.state == "complete"
        assert ckpt.snapshot_payload is not None
        assert ckpt.snapshot_payload["provider_family"] == "openai"
        ckpt_json = json.dumps(ckpt.snapshot_payload)
        assert "anthropic_opaque_sig_xyz" not in ckpt_json
        assert "encrypted_blob_secret" not in ckpt_json
        assert "redacted_thinking" not in ckpt_json

        events = await repositories.list_thread_events(session, th_id, after_seq=0, limit=50)
        assert any(
            e.event_type == "config_changed" and e.turn_id == outcome.turn_id for e in events
        )

    # Follow-up turn must NOT inject a duplicate [system:recovery]!
    _, tok_next = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Normal next prompt"
    )
    out_next = await runner.run_turn(th_id, tok_next)
    assert out_next.status == "completed"
    last_user_next = [
        m["content"] for m in gateway.calls[1]["payload"]["messages"] if m["role"] == "user"
    ][-1]
    assert "[system:recovery]" not in last_user_next


@pytest.mark.asyncio
async def test_interruption_recovery_with_no_checkpoint_closes_started_tool_effect(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    async with pg_database.session() as s:
        th = await repositories.get_thread(s, th_id)
        assert th is not None
        th.has_pending_work = True
        await s.commit()
    async with pg_database.session() as s:
        c0 = await repositories.claim_pending_threads(
            s, worker_id="wk_nockpt", batch_size=1, lease_ttl_seconds=30
        )
        tok0 = c0[0].fencing_token
        await record_tool_effect_started(
            s,
            thread_id=th_id,
            expected_token=tok0,
            tool_call_id="tc_first_turn_crash",
            tool_name="machine_exec",
            turn_id="turn_0",
        )
        await repositories.release_lease(
            s, thread_id=th_id, expected_token=tok0, status="interrupted", has_pending_work=True
        )
        await s.commit()

    runner, router, _, gw, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_nc",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-nc"},
        ),
        steps=[_text_step("Recovered without checkpoint."), _text_step("Second turn clean.")],
    )
    async with pg_database.session() as s:
        c1 = await repositories.claim_pending_threads(
            s, worker_id="wk_nc1", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out1 = await runner.run_turn(th_id, c1[0].fencing_token)
    assert out1.status == "completed"
    assert "[system:recovery]" in json.dumps(gw.calls[0]["payload"])
    assert "tc_first_turn_crash" in json.dumps(gw.calls[0]["payload"])

    async with pg_database.session() as s:
        effs = await repositories.list_tool_effects(s, th_id)
        assert len(effs) == 1 and effs[0].status == "interrupted"

    # Follow-up turn must NOT see was_interrupted=True again!
    _, tok2 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Next turn"
    )
    out2 = await runner.run_turn(th_id, tok2)
    assert out2.status == "completed"
    last_user_2 = [m["content"] for m in gw.calls[1]["payload"]["messages"] if m["role"] == "user"][
        -1
    ]
    assert "[system:recovery]" not in last_user_2


# ---------------------------------------------------------------------------
# 4. Standalone & Mid-Turn Compact, Rebuild Context, Corrupted Checkpoint, & Revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compact_rebuild_corrupted_checkpoint_and_mid_turn_revocation(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    # Seed an initial turn so a checkpoint exists.
    runner_seed, router, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_cmp",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-cmp"},
        ),
        steps=[_text_step("Initial reply")],
    )
    _, tok0 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Seed history"
    )
    assert (await runner_seed.run_turn(th_id, tok0)).status == "completed"

    # 1. Standalone idle compact -> 0 LLM calls, emits context_compacted!
    runner_cmp, _, _, gw_cmp, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_cmp",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-cmp"},
        ),
        steps=[_text_step("Should NOT be called")],
    )
    async with pg_database.session() as s:
        await repositories.create_control_signal(
            s, thread_id=th_id, kind="compact", wake_thread=True
        )
        await s.commit()
    async with pg_database.session() as s:
        c_cmp = await repositories.claim_pending_threads(
            s, worker_id="wk_cmp", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out_cmp = await runner_cmp.run_turn(th_id, c_cmp[0].fencing_token)
    assert out_cmp.status == "completed" and out_cmp.reason == "compacted"
    assert len(gw_cmp.calls) == 0
    async with pg_database.session() as s:
        evs = await repositories.list_thread_events(s, th_id, after_seq=0, limit=50)
        assert any(
            e.event_type == "context_compacted" and e.turn_id == out_cmp.turn_id for e in evs
        )

    # 2. Mid-turn compact signal inside _run_builtin_loop!
    tool_entered = asyncio.Event()
    tool_release = asyncio.Event()

    async def slow_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool_entered.set()
        await tool_release.wait()
        return {"ok": True}

    runner_mc, router_mc, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_cmp",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"slow_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-cmp"},
        ),
        steps=[_tool_step(("tc_mc", "slow_tool", {})), _text_step("Done after mid-turn compact")],
        custom_handlers={"slow_tool": slow_tool},
        custom_schemas=[
            {"name": "slow_tool", "description": "Slow", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok_mc = await _deliver_and_claim(
        pg_database, router_mc, channel_id=ch_id, thread_id=th_id, content="Compact mid-turn"
    )
    task_mc = asyncio.create_task(runner_mc.run_turn(th_id, tok_mc))
    await asyncio.wait_for(tool_entered.wait(), timeout=5.0)
    await _wait_for_control_listener(redis_client, th_id)
    await redis_client.publish_thread_control(th_id, {"type": "compact"})
    await asyncio.sleep(0.05)
    tool_release.set()
    out_mc = await asyncio.wait_for(task_mc, timeout=5.0)
    assert out_mc.status == "completed"
    async with pg_database.session() as s:
        evs = await repositories.list_thread_events(s, th_id, after_seq=0, limit=100)
        assert any(e.event_type == "context_compacted" and e.turn_id == out_mc.turn_id for e in evs)

    # 3. Corrupted checkpoint self-heals via Channel Replay Projection!
    async with pg_database.session() as s:
        th_row = await repositories.get_thread(s, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await s.commit()
    async with pg_database.session() as s:
        c_cor = await repositories.claim_pending_threads(
            s, worker_id="wk_cor", batch_size=1, lease_ttl_seconds=30
        )
        tok_cor = c_cor[0].fencing_token
        await repositories.save_checkpoint(
            s,
            thread_id=th_id,
            expected_token=tok_cor,
            locality="control_plane",
            harness_type="pydantic_ai",
            state="complete",
            snapshot_payload={"version": 999, "messages": "corrupt"},
            config_hash="cfg_cmp",
        )
        await repositories.release_lease(
            s, thread_id=th_id, expected_token=tok_cor, status="idle", has_pending_work=False
        )
        await s.commit()

    runner_heal, router_heal, _, gw_heal, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_cmp",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-cmp"},
        ),
        steps=[_text_step("Self-healed from corruption!")],
    )
    _, tok_h = await _deliver_and_claim(
        pg_database,
        router_heal,
        channel_id=ch_id,
        thread_id=th_id,
        content="Wake corrupted checkpoint",
    )
    out_h = await runner_heal.run_turn(th_id, tok_h)
    assert out_h.status == "completed"
    assert "Seed history" in json.dumps(gw_heal.calls[0]["payload"])
    async with pg_database.session() as s:
        evs = await repositories.list_thread_events(s, th_id, after_seq=0, limit=100)
        assert any(
            e.event_type == "context_rebuilt"
            and e.payload_json.get("reason") == "corrupted_checkpoint"
            for e in evs
        )

    # 4. Explicit rebuild_context signal (standalone) runs cleanly.
    async with pg_database.session() as s:
        await repositories.create_control_signal(
            s,
            thread_id=th_id,
            kind="rebuild_context",
            payload_json={"reason": "operator_reset"},
            wake_thread=True,
        )
        await s.commit()
    async with pg_database.session() as s:
        c_rb = await repositories.claim_pending_threads(
            s, worker_id="wk_rb", batch_size=1, lease_ttl_seconds=30
        )
        await s.commit()
    out_rb = await runner_heal.run_turn(th_id, c_rb[0].fencing_token)
    assert out_rb.status == "noop"
    async with pg_database.session() as s:
        evs = await repositories.list_thread_events(s, th_id, after_seq=0, limit=150)
        assert any(
            e.event_type == "context_rebuilt" and e.payload_json.get("reason") == "operator_reset"
            for e in evs
        )

    # 5. Mid-turn revocation_check -> AdmissionDeniedError on purpose="renew" aborts turn!
    rev_entered = asyncio.Event()
    rev_release = asyncio.Event()

    async def rev_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        rev_entered.set()
        await rev_release.wait()
        return {"ok": True}

    def _admit_revoke_on_renew(req: AdmissionRequest) -> AdmissionResult | Exception:
        if req.purpose == "renew":
            return AdmissionDeniedError(403, "mid_turn_revoked")
        return AdmissionResult(
            config_hash="cfg_rev",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"rev_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-rev"},
        )

    runner_rev, router_rev, _, _, _, cb_rev = _build_runner(
        pg_database,
        redis_client,
        admission_handler=_admit_revoke_on_renew,
        steps=[_tool_step(("tc_rv", "rev_tool", {})), _text_step("Never reached")],
        custom_handlers={"rev_tool": rev_tool},
        custom_schemas=[
            {"name": "rev_tool", "description": "Rev", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok_rev = await _deliver_and_claim(
        pg_database,
        router_rev,
        channel_id=ch_id,
        thread_id=th_id,
        content="Trigger mid-turn revoke",
    )
    task_rev = asyncio.create_task(runner_rev.run_turn(th_id, tok_rev))
    await asyncio.wait_for(rev_entered.wait(), timeout=5.0)
    await _wait_for_control_listener(redis_client, th_id)
    await redis_client.publish_thread_control(th_id, {"type": "revocation_check"})
    await asyncio.sleep(0.05)
    rev_release.set()
    out_rev = await asyncio.wait_for(task_rev, timeout=5.0)
    assert out_rev.status == "admission_denied"
    assert out_rev.reason == "mid_turn_revoked"
    assert any(ev == "admission_denied" for ev, _ in cb_rev.events)


# ---------------------------------------------------------------------------
# 5. Non-Blocking PendingAction, No Peer Wake on action_card, policy="deny", request_user_approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_action_dedup_override_config_reject_deny_yield_and_policy_deny(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    rg_id, ch_id, th_id = await _setup_thread(
        pg_database, addressing_mode="strict_addressed", auto_wake_credit_limit=5
    )

    # Add a peer member thread to verify action_card NEVER wakes peers or deducts auto_wake_credits!
    async with pg_database.session() as session:
        peer_th = await repositories.create_thread(
            session, resource_group_id=rg_id, channel_id=ch_id, channel_role="member"
        )
        await session.commit()

    executed_calls: list[dict[str, Any]] = []

    async def deploy_tool(_ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        executed_calls.append(dict(args))
        return {"deployed_env": args.get("env"), "dry_run": args.get("dry_run", False)}

    async def forbidden_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        executed_calls.append({"forbidden": True})
        return {"should_never": "run"}

    current_policy: dict[str, str] = {"deploy_tool": "require_approval", "forbidden_tool": "deny"}
    current_config_hash = "cfg_pa_1"

    def admit_fn(_req: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash=current_config_hash,
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": dict(current_policy),
                "yield_turn_on_pending": False,
            },
            ephemeral_credentials={"api_key": "sk-pa"},
        )

    # Turn 1: Deduplicates 2 identical deploy_tool requests + tests policy == "deny" branch!
    runner, router, _, gw1, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[
            _tool_step(
                ("tc_a", "deploy_tool", {"env": "prod", "dry_run": False}),
                ("tc_b", "deploy_tool", {"env": "prod", "dry_run": False}),
                ("tc_deny", "forbidden_tool", {}),
            ),
            _text_step(f"@to: channel:{ch_id}\nRequested approval for deploy."),
        ],
        custom_handlers={"deploy_tool": deploy_tool, "forbidden_tool": forbidden_tool},
        custom_schemas=[
            {"name": "deploy_tool", "description": "Deploy", "inputSchema": {"type": "object"}},
            {"name": "forbidden_tool", "description": "Denied", "inputSchema": {"type": "object"}},
        ],
    )

    _, token1 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Deploy prod"
    )
    out1 = await runner.run_turn(th_id, token1)
    assert out1.status == "completed"
    assert executed_calls == []
    assert "policy_denied" in json.dumps(gw1.calls[1]["payload"])

    async with pg_database.session() as session:
        # Verify action_card does not enqueue InboxDelivery rows for peer threads.
        from sqlmodel import col, select

        from kaly.storage.models import InboxDelivery

        msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=20)
        cards = [m for m in msgs if m.message_kind == "action_card"]
        assert len(cards) == 1
        card_deliveries = (
            (
                await session.execute(
                    select(InboxDelivery).where(
                        col(InboxDelivery.channel_message_id) == cards[0].message_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert card_deliveries == []

        actions = await repositories.list_pending_actions(session, th_id)
        assert len(actions) == 1
        action = actions[0]
        assert action.status == "pending"
        assert action.channel_message_id == cards[0].message_id

        await repositories.resolve_pending_action(
            session,
            action_id=action.action_id,
            status="approved",
            override_args={"env": "staging", "dry_run": True},
            answered_by="user_approver",
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="execute_approved_action",
            action_id=action.action_id,
            priority=100,
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        # Clear peer pending flag so claim picks th_id deterministically.
        peer_row = await repositories.get_thread(session, peer_th.thread_id)
        assert peer_row is not None
        peer_row.has_pending_work = False
        await session.commit()

    # Turn 2: Claim & run approved action -> admission purpose == "approved_action",
    # executes with override_args, PendingAction.status == "executed", validated_args frozen!
    runner2, _, admit_prov2, gateway2, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[_text_step(f"@to: channel:{ch_id}\nStaging dry-run deploy succeeded!")],
        custom_handlers={"deploy_tool": deploy_tool},
        custom_schemas=[
            {"name": "deploy_tool", "description": "Deploy", "inputSchema": {"type": "object"}}
        ],
    )
    async with pg_database.session() as session:
        claimed2 = await repositories.claim_pending_threads(
            session, worker_id="wk_pa", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out2 = await runner2.run_turn(th_id, claimed2[0].fencing_token)
    assert out2.status == "completed"
    assert admit_prov2.requests[0].purpose == "approved_action"
    assert executed_calls == [{"env": "staging", "dry_run": True}]
    assert "staging" in json.dumps(gateway2.calls[0]["payload"])

    async with pg_database.session() as session:
        refreshed_act = [
            a
            for a in await repositories.list_pending_actions(session, th_id)
            if a.action_id == action.action_id
        ][0]
        assert refreshed_act.status == "executed"
        assert refreshed_act.validated_args == {"env": "prod", "dry_run": False}
        effs = await repositories.list_tool_effects(session, th_id)
        assert any(e.tool_name == "deploy_tool" and e.status == "completed" for e in effs)
        # Clear peer pending work from Turn 2 channel reply.
        peer_row = await repositories.get_thread(session, peer_th.thread_id)
        assert peer_row is not None
        peer_row.has_pending_work = False
        await session.commit()

    # Turn 2b: Approve WITHOUT override_args -> executes frozen validated_args verbatim!
    executed_calls.clear()
    async with pg_database.session() as session:
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()
    async with pg_database.session() as session:
        c_no_ov = await repositories.claim_pending_threads(
            session, worker_id="wk_pa_noov", batch_size=1, lease_ttl_seconds=30
        )
        act_no_ov, _ = await repositories.create_or_get_pending_action(
            session,
            thread_id=th_id,
            expected_token=c_no_ov[0].fencing_token,
            tool_name="deploy_tool",
            args_hash="hash_no_override",
            validated_args={"env": "canary", "dry_run": False},
        )
        await repositories.resolve_pending_action(
            session, action_id=act_no_ov.action_id, status="approved", answered_by="user_1"
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="execute_approved_action",
            action_id=act_no_ov.action_id,
            priority=100,
        )
        await session.commit()
    runner2b, _, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[_text_step("DONE")],
        custom_handlers={"deploy_tool": deploy_tool},
    )
    out2b = await runner2b.run_turn(th_id, c_no_ov[0].fencing_token)
    assert out2b.status == "completed"
    assert executed_calls == [{"env": "canary", "dry_run": False}]

    # Turn 3: request_user_approval tool end-to-end with yield_turn_on_pending=True!
    executed_calls.clear()
    runner3, router3, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _req: AdmissionResult(
            config_hash="cfg_pa_yield",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"deploy_tool": "require_approval"},
                "yield_turn_on_pending": True,
            },
            ephemeral_credentials={"api_key": "sk-pa"},
        ),
        steps=[
            _tool_step(
                (
                    "tc_req_ap",
                    "request_user_approval",
                    {"summary": "Confirm prod release", "payload": {"release": "v2.0"}},
                )
            ),
            _text_step("Should NOT reach second step when yield_turn_on_pending=True"),
        ],
    )
    _, token3 = await _deliver_and_claim(
        pg_database, router3, channel_id=ch_id, thread_id=th_id, content="Ask user approval"
    )
    out3 = await runner3.run_turn(th_id, token3)
    assert out3.status == "completed"
    assert out3.reason == "yield_turn_on_pending"
    assert out3.committed_message_id is None

    async with pg_database.session() as session:
        pending = await repositories.list_pending_actions(session, th_id, status="pending")
        assert len(pending) == 1
        assert pending[0].tool_name == "request_user_approval"
        act_reject = pending[0]
        await repositories.resolve_pending_action(
            session, action_id=act_reject.action_id, status="approved", answered_by="user_1"
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="execute_approved_action",
            action_id=act_reject.action_id,
            priority=100,
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    # Turn 4: Policy denies request_user_approval -> rejected_by_config_change!
    current_policy = {"request_user_approval": "deny"}
    current_config_hash = "cfg_pa_denied_tool"
    runner4, _, _, gateway4, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[_text_step("DONE")],
    )
    async with pg_database.session() as session:
        claimed4 = await repositories.claim_pending_threads(
            session, worker_id="wk_pa", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out4 = await runner4.run_turn(th_id, claimed4[0].fencing_token)
    assert out4.status == "completed"
    assert "action_rejected_by_config_change" in json.dumps(gateway4.calls[0]["payload"])

    async with pg_database.session() as session:
        rejected = [
            a
            for a in await repositories.list_pending_actions(session, th_id)
            if a.action_id == act_reject.action_id
        ]
        assert rejected[0].status == "rejected_by_config_change"

    # Turn 5: Explicit action_denied delivery informs model without executing tool.
    async with pg_database.session() as session:
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()
    async with pg_database.session() as session:
        claimed_d = await repositories.claim_pending_threads(
            session, worker_id="wk_pa", batch_size=1, lease_ttl_seconds=30
        )
        act_d, _ = await repositories.create_or_get_pending_action(
            session,
            thread_id=th_id,
            expected_token=claimed_d[0].fencing_token,
            tool_name="deploy_tool",
            args_hash="hash_deny_test",
            validated_args={"env": "prod"},
        )
        await repositories.resolve_pending_action(
            session, action_id=act_d.action_id, status="denied", answered_by="user_1"
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="action_denied",
            action_id=act_d.action_id,
            priority=100,
        )
        await session.commit()

    runner5, _, _, gateway5, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[_text_step("DONE")],
        custom_handlers={"deploy_tool": deploy_tool},
    )
    out5 = await runner5.run_turn(th_id, claimed_d[0].fencing_token)
    assert out5.status == "completed"
    assert executed_calls == []
    assert "[system:action_denied]" in json.dumps(gateway5.calls[0]["payload"])


# ---------------------------------------------------------------------------
# 6. Dual-Mode Cancel (Coop + Grace Degradation + Force), Steer, Interrupt, Withdraw
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cooperative_and_force_cancel_with_grace_degradation(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    # Case A: Cooperative cancel during fast tool preserves pending work & emits telemetry.
    tool_started = asyncio.Event()
    tool_release = asyncio.Event()

    async def controllable_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool_started.set()
        await tool_release.wait()
        return {"ok": True}

    runner, router, _, _, tel_coop, cb_coop = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_c",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"controllable_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-c"},
        ),
        steps=[
            _tool_step(("tc_coop", "controllable_tool", {})),
            _text_step("Should NOT execute after cooperative cancel"),
        ],
        custom_handlers={"controllable_tool": controllable_tool},
        custom_schemas=[
            {"name": "controllable_tool", "description": "Tool", "inputSchema": {"type": "object"}}
        ],
        cooperative_cancel_grace_seconds=2.0,
    )

    _, token = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Run tool"
    )
    task = asyncio.create_task(runner.run_turn(th_id, token))
    await asyncio.wait_for(tool_started.wait(), timeout=5.0)
    await _wait_for_control_listener(redis_client, th_id)

    # Enqueue deferred delivery while running: coop cancel must keep has_pending_work=True.
    await _deliver_text(
        pg_database,
        router,
        channel_id=ch_id,
        thread_id=th_id,
        content="Queued after coop",
        when="after_turn",
    )
    async with pg_database.session() as session:
        await repositories.create_control_signal(
            session,
            thread_id=th_id,
            kind="cancel",
            payload_json={"mode": "cooperative", "reason": "user_stopped"},
        )
        await session.commit()
    await redis_client.publish_thread_control(
        th_id, {"type": "cancel", "mode": "cooperative", "reason": "user_stopped"}
    )
    await asyncio.sleep(0.05)
    tool_release.set()

    outcome_coop = await asyncio.wait_for(task, timeout=5.0)
    assert outcome_coop.status == "cancelled"
    assert outcome_coop.reason == "user_stopped"
    assert any(r.get("status") == "cancelled" for r in tel_coop.records)
    assert any(ev == "turn_ended" and p["status"] == "cancelled" for ev, p in cb_coop.events)

    async with pg_database.session() as session:
        th_a = await repositories.get_thread(session, th_id)
        assert th_a is not None
        assert th_a.status == "idle"
        assert th_a.has_pending_work is True
        ckpt_a = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt_a is not None and ckpt_a.state == "complete"
        evs_a = await repositories.list_thread_events(session, th_id, after_seq=0, limit=50)
        assert any(
            e.event_type == "cancelled"
            and e.turn_id == outcome_coop.turn_id
            and e.payload_json.get("mode") == "cooperative"
            for e in evs_a
        )
        effs = await repositories.list_tool_effects(session, th_id)
        assert effs[0].status == "completed"
        # Clean queued delivery before Case B.
        await repositories.drop_pending_deliveries(
            session, thread_id=th_id, drop_reason="test_cleanup"
        )
        th_a.has_pending_work = False
        await session.commit()

    # Case B: Tool hangs past cooperative grace -> degrades to force!
    tool2_started = asyncio.Event()

    async def hanging_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool2_started.set()
        await asyncio.sleep(30.0)
        return {"never": True}

    runner_deg, router_deg, _, _, tel_deg, cb_deg = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_c",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"hanging_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-c"},
        ),
        steps=[_tool_step(("tc_hang", "hanging_tool", {}))],
        custom_handlers={"hanging_tool": hanging_tool},
        custom_schemas=[
            {"name": "hanging_tool", "description": "Hang", "inputSchema": {"type": "object"}}
        ],
        cooperative_cancel_grace_seconds=0.15,
    )

    _, token2 = await _deliver_and_claim(
        pg_database, router_deg, channel_id=ch_id, thread_id=th_id, content="Hang now"
    )
    task2 = asyncio.create_task(runner_deg.run_turn(th_id, token2))
    await asyncio.wait_for(tool2_started.wait(), timeout=5.0)
    await _wait_for_control_listener(redis_client, th_id)
    await redis_client.publish_thread_control(
        th_id, {"type": "cancel", "mode": "cooperative", "reason": "user_stopped_slow"}
    )
    outcome_deg = await asyncio.wait_for(task2, timeout=5.0)
    assert outcome_deg.status == "cancelled"
    assert outcome_deg.reason == "cooperative_cancel_grace_expired"
    assert any(r.get("status") == "cancelled" for r in tel_deg.records)
    assert any(ev == "turn_ended" and p["status"] == "cancelled" for ev, p in cb_deg.events)

    async with pg_database.session() as session:
        th_b = await repositories.get_thread(session, th_id)
        assert th_b is not None and th_b.status == "interrupted"
        ckpt_b = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt_b is not None and ckpt_b.state == "interrupted"
        started_effs = await repositories.list_tool_effects(session, th_id, status="started")
        assert any(e.tool_call_id == "tc_hang" for e in started_effs)

    # Case C: Immediate force cancel aborts an active LLM stream right away.
    stream_started = asyncio.Event()

    async def slow_stream(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        stream_started.set()
        yield ModelStreamChunk(kind="text_delta", text="Partial ")
        await asyncio.sleep(30.0)
        yield ModelStreamChunk(kind="done", finish_reason="stop")

    runner_f, router_f, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_f",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-f"},
        ),
        steps=[slow_stream],
    )
    _, token3 = await _deliver_and_claim(
        pg_database, router_f, channel_id=ch_id, thread_id=th_id, content="Stream slowly"
    )
    task3 = asyncio.create_task(runner_f.run_turn(th_id, token3))
    await asyncio.wait_for(stream_started.wait(), timeout=5.0)
    await _wait_for_control_listener(redis_client, th_id)
    await redis_client.publish_thread_control(
        th_id, {"type": "cancel", "mode": "force", "reason": "force_abort"}
    )
    outcome_force = await asyncio.wait_for(task3, timeout=5.0)
    assert outcome_force.status == "cancelled"
    assert outcome_force.reason == "force_abort"
    async with pg_database.session() as session:
        th_c = await repositories.get_thread(session, th_id)
        assert th_c is not None and th_c.status == "interrupted"
        evs_c = await repositories.list_thread_events(session, th_id, after_seq=0, limit=100)
        assert any(
            e.event_type == "cancelled"
            and e.turn_id == outcome_force.turn_id
            and e.payload_json.get("mode") == "force"
            for e in evs_c
        )


@pytest.mark.asyncio
async def test_mid_turn_steer_interrupt_draft_reset_withdraw_and_input_dropped(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database)

    tool_entered = asyncio.Event()
    tool_proceed = asyncio.Event()

    async def step_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool_entered.set()
        await tool_proceed.wait()
        return {"step": 1}

    runner, router, _, gateway, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_steer",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"step_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-s"},
        ),
        steps=[
            _tool_step(("tc_s1", "step_tool", {})),
            _text_step("Adjusted based on steer!"),
        ],
        custom_handlers={"step_tool": step_tool},
        custom_schemas=[
            {"name": "step_tool", "description": "Step", "inputSchema": {"type": "object"}}
        ],
    )

    _, token = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Initial prompt"
    )
    task = asyncio.create_task(runner.run_turn(th_id, token))
    await asyncio.wait_for(tool_entered.wait(), timeout=5.0)

    async with pg_database.session() as session:
        steer_res = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=th_id),
                content=MessageContent(text="STEER_NEW_DIRECTION"),
                when="now",
                input_id="inp_keep",
            ),
        )
        await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=th_id),
                content=MessageContent(text="SHOULD_BE_WITHDRAWN"),
                when="now",
                input_id="inp_drop",
            ),
        )
        withdrawn_count = await repositories.withdraw_inbox_delivery(
            session, thread_id=th_id, input_id="inp_drop"
        )
        assert withdrawn_count == 1
        await session.commit()
    await router.publish_notifications(steer_res)
    tool_proceed.set()

    out = await asyncio.wait_for(task, timeout=5.0)
    assert out.status == "completed"
    assert len(gateway.calls) == 2
    step2_json = json.dumps(gateway.calls[1]["payload"])
    assert "STEER_NEW_DIRECTION" in step2_json
    assert "SHOULD_BE_WITHDRAWN" not in step2_json

    # Test 2: Mid-turn interrupt preserves committed reply_to, discards uncommitted draft,
    # emits draft_reset frame on channel_stream_key, and replans!
    int_stream_started = asyncio.Event()

    async def interruptible_stream(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        yield ModelStreamChunk(kind="text_delta", text="UNCOMMITTED_")
        await asyncio.sleep(0.025)  # Exceed 0.01s coalescer window so next chunk flushes live!
        yield ModelStreamChunk(kind="text_delta", text="OLD_PLAN_DRAFT")
        int_stream_started.set()
        await asyncio.sleep(30.0)
        yield ModelStreamChunk(kind="done", finish_reason="stop")

    runner_int, router_int, _, gateway_int, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_int",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-i"},
        ),
        steps=[
            _tool_step(
                ("tc_rt", "reply_to", {"to": f"channel:{ch_id}", "content": "COMMITTED_PROGRESS"})
            ),
            interruptible_stream,
            _text_step("Switched to urgent interrupt task!"),
        ],
    )

    ch_frames: list[dict[str, Any]] = []
    sub_ready = asyncio.Event()

    async def _watch_ch() -> None:
        ps = redis_client.raw.pubsub()
        await ps.subscribe(channel_stream_key(ch_id))
        sub_ready.set()
        try:
            async for m in ps.listen():
                if m.get("type") == "message":
                    ch_frames.append(json.loads(str(m["data"])))
        finally:
            await ps.unsubscribe()
            await ps.aclose()

    watch_task = asyncio.create_task(_watch_ch())
    await sub_ready.wait()

    try:
        _, token_int = await _deliver_and_claim(
            pg_database, router_int, channel_id=ch_id, thread_id=th_id, content="Old plan"
        )
        task_int = asyncio.create_task(runner_int.run_turn(th_id, token_int))
        await asyncio.wait_for(int_stream_started.wait(), timeout=5.0)
        await _wait_for_control_listener(redis_client, th_id)
        await asyncio.sleep(0.04)  # Let delta flush fire before interrupting.

        await _deliver_text(
            pg_database,
            router_int,
            channel_id=ch_id,
            thread_id=th_id,
            content="URGENT_INTERRUPT_NOW",
            when="interrupt",
        )
        out_int = await asyncio.wait_for(task_int, timeout=5.0)
        await asyncio.sleep(0.05)
    finally:
        watch_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watch_task

    assert out_int.status == "completed"
    assert len(gateway_int.calls) == 3
    assert "URGENT_INTERRUPT_NOW" in json.dumps(gateway_int.calls[2]["payload"])
    assert any(
        f.get("type") == "ephemeral_delta"
        and isinstance(f.get("delta"), dict)
        and f["delta"].get("kind") == "draft_reset"
        for f in ch_frames
    )
    async with pg_database.session() as session:
        msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=50)
        assert any(m.body_text == "COMMITTED_PROGRESS" for m in msgs)
        assert any(m.body_text == "Switched to urgent interrupt task!" for m in msgs)
        assert not any("UNCOMMITTED_OLD_PLAN_DRAFT" in m.body_text for m in msgs)

    # Test 3: Pre-turn force cancel emits input_dropped for pending queued deliveries.
    await _deliver_text(
        pg_database,
        router_int,
        channel_id=ch_id,
        thread_id=th_id,
        content="Will be dropped by cancel",
    )
    async with pg_database.session() as session:
        await repositories.create_control_signal(
            session,
            thread_id=th_id,
            kind="cancel",
            payload_json={"mode": "force", "reason": "pre_turn_cancel"},
        )
        await session.commit()
    async with pg_database.session() as session:
        claimed_drop = await repositories.claim_pending_threads(
            session, worker_id="wk_drop", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out_drop = await runner_int.run_turn(th_id, claimed_drop[0].fencing_token)
    assert out_drop.status == "cancelled"
    async with pg_database.session() as session:
        events = await repositories.list_thread_events(session, th_id, after_seq=0, limit=100)
        assert any(
            e.event_type == "input_dropped" and e.turn_id == out_drop.turn_id for e in events
        )


# ---------------------------------------------------------------------------
# 7. Admission, Egress Recovery/Exhaustion, DONE Suppression, & Separate Guardrails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admission_egress_recovery_exhaustion_done_and_separate_guardrails(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    _, ch_id, th_id = await _setup_thread(pg_database, addressing_mode="strict_addressed")

    # 1. AdmissionTransientError -> sets next_wake_at & keeps has_pending_work=True.
    runner_t, router, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionTransientError(
            503, "upstream_busy", retry_after_seconds=2.5
        ),
        steps=[],
    )
    _, tok_t = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Wait for admission"
    )
    out_t = await runner_t.run_turn(th_id, tok_t)
    assert out_t.status == "transient_backoff"
    async with pg_database.session() as session:
        th = await repositories.get_thread(session, th_id)
        assert th is not None and th.has_pending_work is True and th.next_wake_at is not None
        th.next_wake_at = None
        await session.commit()

    # 2. AdmissionDeniedError -> admission_denied + input_dropped + idle.
    runner_d, _, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionDeniedError(403, "subscription_revoked"),
        steps=[],
    )
    async with pg_database.session() as session:
        claimed_d = await repositories.claim_pending_threads(
            session, worker_id="wk_deny", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out_d = await runner_d.run_turn(th_id, claimed_d[0].fencing_token)
    assert out_d.status == "admission_denied"
    async with pg_database.session() as session:
        th = await repositories.get_thread(session, th_id)
        assert th is not None and th.has_pending_work is False and th.status == "idle"
        evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=50)
        assert any(e.event_type == "admission_denied" and e.turn_id == out_d.turn_id for e in evs)
        assert any(e.event_type == "input_dropped" and e.turn_id == out_d.turn_id for e in evs)

    # 3. Egress VIOLATION_HOLD recovery via deliver_draft + silent DONE suppression.
    async def _deliver_draft_step(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        raw_text = json.dumps(payload)
        idx = raw_text.find("draft_id=")
        assert idx != -1
        draft_id = raw_text[idx + len("draft_id=") :].split()[0].strip(".,)\"'\\n")
        yield ModelStreamChunk(
            kind="tool_call_delta",
            tool_call_index=0,
            tool_call_id="tc_deliver_draft",
            tool_name="deliver_draft",
            arguments_delta=json.dumps({"draft_id": draft_id, "to": f"channel:{ch_id}"}),
        )
        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")

    runner_eg, router_eg, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_eg",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-eg"},
        ),
        steps=[_text_step("Missing header draft reply!"), _deliver_draft_step, _text_step("DONE")],
    )
    _, tok_eg = await _deliver_and_claim(
        pg_database, router_eg, channel_id=ch_id, thread_id=th_id, content="Reply strictly"
    )
    out_eg = await runner_eg.run_turn(th_id, tok_eg)
    assert out_eg.status == "completed"
    assert out_eg.committed_message_id is None  # DONE ended silently after deliver_draft!
    async with pg_database.session() as session:
        msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=50)
        assert any(
            m.body_text == "Missing header draft reply!" and m.from_id == th_id for m in msgs
        )
        assert not any(m.body_text == "DONE" for m in msgs)

    # 4. Egress VIOLATION_HOLD exhaustion -> egress_protocol_violation!
    runner_exh, router_exh, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_exh",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "max_egress_retries": 1,
            },
            ephemeral_credentials={"api_key": "sk-exh"},
        ),
        steps=[_text_step("Bad reply 1"), _text_step("Still bad reply 2")],
    )
    _, tok_exh = await _deliver_and_claim(
        pg_database, router_exh, channel_id=ch_id, thread_id=th_id, content="Exhaust retries"
    )
    out_exh = await runner_exh.run_turn(th_id, tok_exh)
    assert out_exh.status == "failed" and out_exh.reason == "egress_protocol_violation"

    # 5a. Guardrail: identical repeated tool call -> loop_detected (distinct from request_limit!).
    async def noop_tool(_ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        return {"seen": args.get("x")}

    runner_loop, router_loop, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_guard",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"noop_tool": "allow"},
                "max_identical_tool_repeats": 2,
                "request_limit": 10,
            },
            ephemeral_credentials={"api_key": "sk-g"},
        ),
        steps=[
            _tool_step(("tc_r1", "noop_tool", {"x": 1})),
            _tool_step(("tc_r2", "noop_tool", {"x": 1})),
        ],
        custom_handlers={"noop_tool": noop_tool},
        custom_schemas=[
            {"name": "noop_tool", "description": "Noop", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok_loop = await _deliver_and_claim(
        pg_database, router_loop, channel_id=ch_id, thread_id=th_id, content="Loop test"
    )
    out_loop = await runner_loop.run_turn(th_id, tok_loop)
    assert out_loop.status == "failed" and out_loop.reason == "loop_detected"
    async with pg_database.session() as session:
        evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=100)
        assert any(e.event_type == "loop_detected" and e.turn_id == out_loop.turn_id for e in evs)

    # 5b. Guardrail: distinct tool args exceeding request_limit -> request_limit_exceeded!
    runner_rl, router_rl, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_rl",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"noop_tool": "allow"},
                "max_identical_tool_repeats": 5,
                "request_limit": 2,
            },
            ephemeral_credentials={"api_key": "sk-rl"},
        ),
        steps=[
            _tool_step(("tc_d1", "noop_tool", {"x": 1})),
            _tool_step(("tc_d2", "noop_tool", {"x": 2})),
            _text_step("Never reached"),
        ],
        custom_handlers={"noop_tool": noop_tool},
        custom_schemas=[
            {"name": "noop_tool", "description": "Noop", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok_rl = await _deliver_and_claim(
        pg_database, router_rl, channel_id=ch_id, thread_id=th_id, content="Request limit test"
    )
    out_rl = await runner_rl.run_turn(th_id, tok_rl)
    assert out_rl.status == "failed" and out_rl.reason == "request_limit_exceeded"

    # 5c. Guardrail: turn_timeout_seconds -> turn_timeout!
    runner_to, router_to, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_to",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "turn_timeout_seconds": 0.15,
            },
            ephemeral_credentials={"api_key": "sk-to"},
        ),
        steps=[_text_step("Too slow", delay_seconds=5.0)],
    )
    _, tok_to = await _deliver_and_claim(
        pg_database, router_to, channel_id=ch_id, thread_id=th_id, content="Timeout test"
    )
    out_to = await runner_to.run_turn(th_id, tok_to)
    assert out_to.status == "failed" and out_to.reason == "turn_timeout"


# ---------------------------------------------------------------------------
# 8. Runtime Tool Permissions, MachineLost ThreadEvent, & Full Tool Suite Coverage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_tool_permissions_and_machine_lost_handling(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    rg1, ch_id, th_direct = await _setup_thread(pg_database, role="direct")

    async with pg_database.session() as session:
        rg2 = await repositories.create_resource_group(session, namespace="ns_loop")
        th_other = await repositories.create_thread(
            session, resource_group_id=rg1, channel_id=ch_id, channel_role="direct"
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            message_kind="chat",
            from_kind="external_actor",
            from_id="user_1",
            to_kind="channel",
            to_id=ch_id,
            body_text="channel_broadcast_hidden_from_direct",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            message_kind="chat",
            from_kind="external_actor",
            from_id="user_1",
            to_kind="thread",
            to_id=th_other.thread_id,
            body_text="secret_other_direct_message",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            message_kind="chat",
            from_kind="external_actor",
            from_id="user_1",
            to_kind="thread",
            to_id=th_direct,
            body_text="visible_to_direct_thread",
        )

        mc_ro = await repositories.create_machine(
            session, resource_group_id=rg1, backend_type="local", machine_ref="ref_ro"
        )
        await repositories.mount_machine(
            session,
            thread_id=th_direct,
            machine_id=mc_ro.machine_id,
            alias="readonly_box",
            permissions="ro",
        )
        mc_borrowed = await repositories.create_machine(
            session,
            resource_group_id=rg2.resource_group_id,
            backend_type="local",
            machine_ref="ref_borrowed",
            allow_cross_group_mount=True,
        )
        await repositories.mount_machine(
            session,
            thread_id=th_direct,
            machine_id=mc_borrowed.machine_id,
            alias="shared_box",
            permissions="rw",
        )
        th_row = await repositories.get_thread(session, th_direct)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    # Claim th_direct so ctx.fencing_token matches PostgreSQL!
    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_tools_perm", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        assert len(claimed) == 1 and claimed[0].thread_id == th_direct
        fencing_token = claimed[0].fencing_token

    class LostMachineDispatcher(UnconfiguredMachineCommandDispatcher):
        async def read_file(self, **_kwargs: Any) -> dict[str, Any]:
            raise GatewayHTTPError(410, "machine_lost", "container vanished")

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    telemetry = RecordingTelemetry()
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=LostMachineDispatcher(),
        telemetry=telemetry,
    )

    ctx = TunnelContext(
        tunnel_id="tun_test",
        thread_id=th_direct,
        resource_group_id=rg1,
        namespace="ns_loop",
        machine_id=mc_ro.machine_id,
        fencing_token=fencing_token,
        turn_id="turn_tools",
    )

    try:
        read_res = await executor.call_tool(
            ctx, "read_channel_messages", {"after_seq": 0, "limit": 20}
        )
        assert [m["content"]["text"] for m in read_res["messages"]] == ["visible_to_direct_thread"]

        # Negative AND positive controls for search_channel_messages!
        assert (await executor.call_tool(ctx, "search_channel_messages", {"query": "secret"}))[
            "messages"
        ] == []
        pos_search = await executor.call_tool(
            ctx, "search_channel_messages", {"query": "visible_to_direct"}
        )
        assert len(pos_search["messages"]) == 1
        assert pos_search["messages"][0]["content"]["text"] == "visible_to_direct_thread"

        exec_ro_res = await executor.call_tool(
            ctx, "machine_exec", {"machine": "readonly_box", "cmd": "ls"}
        )
        assert exec_ro_res["error"] == "permission_denied"
        assert exec_ro_res["reason"] == "read_only_mount"

        write_ro_res = await executor.call_tool(
            ctx, "machine_files_write", {"machine": "readonly_box", "path": "a.txt", "content": "x"}
        )
        assert write_ro_res["error"] == "permission_denied"
        assert write_ro_res["reason"] == "read_only_mount"

        with pytest.raises(ForbiddenError, match="cannot retire Machine"):
            await executor.call_tool(ctx, "retire_machine", {"machine_id": mc_borrowed.machine_id})

        # Daemonless local mount honestly rejects files_list before backend I/O.
        unsup_ls = await executor.call_tool(
            ctx, "machine_files_list", {"machine": "readonly_box", "path": "."}
        )
        assert unsup_ls["error"] == "capability_unsupported"

        lost_res = await executor.call_tool(
            ctx, "machine_files_read", {"machine": "readonly_box", "path": "a.txt"}
        )
        assert lost_res["error"] == "machine_lost"
        assert lost_res["machine_id"] == mc_ro.machine_id
        assert any(r.get("event") == "machine_lost" for r in telemetry.records)

        # Verify persisted PG machine_lost ThreadEvent!
        async with pg_database.session() as session:
            evs = await repositories.list_thread_events(session, th_direct, after_seq=0, limit=50)
            assert any(
                e.event_type == "machine_lost"
                and e.payload_json.get("machine_id") == mc_ro.machine_id
                for e in evs
            )
            await repositories.release_lease(
                session,
                thread_id=th_direct,
                expected_token=fencing_token,
                status="idle",
                has_pending_work=False,
            )
            await session.commit()
    finally:
        await executor.aclose()


@pytest.mark.asyncio
async def test_all_runtime_tools_end_to_end(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Exercise all remaining runtime tools: machines, snapshots, channel/egress, and artifacts."""
    rg_id, ch_id, th_id = await _setup_thread(pg_database)

    async with pg_database.session() as session:
        ch_ext = await repositories.create_channel(session, resource_group_id=rg_id)
        await repositories.upsert_channel_member(
            session,
            channel_id=ch_ext.channel_id,
            actor_kind="thread",
            actor_id=th_id,
            role="external_sender",
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_all_tools", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        tok = claimed[0].fencing_token

    artifact_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    snapshot_backend = PortableSnapshotBackend(artifact_store)
    profile = MachineBackendProfile(
        profile_id="local-tools",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(mode="none"),
        local_root=str(tmp_path / "machines"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"local": profile},
        snapshot_backend=snapshot_backend,
        artifact_store=artifact_store,
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snapshot_backend,
        artifact_store=artifact_store,
        database=pg_database,
    )
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=dispatcher,
        artifact_store=artifact_store,
    )

    ctx = TunnelContext(
        tunnel_id="tun_all",
        thread_id=th_id,
        resource_group_id=rg_id,
        namespace="ns_loop",
        machine_id="",
        fencing_token=tok,
        turn_id="turn_all_tools",
    )

    try:
        # 1. create_machine (allow_cross_group_mount=False, exact machine_id, mounted as workspace).
        created = await executor.call_tool(
            ctx,
            "create_machine",
            {"backend_type": "local", "alias": "workspace"},
        )
        mc_id = created["machine_id"]
        assert created["mounted"] is True
        async with pg_database.session() as session:
            mc_row = await repositories.get_machine(session, mc_id)
            assert mc_row is not None and mc_row.allow_cross_group_mount is False

        # 2. Machine inspection, exec, files_{write,read,list}, keep_awake, snapshot.
        listed = await executor.call_tool(ctx, "list_attached_machines", {})
        assert len(listed["machines"]) == 1 and listed["machines"][0]["alias"] == "workspace"

        ex = await executor.call_tool(
            ctx, "machine_exec", {"cmd": ["sh", "-c", "printf 'ok-exec'"]}
        )
        assert ex["exit_code"] == 0 and ex["stdout"] == "ok-exec"

        wr = await executor.call_tool(
            ctx, "machine_files_write", {"path": "notes/hi.txt", "content": "hello-world"}
        )
        assert wr["bytes_written"] == 11
        rd = await executor.call_tool(
            ctx, "machine_files_read", {"path": "notes/hi.txt", "offset": 6, "limit": 5}
        )
        assert rd["content"] == "world"
        # Daemonless local profile honestly fails closed on machine_files_list.
        ls = await executor.call_tool(ctx, "machine_files_list", {"path": "notes"})
        assert ls["error"] == "capability_unsupported"

        ka_res = await executor.call_tool(ctx, "machine_keep_awake", {"duration_seconds": 60})
        assert ka_res["supported"] is False

        # Also exercise machine_keep_awake on an ephemeral machine (supports_keep_awake=True)
        # verifying max_keep_awake_seconds clamping + PG Machine.awake_until persistence + clear.
        ka_calls: list[int] = []

        class _SupportedKeepAwakeDispatcher:
            async def keep_awake(
                self,
                *,
                machine_id: str,
                machine_ref: str,
                backend_type: str,
                ownership_mode: str = "managed",
                duration_seconds: int,
            ) -> dict[str, Any]:
                del machine_id, machine_ref, backend_type, ownership_mode
                ka_calls.append(duration_seconds)
                if duration_seconds <= 0:
                    return {
                        "supported": True,
                        "awake_until": None,
                        "effective_ttl_seconds": 0,
                    }
                until = datetime.now(UTC) + timedelta(seconds=duration_seconds)
                return {
                    "supported": True,
                    "awake_until": until.isoformat(),
                    "effective_ttl_seconds": duration_seconds,
                }

        ephemeral_ref = json.dumps(
            {
                "v": 1,
                "backend_type": "docker",
                "ownership_mode": "managed",
                "sandbox_id": "sb_ka_test",
                "capabilities": {
                    "ownership_mode": "managed",
                    "sleep_behavior": "ephemeral",
                    "supports_keep_awake": True,
                    "max_keep_awake_seconds": 3600,
                },
            }
        )
        async with pg_database.session() as session:
            ka_mc = await repositories.create_machine(
                session,
                resource_group_id=rg_id,
                backend_type="docker",
                machine_ref=ephemeral_ref,
            )
            await repositories.mount_machine(
                session,
                thread_id=th_id,
                machine_id=ka_mc.machine_id,
                alias="ka_box",
                permissions="rw",
            )
            await session.commit()

        ka_executor = KalyRuntimeToolExecutor(
            database=pg_database,
            egress_gate=egress,
            pending_action_gate=pending_gate,
            machine_dispatcher=_SupportedKeepAwakeDispatcher(),  # type: ignore[arg-type]
            artifact_store=artifact_store,
            max_keep_awake_seconds=300,
        )
        try:
            ka_clamped = await ka_executor.call_tool(
                ctx, "machine_keep_awake", {"machine": "ka_box", "duration_seconds": 9999}
            )
            assert ka_clamped["supported"] is True
            assert ka_clamped["duration_seconds"] == 300
            assert ka_clamped["awake_until"] is not None
            assert ka_calls == [300]
            async with pg_database.session() as session:
                mc_ka = await repositories.get_machine(session, ka_mc.machine_id)
                assert mc_ka is not None and mc_ka.awake_until is not None

            ka_cleared = await ka_executor.call_tool(
                ctx, "machine_keep_awake", {"machine": "ka_box", "duration_seconds": 0}
            )
            assert ka_cleared["supported"] is True
            assert ka_cleared["duration_seconds"] == 0
            assert ka_cleared["awake_until"] is None
            assert ka_calls == [300, 0]
            async with pg_database.session() as session:
                mc_ka2 = await repositories.get_machine(session, ka_mc.machine_id)
                assert mc_ka2 is not None and mc_ka2.awake_until is None
        finally:
            await ka_executor.aclose()
            async with pg_database.session() as session:
                await repositories.unmount_machine(
                    session, thread_id=th_id, machine_id=ka_mc.machine_id
                )
                await session.commit()

        snap = await executor.call_tool(
            ctx, "machine_snapshot", {"label": "v1"}
        )
        assert snap["snapshot_id"].startswith("snap_")
        assert snap["actual_fidelity"] == "filesystem_only"
        assert snap["label"] == "v1"

        # 3. detach_machine -> attach_machine -> same-RG retire_machine!
        det = await executor.call_tool(ctx, "detach_machine", {"machine_id": mc_id})
        assert det["detached"] is True
        att = await executor.call_tool(
            ctx,
            "attach_machine",
            {"machine_id": mc_id, "alias": "workspace", "permissions": "rw"},
        )
        assert att["attached"] is True
        ret = await executor.call_tool(ctx, "retire_machine", {"machine_id": mc_id})
        assert ret["status"] == "retired"

        # 4. create_machine compensating destroy on DB failure (duplicate alias conflict).
        machines_root = tmp_path / "machines"
        c_ok = await executor.call_tool(
            ctx, "create_machine", {"backend_type": "local", "alias": "dup_alias"}
        )
        dirs_before = {p.parent.name for p in machines_root.rglob("workspace") if p.is_dir()}
        assert dirs_before == {c_ok["machine_id"]}
        with pytest.raises(ConflictError):
            await executor.call_tool(
                ctx, "create_machine", {"backend_type": "local", "alias": "dup_alias"}
            )
        dirs_after = {p.parent.name for p in machines_root.rglob("workspace") if p.is_dir()}
        assert dirs_after == dirs_before, (
            f"Orphaned workspace directory leaked after compensating destroy: {dirs_after}"
        )
        await executor.call_tool(ctx, "retire_machine", {"machine_id": c_ok["machine_id"]})
        dirs_final = {p.parent.name for p in machines_root.rglob("workspace") if p.is_dir()}
        assert dirs_final == set()

        # 5. reply_to, send_to_channel (outbound_mirror), update_channel_members, discard_draft.
        rt = await executor.call_tool(
            ctx, "reply_to", {"to": f"channel:{ch_id}", "content": "Direct reply_to body"}
        )
        assert rt["delivered"] is True

        st = await executor.call_tool(
            ctx,
            "send_to_channel",
            {"channel_id": ch_ext.channel_id, "content": "Cross-channel hello"},
        )
        assert st["delivered"] is True and st["mirrored"] is True
        async with pg_database.session() as session:
            home_msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0)
            assert any(
                m.metadata_json.get("outbound_mirror") is True
                and "Cross-channel hello" in m.body_text
                for m in home_msgs
            )

        up_add = await executor.call_tool(
            ctx,
            "update_channel_members",
            {"action": "add", "actor_kind": "user", "actor_id": "user_2", "role": "observer"},
        )
        assert up_add["action"] == "add"
        up_rm = await executor.call_tool(
            ctx,
            "update_channel_members",
            {"action": "remove", "actor_kind": "user", "actor_id": "user_2"},
        )
        assert up_rm["removed"] is True

        staged = egress.stage_draft(ctx.turn_id or "", "Draft to discard")
        disc = await executor.call_tool(ctx, "discard_draft", {"draft_id": staged.draft_id})
        assert disc["discarded"] is True

        # 6. upload_artifact & download_artifact!
        up_art = await executor.call_tool(
            ctx,
            "upload_artifact",
            {"filename": "report.txt", "content": "artifact-payload-123", "mime": "text/plain"},
        )
        art_uri = up_art["artifact_uri"]
        assert art_uri.startswith("artifact://")
        dl_art = await executor.call_tool(ctx, "download_artifact", {"artifact_uri": art_uri})
        assert dl_art["content"] == "artifact-payload-123"
        assert dl_art["size"] == len(b"artifact-payload-123")

        async with pg_database.session() as session:
            await repositories.release_lease(
                session, thread_id=th_id, expected_token=tok, status="idle", has_pending_work=False
            )
            await session.commit()
    finally:
        await executor.aclose()
        await snapshot_backend.aclose()
        await keep_awake.aclose()
        await registry.aclose()


# ---------------------------------------------------------------------------
# 10. Round 2 Regressions: Rebuild Warning/No-Double-Inject, Concurrent Seq, Approved Safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rebuild_unresolved_tool_warning_no_double_inject_and_concurrent_msg_catchup(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify Findings #2, #3, and #4 on built-in loop:

    - Active rebuild keeps unresolved ToolEffect(status='started') warning in
      ``[system:context_rebuilt]`` and records non-empty ``repaired_effect_ids``.
    - Active rebuild injects the triggering inbound message ONCE (never twice) and
      does NOT leak a pending ``when_idle`` deferred delivery prematurely.
    - Committing an outbound reply does NOT advance ``highest_consumed_seq`` past
      a concurrent non-mention channel message posted while Turn 1 was running.
    """
    _, ch_id, th_id = await _setup_thread(pg_database)

    # Seed historical message + reply (Turn 0).
    runner0, router, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_r2",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-r2"},
        ),
        steps=[_text_step("Historical assistant reply")],
    )
    _, tok0 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Historical user prompt"
    )
    assert (await runner0.run_turn(th_id, tok0)).status == "completed"

    # Seed a dangling started ToolEffect + a pending when_idle deferred message +
    # a triggering `now` message + explicit rebuild_context signal.
    async with pg_database.session() as session:
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()
    async with pg_database.session() as session:
        c_seed = await repositories.claim_pending_threads(
            session, worker_id="wk_seed_eff", batch_size=1, lease_ttl_seconds=30
        )
        tok_seed = c_seed[0].fencing_token
        await record_tool_effect_started(
            session,
            thread_id=th_id,
            expected_token=tok_seed,
            tool_call_id="tc_unres_rb",
            tool_name="deploy_release",
            turn_id="turn_crashed_before_rb",
        )
        await repositories.release_lease(
            session, thread_id=th_id, expected_token=tok_seed, status="idle", has_pending_work=False
        )
        await session.commit()

    # Queue deferred when_idle delivery BEFORE the triggering `now` delivery + rebuild signal.
    async with pg_database.session() as session:
        await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=th_id),
                content=MessageContent(text="DEFERRED_IDLE_ONLY_TURN2"),
                when="when_idle",
            ),
        )
        await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="external_actor", id="user_1"),
                to_actor=ActorRef(kind="thread", id=th_id),
                content=MessageContent(text="TRIGGER_REBUILD_ONCE_TOKEN"),
                when="now",
            ),
        )
        await repositories.create_control_signal(
            session,
            thread_id=th_id,
            kind="rebuild_context",
            payload_json={"reason": "regression_check"},
            wake_thread=True,
        )
        await session.commit()

    runner_rb, _, _, gw_rb, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_r2",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-r2"},
        ),
        steps=[_text_step("Rebuilt reply"), _text_step("Deferred turn reply")],
    )
    async with pg_database.session() as session:
        c_rb = await repositories.claim_pending_threads(
            session, worker_id="wk_rb_r2", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()

    out_rb1 = await runner_rb.run_turn(th_id, c_rb[0].fencing_token)
    assert out_rb1.status == "completed"
    sent1 = json.dumps(gw_rb.calls[0]["payload"])
    # Finding #2: unresolved tool warning present & repaired_effect_ids persisted.
    assert "[system:context_rebuilt]" in sent1
    assert "tc_unres_rb" in sent1 and "deploy_release" in sent1
    # Finding #4: triggering message appears EXACTLY ONCE; deferred when_idle NOT leaked!
    assert sent1.count("TRIGGER_REBUILD_ONCE_TOKEN") == 1
    assert "DEFERRED_IDLE_ONLY_TURN2" not in sent1

    async with pg_database.session() as session:
        evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=100)
        rb_evs = [
            e
            for e in evs
            if e.event_type == "context_rebuilt"
            and e.payload_json.get("reason") == "regression_check"
        ]
        assert len(rb_evs) == 1
        assert rb_evs[0].payload_json.get("repaired_effect_ids") == ["tc_unres_rb"]
        effects = await repositories.list_tool_effects(session, th_id)
        assert any(
            eff.tool_call_id == "tc_unres_rb" and eff.status == "interrupted" for eff in effects
        )

    # Turn 2: Deferred `when_idle` delivery now arrives cleanly, without duplicating Turn 1.
    async with pg_database.session() as session:
        c_def = await repositories.claim_pending_threads(
            session, worker_id="wk_rb_r2", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    assert len(c_def) == 1
    out_rb2 = await runner_rb.run_turn(th_id, c_def[0].fencing_token)
    assert out_rb2.status == "completed"
    sent2 = json.dumps(gw_rb.calls[1]["payload"])
    assert sent2.count("DEFERRED_IDLE_ONLY_TURN2") == 1
    assert sent2.count("TRIGGER_REBUILD_ONCE_TOKEN") == 1

    # Finding #3: Concurrent non-mention channel message posted while Turn A is executing
    # MUST NOT be skipped when Turn A commits its own outbound reply at a higher seq!
    tool_entered = asyncio.Event()
    tool_release = asyncio.Event()

    async def pause_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool_entered.set()
        await tool_release.wait()
        return {"ok": True}

    runner_seq, router_seq, _, gw_seq, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=lambda _r: AdmissionResult(
            config_hash="cfg_r2_seq",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"pause_tool": "allow"},
            },
            ephemeral_credentials={"api_key": "sk-r2"},
        ),
        steps=[
            _tool_step(("tc_pause_seq", "pause_tool", {})),
            _text_step("Turn A outbound reply"),
            _text_step("Turn B saw concurrent message"),
        ],
        custom_handlers={"pause_tool": pause_tool},
        custom_schemas=[
            {"name": "pause_tool", "description": "Pause", "inputSchema": {"type": "object"}}
        ],
    )
    _, tok_a = await _deliver_and_claim(
        pg_database, router_seq, channel_id=ch_id, thread_id=th_id, content="Turn A start"
    )
    task_a = asyncio.create_task(runner_seq.run_turn(th_id, tok_a))
    await asyncio.wait_for(tool_entered.wait(), timeout=5.0)

    # Post a concurrent non-mention channel message (no InboxDelivery for th_id) BEFORE
    # Turn A commits its own outbound reply.
    async with pg_database.session() as session:
        concurrent_res = await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            from_kind="user",
            from_id="user_2",
            to_kind="channel",
            to_id=ch_id,
            message_kind="chat",
            body_text="CONCURRENT_NON_MENTION_MUST_NOT_BE_SKIPPED",
        )
        concurrent_msg = concurrent_res.message
        await session.commit()
    tool_release.set()
    out_a = await asyncio.wait_for(task_a, timeout=5.0)
    assert out_a.status == "completed" and out_a.committed_message_id is not None

    async with pg_database.session() as session:
        th_after_a = await repositories.get_thread(session, th_id)
        assert th_after_a is not None
        assert th_after_a.last_consumed_channel_seq < concurrent_msg.seq

    _, tok_b = await _deliver_and_claim(
        pg_database, router_seq, channel_id=ch_id, thread_id=th_id, content="Turn B follow-up"
    )
    out_b = await runner_seq.run_turn(th_id, tok_b)
    assert out_b.status == "completed"
    sent_b = json.dumps(gw_seq.calls[-1]["payload"])
    assert "CONCURRENT_NON_MENTION_MUST_NOT_BE_SKIPPED" in sent_b


@pytest.mark.asyncio
async def test_approved_action_request_user_approval_and_tool_exception_safety(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify Finding #5 ``execute_approved_action`` safety branches:

    (a) Approved ``request_user_approval`` under ``allow`` policy transitions to
        ``executed``, injects confirmation text into model input, and creates NO
        recursive ``PendingAction`` or extra ``action_card``.
    (b) Approved tool raising ``RuntimeError`` transitions ``PendingAction.status``
        to ``executed``, ``ToolEffect.status`` to ``failed``, emits ``action_executed``
        with ``status='failed'``, and injects ``approved_action_execution_failed``.
    """
    _, ch_id, th_id = await _setup_thread(pg_database)

    async def failing_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom-approved-tool")

    def _admit(_req: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash="cfg_pa_safety",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {
                    "request_user_approval": "allow",
                    "failing_tool": "require_approval",
                },
            },
            ephemeral_credentials={"api_key": "sk-safety"},
        )

    runner, router, _, gateway, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=_admit,
        steps=[
            _tool_step(
                (
                    "tc_ua_1",
                    "request_user_approval",
                    {"summary": "Approve DB migration", "payload": {"table": "orders"}},
                )
            ),
            _text_step("Requested user approval."),
            _text_step("Proceeding after approval confirmation."),
            _tool_step(("tc_fail_1", "failing_tool", {"target": "prod"})),
            _text_step("Awaiting failing_tool approval."),
            _text_step("Handled approved tool failure."),
        ],
        custom_handlers={"failing_tool": failing_tool},
        custom_schemas=[
            {
                "name": "failing_tool",
                "description": "Raises RuntimeError",
                "inputSchema": {"type": "object", "properties": {"target": {"type": "string"}}},
            }
        ],
    )

    # Branch (a): Create PendingAction via request_user_approval, approve it, execute in-lease.
    _, tok1 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Need migration approval"
    )
    out1 = await runner.run_turn(th_id, tok1)
    assert out1.status == "completed"

    async with pg_database.session() as session:
        pending_ua = await repositories.list_pending_actions(session, th_id, status="pending")
        assert len(pending_ua) == 1
        ua_action = pending_ua[0]
        assert ua_action.tool_name == "request_user_approval"
        cards_before = [
            m
            for m in await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=50)
            if m.message_kind == "action_card"
        ]
        assert len(cards_before) == 1
        await repositories.resolve_pending_action(
            session, action_id=ua_action.action_id, status="approved", answered_by="user_approver"
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="execute_approved_action",
            action_id=ua_action.action_id,
            priority=100,
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    async with pg_database.session() as session:
        c2 = await repositories.claim_pending_threads(
            session, worker_id="wk_pa_safe", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out2 = await runner.run_turn(th_id, c2[0].fencing_token)
    assert out2.status == "completed"
    sent_ua = json.dumps(gateway.calls[2]["payload"])
    assert "[system:action_executed]" in sent_ua
    assert ua_action.action_id in sent_ua
    assert "approved" in sent_ua.lower()

    async with pg_database.session() as session:
        all_actions = await repositories.list_pending_actions(session, th_id)
        # No recursive PendingAction created!
        assert len(all_actions) == 1
        assert all_actions[0].status == "executed"
        cards_after = [
            m
            for m in await repositories.list_channel_messages(session, ch_id, after_seq=0, limit=50)
            if m.message_kind == "action_card"
        ]
        # No recursive action_card posted!
        assert len(cards_after) == 1

    # Branch (b): Approved tool raising RuntimeError -> PendingAction="executed",
    # ToolEffect="failed", action_executed(status="failed"), error injected to model.
    _, tok3 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Run failing_tool"
    )
    out3 = await runner.run_turn(th_id, tok3)
    assert out3.status == "completed"

    async with pg_database.session() as session:
        pending_f = await repositories.list_pending_actions(session, th_id, status="pending")
        assert len(pending_f) == 1
        fail_action = pending_f[0]
        assert fail_action.tool_name == "failing_tool"
        await repositories.resolve_pending_action(
            session, action_id=fail_action.action_id, status="approved", answered_by="user_approver"
        )
        await repositories.enqueue_inbox_delivery(
            session,
            target_thread_id=th_id,
            delivery_kind="execute_approved_action",
            action_id=fail_action.action_id,
            priority=100,
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    async with pg_database.session() as session:
        c4 = await repositories.claim_pending_threads(
            session, worker_id="wk_pa_safe", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
    out4 = await runner.run_turn(th_id, c4[0].fencing_token)
    assert out4.status == "completed"
    sent_fail = json.dumps(gateway.calls[-1]["payload"])
    assert "approved_action_execution_failed" in sent_fail
    assert "boom-approved-tool" in sent_fail

    async with pg_database.session() as session:
        refreshed_f = [
            a
            for a in await repositories.list_pending_actions(session, th_id)
            if a.action_id == fail_action.action_id
        ]
        assert len(refreshed_f) == 1 and refreshed_f[0].status == "executed"
        effects = await repositories.list_tool_effects(session, th_id)
        assert any(
            eff.tool_call_id == (fail_action.tool_call_id or "tc_fail_1")
            and eff.tool_name == "failing_tool"
            and eff.status == "failed"
            for eff in effects
        )
        evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=150)
        assert any(
            e.event_type == "action_executed"
            and e.payload_json.get("action_id") == fail_action.action_id
            and e.payload_json.get("status") == "failed"
            for e in evs
        )


@pytest.mark.asyncio
async def test_multiturn_frozen_tools_and_machine_state_update_delta_pg(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Verify P1-13: byte-identical frozen tools JSON & accurate <machine_state_update> deltas."""
    from kaly.machine.backend import FilesCapabilitiesProjection, MachineCapabilities, MachineHandle

    gateway = ScriptedStreamingGateway(
        [_text_step("ack-1"), _text_step("ack-2"), _text_step("ack-3"), _text_step("ack-4")]
    )
    admission = ScriptedAdmissionProvider(
        lambda _req: AdmissionResult(
            config_hash="cfg_delta_v1",
            runtime_config={
                "model": "gpt-5",
                "provider": {"type": "openai", "model": "gpt-5"},
                "enabled_capability_families": ["processes"],
            },
            ephemeral_credentials={"api_key": "sk-test"},
        )
    )
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=LocalFsArtifactStore(data_dir=tmp_path / "art"),
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        admission_guard=AdmissionGuard(admission),
        model_gateway=gateway,
        egress_gate=egress,
        tool_executor=tool_executor,
        pending_action_gate=pending_gate,
    )

    caps_a = MachineCapabilities(
        ownership_mode="managed",
        sleep_behavior="ephemeral",
        supports_keep_awake=True,
        fork_fidelity="filesystem_only",
        snapshot_fidelity="filesystem_only",
        files=FilesCapabilitiesProjection(
            enabled=True, mode="rw", supports_list=True, via="machine_daemon"
        ),
    )

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_delta")
        ch = await repositories.create_channel(
            s,
            resource_group_id=rg.resource_group_id,
            initial_members=[("user", "u1", "chat_user")],
        )
        th = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            channel_id=ch.channel_id,
            channel_role="member",
            addressing_mode="implicit_default_recipient",
        )
        m1_h = MachineHandle(
            machine_id="mc_d1",
            backend_type="docker",
            namespace="ns_delta",
            resource_group_id=rg.resource_group_id,
            ownership_mode="managed",
            capabilities=caps_a,
        )
        m2_h = MachineHandle(
            machine_id="mc_d2",
            backend_type="docker",
            namespace="ns_delta",
            resource_group_id=rg.resource_group_id,
            ownership_mode="managed",
            capabilities=caps_a,
        )
        m3_h = MachineHandle(
            machine_id="mc_d3",
            backend_type="docker",
            namespace="ns_delta",
            resource_group_id=rg.resource_group_id,
            ownership_mode="managed",
            capabilities=caps_a,
        )
        for h in (m1_h, m2_h, m3_h):
            await repositories.create_machine(
                s,
                resource_group_id=rg.resource_group_id,
                backend_type="docker",
                machine_ref=h.to_machine_ref(),
                machine_id=h.machine_id,
            )
        await repositories.mount_machine(
            s,
            thread_id=th.thread_id,
            machine_id="mc_d1",
            alias="work",
            is_default=True,
            permissions="rw",
        )
        await repositories.mount_machine(
            s, thread_id=th.thread_id, machine_id="mc_d2", alias="aux", permissions="ro"
        )
        await s.commit()

    async def _run_msg(text: str) -> None:
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th.thread_id),
                    content=MessageContent(text=text),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed = await repositories.claim_pending_threads(
                s, worker_id="wk_delta", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        out = await runner.run_turn(th.thread_id, claimed[0].fencing_token)
        assert out.status == "completed"

    def _last_user_payload_text(call_idx: int) -> str:
        msgs = gateway.calls[call_idx]["payload"]["messages"]
        return str(msgs[-1]["content"])

    # Turn 1: initial mounts inject <machine_state_update reason="initial_mounts"> & persist digest!
    await _run_msg("turn-1")
    t1_tool_names = {
        str(t.get("function", {}).get("name") or t.get("name") or "")
        for t in gateway.calls[0]["payload"]["tools"]
    }
    assert "machine_process_spawn" in t1_tool_names
    t1_tools = json.dumps(gateway.calls[0]["payload"]["tools"], sort_keys=True)
    assert '<machine_state_update reason="initial_mounts">' in _last_user_payload_text(0)
    assert 'alias="work"' in _last_user_payload_text(0)
    assert 'alias="aux"' in _last_user_payload_text(0)
    async with pg_database.session() as s:
        ck1 = await repositories.get_latest_checkpoint(s, th.thread_id)
        assert ck1 is not None and ck1.last_machine_state_digest is not None
        digest_1 = ck1.last_machine_state_digest

    # Turn 2: unchanged mounts -> ZERO <machine_state_update> injected & tools JSON byte-identical!
    await _run_msg("turn-2")
    assert json.dumps(gateway.calls[1]["payload"]["tools"], sort_keys=True) == t1_tools
    assert "<machine_state_update" not in _last_user_payload_text(1)

    # Turn 3: unmount active mc_d2 -> Removed shows (unmounted), tools STILL byte-identical!
    async with pg_database.session() as s:
        await repositories.unmount_machine(s, thread_id=th.thread_id, machine_id="mc_d2")
        await s.commit()
    await _run_msg("turn-3")
    assert json.dumps(gateway.calls[2]["payload"]["tools"], sort_keys=True) == t1_tools
    t3_text = _last_user_payload_text(2)
    assert '<machine_state_update reason="mount_changed">' in t3_text
    assert "Removed since last turn:" in t3_text
    assert '- alias="aux" (unmounted)' in t3_text
    async with pg_database.session() as s:
        ck3 = await repositories.get_latest_checkpoint(s, th.thread_id)
        assert ck3 is not None and ck3.last_machine_state_digest != digest_1

    # Turn 4: same-alias rebind (work: mc_d1 -> mc_d3) + retire mc_d1 -> Removed shows (retired)!
    async with pg_database.session() as s:
        await repositories.unmount_machine(s, thread_id=th.thread_id, machine_id="mc_d1")
        row_d1 = await repositories.get_machine(s, "mc_d1")
        assert row_d1 is not None
        row_d1.status = "retired"
        await repositories.mount_machine(
            s,
            thread_id=th.thread_id,
            machine_id="mc_d3",
            alias="work",
            is_default=True,
            permissions="rw",
        )
        await s.commit()
    await _run_msg("turn-4")
    assert json.dumps(gateway.calls[3]["payload"]["tools"], sort_keys=True) == t1_tools
    t4_text = _last_user_payload_text(3)
    assert "Removed since last turn:" in t4_text
    assert '- alias="work" (retired)' in t4_text
    assert '- alias="work" (default, rw, managed)' in t4_text
