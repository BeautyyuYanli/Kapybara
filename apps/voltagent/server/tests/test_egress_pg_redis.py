"""Real PostgreSQL + Redis integration tests for ``MessageRouter`` and ``EgressGate``.

Activated when ``VOLTAGENT_TEST_DATABASE_URL`` and ``VOLTAGENT_TEST_REDIS_URL``
are configured. Exercises real PG transactions, write-ahead isolation/rollback,
CHECK constraints, row locking, anti-loop credits, and live Redis Pub/Sub.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlmodel import col, select

from voltagent.egress import (
    ActorRef,
    DeliverInput,
    EgressGate,
    MessageContent,
    MessageRouter,
    TurnEgressState,
)
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.errors import ConflictError, FencingError, ForbiddenError
from voltagent.storage.models import Channel, ChannelMessage, ControlSignal, InboxDelivery
from voltagent.storage.redis import (
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)


async def _drain_subscribe_acks(
    pubsub: Any,
    expected_count: int,
    *,
    max_wait_seconds: float = 2.0,
) -> None:
    """Drain and assert ``expected_count`` Redis ``subscribe`` ack frames before silence checks."""
    acks = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_seconds
    while acks < expected_count:
        remaining = deadline - loop.time()
        assert remaining > 0, f"Timed out waiting for {expected_count} Redis subscribe acks"
        msg = await pubsub.get_message(ignore_subscribe_messages=False, timeout=remaining)
        if msg is None:
            continue
        assert msg.get("type") == "subscribe", f"Unexpected non-subscribe frame during drain: {msg}"
        acks += 1


async def _assert_no_pubsub_message(
    pubsub: Any,
    *,
    window_seconds: float = 0.15,
) -> None:
    """Assert that zero Redis ``message`` frames arrive over ``window_seconds``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + window_seconds
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        msg = await pubsub.get_message(ignore_subscribe_messages=False, timeout=remaining)
        if msg is None:
            continue
        if msg.get("type") == "message":
            raise AssertionError(f"Unexpected Redis pubsub message before commit: {msg}")


async def _collect_pubsub_messages(
    redis_client: RedisClient,
    topics: list[str],
    expected_count: int,
    *,
    max_wait_seconds: float = 3.0,
) -> asyncio.Task[list[tuple[str, dict[str, Any]]]]:
    """Subscribe to ``topics`` and collect ``expected_count`` JSON messages asynchronously."""
    ready = asyncio.Event()

    async def _runner() -> list[tuple[str, dict[str, Any]]]:
        pubsub = redis_client.raw.pubsub()
        await pubsub.subscribe(*topics)
        ready.set()
        collected: list[tuple[str, dict[str, Any]]] = []
        try:
            async with asyncio.timeout(max_wait_seconds):
                async for msg in pubsub.listen():
                    if msg.get("type") != "message":
                        continue
                    ch = (
                        msg["channel"].decode("utf-8")
                        if isinstance(msg["channel"], bytes)
                        else str(msg["channel"])
                    )
                    raw = (
                        msg["data"].decode("utf-8")
                        if isinstance(msg["data"], bytes)
                        else str(msg["data"])
                    )
                    collected.append((ch, json.loads(raw)))
                    if len(collected) >= expected_count:
                        break
        finally:
            await pubsub.unsubscribe(*topics)
            await pubsub.aclose()
        return collected

    task = asyncio.create_task(_runner())
    await ready.wait()
    return task


