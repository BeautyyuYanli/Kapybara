"""Integration tests for ``ThreadLoopRunner`` and runtime tools.

Covers Required Test Coverage #1, #2 (runner paths), #3, #4, and orthogonal M:N
Channel/Thread invariants against live PostgreSQL + Redis:
1. Full ``ThreadLoopRunner`` turn lifecycle (deliver -> claim -> admission -> streaming
   ``ephemeral_delta`` -> tool call with two-phase ``ToolEffect`` -> final
   ``ChannelMessage`` commit -> telemetry + callback -> ``idle``).
2. Interruption recovery via real DB state (both with control-plane checkpoint AND with
   ``latest_checkpoint is None``), ``config_changed``, cross-provider history sanitization
   (verified directly on persisted PG ``ThreadCheckpoint`` and wire payload), standalone &
   mid-turn ``compact``, explicit ``rebuild_context`` (from ``kaly_thread_events``), and
   corrupted-checkpoint self-healing.
3. Policy ``deny`` enforcement, multi-channel M:N addressing, ``auto_wake_blocked``
   sender events, and fail-closed membership/observer gating.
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
   ``machine_snapshot``, ``reply_to``, ``list_joined_channels``, ``list_channel_members``,
   ``discard_draft``, ``upload_artifact``/``download_artifact``,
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
    ingest_inbox_deliveries,
    make_text_message,
    make_tool_call_part,
    record_tool_effect_started,
)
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
from kaly.storage.models import ChannelMember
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
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id,
                    role=role,  # type: ignore[arg-type]
                )
            ],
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
                from_actor=from_actor or ActorRef(kind="user", id="user_1"),
                mentions=(f"thread:{thread_id}",),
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
    admission_provider = ScriptedAdmissionProvider(admission_handler)
    admission_guard = AdmissionGuard(admission_provider)
    model_gateway = ScriptedStreamingGateway(steps)
    telemetry = RecordingTelemetry()
    callbacks = RecordingCallbacks()
    tool_executor = KalyRuntimeToolExecutor(
        database=db,
        egress_gate=egress_gate,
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
        cms = await repositories.list_thread_channels(session, th_id)
        cm = next((m for m in cms if m.channel_id == ch_id), None)
        assert cm is not None and cm.last_consumed_seq >= msgs[0].seq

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
            last_transcript_event_seq=0,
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
        steps=[
            _text_step(f"@to: channel:{ch_id}\nRecovered cleanly on OpenAI."),
            _text_step("Normal follow-up."),
        ],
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
        steps=[
            _text_step(f"@to: channel:{ch_id}\nRecovered without checkpoint."),
            _text_step("Second turn clean."),
        ],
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
# 5. Policy Deny, Multi-Channel M:N Addressing, & auto_wake_blocked Semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_policy_deny_multichannel_addressing_and_auto_wake_blocked(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    rg_id, ch_a_id, th_id = await _setup_thread(pg_database, auto_wake_credit_limit=0)

    async with pg_database.session() as session:
        ch_b = await repositories.create_channel(
            session,
            resource_group_id=rg_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
        ch_obs = await repositories.create_channel(
            session,
            resource_group_id=rg_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
        await repositories.upsert_channel_member(
            session,
            channel_id=ch_b.channel_id,
            actor_kind="thread",
            actor_id=th_id,
            role="member",
            auto_wake=True,
        )
        await repositories.upsert_channel_member(
            session,
            channel_id=ch_obs.channel_id,
            actor_kind="thread",
            actor_id=th_id,
            role="observer",
            auto_wake=False,
        )
        # Peer thread in ch_a with auto_wake=True on a 0-credit RG -> triggers auto_wake_blocked!
        peer_blocked = await repositories.create_thread(
            session,
            resource_group_id=rg_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch_a_id, role="member", auto_wake=True
                )
            ],
        )
        await session.commit()

    executed_calls: list[dict[str, Any]] = []

    async def forbidden_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        executed_calls.append({"forbidden": True})
        return {"should_never": "run"}

    def admit_fn(_req: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash="cfg_mc_1",
            runtime_config={
                "provider": {"type": "openai", "model": "gpt-4o-mini"},
                "tool_policies": {"forbidden_tool": "deny"},
            },
            ephemeral_credentials={"api_key": "sk-mc"},
        )

    runner, router, _, gw, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=admit_fn,
        steps=[
            _tool_step(
                ("tc_deny", "forbidden_tool", {}),
                ("tc_joined", "list_joined_channels", {}),
                (
                    "tc_obs_fail",
                    "reply_to",
                    {"to": f"channel:{ch_obs.channel_id}", "content": "Observer cannot write"},
                ),
                (
                    "tc_cross",
                    "reply_to",
                    {
                        "to": f"channel:{ch_b.channel_id}",
                        "content": "Posted cleanly to channel B!",
                    },
                ),
            ),
            _text_step(
                f"@to: channel:{ch_a_id}\nPing @thread:{peer_blocked.thread_id} on channel A."
            ),
        ],
        custom_handlers={"forbidden_tool": forbidden_tool},
        custom_schemas=[
            {"name": "forbidden_tool", "description": "Denied", "inputSchema": {"type": "object"}},
        ],
    )

    _, token1 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_a_id, thread_id=th_id, content="Multi-channel check"
    )
    out1 = await runner.run_turn(th_id, token1)
    assert out1.status == "completed"
    assert executed_calls == []

    # Parse each tool return independently by tool_call_id so no assertion can be masked!
    tool_returns = {
        str(m["tool_call_id"]): json.loads(str(m["content"]))
        for m in gw.calls[1]["payload"]["messages"]
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    assert tool_returns["tc_deny"]["error"] == "policy_denied"
    joined_roles = {
        entry["channel_id"]: entry["role"]
        for entry in tool_returns["tc_joined"]["channels"]
    }
    assert joined_roles == {
        ch_a_id: "member",
        ch_b.channel_id: "member",
        ch_obs.channel_id: "observer",
    }
    assert tool_returns["tc_obs_fail"]["error"] == "tool_execution_error"
    assert "not a writable member" in tool_returns["tc_obs_fail"]["message"]
    assert ch_obs.channel_id in tool_returns["tc_obs_fail"]["message"]

    async with pg_database.session() as session:
        msgs_obs = await repositories.list_channel_messages(
            session, ch_obs.channel_id, after_seq=0
        )
        assert msgs_obs == []
        msgs_b = await repositories.list_channel_messages(session, ch_b.channel_id, after_seq=0)
        assert [m.body_text for m in msgs_b] == ["Posted cleanly to channel B!"]
        # Zero outbound_mirror on ch_a!
        msgs_a = await repositories.list_channel_messages(session, ch_a_id, after_seq=0)
        assert not any("Posted cleanly to channel B!" in m.body_text for m in msgs_a)
        assert any(
            m.from_id == th_id and f"thread:{peer_blocked.thread_id}" in m.mentions
            for m in msgs_a
        )
        # Sender th_id gets auto_wake_blocked ThreadEvent since RG credits == 0!
        evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=100)
        blocked_evs = [e for e in evs if e.event_type == "auto_wake_blocked"]
        assert len(blocked_evs) == 1
        assert blocked_evs[0].payload_json["blocked_threads"] == [
            {
                "thread_id": peer_blocked.thread_id,
                "reason": "auto_wake_exhausted",
                "remaining_credits": 0,
            }
        ]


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
                from_actor=ActorRef(kind="user", id="user_1"),
                mentions=(f"thread:{th_id}",),
                content=MessageContent(text="STEER_NEW_DIRECTION"),
                when="now",
                input_id="inp_keep",
            ),
        )
        await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="user", id="user_1"),
                mentions=(f"thread:{th_id}",),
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
    rg_id, ch_id, th_id = await _setup_thread(pg_database)
    # Join a second channel so multi-channel turns have default_channel_id=None (strict addressing).
    async with pg_database.session() as session:
        ch2 = await repositories.create_channel(
            session,
            resource_group_id=rg_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="user_1", role="member")
            ],
        )
        await repositories.upsert_channel_member(
            session,
            channel_id=ch2.channel_id,
            actor_kind="thread",
            actor_id=th_id,
            role="member",
            auto_wake=True,
        )
        await session.commit()
    ch2_id = ch2.channel_id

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
    #    Deliver on BOTH ch_id and ch2_id so origin_channel_id=None -> default_channel_id=None!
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
    await _deliver_text(
        pg_database, router_eg, channel_id=ch2_id, thread_id=th_id, content="Ping from ch2"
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
        steps=[
            _text_step("@to: channel:ch_unauth\nBad reply 1"),
            _text_step("@to: channel:ch_unauth\nStill bad reply 2"),
        ],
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
    rg1, ch_id, th_id = await _setup_thread(pg_database)

    async with pg_database.session() as session:
        rg_other_ns = await repositories.create_resource_group(session, namespace="ns_other_loop")
        ch_unjoined = await repositories.create_channel(session, resource_group_id=rg1)
        th_other = await repositories.create_thread(
            session,
            resource_group_id=rg1,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch_id)],
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_unjoined.channel_id,
            from_kind="user",
            from_id="user_1",
            body_text="unjoined_secret_marker_payload",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            from_kind="user",
            from_id="user_1",
            body_text="channel_broadcast_for_members",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            from_kind="user",
            from_id="user_1",
            mentions=(f"thread:{th_other.thread_id}",),
            body_text="secret_mentioned_other_thread",
        )
        await repositories.append_channel_message(
            session,
            channel_id=ch_id,
            from_kind="user",
            from_id="user_1",
            mentions=(f"thread:{th_id}",),
            body_text="visible_mentioned_this_thread",
        )

        mc_ro = await repositories.create_machine(
            session, resource_group_id=rg1, backend_type="local", machine_ref="ref_ro"
        )
        await repositories.mount_machine(
            session,
            thread_id=th_id,
            machine_id=mc_ro.machine_id,
            alias="readonly_box",
            permissions="ro",
        )
        mc_foreign_ns = await repositories.create_machine(
            session,
            resource_group_id=rg_other_ns.resource_group_id,
            backend_type="local",
            machine_ref="ref_foreign_ns",
        )
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()

    # Claim th_id so ctx.fencing_token matches PostgreSQL!
    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_tools_perm", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        assert len(claimed) == 1 and claimed[0].thread_id == th_id
        fencing_token = claimed[0].fencing_token

    class LostMachineDispatcher(UnconfiguredMachineCommandDispatcher):
        async def read_file(self, **_kwargs: Any) -> dict[str, Any]:
            raise GatewayHTTPError(410, "machine_lost", "container vanished")

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    telemetry = RecordingTelemetry()
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        machine_dispatcher=LostMachineDispatcher(),
        telemetry=telemetry,
    )

    ctx = TunnelContext(
        tunnel_id="tun_test",
        thread_id=th_id,
        resource_group_id=rg1,
        namespace="ns_loop",
        machine_id=mc_ro.machine_id,
        fencing_token=fencing_token,
        turn_id="turn_tools",
    )

    try:
        # Unjoined channel fails closed on read/search/list_channel_members!
        with pytest.raises(ForbiddenError) as unjoined_read_exc:
            await executor.call_tool(
                ctx, "read_channel_messages", {"channel_id": ch_unjoined.channel_id}
            )
        assert unjoined_read_exc.value.code == "channel_access_forbidden"

        with pytest.raises(ForbiddenError) as unjoined_members_exc:
            await executor.call_tool(
                ctx, "list_channel_members", {"channel_id": ch_unjoined.channel_id}
            )
        assert unjoined_members_exc.value.code == "channel_access_forbidden"

        with pytest.raises(ForbiddenError) as unjoined_search_exc:
            await executor.call_tool(
                ctx,
                "search_channel_messages",
                {"query": "unjoined_secret_marker_payload", "channel_id": ch_unjoined.channel_id},
            )
        assert unjoined_search_exc.value.code == "channel_access_forbidden"

        # search_channel_messages(channel_id=None) scopes strictly to joined channels!
        unjoined_all_search = await executor.call_tool(
            ctx, "search_channel_messages", {"query": "unjoined_secret_marker_payload"}
        )
        assert unjoined_all_search["messages"] == []
        joined_all_search = await executor.call_tool(
            ctx, "search_channel_messages", {"query": "visible_mentioned"}
        )
        assert [m["content"]["text"] for m in joined_all_search["messages"]] == [
            "visible_mentioned_this_thread"
        ]

        # read_channel_messages(unread_only=True) returns strictly seq > last_consumed_seq
        # and is purely read-only (NEVER advances last_consumed_seq!).
        async with pg_database.session() as session:
            await repositories.advance_member_watermark(
                session,
                channel_id=ch_id,
                thread_id=th_id,
                expected_token=fencing_token,
                last_consumed_seq=1,
            )
            await session.commit()
        read_unread = await executor.call_tool(
            ctx,
            "read_channel_messages",
            {"channel_id": ch_id, "unread_only": True},
        )
        assert [m["content"]["text"] for m in read_unread["messages"]] == [
            "secret_mentioned_other_thread",
            "visible_mentioned_this_thread",
        ]
        async with pg_database.session() as session:
            mem_after_read = await session.get(ChannelMember, (ch_id, "thread", th_id))
            assert mem_after_read is not None and mem_after_read.last_consumed_seq == 1

        # Joined channel read with only_mentioned_me=True filters strictly by mentions!
        read_mentioned = await executor.call_tool(
            ctx,
            "read_channel_messages",
            {"channel_id": ch_id, "after_seq": 0, "limit": 20, "only_mentioned_me": True},
        )
        assert [m["content"]["text"] for m in read_mentioned["messages"]] == [
            "visible_mentioned_this_thread"
        ]

        # Negative AND positive controls for search_channel_messages(only_mentioned_me=True)!
        assert (
            await executor.call_tool(
                ctx,
                "search_channel_messages",
                {"query": "secret", "channel_id": ch_id, "only_mentioned_me": True},
            )
        )["messages"] == []
        pos_search = await executor.call_tool(
            ctx,
            "search_channel_messages",
            {"query": "visible_mentioned", "channel_id": ch_id, "only_mentioned_me": True},
        )
        assert len(pos_search["messages"]) == 1
        assert pos_search["messages"][0]["content"]["text"] == "visible_mentioned_this_thread"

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

        with pytest.raises(ForbiddenError) as xns_ret_exc:
            await executor.call_tool(
                ctx, "retire_machine", {"machine_id": mc_foreign_ns.machine_id}
            )
        assert xns_ret_exc.value.code == "cross_namespace_forbidden"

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
            evs = await repositories.list_thread_events(session, th_id, after_seq=0, limit=50)
            assert any(
                e.event_type == "machine_lost"
                and e.payload_json.get("machine_id") == mc_ro.machine_id
                for e in evs
            )
            await repositories.release_lease(
                session,
                thread_id=th_id,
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
            role="member",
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
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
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
        # 1. create_machine (exact machine_id, mounted as workspace).
        created = await executor.call_tool(
            ctx,
            "create_machine",
            {"backend_type": "local", "alias": "workspace"},
        )
        mc_id = created["machine_id"]
        assert created["mounted"] is True
        async with pg_database.session() as session:
            mc_row = await repositories.get_machine(session, mc_id)
            assert mc_row is not None and mc_row.namespace == "ns_loop"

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

        # 5. list_joined_channels, list_channel_members, reply_to (multi-channel), discard_draft.
        joined = await executor.call_tool(ctx, "list_joined_channels", {})
        assert {c["channel_id"] for c in joined["channels"]} == {ch_id, ch_ext.channel_id}

        members_res = await executor.call_tool(
            ctx, "list_channel_members", {"channel_id": ch_id}
        )
        assert any(m["actor_id"] == th_id for m in members_res["members"])

        rt = await executor.call_tool(
            ctx, "reply_to", {"to": f"channel:{ch_id}", "content": "Direct reply_to body"}
        )
        assert rt["delivered"] is True

        rt_ext = await executor.call_tool(
            ctx,
            "reply_to",
            {"to": f"channel:{ch_ext.channel_id}", "content": "Second-channel hello"},
        )
        assert rt_ext["delivered"] is True and rt_ext["channel_id"] == ch_ext.channel_id
        # Pure orthogonal channels: zero outbound_mirror on ch_id!
        async with pg_database.session() as session:
            home_msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0)
            assert not any("Second-channel hello" in m.body_text for m in home_msgs)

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
                from_actor=ActorRef(kind="user", id="user_1"),
                mentions=(f"thread:{th_id}",),
                content=MessageContent(text="DEFERRED_IDLE_ONLY_TURN2"),
                when="when_idle",
            ),
        )
        await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_id,
                from_actor=ActorRef(kind="user", id="user_1"),
                mentions=(f"thread:{th_id}",),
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
            body_text="CONCURRENT_NON_MENTION_MUST_NOT_BE_SKIPPED",
        )
        concurrent_msg = concurrent_res.message
        await session.commit()
    tool_release.set()
    out_a = await asyncio.wait_for(task_a, timeout=5.0)
    assert out_a.status == "completed" and out_a.committed_message_id is not None

    async with pg_database.session() as session:
        cms_a = await repositories.list_thread_channels(session, th_id)
        cm_a = next((m for m in cms_a if m.channel_id == ch_id), None)
        assert cm_a is not None
        assert cm_a.last_consumed_seq < concurrent_msg.seq

    _, tok_b = await _deliver_and_claim(
        pg_database, router_seq, channel_id=ch_id, thread_id=th_id, content="Turn B follow-up"
    )
    out_b = await runner_seq.run_turn(th_id, tok_b)
    assert out_b.status == "completed"
    sent_b = json.dumps(gw_seq.calls[-1]["payload"])
    assert "CONCURRENT_NON_MENTION_MUST_NOT_BE_SKIPPED" in sent_b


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
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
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
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
            ],
        )
        th = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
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
                    from_actor=ActorRef(kind="user", id="u1"),
                    mentions=(f"thread:{th.thread_id}",),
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


@pytest.mark.asyncio
async def test_multi_channel_thread_omitting_to_enters_violation_hold(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Thread in 2 writable Channels woken by 1 MUST enter VIOLATION_HOLD without @to:."""
    rg_id, ch1_id, th_id = await _setup_thread(pg_database)
    async with pg_database.session() as session:
        ch2 = await repositories.create_channel(session, resource_group_id=rg_id)
        await repositories.upsert_channel_member(
            session,
            channel_id=ch2.channel_id,
            actor_kind="thread",
            actor_id=th_id,
            role="member",
        )
        await session.commit()

    def _admit_default(_req: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash="cfg_multi_viol",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-test"},
        )

    # Step 1 omits @to: (must enter VIOLATION_HOLD, zero leakage to ch1/ch2);
    # Step 2 receives recovery prompt with draft_id and discards via DONE.
    runner, router, _, gw, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=_admit_default,
        steps=[
            _text_step("Oops I forgot the @to header on a multi-channel thread!"),
            _text_step("DONE"),
        ],
        default_max_egress_retries=1,
    )
    _, token = await _deliver_and_claim(
        pg_database, router, channel_id=ch1_id, thread_id=th_id, content="Reply on ch1"
    )
    out = await runner.run_turn(th_id, token)
    assert out.status == "completed"
    assert len(gw.calls) == 2
    recovery_msg = str(gw.calls[1]["payload"]["messages"][-1]["content"])
    assert "draft_id" in recovery_msg
    assert "missing_addressing_header" in recovery_msg

    # Verify ZERO assistant messages leaked onto either ch1 or ch2!
    async with pg_database.session() as session:
        ch1_msgs = await repositories.list_channel_messages(session, ch1_id, after_seq=0)
        ch2_msgs = await repositories.list_channel_messages(session, ch2.channel_id, after_seq=0)
        assert all(m.from_id != th_id for m in ch1_msgs)
        assert ch2_msgs == []


