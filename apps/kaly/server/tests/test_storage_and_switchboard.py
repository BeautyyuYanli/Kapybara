"""Contract tests for the 13-table Kaly v3 storage model & Thread-integrated Switchboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError, ForbiddenError, TombstonedError
from kaly.storage.models import target_metadata
from kaly.switchboard.models import SwitchboardEnqueueInput
from kaly.switchboard.service import SwitchboardService


def test_exactly_13_kaly_v3_tables_registered() -> None:
    table_names = sorted(target_metadata.tables.keys())
    assert len(table_names) == 13
    assert table_names == [
        "kaly_control_signals",
        "kaly_machines",
        "kaly_outbound_deliveries",
        "kaly_resource_groups",
        "kaly_snapshots",
        "kaly_switchboard_inbox",
        "kaly_switchboard_sources",
        "kaly_thread_checkpoints",
        "kaly_thread_events",
        "kaly_thread_machines",
        "kaly_threads",
        "kaly_tombstones",
        "kaly_tool_effects",
    ]


@pytest.mark.asyncio
async def test_resource_group_machine_mount_namespace_isolation_and_retire(
    sqlite_db: Database,
) -> None:
    async with sqlite_db.session() as session:
        rg_a = await repositories.create_resource_group(session, namespace="ns_a")
        rg_a2 = await repositories.create_resource_group(session, namespace="ns_a")
        rg_b = await repositories.create_resource_group(session, namespace="ns_b")

        m_managed = await repositories.create_machine(
            session,
            resource_group_id=rg_a.resource_group_id,
            backend_type="local",
            machine_ref='{"v":1,"ownership_mode":"managed"}',
            ownership_mode="managed",
        )
        m_attached = await repositories.create_machine(
            session,
            resource_group_id=rg_a.resource_group_id,
            backend_type="ssh",
            machine_ref='{"v":1,"ownership_mode":"attached"}',
            ownership_mode="attached",
        )
        t_a2 = await repositories.create_thread(session, resource_group_id=rg_a2.resource_group_id)
        t_b = await repositories.create_thread(session, resource_group_id=rg_b.resource_group_id)

        # Cross-RG within same namespace is allowed.
        mount = await repositories.mount_machine(
            session,
            thread_id=t_a2.thread_id,
            machine_id=m_managed.machine_id,
            alias="shared",
            is_default=True,
            permissions="ro",
        )
        assert mount.permissions == "ro"

        # Cross-namespace mount fails closed.
        with pytest.raises(ForbiddenError) as err:
            await repositories.mount_machine(
                session,
                thread_id=t_b.thread_id,
                machine_id=m_managed.machine_id,
                alias="illegal",
            )
        assert err.value.code == "cross_namespace_forbidden"

        # Retiring borrower rg_a2 unmounts borrowed machine without retiring owner's machine.
        await repositories.retire_resource_group(session, rg_a2.resource_group_id)
        owner_machine = await repositories.get_machine(session, m_managed.machine_id)
        assert owner_machine is not None
        assert owner_machine.status == "active"
        assert await repositories.list_thread_mounts(session, t_a2.thread_id) == []

        # Retiring owner rg_a transitions managed -> retired and attached -> detached.
        await repositories.retire_resource_group(session, rg_a.resource_group_id)
        await session.commit()

        m1 = await repositories.get_machine(session, m_managed.machine_id)
        m2 = await repositories.get_machine(session, m_attached.machine_id)
        assert m1 is not None and m1.status == "retired"
        assert m2 is not None and m2.status == "detached"


@pytest.mark.asyncio
async def test_switchboard_fifo_priority_steer_low_poll_withdraw_and_commit_reply(
    sqlite_db: Database,
    fake_redis: object,
) -> None:
    sb = SwitchboardService(redis=fake_redis)  # type: ignore[arg-type]

    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session, namespace="default")
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        await sb.bind_source(session, thread_id=th.thread_id, source_id="room:r1", writable=True)
        await sb.bind_source(
            session, thread_id=th.thread_id, source_id="webhook:ro", writable=False
        )
        await session.commit()

    # Enqueue low item -> does NOT immediately wake idle thread.
    async with sqlite_db.session() as session:
        low_res = await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="low 1",
                priority="low",
                external_message_id="ext_low_1",
            ),
            auto_commit=True,
        )
        assert low_res.created is True
        assert low_res.item.inbox_seq == 1
        t_check = await repositories.get_thread(session, th.thread_id)
        assert t_check is not None and t_check.has_pending_work is False

    # Poll wakes idle thread when pending low items exist.
    async with sqlite_db.session() as session:
        poll_res = await sb.poll(session, th.thread_id, auto_commit=True)
        assert poll_res.woken is True
        assert poll_res.pending_low_count == 1

    # Idempotent enqueue deduplicates on idempotency_key.
    async with sqlite_db.session() as session:
        r1 = await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="normal 2",
                priority="normal",
                idempotency_key="idem-1",
                external_message_id="ext_2",
            ),
            auto_commit=True,
        )
        r2 = await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="normal 2 dup",
                priority="normal",
                idempotency_key="idem-1",
            ),
            auto_commit=True,
        )
        assert r1.created is True
        assert r2.created is False
        assert r2.item.inbox_id == r1.item.inbox_id

    # Withdraw pending item by external_message_id.
    async with sqlite_db.session() as session:
        w = await sb.withdraw(session, thread_id=th.thread_id, external_message_id="ext_low_1")
        await session.commit()
        assert w.withdrawn_count == 1

    # Claim thread lease -> fencing token increments to 1.
    async with sqlite_db.session() as session:
        claimed = await repositories.claim_pending_threads(session, worker_id="wk_1")
        await session.commit()
        assert len(claimed) == 1
        token = claimed[0].fencing_token
        assert token == 1

    # While running, enqueue normal then high on same source -> steer grabs FIFO prefix!
    async with sqlite_db.session() as session:
        await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="norm before high",
                priority="normal",
            ),
            auto_commit=True,
        )
        await sb.enqueue(
            session,
            SwitchboardEnqueueInput(
                thread_id=th.thread_id,
                source_id="room:r1",
                body_text="urgent steer",
                priority="high",
            ),
            auto_commit=True,
        )

    async with sqlite_db.session() as session:
        steered = await sb.claim_mid_run_steer(
            session, thread_id=th.thread_id, expected_token=token
        )
        await session.commit()
        assert steered is not None
        assert [i.body_text for i in steered.items] == [
            "normal 2",
            "norm before high",
            "urgent steer",
        ]

    # commit_reply rejects read-only source fail-closed and writes event + outbox atomically.
    async with sqlite_db.session() as session:
        with pytest.raises(ForbiddenError):
            await sb.commit_reply(
                session,
                thread_id=th.thread_id,
                expected_token=token,
                turn_id="trn_1",
                source_id="webhook:ro",
                text="blocked",
                method="reply_tool",
            )
        reply = await sb.commit_reply(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            turn_id="trn_1",
            source_id="room:r1",
            text="hello room!",
            method="direct_text",
            enqueue_callback=True,
        )
        await session.commit()
        assert reply.event.event_type == "reply_committed"
        assert reply.delivery_id is not None

    # Stale fencing token raises FencingError.
    async with sqlite_db.session() as session:
        with pytest.raises(FencingError):
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token + 99,
                event_type="turn_ended",
            )


@pytest.mark.asyncio
async def test_tombstone_fence_and_stage3_purge(sqlite_db: Database) -> None:
    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_purge")
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        tomb, created, _ = await repositories.create_tombstone(
            session, scope_type="resource_group", scope_id=rg.resource_group_id, reason="gdpr"
        )
        await session.commit()
        assert created is True
        assert tomb.scope_id == rg.resource_group_id

        with pytest.raises(TombstonedError):
            await repositories.create_thread(session, resource_group_id=rg.resource_group_id)

        purged = await repositories.purge_tombstoned_scope(
            session, scope_type="resource_group", scope_id=rg.resource_group_id
        )
        await session.commit()
        assert purged == 1

    async with sqlite_db.session() as session:
        assert await repositories.get_resource_group(session, rg.resource_group_id) is None
        assert await repositories.get_thread(session, th.thread_id) is None


@pytest.mark.asyncio
async def test_lease_reaper_and_cold_checkpoint_pruner(sqlite_db: Database) -> None:
    past = datetime.now(UTC) - timedelta(hours=200)
    async with sqlite_db.session() as session:
        rg = await repositories.create_resource_group(session)
        th_crashed = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id
        )
        th_cold = await repositories.create_thread(
            session, resource_group_id=rg.resource_group_id, now=past
        )
        th_crashed.has_pending_work = True
        th_cold.has_pending_work = True
        await session.flush()
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_dead", batch_size=2, lease_ttl_seconds=5, now=past
        )
        by_id = {c.thread.thread_id: c.fencing_token for c in claimed}
        await repositories.save_checkpoint(
            session,
            thread_id=th_crashed.thread_id,
            expected_token=by_id[th_crashed.thread_id],
            snapshot_payload={"version": 1, "messages": []},
            now=past,
        )
        await repositories.save_checkpoint(
            session,
            thread_id=th_cold.thread_id,
            expected_token=by_id[th_cold.thread_id],
            snapshot_payload={"version": 1, "messages": []},
            now=past,
        )
        await repositories.release_thread_lease(
            session,
            thread_id=th_cold.thread_id,
            expected_token=by_id[th_cold.thread_id],
            target_status="idle",
            has_pending_work=False,
            now=past,
        )
        await session.commit()

    async with sqlite_db.session() as session:
        reaped, _ = await repositories.reap_expired_leases(session, requeue=True)
        pruned = await repositories.prune_cold_checkpoints(
            session, older_than=datetime.now(UTC) - timedelta(hours=168)
        )
        await session.commit()
        assert reaped == [th_crashed.thread_id]
        # Only the cold idle thread's checkpoint is pruned; interrupted thread keeps its checkpoint.
        assert pruned == 1
        refreshed = await repositories.get_thread(session, th_crashed.thread_id)
        assert refreshed is not None
        assert refreshed.status == "interrupted"
        assert refreshed.has_pending_work is True

    # Archiving rejects subsequent wake control signals.
    async with sqlite_db.session() as session:
        await repositories.archive_thread(session, th_crashed.thread_id)
        await session.commit()
        with pytest.raises(ConflictError):
            await repositories.record_control_signal(
                session, thread_id=th_crashed.thread_id, kind="compact", wake_if_idle=True
            )
