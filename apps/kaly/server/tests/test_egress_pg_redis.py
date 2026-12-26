"""Real PostgreSQL + Redis integration tests for ``MessageRouter`` and ``SwitchboardEgressGate``.

Activated when ``KALY_TEST_DATABASE_URL`` and ``KALY_TEST_REDIS_URL``
are configured. Exercises real PG transactions, uniform write gating,
structured ``to`` + ``reply_to`` addressing, three-stage Channel dispatch
(``targeted | moderator | broadcast``), write-ahead isolation/rollback,
anti-loop ``hop_count`` caps, quiet-channel cooldown recharge, credit pools
(``blocked_members`` + ``auto_wake_blocked`` ThreadEvent), ``SwitchboardEgressGate``
+ ``ChannelSwitchboardSink`` + ``DirectSwitchboardSink`` contracts, and live
Redis Pub/Sub.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlmodel import col, select

from kaly.egress import (
    ActorRef,
    DeliverInput,
    MessageContent,
)
from kaly.loop._stream import append_and_build_execution_step
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import (
    BadRequestError,
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
)
from kaly.storage.models import (
    Channel,
    ChannelMessage,
    ControlSignal,
    SwitchboardInboxItem,
    SwitchboardSource,
)
from kaly.storage.redis import (
    WAKE_CHANNEL,
    RedisClient,
    channel_stream_key,
    publish_notifications_best_effort,
    thread_control_key,
    thread_events_key,
)
from kaly.switchboard.egress import TurnEgressState

from .conftest import enqueue_test_thread_input, make_switchboard_stack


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


async def test_router_uniform_write_gate_policies_auto_wake_and_structured_addressing(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    router = make_switchboard_stack(redis_client).router

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_route")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member"),
                repositories.MemberSpec(actor_kind="user", actor_id="u_obs", role="observer"),
                repositories.MemberSpec(
                    actor_kind="bot", actor_id="reviewer", role="member", auto_wake=True
                ),
            ],
        )
        t_member = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            profile_id="planner",
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id, role="member", auto_wake=True
                )
            ],
        )
        t_mod = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            profile_id="lead",
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id, role="moderator", auto_wake=True
                )
            ],
        )
        t_muted = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id, role="member", auto_wake=False
                )
            ],
        )
        t_obs = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="observer")
            ],
        )
        await repositories.update_channel(
            session, ch.channel_id, default_responder=f"thread:{t_member.thread_id}"
        )
        await session.commit()

    async with pg_database.session() as session:
        # 0. Uniform write gate: unregistered user & observer actors rejected before seq bump!
        seq_before = (
            await session.execute(
                select(col(Channel.last_seq)).where(col(Channel.channel_id) == ch.channel_id)
            )
        ).scalar_one()
        for bad_sender in (
            ActorRef("user", "stranger"),
            ActorRef("user", "u_obs"),
            ActorRef("thread", t_obs.thread_id),
        ):
            with pytest.raises(ForbiddenError) as exc_forb:
                await router.deliver(
                    session,
                    DeliverInput(
                        channel_id=ch.channel_id,
                        from_actor=bad_sender,
                        content=MessageContent(text="unauthorized"),
                    ),
                )
            assert exc_forb.value.code == "channel_write_forbidden"
        assert (
            await session.execute(
                select(col(Channel.last_seq)).where(col(Channel.channel_id) == ch.channel_id)
            )
        ).scalar_one() == seq_before

        # 0b. Invalid `to` recipient and invalid `reply_to` fail closed with 400.
        with pytest.raises(BadRequestError) as exc_bad_to:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("user", "u_1"),
                    to=["bot:nonexistent"],
                    content=MessageContent(text="bad target"),
                ),
            )
        assert exc_bad_to.value.code == "invalid_recipient"

        with pytest.raises(BadRequestError) as exc_bad_reply:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("user", "u_1"),
                    reply_to="msg_does_not_exist",
                    content=MessageContent(text="bad reply"),
                ),
            )
        assert exc_bad_reply.value.code == "invalid_reply_target"

        # 1. targeted: user without `to`/`reply_to` wakes default_responder only.
        res_default = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                content=MessageContent(text="hello team"),
            ),
        )
        assert res_default.created is True
        assert res_default.woken_members == (f"thread:{t_member.thread_id}",)
        assert res_default.message.hop_count == 0

        # 2a. targeted: proactive hop_count==0 non-user post reaches default_responder.
        res_proactive_root = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "reviewer"),
                content=MessageContent(text="proactive incident alert"),
            ),
        )
        assert res_proactive_root.message.hop_count == 0
        assert res_proactive_root.woken_members == (f"thread:{t_member.thread_id}",)

        # 2b. targeted: reactive hop_count>=1 non-user post without to/reply_to wakes 0 members
        #     (even when body text includes @<thread_id>, since Markdown scanning is removed).
        res_non_human = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                content=MessageContent(text=f"status update mentioning @{t_member.thread_id}"),
                min_hop_count=1,
            ),
        )
        assert res_non_human.message.hop_count == 1
        assert res_non_human.message.to_members == []
        assert res_non_human.woken_members == ()

        # 3a. targeted: `reply_to` with empty `to` wakes parent author automatically (bot:reviewer).
        res_bot_msg = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "reviewer"),
                content=MessageContent(text="Found a lint issue"),
            ),
        )
        res_reply_to_bot = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                reply_to=res_bot_msg.message.message_id,
                content=MessageContent(text="Can you fix it?"),
            ),
        )
        assert res_reply_to_bot.woken_members == ("bot:reviewer",)
        assert res_reply_to_bot.message.reply_to == res_bot_msg.message.message_id

        # 3b. targeted: explicit structured `to` persists all valid recipients while waking
        #     only auto_wake=True non-self writable members (including non-thread bots!).
        res_targeted = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                to=[
                    f"thread:{t_member.thread_id}",
                    f"thread:{t_mod.thread_id}",
                    f"thread:{t_muted.thread_id}",
                    "user:u_1",
                    "bot:reviewer",
                ],
                content=MessageContent(text="Structured handoff"),
            ),
        )
        assert set(res_targeted.message.to_members) == {
            f"thread:{t_member.thread_id}",
            f"thread:{t_mod.thread_id}",
            f"thread:{t_muted.thread_id}",
            "user:u_1",
            "bot:reviewer",
        }
        assert set(res_targeted.woken_members) == {
            f"thread:{t_member.thread_id}",
            "bot:reviewer",
        }

        # 4. broadcast: wakes all active member|moderator with auto_wake=True except self.
        await repositories.update_channel(session, ch.channel_id, dispatch_policy="broadcast")
        res_bcast = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_member.thread_id),
                content=MessageContent(text="everyone listen"),
            ),
        )
        assert set(res_bcast.woken_members) == {f"thread:{t_mod.thread_id}", "bot:reviewer"}

        # 5. moderator policy: wakes eligible moderators PLUS explicitly addressed eligible members.
        await repositories.update_channel(session, ch.channel_id, dispatch_policy="moderator")
        res_mod_plus_member = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                to=[f"thread:{t_member.thread_id}"],
                content=MessageContent(text="Coordinate with lead"),
            ),
        )
        assert set(res_mod_plus_member.woken_members) == {
            f"thread:{t_mod.thread_id}",
            f"thread:{t_member.thread_id}",
        }

        res_mod_dispatch = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                to=[f"thread:{t_member.thread_id}"],
                content=MessageContent(text="Take this task"),
                idempotency_key="idem_mod_1",
            ),
        )
        assert res_mod_dispatch.woken_members == (f"thread:{t_member.thread_id}",)
        await session.commit()

    # Verify idempotency replay returns original message with zero side effects.
    async with pg_database.session() as session:
        res_replay = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t_mod.thread_id),
                to=[f"thread:{t_member.thread_id}"],
                content=MessageContent(text="Take this task"),
                idempotency_key="idem_mod_1",
            ),
        )
        assert res_replay.created is False
        assert res_replay.message.message_id == res_mod_dispatch.message.message_id
        assert res_replay.woken_members == res_mod_dispatch.woken_members
        assert res_replay.post_commit_events == ()


async def test_router_anti_loop_credits_hop_cap_paused_and_live_pubsub(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    router = make_switchboard_stack(redis_client, max_wake_hops=3).router

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(
            session, namespace="ns_credits", auto_wake_credit_limit=3
        )
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_human", role="member")
            ],
        )
        t1 = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        t2 = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        await session.commit()

    # 1. Waking idle thread with normal priority publishes live_event + WAKE_CHANNEL (zero steer).
    now_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch.channel_id), WAKE_CHANNEL],
        expected_count=2,
    )
    steer_pubsub = redis_client.raw.pubsub()
    await steer_pubsub.subscribe(thread_control_key(t2.thread_id))
    try:
        await _drain_subscribe_acks(steer_pubsub, 1)
        async with pg_database.session() as session:
            res_1 = await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("thread", t1.thread_id),
                    to=[f"thread:{t2.thread_id}"],
                    content=MessageContent(text="hop 1 step"),
                    min_hop_count=1,
                ),
            )
            assert res_1.woken_members == (f"thread:{t2.thread_id}",)
            assert res_1.message.hop_count == 1
            assert not any(
                note.topic == thread_control_key(t2.thread_id)
                for note in res_1.post_commit_events
            )
            await session.commit()
        await router.publish_notifications(res_1)
        now_events = await now_listener
        now_topics = [(topic, payload["type"]) for topic, payload in now_events]
        assert (channel_stream_key(ch.channel_id), "live_event") in now_topics
        assert (WAKE_CHANNEL, "wake") in now_topics
        await _assert_no_pubsub_message(steer_pubsub)
    finally:
        await steer_pubsub.unsubscribe(thread_control_key(t2.thread_id))
        await steer_pubsub.aclose()

    # 2. Second & third deliveries exhaust the 3-credit pool (keeping hop_count < max_wake_hops).
    async with pg_database.session() as session:
        res_2 = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t2.thread_id}"],
                content=MessageContent(text="credit 2"),
                min_hop_count=1,
            ),
        )
        assert res_2.woken_members == (f"thread:{t2.thread_id}",)

        res_3 = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t2.thread_id}"],
                content=MessageContent(text="last credit"),
                min_hop_count=1,
            ),
        )
        assert res_3.woken_members == (f"thread:{t2.thread_id}",)
        await session.commit()

    async with pg_database.session() as verify_session:
        deliveries = (
            (
                await verify_session.execute(
                    select(SwitchboardInboxItem)
                    .where(col(SwitchboardInboxItem.endpoint_id) == f"thread:{t2.thread_id}")
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(deliveries) == 3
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

    # 3. Exhausted credits -> message persisted, 0 wakes, blocked_members set, ZERO system msg!
    chan_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch.channel_id)],
        expected_count=1,
    )
    async with pg_database.session() as session:
        res_exh = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t2.thread_id}"],
                content=MessageContent(text="should not wake"),
                min_hop_count=1,
            ),
        )
        assert res_exh.woken_members == ()
        assert len(res_exh.blocked_members) == 1
        assert res_exh.blocked_members[0].member == f"thread:{t2.thread_id}"
        assert res_exh.blocked_members[0].reason == "auto_wake_exhausted"
        assert res_exh.blocked_members[0].remaining_credits == 0
        await session.commit()
    await router.publish_notifications(res_exh)
    received = await chan_listener
    assert len(received) == 1
    assert "message_kind" not in received[0][1]

    # 4. Cross-RG human ingress resets BOTH Channel's RG pool AND cross-RG woken Thread's pool.
    async with pg_database.session() as session:
        rg_ext = await repositories.create_resource_group(
            session, namespace="ns_credits", auto_wake_credit_limit=2
        )
        t_ext = await repositories.create_thread(
            session,
            resource_group_id=rg_ext.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        res_ext_auto = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t_ext.thread_id}"],
                content=MessageContent(text="decrement external RG pool"),
                min_hop_count=1,
            ),
        )
        assert res_ext_auto.woken_members == (f"thread:{t_ext.thread_id}",)
        rg_ext_row = await repositories.get_resource_group(session, rg_ext.resource_group_id)
        assert rg_ext_row is not None
        assert rg_ext_row.auto_wake_credits == 1

        res_human = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_human"),
                to=[f"thread:{t2.thread_id}", f"thread:{t_ext.thread_id}"],
                content=MessageContent(text="continue please"),
            ),
        )
        assert set(res_human.woken_members) == {
            f"thread:{t2.thread_id}",
            f"thread:{t_ext.thread_id}",
        }
        await session.commit()

    async with pg_database.session() as verify_session:
        rg_reloaded = await repositories.get_resource_group(verify_session, rg.resource_group_id)
        rg_ext_reloaded = await repositories.get_resource_group(
            verify_session, rg_ext.resource_group_id
        )
        assert rg_reloaded is not None and rg_reloaded.auto_wake_credits == 3
        assert rg_ext_reloaded is not None and rg_ext_reloaded.auto_wake_credits == 2

    # 5. Chain hop_count reaching max_wake_hops blocks auto-wake without burning credits.
    async with pg_database.session() as session:
        res_hop_cap = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t2.thread_id}"],
                content=MessageContent(text="too deep"),
                min_hop_count=3,
            ),
        )
        assert res_hop_cap.woken_members == ()
        assert res_hop_cap.message.hop_count == 3
        assert len(res_hop_cap.blocked_members) == 1
        assert res_hop_cap.blocked_members[0].reason == "max_wake_hops_exceeded"
        await session.commit()

    # 6. auto_wake_paused circuit breaker blocks non-human wake via blocked_members.
    async with pg_database.session() as session:
        await repositories.update_resource_group_credits(
            session, rg.resource_group_id, auto_wake_paused=True
        )
        res_paused = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("thread", t1.thread_id),
                to=[f"thread:{t2.thread_id}"],
                content=MessageContent(text="blocked by pause switch"),
                min_hop_count=1,
            ),
        )
        assert res_paused.woken_members == ()
        assert len(res_paused.blocked_members) == 1
        assert res_paused.blocked_members[0].reason == "auto_wake_paused"
        await session.commit()


async def test_write_ahead_isolation_rollback_and_commit_before_publish(
    pg_database: Database,
    redis_client: RedisClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove uncommitted writes stay hidden, emit zero Redis events, and fail cleanly."""
    stack = make_switchboard_stack(redis_client)
    router = stack.router
    gate = stack.egress_gate

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_wal")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_wal", role="member")
            ],
        )
        t1 = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        seed = await repositories.append_channel_message(
            session, channel_id=ch.channel_id, from_kind="user", from_id="u_wal", body_text="seed"
        )
        await enqueue_test_thread_input(
            session,
            thread_id=t1.thread_id,
            channel_id=ch.channel_id,
            channel_message_id=seed.message.message_id,
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_w", batch_size=5)
        token = claimed[0].fencing_token
        ep_id = f"thread:{t1.thread_id}"
        ch_src = await session.get(SwitchboardSource, (ep_id, f"channel:{ch.channel_id}"))
        assert ch_src is not None
        await session.commit()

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
                    to=[f"thread:{t1.thread_id}"],
                    content=MessageContent(text="rolled back message"),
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
                assert [m.body_text for m in visible] == ["seed"]

            await _assert_no_pubsub_message(pubsub)
            await session.rollback()

        # 2. Execution step without commit: invisible to other sessions & 0 Redis events.
        async with pg_database.session() as session:
            ev, notes = await append_and_build_execution_step(
                session,
                egress_gate=gate,
                endpoint_id=ep_id,
                thread_id=t1.thread_id,
                expected_token=token,
                turn_id="turn_wal_1",
                event_type="tool_call",
                payload={"tool": "echo"},
                origin_source=ch_src,
            )
            assert len(notes) == 2
            await _assert_no_pubsub_message(pubsub)
            async with pg_database.session() as observer:
                assert await repositories.list_thread_events(observer, t1.thread_id) == []
            await session.rollback()
            assert ev.seq == 1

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
                    endpoint_id=ep_id,
                    source_id=f"channel:{ch.channel_id}",
                    stream_id="turn_commit_fail",
                    content="must not leak",
                    expected_fencing_token=token,
                    auto_commit=True,
                )
            assert order == ["commit_fail"]
            assert gate.get_turn_state("turn_commit_fail") is None
            assert await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1) is None
            await session.rollback()

            order.clear()

            async def _tracked_commit() -> None:
                order.append("commit_ok")
                await orig_commit()

            monkeypatch.setattr(session, "commit", _tracked_commit)
            await gate.commit_chat_message(
                session,
                endpoint_id=ep_id,
                source_id=f"channel:{ch.channel_id}",
                stream_id="turn_commit_ok",
                content="committed cleanly",
                expected_fencing_token=token,
                auto_commit=True,
            )
            assert order[0] == "commit_ok"
            assert any(item.startswith("publish:") for item in order[1:])
            assert gate.get_turn_state("turn_commit_ok") == TurnEgressState.FLUSHED
    finally:
        await pubsub.unsubscribe(channel_stream_key(ch.channel_id), WAKE_CHANNEL)
        await pubsub.aclose()