async def test_router_policies_isolation_self_echo_and_targeted_delivery(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    router = MessageRouter(redis_client)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_route")
        ch = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id, dispatch_policy="mention_only"
        )
        ch_other = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id
        )
        t_member = await repositories.create_thread(
            session,
            channel_id=ch.channel_id,
            channel_role="member",
            profile_id="planner",
        )
        t_mod = await repositories.create_thread(
            session,
            channel_id=ch.channel_id,
            channel_role="moderator",
            profile_id="lead",
        )
        t_direct = await repositories.create_thread(
            session,
            channel_id=ch.channel_id,
            channel_role="direct",
            profile_id="subagent",
        )
        t_archived = await repositories.create_thread(
            session,
            channel_id=ch.channel_id,
            channel_role="member",
            profile_id="old",
        )
        await repositories.archive_thread(session, t_archived.thread_id)
        await repositories.update_channel(
            session, ch.channel_id, default_responder=t_member.thread_id
        )
        await session.commit()

    async with pg_database.session() as session:
        # 0. Mismatched channel-wide to.id != channel_id is rejected before allocating seq.
        with pytest.raises(ConflictError) as exc_mismatch:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("user", "u_1"),
                    to_actor=ActorRef("channel", ch_other.channel_id),
                    content=MessageContent(text="wrong target channel"),
                    origin="user",
                ),
            )
        assert exc_mismatch.value.code == "invalid_state"

        # 1. mention_only: human without mentions wakes default_responder only.
        res_default = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                content=MessageContent(text="hello team"),
                origin="user",
            ),
        )
        assert res_default.created is True
        assert res_default.woken_thread_ids == (t_member.thread_id,)

        # 2. mention_only: non-human without mentions wakes 0 threads.
        res_non_human = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                content=MessageContent(text="just a status update"),
                origin="automation",
            ),
        )
        assert res_non_human.woken_thread_ids == ()

        # 3. mention_only: @profile_id wakes matching active eligible thread; skips self & direct.
        res_mention = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                content=MessageContent(text="ping @planner @lead @subagent @old"),
                origin="automation",
            ),
        )
        assert res_mention.woken_thread_ids == (t_member.thread_id,)

        # 4. broadcast: wakes all active member|moderator except self; NEVER wakes direct/archived.
        await repositories.update_channel(session, ch.channel_id, dispatch_policy="broadcast")
        res_bcast = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_member.thread_id),
                content=MessageContent(text="everyone listen"),
                origin="automation",
            ),
        )
        assert res_bcast.woken_thread_ids == (t_mod.thread_id,)

        # 5. moderator policy: non-moderator wakes moderator; moderator mentioning wakes target.
        await repositories.update_channel(session, ch.channel_id, dispatch_policy="moderator")
        res_to_mod = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                content=MessageContent(text="hey @planner"),
                origin="user",
            ),
        )
        assert res_to_mod.woken_thread_ids == (t_mod.thread_id,)

        res_mod_dispatch = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                content=MessageContent(text="@planner take this"),
                origin="automation",
            ),
        )
        assert res_mod_dispatch.woken_thread_ids == (t_member.thread_id,)

        # 6. Targeted delivery reaches direct thread, blocks archived target with target_archived.
        res_direct = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_member.thread_id),
                to_actor=ActorRef("thread", t_direct.thread_id),
                content=MessageContent(text="run sub-task"),
                message_kind="actor_signal",
                origin="automation",
                idempotency_key="idem_direct_1",
            ),
        )
        assert res_direct.woken_thread_ids == (t_direct.thread_id,)
        await session.commit()

    # Verify idempotency replay and archived rejection on a fresh session.
    async with pg_database.session() as session:
        res_replay = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_member.thread_id),
                to_actor=ActorRef("thread", t_direct.thread_id),
                content=MessageContent(text="run sub-task"),
                message_kind="actor_signal",
                origin="automation",
                idempotency_key="idem_direct_1",
            ),
        )
        assert res_replay.created is False
        assert res_replay.message.message_id == res_direct.message.message_id
        assert res_replay.woken_thread_ids == ()
        assert res_replay.post_commit_events == ()

        seq_before = (
            await session.execute(
                select(col(Channel.last_seq)).where(col(Channel.channel_id) == ch.channel_id)
            )
        ).scalar_one()
        with pytest.raises(ConflictError) as exc_info:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("user", "u_1"),
                    to_actor=ActorRef("thread", t_archived.thread_id),
                    content=MessageContent(text="wake dead"),
                    origin="user",
                ),
            )
        assert exc_info.value.code == "target_archived"
        seq_after_in_tx = (
            await session.execute(
                select(col(Channel.last_seq)).where(col(Channel.channel_id) == ch.channel_id)
            )
        ).scalar_one()
        assert seq_after_in_tx == seq_before
        await session.commit()

    async with pg_database.session() as verify_session:
        seq_after_fresh = (
            await verify_session.execute(
                select(col(Channel.last_seq)).where(col(Channel.channel_id) == ch.channel_id)
            )
        ).scalar_one()
        assert seq_after_fresh == seq_before


