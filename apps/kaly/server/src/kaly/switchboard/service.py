"""Thin facade wrapping Thread-integrated Switchboard operations + Redis publication."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from kaly.storage.models import SwitchboardSource
from kaly.storage.redis import RedisClient, publish_notifications_best_effort

from . import scheduler
from .models import (
    ReplyCommitMethod,
    SwitchboardClaimedBatch,
    SwitchboardClaimPhase,
    SwitchboardEnqueueInput,
    SwitchboardEnqueueResult,
    SwitchboardPollResult,
    SwitchboardReplyResult,
    SwitchboardWithdrawResult,
)


class SwitchboardService:
    """High-level coordinator over ``kaly.switchboard.scheduler`` and Redis nudges."""

    def __init__(self, *, redis: RedisClient | None = None) -> None:
        self._redis = redis

    async def list_sources(self, session: AsyncSession, thread_id: str) -> list[SwitchboardSource]:
        return await scheduler.list_sources(session, thread_id)

    async def bind_source(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        source_id: str,
        display_name: str | None = None,
        writable: bool = True,
        metadata: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> SwitchboardSource:
        return await scheduler.bind_source(
            session,
            thread_id=thread_id,
            source_id=source_id,
            display_name=display_name,
            writable=writable,
            metadata=metadata,
            now=now,
        )

    async def unbind_source(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        source_id: str,
    ) -> bool:
        return await scheduler.unbind_source(session, thread_id=thread_id, source_id=source_id)

    async def enqueue(
        self,
        session: AsyncSession,
        payload: SwitchboardEnqueueInput,
        *,
        auto_commit: bool = False,
        now: datetime | None = None,
    ) -> SwitchboardEnqueueResult:
        res = await scheduler.enqueue(session, payload, now=now)
        if auto_commit:
            await session.commit()
            await publish_notifications_best_effort(self._redis, res.notifications)
        return res

    async def poll(
        self,
        session: AsyncSession,
        thread_id: str,
        *,
        auto_commit: bool = False,
        now: datetime | None = None,
    ) -> SwitchboardPollResult:
        res = await scheduler.trigger_poll(session, thread_id, now=now)
        if auto_commit:
            await session.commit()
            await publish_notifications_best_effort(self._redis, res.notifications)
        return res

    async def withdraw(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        inbox_id: str | None = None,
        external_message_id: str | None = None,
        now: datetime | None = None,
    ) -> SwitchboardWithdrawResult:
        return await scheduler.withdraw(
            session,
            thread_id=thread_id,
            inbox_id=inbox_id,
            external_message_id=external_message_id,
            now=now,
        )

    async def claim_mid_run_steer(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        expected_token: int,
        now: datetime | None = None,
    ) -> SwitchboardClaimedBatch | None:
        return await scheduler.claim_mid_run_steer(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            now=now,
        )

    async def claim_next_run_batch(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        expected_token: int,
        allow_low: bool = True,
        phase: SwitchboardClaimPhase = "turn_start",
        now: datetime | None = None,
    ) -> SwitchboardClaimedBatch | None:
        return await scheduler.claim_next_run_batch(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            allow_low=allow_low,
            phase=phase,
            now=now,
        )

    async def commit_reply(
        self,
        session: AsyncSession,
        *,
        thread_id: str,
        expected_token: int,
        turn_id: str,
        source_id: str,
        text: str,
        method: ReplyCommitMethod,
        attachments: Sequence[Mapping[str, Any]] = (),
        enqueue_callback: bool = True,
        auto_commit: bool = False,
        now: datetime | None = None,
    ) -> SwitchboardReplyResult:
        res = await scheduler.commit_reply(
            session,
            thread_id=thread_id,
            expected_token=expected_token,
            turn_id=turn_id,
            source_id=source_id,
            text=text,
            method=method,
            attachments=attachments,
            enqueue_callback=enqueue_callback,
            now=now,
        )
        if auto_commit:
            await session.commit()
            await publish_notifications_best_effort(self._redis, res.notifications)
        return res


__all__ = ["SwitchboardService"]