async def test_switchboard_egress_gate_channel_and_direct_sinks_drafts_guards_and_commit(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    cb_events: list[tuple[str, dict[str, Any]]] = []

    class _CbSink:
        async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
            cb_events.append((event_type, dict(payload)))

    stack = make_switchboard_stack(
        redis_client, max_drafts_per_turn=2, actor_callbacks=_CbSink()
    )
    gate = stack.egress_gate

    async with pg_database.session() as session:
        rg1 = await repositories.create_resource_group(session, namespace="ns_gate")
        rg2 = await repositories.create_resource_group(
            session, namespace="ns_gate", auto_wake_credit_limit=0
        )

        ch1 = await repositories.create_channel(session, resource_group_id=rg1.resource_group_id)
        ch2 = await repositories.create_channel(
            session, resource_group_id=rg2.resource_group_id, dispatch_policy="broadcast"
        )
        ch_obs = await repositories.create_channel(
            session, resource_group_id=rg1.resource_group_id
        )

        t1 = await repositories.create_thread(
            session,
            resource_group_id=rg1.resource_group_id,
            sources=[repositories.SwitchboardSourceSpec(source_id="direct:cli")],
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch1.channel_id),
                repositories.ChannelMembershipSpec(channel_id=ch_obs.channel_id, role="observer"),
            ],
        )
        t2 = await repositories.create_thread(
            session,
            resource_group_id=rg2.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch2.channel_id)],
        )
        seed = await repositories.append_channel_message(
            session, channel_id=ch1.channel_id, from_kind="user", from_id="u_seed", body_text="go"
        )
        await enqueue_test_thread_input(
            session,
            thread_id=t1.thread_id,
            channel_id=ch1.channel_id,
            channel_message_id=seed.message.message_id,
        )
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1", batch_size=5)
        assert [t.thread_id for t in claimed] == [t1.thread_id]
        token = claimed[0].fencing_token
        ep1 = f"thread:{t1.thread_id}"
        ch1_src = await session.get(SwitchboardSource, (ep1, f"channel:{ch1.channel_id}"))
        assert ch1_src is not None
        await session.commit()

    # 1. Execution step under fencing_token publishes execution_step + 8-key thread live_event.
    step_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch1.channel_id), thread_events_key(t1.thread_id)],
        expected_count=2,
    )
    async with pg_database.session() as session:
        ev, notes = await append_and_build_execution_step(
            session,
            egress_gate=gate,
            endpoint_id=ep1,
            thread_id=t1.thread_id,
            expected_token=token,
            turn_id="turn_a",
            event_type="tool_call",
            payload={"tool": "bash"},
            origin_source=ch1_src,
        )
        await session.commit()
        assert ev.seq == 1
    await publish_notifications_best_effort(redis_client, notes)
    step_msgs = await step_listener
    assert (channel_stream_key(ch1.channel_id), "execution_step") in [
        (t, p["type"]) for t, p in step_msgs
    ]
    assert (thread_events_key(t1.thread_id), "live_event") in [(t, p["type"]) for t, p in step_msgs]
    for _, frame in step_msgs:
        assert "event_id" in frame["event"] and "thread_id" in frame["event"]

    # 2. Guardrails: stale fencing_token, unbound source (403 source_not_bound),
    #    read-only source (403 source_write_forbidden), and missing sink (404 sink_not_configured).
    async with pg_database.session() as session:
        with pytest.raises(FencingError) as exc_fence:
            await append_and_build_execution_step(
                session,
                egress_gate=gate,
                endpoint_id=ep1,
                thread_id=t1.thread_id,
                expected_token=token + 99,
                turn_id="turn_a",
                event_type="tool_result",
                origin_source=ch1_src,
            )
        assert exc_fence.value.code == "fencing_token_mismatch"

        with pytest.raises(ForbiddenError) as exc_unbound:
            await gate.reply(
                session,
                endpoint_id=ep1,
                source_id=f"channel:{ch2.channel_id}",
                stream_id="turn_a",
                expected_fencing_token=token,
                content="unauthorized ping",
                auto_commit=False,
            )
        assert exc_unbound.value.code == "source_not_bound"

        with pytest.raises(ForbiddenError) as exc_ro:
            await gate.reply(
                session,
                endpoint_id=ep1,
                source_id=f"channel:{ch_obs.channel_id}",
                stream_id="turn_a",
                expected_fencing_token=token,
                content="observer write",
                auto_commit=False,
            )
        assert exc_ro.value.code == "source_write_forbidden"

        gate_no_channel = make_switchboard_stack(redis_client).egress_gate
        gate_no_channel._sinks.pop("channel")
        with pytest.raises(NotFoundError) as exc_nosink:
            await gate_no_channel.reply(
                session,
                endpoint_id=ep1,
                source_id=f"channel:{ch1.channel_id}",
                stream_id="turn_a",
                expected_fencing_token=token,
                content="missing sink",
                auto_commit=False,
            )
        assert exc_nosink.value.code == "sink_not_configured"

    # 3. DirectSwitchboardSink reply emits switchboard_reply + actor_callbacks (0 ChannelMessages).
    direct_listener = await _collect_pubsub_messages(
        redis_client, [thread_events_key(t1.thread_id)], expected_count=1
    )
    async with pg_database.session() as session:
        direct_receipt = await gate.reply(
            session,
            endpoint_id=ep1,
            source_id="direct:cli",
            stream_id="turn_a",
            expected_fencing_token=token,
            content="direct cli answer",
            auto_commit=True,
        )
        assert direct_receipt.sink_kind == "direct"
        assert direct_receipt.committed_text == "direct cli answer"
    direct_frames = await direct_listener
    assert direct_frames[0][1]["type"] == "switchboard_reply"
    assert direct_frames[0][1]["content"]["text"] == "direct cli answer"
    assert len(cb_events) == 1 and cb_events[0][0] == "switchboard_reply"

    # 4. Join ch2 across RG boundary -> gate.reply commits directly and records auto_wake_blocked
    #    (since rg2 has credit limit 0), fanning out auto_wake_blocked to ch2 + t1.
    async with pg_database.session() as session:
        await repositories.upsert_channel_member(
            session,
            channel_id=ch2.channel_id,
            actor_kind="thread",
            actor_id=t1.thread_id,
            role="member",
        )
        await session.commit()

    blocked_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch2.channel_id), thread_events_key(t1.thread_id)],
        # ch2 live_event + ch2 execution_step + t1 auto_wake_blocked live_event
        expected_count=3,
    )
    async with pg_database.session() as session:
        cross_receipt = await gate.reply(
            session,
            endpoint_id=ep1,
            source_id=f"channel:{ch2.channel_id}",
            stream_id="turn_a",
            expected_fencing_token=token,
            content="cross-RG channel ping",
            auto_commit=True,
        )
        assert cross_receipt.details["channel_id"] == ch2.channel_id
        assert cross_receipt.details["woken_members"] == []
        assert len(cross_receipt.details["blocked_members"]) == 1
        assert cross_receipt.details["blocked_members"][0]["member"] == f"thread:{t2.thread_id}"
        assert cross_receipt.details["blocked_members"][0]["reason"] == "auto_wake_exhausted"

    blocked_frames = await blocked_listener
    assert (channel_stream_key(ch2.channel_id), "execution_step") in [
        (t, p["type"]) for t, p in blocked_frames
    ]
    async with pg_database.session() as verify:
        events = await repositories.list_thread_events(verify, t1.thread_id, after_seq=0)
        awb = next(e for e in events if e.event_type == "auto_wake_blocked")
        assert awb.payload_json["channel_id"] == ch2.channel_id
        assert awb.payload_json["blocked_members"][0]["member"] == f"thread:{t2.thread_id}"

    # 5. deliver_draft: staged draft promotion + direct content + max_drafts_per_turn limit.
    staged = gate.stage_draft("turn_a", "recovered draft body")
    async with pg_database.session() as session:
        d1 = await gate.deliver_draft(
            session,
            endpoint_id=ep1,
            source_id=f"channel:{ch1.channel_id}",
            stream_id="turn_a",
            expected_fencing_token=token,
            draft_id=staged.draft_id,
            auto_commit=True,
        )
        assert d1.committed_text == "recovered draft body"
        assert gate.get_staged_draft("turn_a", staged.draft_id) is None

        d2 = await gate.deliver_draft(
            session,
            endpoint_id=ep1,
            source_id=f"channel:{ch1.channel_id}",
            stream_id="turn_a",
            expected_fencing_token=token,
            content="direct bounded draft",
            auto_commit=False,
        )
        assert len(d2.post_commit_events) >= 1
        await session.commit()
    await gate.publish_receipt(d2)

    async with pg_database.session() as session:
        with pytest.raises(ConflictError) as exc_cap:
            await gate.deliver_draft(
                session,
                endpoint_id=ep1,
                source_id=f"channel:{ch1.channel_id}",
                stream_id="turn_a",
                expected_fencing_token=token,
                content="over cap",
                auto_commit=False,
            )
        assert exc_cap.value.code == "draft_limit_exceeded"

    # 6. commit_chat_message persists with stream_id=turn_a, user-only auto reply_to, sets FLUSHED.
    commit_listener = await _collect_pubsub_messages(
        redis_client,
        [channel_stream_key(ch1.channel_id)],
        expected_count=1,
    )
    async with pg_database.session() as session:
        commit_receipt = await gate.commit_chat_message(
            session,
            endpoint_id=ep1,
            source_id=f"channel:{ch1.channel_id}",
            stream_id="turn_a",
            expected_fencing_token=token,
            content="final answer",
            sink_context={
                "channel_id": ch1.channel_id,
                "trigger_from_kind": "user",
                "trigger_message_id": seed.message.message_id,
            },
            auto_commit=True,
        )
        assert commit_receipt.details["reply_to"] == seed.message.message_id
        assert gate.get_turn_state("turn_a") == TurnEgressState.FLUSHED
    commit_events = await commit_listener
    assert commit_events[0][1]["type"] == "live_event"
    assert commit_events[0][1]["event"]["stream_id"] == "turn_a"
    assert "turn_id" not in commit_events[0][1]
    assert "turn_id" not in commit_events[0][1]["event"]

    # Already-flushed turn rejects abort and further commits.
    with pytest.raises(ConflictError) as exc_abort:
        await gate.abort_turn(ep1, "turn_a")
    assert exc_abort.value.code == "invalid_state"
    async with pg_database.session() as session:
        with pytest.raises(ConflictError) as exc_dup:
            await gate.commit_chat_message(
                session,
                endpoint_id=ep1,
                source_id=f"channel:{ch1.channel_id}",
                stream_id="turn_a",
                expected_fencing_token=token,
                content="duplicate commit",
                auto_commit=False,
            )
        assert exc_dup.value.code == "invalid_state"