async def test_router_anti_loop_credits_paused_when_modes_and_live_pubsub(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    router = MessageRouter(redis_client)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(
            session, namespace="ns_credits", auto_wake_credit_limit=3
        )
        ch = await repositories.create_channel(
            session, resource_group_id=rg.resource_group_id, dispatch_policy="mention_only"
        )
        t1 = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        t2 = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        await session.commit()

    # 1. when="now" -> publishes live_event + WAKE_CHANNEL + steer on thread_control_key.
    now_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch.channel_id), WAKE_CHANNEL, thread_control_key(t2.thread_id)],
        expected_count=3,
    )
    async with pg_database.session() as session:
        res_now = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="steer step"),
                origin="automation",
                when="now",
            ),
        )
        assert res_now.woken_thread_ids == (t2.thread_id,)
        assert res_now.budget_hints == {t2.thread_id: 2}
        await session.commit()
    await router.publish_notifications(res_now)
    now_events = await now_listener
    assert (thread_control_key(t2.thread_id), "steer") in [
        (topic, payload["type"]) for topic, payload in now_events
    ]

    # 2. when="interrupt" -> live_event + WAKE + interrupt control nudge; ZERO cancel signals.
    int_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch.channel_id), WAKE_CHANNEL, thread_control_key(t2.thread_id)],
        expected_count=3,
    )
    async with pg_database.session() as session:
        res_int = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="interrupting step"),
                origin="automation",
                when="interrupt",
            ),
        )
        assert res_int.woken_thread_ids == (t2.thread_id,)
        assert res_int.budget_hints == {t2.thread_id: 1}
        await session.commit()
    await router.publish_notifications(res_int)
    int_events = await int_listener
    int_topics = [(topic, payload["type"]) for topic, payload in int_events]
    assert (channel_stream_key(ch.channel_id), "live_event") in int_topics
    assert (WAKE_CHANNEL, "wake") in int_topics
    assert (thread_control_key(t2.thread_id), "interrupt") in int_topics

    # Fresh session verification: InboxDelivery(when="interrupt") present, ZERO ControlSignals.
    async with pg_database.session() as verify_session:
        deliveries = (
            (
                await verify_session.execute(
                    select(InboxDelivery)
                    .where(col(InboxDelivery.target_thread_id) == t2.thread_id)
                    .order_by(col(InboxDelivery.created_at).asc())
                )
            )
            .scalars()
            .all()
        )
        assert [d.when for d in deliveries] == ["now", "interrupt"]
        signals = (
            (
                await verify_session.execute(
                    select(ControlSignal).where(col(ControlSignal.thread_id) == t2.thread_id)
                )
            )
            .scalars()
            .all()
        )
        assert signals == []

    # 3. when="after_turn" -> WAKE_CHANNEL only (no thread_control_key nudge!).
    async with pg_database.session() as session:
        res_after = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="last credit"),
                origin="automation",
                when="after_turn",
            ),
        )
        assert res_after.woken_thread_ids == (t2.thread_id,)
        assert res_after.budget_hints == {t2.thread_id: 0}
        assert all(
            note.topic != thread_control_key(t2.thread_id) for note in res_after.post_commit_events
        )
        await session.commit()

    # 4. Exhausted credits -> message persisted, 0 wakes, durable system notice!
    notice_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch.channel_id)],
        expected_count=2,
    )
    async with pg_database.session() as session:
        res_exh = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="should not wake"),
                origin="automation",
            ),
        )
        assert res_exh.woken_thread_ids == ()
        assert len(res_exh.system_notices) == 1
        assert res_exh.system_notices[0].message_kind == "system"
        assert res_exh.system_notices[0].metadata_json["event"] == "auto_wake_exhausted"
        assert res_exh.system_notices[0].metadata_json["target_thread_id"] == t2.thread_id
        await session.commit()
    await router.publish_notifications(res_exh)
    received_exhausted = await notice_listener
    assert [p["message_kind"] for _, p in received_exhausted] == ["chat", "system"]

    # 5. Human ingress resets credits back to limit (3) and wakes without deducting.
    async with pg_database.session() as session:
        res_human = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_human"),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="continue please"),
                origin="user",
            ),
        )
        assert res_human.woken_thread_ids == (t2.thread_id,)
        await session.commit()

    async with pg_database.session() as verify_session:
        rg_reloaded = await repositories.get_resource_group(verify_session, rg.resource_group_id)
        assert rg_reloaded is not None
        assert rg_reloaded.auto_wake_credits == 3

    # 6. auto_wake_paused circuit breaker blocks non-human wake with system notice.
    async with pg_database.session() as session:
        await repositories.update_resource_group_credits(
            session, rg.resource_group_id, auto_wake_paused=True
        )
        res_paused = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to_actor=ActorRef("thread", t2.thread_id),
                content=MessageContent(text="blocked by pause switch"),
                origin="automation",
            ),
        )
        assert res_paused.woken_thread_ids == ()
        assert len(res_paused.system_notices) == 1
        assert res_paused.system_notices[0].metadata_json["event"] == "auto_wake_paused"
        await session.commit()