@pytest.mark.asyncio
async def test_missing_checkpoint_rebuild_interrupted_recovery_and_unfolded_transcript_catchup(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Cover fresh contrast, missing_checkpoint, invalidated+interrupted, & unfolded catch-up."""
    def _admit_cp(_req: AdmissionRequest) -> AdmissionResult:
        return AdmissionResult(
            config_hash="cfg_cp_rec",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-cp"},
        )

    # 1. Contrast: brand-new Thread (last_seq == 0) emits NO context_rebuilt event.
    _, ch_fresh, th_fresh = await _setup_thread(pg_database)
    runner_fresh, router_fresh, _, _, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=_admit_cp,
        steps=[_text_step("Fresh reply")],
    )
    _, tok_fresh = await _deliver_and_claim(
        pg_database, router_fresh, channel_id=ch_fresh, thread_id=th_fresh, content="Fresh hello"
    )
    out_fresh = await runner_fresh.run_turn(th_fresh, tok_fresh)
    assert out_fresh.status == "completed"
    async with pg_database.session() as session:
        fresh_evs = await repositories.list_thread_events(session, th_fresh, after_seq=0)
        assert not any(e.event_type == "context_rebuilt" for e in fresh_evs)

    # 2. Crash after first-turn ingest_inbox_deliveries (checkpoint is None, last_seq > 0):
    #    MUST trigger missing_checkpoint rebuild and execute turn (NEVER silently return noop!).
    _, ch_id, th_id = await _setup_thread(pg_database)
    runner, router, _, gw, _, _ = _build_runner(
        pg_database,
        redis_client,
        admission_handler=_admit_cp,
        steps=[
            _text_step(f"@to: channel:{ch_id}\nRecovered from missing_checkpoint crash!"),
            _text_step(f"@to: channel:{ch_id}\nRecovered from invalidated+interrupted crash!"),
            _text_step(f"@to: channel:{ch_id}\nTurn after unfolded transcript!"),
            _text_step(f"@to: channel:{ch_id}\nFollow-up turn confirming single fold!"),
        ],
    )
    _, tok1 = await _deliver_and_claim(
        pg_database,
        router,
        channel_id=ch_id,
        thread_id=th_id,
        content="first_inbound_before_first_ckpt_crash",
    )
    async with pg_database.session() as session:
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        ing = await ingest_inbox_deliveries(
            session,
            thread=th_row,
            expected_token=tok1,
            turn_id="turn_crashed_first",
            mode="turn_start",
        )
        assert len(ing.ingested_messages) == 1
        await repositories.append_thread_event(
            session,
            thread_id=th_id,
            expected_token=tok1,
            event_type="worker_lease_expired",
            payload_json={"previous_owner": "wk_dead"},
        )
        await repositories.release_lease(
            session,
            thread_id=th_id,
            expected_token=tok1,
            status="interrupted",
            has_pending_work=True,
        )
        await session.commit()

    # Claim with ZERO new pending deliveries -> must rebuild & run (NOT noop!).
    async with pg_database.session() as session:
        claimed_2 = await repositories.claim_pending_threads(
            session, worker_id="wk_recover", batch_size=5, lease_ttl_seconds=30
        )
        await session.commit()
        tok2 = next(t.fencing_token for t in claimed_2 if t.thread_id == th_id)

    out_missing = await runner.run_turn(th_id, tok2)
    assert out_missing.status == "completed"
    assert len(gw.calls) == 1
    assert "first_inbound_before_first_ckpt_crash" in json.dumps(gw.calls[0]["payload"]["messages"])
    async with pg_database.session() as session:
        evs_after_missing = await repositories.list_thread_events(session, th_id, after_seq=0)
        assert any(
            e.event_type == "context_rebuilt"
            and e.payload_json.get("reason") == "missing_checkpoint"
            for e in evs_after_missing
        )
        msgs = await repositories.list_channel_messages(session, ch_id, after_seq=0)
        assert any(m.body_text == "Recovered from missing_checkpoint crash!" for m in msgs)

    # 3. Interrupt recovery coinciding with an invalidated checkpoint -> rebuilds & executes!
    async with pg_database.session() as session:
        th_row = await repositories.get_thread(session, th_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await session.commit()
    async with pg_database.session() as session:
        claimed_inv = await repositories.claim_pending_threads(
            session, worker_id="wk_inv_setup", batch_size=5, lease_ttl_seconds=30
        )
        tok_inv_setup = next(t.fencing_token for t in claimed_inv if t.thread_id == th_id)
        await repositories.save_checkpoint(
            session,
            thread_id=th_id,
            expected_token=tok_inv_setup,
            locality="control_plane",
            harness_type="pydantic_ai",
            state="invalidated",
            invalidated_reason="manual_invalidation",
        )
        await repositories.append_thread_event(
            session,
            thread_id=th_id,
            expected_token=tok_inv_setup,
            event_type="transcript_input",
            payload_json={
                "channel_id": ch_id,
                "channel_message_id": "msg_inv_pre",
                "channel_seq": 99,
                "from": {"kind": "user", "id": "user_1", "display_name": "User"},
                "origin": "user",
                "mentions": [],
                "text": "pre_crash_input_on_invalidated_ckpt",
                "attachments": [],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th_id,
            expected_token=tok_inv_setup,
            event_type="worker_lease_expired",
            payload_json={"previous_owner": "wk_inv_setup"},
        )
        await repositories.release_lease(
            session,
            thread_id=th_id,
            expected_token=tok_inv_setup,
            status="interrupted",
            has_pending_work=True,
        )
        await session.commit()

    async with pg_database.session() as session:
        claimed_3 = await repositories.claim_pending_threads(
            session, worker_id="wk_recover_inv", batch_size=5, lease_ttl_seconds=30
        )
        await session.commit()
        tok3 = next(t.fencing_token for t in claimed_3 if t.thread_id == th_id)

    out_inv = await runner.run_turn(th_id, tok3)
    assert out_inv.status == "completed"
    assert len(gw.calls) == 2
    assert "pre_crash_input_on_invalidated_ckpt" in json.dumps(gw.calls[1]["payload"]["messages"])
    async with pg_database.session() as session:
        evs_after_inv = await repositories.list_thread_events(session, th_id, after_seq=0)
        assert any(
            e.event_type == "context_rebuilt"
            and e.payload_json.get("reason") == "manual_invalidation"
            for e in evs_after_inv
        )

    # 4. Post-checkpoint unfolded transcript_input / transcript_output catch-up (control_plane):
    #    folded ONCE and advances last_transcript_event_seq!
    async with pg_database.session() as session:
        ckpt_before = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt_before is not None
        th_cur = await repositories.get_thread(session, th_id)
        assert th_cur is not None
        cur_tok = th_cur.fencing_token
        await repositories.append_thread_event(
            session,
            thread_id=th_id,
            expected_token=cur_tok,
            event_type="transcript_input",
            payload_json={
                "channel_id": ch_id,
                "channel_message_id": "msg_unfolded_in",
                "channel_seq": 101,
                "from": {"kind": "user", "id": "user_1", "display_name": "User"},
                "origin": "user",
                "mentions": [],
                "text": "CP_UNFOLDED_INPUT_MARKER",
                "attachments": [],
            },
        )
        ev_unfolded_out = await repositories.append_thread_event(
            session,
            thread_id=th_id,
            expected_token=cur_tok,
            event_type="transcript_output",
            payload_json={
                "channel_id": ch_id,
                "channel_message_id": "msg_unfolded_out",
                "channel_seq": 102,
                "mentions": [],
                "text": "CP_UNFOLDED_OUTPUT_MARKER",
                "attachments": [],
            },
        )
        assert ev_unfolded_out.seq > ckpt_before.last_transcript_event_seq
        await session.commit()

    _, tok4 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Next turn after unfold"
    )
    out4 = await runner.run_turn(th_id, tok4)
    assert out4.status == "completed"
    call4_json = json.dumps(gw.calls[2]["payload"]["messages"])
    assert call4_json.count("CP_UNFOLDED_INPUT_MARKER") == 1
    assert call4_json.count("CP_UNFOLDED_OUTPUT_MARKER") == 1
    async with pg_database.session() as session:
        ckpt_after_4 = await repositories.get_latest_checkpoint(session, th_id)
        assert ckpt_after_4 is not None
        assert ckpt_after_4.last_transcript_event_seq >= ev_unfolded_out.seq

    # Subsequent turn MUST NOT duplicate-fold the already-folded transcript events!
    _, tok5 = await _deliver_and_claim(
        pg_database, router, channel_id=ch_id, thread_id=th_id, content="Second follow-up"
    )
    out5 = await runner.run_turn(th_id, tok5)
    assert out5.status == "completed"
    call5_json = json.dumps(gw.calls[3]["payload"]["messages"])
    assert call5_json.count("CP_UNFOLDED_INPUT_MARKER") == 1
    assert call5_json.count("CP_UNFOLDED_OUTPUT_MARKER") == 1