async def test_router_and_gate_stale_fencing_rejects_zero_persist_and_archived_default_responder(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify stale fencing rejects with 0 writes and archived default_responder routes cleanly."""
    stack = make_switchboard_stack(redis_client)
    router = stack.router
    gate = stack.egress_gate

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_fence_dr")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u_1", role="member")
            ],
        )
        t_sender = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        t_default = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[repositories.ChannelMembershipSpec(channel_id=ch.channel_id)],
        )
        await repositories.update_channel(
            session, ch.channel_id, default_responder=f"thread:{t_default.thread_id}"
        )
        stale_token = t_sender.fencing_token
        seed_msg = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                to=[f"thread:{t_sender.thread_id}"],
                content=MessageContent(text="seed"),
            ),
        )
        await session.commit()

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="w-fence", batch_size=5
        )
        assert any(t.thread_id == t_sender.thread_id for t in claimed)
        await session.commit()

    # 1. Stale token on MessageRouter.deliver raises FencingError and persists zero messages.
    async with pg_database.session() as session:
        with pytest.raises(FencingError):
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef("thread", t_sender.thread_id),
                    content=MessageContent(text="should not persist via router"),
                    expected_thread_fencing=(t_sender.thread_id, stale_token),
                ),
            )
        await session.rollback()

    # 2. Stale token on SwitchboardEgressGate.reply (ChannelSwitchboardSink) raises FencingError
    #    and persists zero ChannelMessages.
    async with pg_database.session() as session:
        with pytest.raises(FencingError):
            await gate.reply(
                session,
                endpoint_id=f"thread:{t_sender.thread_id}",
                source_id=f"channel:{ch.channel_id}",
                stream_id="turn_stale",
                expected_fencing_token=stale_token,
                content="should not persist via gate",
                auto_commit=False,
            )
        await session.rollback()

    async with pg_database.session() as verify:
        msgs = await repositories.list_channel_messages(verify, ch.channel_id)
        assert [m.message_id for m in msgs] == [seed_msg.message.message_id]

    # 3. Archiving default_responder preserves untargeted user deliveries with 0 wakes.
    async with pg_database.session() as session:
        await repositories.archive_thread(session, t_default.thread_id)
        res_after_arch = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "u_1"),
                content=MessageContent(text="anyone still around?"),
            ),
        )
        assert res_after_arch.created is True
        assert res_after_arch.message.body_text == "anyone still around?"
        assert res_after_arch.woken_members == ()
        await session.commit()


async def test_unacked_wake_hop_floor_cross_channel_reply_idempotency_zero_limit_and_gate_trigger(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify router and ChannelSwitchboardSink anti-loop & addressing invariants."""
    t0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
    stack = make_switchboard_stack(
        redis_client, max_wake_hops=10, auto_wake_idle_reset_seconds=60
    )
    router = stack.router
    gate = stack.egress_gate

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(
            session, namespace="ns_inv", auto_wake_credit_limit=10, now=t0
        )
        t_default = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id, now=t0
        )
        ch1 = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec("user", "alice", role="member", auto_wake=False),
                repositories.MemberSpec("bot", "worker_bot", role="member", auto_wake=True),
                repositories.MemberSpec(
                    "thread", t_default.thread_id, role="member", auto_wake=True
                ),
            ],
            now=t0,
        )
        ch2 = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec("user", "alice", role="member", auto_wake=False),
                repositories.MemberSpec(
                    "thread", t_default.thread_id, role="member", auto_wake=True
                ),
            ],
            now=t0,
        )
        await repositories.update_channel(
            session,
            ch1.channel_id,
            default_responder=f"thread:{t_default.thread_id}",
            now=t0,
        )

        # 1. Idempotent replay preserves top-level woken_members (P2-1).
        first = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=["bot:worker_bot"],
                content=MessageContent(text="idempotent wake"),
                idempotency_key="idem_woken_parity",
            ),
            now=t0,
        )
        assert first.created is True
        assert first.woken_members == ("bot:worker_bot",)

        replay = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=["bot:worker_bot"],
                content=MessageContent(text="idempotent wake"),
                idempotency_key="idem_woken_parity",
            ),
            now=t0,
        )
        assert replay.created is False
        assert replay.message.message_id == first.message.message_id
        assert replay.woken_members == ("bot:worker_bot",)

        # 2. Cross-channel reply_to fails closed with 400 invalid_reply_target (P1-5 #4).
        ch2_user_msg = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch2.channel_id,
                from_actor=ActorRef("user", "alice"),
                content=MessageContent(text="message on ch2"),
            ),
            now=t0,
        )
        with pytest.raises(BadRequestError) as err_xch:
            await router.deliver(
                session,
                DeliverInput(
                    channel_id=ch1.channel_id,
                    from_actor=ActorRef("user", "alice"),
                    reply_to=ch2_user_msg.message.message_id,
                    content=MessageContent(text="cross channel reply"),
                ),
                now=t0,
            )
        assert err_xch.value.code == "invalid_reply_target"

        # 3. Unacked-wake hop_count floor prevents hop reset & default_responder fallback (P1-5 #1).
        # bot:worker_bot was woken by `first` (seq=1, hop_count=0) and has last_consumed_seq=0.
        unacked_post = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("bot", "worker_bot"),
                content=MessageContent(text="posting without reply_to while wake is unacked"),
            ),
            now=t0 + timedelta(seconds=1),
        )
        assert unacked_post.message.hop_count == 1
        assert unacked_post.woken_members == ()  # hop_count=1 does NOT fall back to default!

        # Advancing bot:worker_bot's watermark past seq=1 restores hop_count=0 on proactive post.
        await repositories.advance_member_watermark(
            session,
            channel_id=ch1.channel_id,
            actor_kind="bot",
            actor_id="worker_bot",
            last_consumed_seq=first.message.seq,
        )
        proactive_post = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch1.channel_id,
                from_actor=ActorRef("bot", "worker_bot"),
                content=MessageContent(text="proactive alert after ack"),
            ),
            now=t0 + timedelta(seconds=2),
        )
        assert proactive_post.message.hop_count == 0
        assert proactive_post.woken_members == (f"thread:{t_default.thread_id}",)

        # 4. ChannelSwitchboardSink (via SwitchboardEgressGate) leaves reply_to=None for non-user
        #    OR cross-channel triggers.
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_gate_trig", batch_size=1, lease_ttl_seconds=30
        )
        token = claimed[0].fencing_token
        res_non_user_trig = await gate.commit_chat_message(
            session,
            endpoint_id=f"thread:{t_default.thread_id}",
            source_id=f"channel:{ch1.channel_id}",
            stream_id="turn_non_user_trig",
            expected_fencing_token=token,
            content="reply to bot trigger",
            sink_context={
                "channel_id": ch1.channel_id,
                "trigger_from_kind": proactive_post.message.from_kind,
                "trigger_message_id": proactive_post.message.message_id,
            },
            auto_commit=False,
        )
        assert res_non_user_trig.details["reply_to"] is None

        res_xch_user_trig = await gate.commit_chat_message(
            session,
            endpoint_id=f"thread:{t_default.thread_id}",
            source_id=f"channel:{ch1.channel_id}",
            stream_id="turn_xch_user_trig",
            expected_fencing_token=token,
            content="reply with cross-channel user trigger",
            sink_context={
                "channel_id": ch2.channel_id,
                "trigger_from_kind": ch2_user_msg.message.from_kind,
                "trigger_message_id": ch2_user_msg.message.message_id,
            },
            auto_commit=False,
        )
        assert res_xch_user_trig.details["reply_to"] is None

        # 5. Quiet-channel cooldown recharge honors auto_wake_credit_limit == 0 (P2-3).
        rg_zero = await repositories.create_resource_group(
            session, namespace="ns_zero", auto_wake_credit_limit=0, now=t0
        )
        ch_zero = await repositories.create_channel(
            session,
            resource_group_id=rg_zero.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec("workflow", "cron", role="member", auto_wake=False),
                repositories.MemberSpec("bot", "responder", role="member", auto_wake=True),
            ],
            now=t0,
        )
        await repositories.update_channel(
            session, ch_zero.channel_id, default_responder="bot:responder", now=t0
        )
        res_zero = await router.deliver(
            session,
            DeliverInput(
                channel_id=ch_zero.channel_id,
                from_actor=ActorRef("workflow", "cron"),
                content=MessageContent(text="root alert after quiet window on zero-limit RG"),
            ),
            now=t0 + timedelta(seconds=120),
        )
        assert res_zero.woken_members == ()
        assert len(res_zero.blocked_members) == 1
        assert res_zero.blocked_members[0].member == "bot:responder"
        assert res_zero.blocked_members[0].reason == "auto_wake_exhausted"
        assert res_zero.blocked_members[0].remaining_credits == 0
        await session.commit()