async def test_write_ahead_isolation_rollback_and_commit_before_publish(
    pg_database: Database,
    redis_client: RedisClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove uncommitted writes stay hidden, emit zero Redis events, and fail cleanly."""
    router = MessageRouter(redis_client)
    gate = EgressGate(router=router, redis=redis_client)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_wal")
        ch = await repositories.create_channel(session, resource_group_id=rg.resource_group_id)
        t1 = await repositories.create_thread(
            session, channel_id=ch.channel_id, channel_role="member"
        )
        await repositories.enqueue_inbox_delivery(session, target_thread_id=t1.thread_id)
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_w", batch_size=5)
        token = claimed[0].fencing_token
        await session.commit()

    # Subscribe to live channel & wake topics and drain both "subscribe" acks so
    # pre-commit silence checks inspect only real message frames.
    pubsub = redis_client.raw.pubsub()
    await pubsub.subscribe(channel_stream_key(ch.channel_id), WAKE_CHANNEL)
    try:
        await _drain_subscribe_acks(pubsub, 2)

        # 1. MessageRouter.deliver without commit: invisible to other PG sessions & 0 Redis events.
        async with pg_database.session() as session:
            uncommitted = await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("user", "u_wal"),
                    to_actor=ActorRef("thread", t1.thread_id),
                    content=MessageContent(text="rolled back message"),
                    origin="user",
                ),
            )
            assert len(uncommitted.post_commit_events) >= 1

            async with pg_database.session() as observer:
                visible = (
                    (
                        await observer.execute(
                            select(ChannelMessage).where(
                                col(ChannelMessage.channel_id) == ch.channel_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert visible == []

            await _assert_no_pubsub_message(pubsub)
            await session.rollback()

        async with pg_database.session() as observer:
            assert (
                await repositories.list_channel_messages(observer, ch.channel_id, after_seq=0) == []
            )

        # 2. EgressGate(..., auto_commit=False): invisible & 0 Redis events until commit + publish.
        async with pg_database.session() as session:
            step = await gate.emit_execution_step(
                session,
                channel_id=ch.channel_id,
                thread_id=t1.thread_id,
                expected_token=token,
                turn_id="turn_wal_1",
                event_type="tool_call",
                payload={"tool": "echo"},
                auto_commit=False,
            )
            await _assert_no_pubsub_message(pubsub)
            async with pg_database.session() as observer:
                assert await repositories.list_thread_events(observer, t1.thread_id) == []
            await session.rollback()
            assert step.event.seq == 1

        # 3. auto_commit=True strictly commits BEFORE publishing Redis; failed commit emits zero
        #    ghost events and does NOT mark the turn FLUSHED.
        order: list[str] = []
        orig_publish = redis_client.publish_json

        async def _tracked_publish(channel: str, payload: dict[str, Any]) -> int:
            order.append(f"publish:{channel}")
            return await orig_publish(channel, payload)

        monkeypatch.setattr(redis_client, "publish_json", _tracked_publish)

        async with pg_database.session() as session:
            orig_commit = session.commit

            async def _failing_commit() -> None:
                order.append("commit_fail")
                raise RuntimeError("simulated PG commit failure")

            monkeypatch.setattr(session, "commit", _failing_commit)
            with pytest.raises(RuntimeError, match="simulated PG commit failure"):
                await gate.commit_chat_message(
                    session,
                    channel_id=ch.channel_id,
                    thread_id=t1.thread_id,
                    turn_id="turn_commit_fail",
                    content="must not leak",
                    expected_token=token,
                    auto_commit=True,
                )
            assert order == ["commit_fail"]
            assert gate.get_turn_state("turn_commit_fail") is None
            assert await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1) is None
            await session.rollback()

            # Now succeed and assert commit happens strictly before publish.
            order.clear()

            async def _tracked_commit() -> None:
                order.append("commit_ok")
                await orig_commit()

            monkeypatch.setattr(session, "commit", _tracked_commit)
            await gate.commit_chat_message(
                session,
                channel_id=ch.channel_id,
                thread_id=t1.thread_id,
                turn_id="turn_commit_ok",
                content="committed cleanly",
                expected_token=token,
                auto_commit=True,
            )
            assert order[0] == "commit_ok"
            assert any(item.startswith("publish:") for item in order[1:])
            assert gate.get_turn_state("turn_commit_ok") == TurnEgressState.FLUSHED
    finally:
        await pubsub.unsubscribe(channel_stream_key(ch.channel_id), WAKE_CHANNEL)
        await pubsub.aclose()


async def test_egress_gate_execution_step_drafts_reply_to_mirror_and_commit(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    router = MessageRouter(redis_client)
    gate = EgressGate(router=router, redis=redis_client, max_drafts_per_turn=2)

    async with pg_database.session() as session:
        rg1 = await repositories.create_resource_group(session, namespace="ns_gate")
        rg2 = await repositories.create_resource_group(session, namespace="ns_gate")
        rg_other_ns = await repositories.create_resource_group(session, namespace="ns_other")

        ch1 = await repositories.create_channel(session, resource_group_id=rg1.resource_group_id)
        ch2 = await repositories.create_channel(
            session, resource_group_id=rg2.resource_group_id, dispatch_policy="broadcast"
        )
        ch_other = await repositories.create_channel(
            session, resource_group_id=rg_other_ns.resource_group_id
        )

        t1 = await repositories.create_thread(
            session, channel_id=ch1.channel_id, channel_role="member"
        )
        t2 = await repositories.create_thread(
            session, channel_id=ch2.channel_id, channel_role="member"
        )
        await repositories.enqueue_inbox_delivery(
            session, target_thread_id=t1.thread_id, delivery_kind="message"
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1", batch_size=5)
        assert [t.thread_id for t in claimed] == [t1.thread_id]
        token = claimed[0].fencing_token
        await session.commit()

    # 1. emit_execution_step under fencing_token publishes execution_step + thread live_event.
    step_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch1.channel_id), thread_events_key(t1.thread_id)],
        expected_count=2,
    )
    async with pg_database.session() as session:
        step_res = await gate.emit_execution_step(
            session,
            channel_id=ch1.channel_id,
            thread_id=t1.thread_id,
            expected_token=token,
            turn_id="turn_a",
            event_type="tool_call",
            payload={"tool": "bash"},
            auto_commit=True,
        )
        assert step_res.state == TurnEgressState.HOLDING_FOR_TOOL
        assert step_res.event.seq == 1
    step_msgs = await step_listener
    assert (channel_stream_key(ch1.channel_id), "execution_step") in [
        (t, p["type"]) for t, p in step_msgs
    ]
    assert (thread_events_key(t1.thread_id), "live_event") in [(t, p["type"]) for t, p in step_msgs]

    # Stale fencing_token rejected cleanly.
    async with pg_database.session() as session:
        with pytest.raises(FencingError) as exc_fence:
            await gate.emit_execution_step(
                session,
                channel_id=ch1.channel_id,
                thread_id=t1.thread_id,
                expected_token=token + 99,
                turn_id="turn_a",
                event_type="tool_result",
                auto_commit=False,
            )
        assert exc_fence.value.code == "fencing_token_mismatch"

        # 2. Cross-channel reply_to fails without external_sender and fails across namespaces.
        with pytest.raises(ForbiddenError) as exc_no_edge:
            await gate.reply_to(
                session,
                source_channel_id=ch1.channel_id,
                thread_id=t1.thread_id,
                turn_id="turn_a",
                to_kind="channel",
                to_id=ch2.channel_id,
                content="unauthorized ping",
                auto_commit=False,
            )
        assert exc_no_edge.value.code == "cross_channel_forbidden"

        with pytest.raises(ForbiddenError) as exc_cross_ns:
            await gate.reply_to(
                session,
                source_channel_id=ch1.channel_id,
                thread_id=t1.thread_id,
                turn_id="turn_a",
                to_kind="channel",
                to_id=ch_other.channel_id,
                content="cross ns",
                auto_commit=False,
            )
        assert exc_cross_ns.value.code == "cross_namespace_forbidden"

    # Grant external_sender on ch2 -> cross-channel reply_to (channel & thread) works.
    async with pg_database.session() as session:
        await repositories.upsert_channel_member(
            session,
            channel_id=ch2.channel_id,
            actor_kind="thread",
            actor_id=t1.thread_id,
            role="external_sender",
        )
        await session.commit()

    mirror_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch1.channel_id), channel_stream_key(ch2.channel_id)],
        expected_count=2,
    )
    async with pg_database.session() as session:
        cross_res = await gate.reply_to(
            session,
            source_channel_id=ch1.channel_id,
            thread_id=t1.thread_id,
            turn_id="turn_a",
            to_kind="thread",
            to_id=t2.thread_id,
            content="cross-channel thread ping",
            expected_token=token,
            auto_commit=True,
        )
        assert cross_res.message.channel_id == ch2.channel_id
        assert cross_res.mirror_message is not None
        assert cross_res.mirror_message.channel_id == ch1.channel_id
        assert cross_res.mirror_message.message_kind == "actor_signal"
        assert cross_res.mirror_message.target_message_id == cross_res.message.message_id
        assert cross_res.woken_thread_ids == (t2.thread_id,)
    mirror_events = await mirror_listener
    assert {topic for topic, _ in mirror_events} == {
        channel_stream_key(ch1.channel_id),
        channel_stream_key(ch2.channel_id),
    }

    # 3. deliver_draft: staged draft promotion + direct content + max_drafts_per_turn limit.
    staged = gate.stage_draft("turn_a", "recovered draft body")
    async with pg_database.session() as session:
        d1 = await gate.deliver_draft(
            session,
            channel_id=ch1.channel_id,
            thread_id=t1.thread_id,
            turn_id="turn_a",
            draft_id=staged.draft_id,
            expected_token=token,
            auto_commit=True,
        )
        assert d1.message.body_text == "recovered draft body"
        assert d1.message.metadata_json["turn_id"] == "turn_a"
        assert gate.get_staged_draft("turn_a", staged.draft_id) is None

        d2 = await gate.deliver_draft(
            session,
            channel_id=ch1.channel_id,
            thread_id=t1.thread_id,
            turn_id="turn_a",
            content="direct bounded draft",
            auto_commit=False,
        )
        assert len(d2.post_commit_events) >= 1
        await session.commit()
    await gate.publish(d2)

    async with pg_database.session() as session:
        with pytest.raises(ConflictError) as exc_cap:
            await gate.deliver_draft(
                session,
                channel_id=ch1.channel_id,
                thread_id=t1.thread_id,
                turn_id="turn_a",
                content="over cap",
                auto_commit=False,
            )
        assert exc_cap.value.code == "draft_limit_exceeded"

    # 4. commit_chat_message persists with turn_id, publishes live_event with turn_id, sets FLUSHED.
    commit_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch1.channel_id)],
        expected_count=1,
    )
    async with pg_database.session() as session:
        commit_res = await gate.commit_chat_message(
            session,
            channel_id=ch1.channel_id,
            thread_id=t1.thread_id,
            turn_id="turn_a",
            content="final answer",
            expected_token=token,
            auto_commit=True,
        )
        assert commit_res.message.metadata_json["turn_id"] == "turn_a"
        assert gate.get_turn_state("turn_a") == TurnEgressState.FLUSHED
    commit_events = await commit_listener
    assert commit_events[0][1]["type"] == "live_event"
    assert commit_events[0][1]["turn_id"] == "turn_a"

    # Already-flushed turn rejects abort and further commits.
    with pytest.raises(ConflictError) as exc_abort:
        await gate.abort_turn(ch1.channel_id, t1.thread_id, "turn_a")
    assert exc_abort.value.code == "invalid_state"
    async with pg_database.session() as session:
        with pytest.raises(ConflictError) as exc_dup:
            await gate.commit_chat_message(
                session,
                channel_id=ch1.channel_id,
                thread_id=t1.thread_id,
                turn_id="turn_a",
                content="duplicate commit",
                auto_commit=False,
            )
        assert exc_dup.value.code == "invalid_state"
