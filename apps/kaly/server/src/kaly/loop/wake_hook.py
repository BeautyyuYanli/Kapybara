"""``SwitchboardWakeHook`` implementation plugging ``Thread`` scheduling into ``Switchboard v1``.

Isolation invariant:
- Lives in ``kaly.loop`` and has ZERO imports of ``Channel``, ``ChannelMember``,
  ``ChannelMessage``, ``ChannelMemberService``, or ``MessageRouter``.
- Maintains canonical lock ordering: called by ``SwitchboardService`` AFTER
  ``SwitchboardEndpoint`` is locked ``FOR UPDATE``, then locks ``Thread``
  ``FOR UPDATE`` (``SwitchboardEndpoint -> Thread``).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from kaly.storage.models import ControlSignal, SwitchboardEndpoint, Thread
from kaly.storage.redis import WAKE_CHANNEL, PostCommitNotification, thread_control_key

_WAKE_CONTROL_KINDS: tuple[str, ...] = ("rebuild_context", "compact")


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _clamp_wake_requested_at(existing: datetime | None, target: datetime) -> datetime:
    target_utc = _ensure_utc(target)
    if existing is None:
        return target_utc
    return min(_ensure_utc(existing), target_utc)


class ThreadWakeHook:
    """Maps ``Switchboard v1`` schedule updates onto ``kaly_threads`` wake columns and nudges."""

    async def on_schedule_updated(
        self,
        session: AsyncSession,
        endpoint: SwitchboardEndpoint,
        *,
        has_immediate_work: bool,
        next_due_at: datetime | None,
        steer_running: bool,
        now: datetime,
    ) -> Sequence[PostCommitNotification]:
        """Update ``kaly_threads.(has_pending_work, next_wake_at, wake_requested_at)``."""
        if endpoint.consumer_kind != "thread":
            return ()

        thread_id = endpoint.consumer_id
        thread = await session.get(
            Thread,
            thread_id,
            with_for_update=True,
            populate_existing=True,
        )
        if thread is None or thread.status == "archived":
            return ()

        now_utc = _ensure_utc(now)
        notifications: list[PostCommitNotification] = []

        if has_immediate_work:
            thread.has_pending_work = True
            thread.next_wake_at = None
            thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, now_utc)
            thread.updated_at = now_utc
            if thread.status in ("idle", "interrupted"):
                notifications.append(
                    PostCommitNotification(
                        topic=WAKE_CHANNEL,
                        payload={
                            "type": "wake",
                            "thread_id": thread_id,
                            "endpoint_id": endpoint.endpoint_id,
                        },
                    )
                )
            elif steer_running and thread.status == "running":
                notifications.append(
                    PostCommitNotification(
                        topic=thread_control_key(thread_id),
                        payload={
                            "type": "steer",
                            "thread_id": thread_id,
                            "endpoint_id": endpoint.endpoint_id,
                        },
                    )
                )
            await session.flush()
            return notifications

        has_wake_signal = (
            await session.execute(
                select(col(ControlSignal.signal_id))
                .where(
                    col(ControlSignal.thread_id) == thread_id,
                    col(ControlSignal.status) == "pending",
                    col(ControlSignal.kind).in_(list(_WAKE_CONTROL_KINDS)),
                )
                .limit(1)
            )
        ).scalar_one_or_none() is not None

        # Never stamp a future next_wake_at onto an actively running Thread; lease
        # release recomputes final next_wake_at when the turn concludes, and crashed
        # leases must remain immediately claimable after reaper recovery.
        if thread.status == "running":
            if has_wake_signal:
                thread.has_pending_work = True
                thread.next_wake_at = None
                thread.wake_requested_at = _clamp_wake_requested_at(
                    thread.wake_requested_at, now_utc
                )
                thread.updated_at = now_utc
                await session.flush()
            elif next_due_at is not None:
                thread.has_pending_work = True
                thread.updated_at = now_utc
                await session.flush()
            return ()

        if has_wake_signal:
            thread.has_pending_work = True
            thread.next_wake_at = None
            thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, now_utc)
            thread.updated_at = now_utc
            await session.flush()
            return ()

        if next_due_at is not None:
            due_utc = _ensure_utc(next_due_at)
            thread.has_pending_work = True
            thread.next_wake_at = due_utc
            thread.wake_requested_at = _clamp_wake_requested_at(thread.wake_requested_at, due_utc)
            thread.updated_at = now_utc
            await session.flush()
            return ()

        thread.has_pending_work = False
        thread.next_wake_at = None
        thread.wake_requested_at = None
        thread.updated_at = now_utc
        await session.flush()
        return ()


__all__ = ["ThreadWakeHook"]
