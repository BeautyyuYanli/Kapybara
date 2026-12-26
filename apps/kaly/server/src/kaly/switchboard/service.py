"""High-level ``SwitchboardService`` facade composing endpoint/source registry and scheduler."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from kaly.storage.models import (
    SwitchboardEndpoint,
    SwitchboardInboxItem,
    SwitchboardSinkKind,
    SwitchboardSource,
)
from kaly.storage.redis import (
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
)
from kaly.storage.repositories import UNSET, _UnsetType

from . import scheduler
from .models import (
    SwitchboardClaimedBatch,
    SwitchboardEnqueueInput,
    SwitchboardEnqueueResult,
    SwitchboardPollResult,
    SwitchboardScheduleState,
    SwitchboardWakeHook,
    SwitchboardWithdrawResult,
)


class SwitchboardService:
    """Stateless ``Switchboard v1`` service facade wired with an optional wake hook."""

    def __init__(
        self,
        *,
        redis: RedisClient | None = None,
        wake_hook: SwitchboardWakeHook | None = None,
    ) -> None:
        self._redis = redis
        self._wake_hook = wake_hook

    @property
    def redis(self) -> RedisClient | None:
        """Optional ``RedisClient`` used for post-commit Pub/Sub notifications."""
        return self._redis

    @property
    def wake_hook(self) -> SwitchboardWakeHook | None:
        """Consumer-side scheduling hook invoked on enqueue, withdraw, unbind, and poll."""
        return self._wake_hook

    async def publish_notifications(
        self,
        notifications: Sequence[PostCommitNotification],
    ) -> int:
        """Publish queued post-commit Redis notifications best-effort."""
        return await publish_notifications_best_effort(self._redis, notifications)

    async def get_endpoint(
        self, session: AsyncSession, endpoint_id: str
    ) -> SwitchboardEndpoint | None:
        """Fetch a ``SwitchboardEndpoint`` by ID, or ``None``."""
        return await scheduler.get_endpoint(session, endpoint_id)

    async def update_endpoint(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        low_max_defer_seconds: int | None | _UnsetType = UNSET,
        now: datetime | None = None,
    ) -> SwitchboardEndpoint:
        """Update ``low_max_defer_seconds`` on an active endpoint."""
        return await scheduler.update_endpoint(
            session,
            endpoint_id,
            low_max_defer_seconds=low_max_defer_seconds,
            now=now,
        )

    async def list_sources(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        writable_only: bool = False,
    ) -> list[SwitchboardSource]:
        """List bound ``SwitchboardSource`` lines on ``endpoint_id``."""
        return await scheduler.list_sources(
            session, endpoint_id, writable_only=writable_only
        )

    async def bind_source(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        display_name: str | None = None,
        writable: bool = True,
        coalesce_low: bool = True,
        sink_kind: SwitchboardSinkKind = "direct",
        sink_config: Mapping[str, Any] | None = None,
        allow_channel_prefix: bool = False,
        now: datetime | None = None,
    ) -> SwitchboardSource:
        """Idempotently bind or update a ``source_id`` line on ``endpoint_id``."""
        return await scheduler.bind_source(
            session,
            endpoint_id=endpoint_id,
            source_id=source_id,
            display_name=display_name,
            writable=writable,
            coalesce_low=coalesce_low,
            sink_kind=sink_kind,
            sink_config=sink_config,
            allow_channel_prefix=allow_channel_prefix,
            now=now,
        )

    async def unbind_source(
        self,
        session: AsyncSession,
        *,
        endpoint_id: str,
        source_id: str,
        drop_reason: str = "source_unbound",
        now: datetime | None = None,
    ) -> tuple[bool, tuple[PostCommitNotification, ...]]:
        """Unbind ``source_id`` from ``endpoint_id`` and drop its pending inbox items."""
        return await scheduler.unbind_source(
            session,
            endpoint_id=endpoint_id,
            source_id=source_id,
            drop_reason=drop_reason,
            wake_hook=self._wake_hook,
            now=now,
        )

    async def compute_schedule(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        now: datetime | None = None,
    ) -> SwitchboardScheduleState:
        """Inspect pending ``Priority × Timeline`` work on ``endpoint_id``."""
        return await scheduler.compute_schedule_state(session, endpoint_id, now=now)

    async def enqueue(
        self,
        session: AsyncSession,
        payload: SwitchboardEnqueueInput,
        *,
        invoke_wake_hook: bool = True,
        now: datetime | None = None,
    ) -> SwitchboardEnqueueResult:
        """Enqueue one item into ``kaly_switchboard_inbox`` (flush-only)."""
        return await scheduler.enqueue(
            session,
            payload,
            wake_hook=self._wake_hook,
            invoke_wake_hook=invoke_wake_hook,
            now=now,
        )

    async def withdraw(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        inbox_id: str | None = None,
        external_message_id: str | None = None,
        now: datetime | None = None,
    ) -> SwitchboardWithdrawResult:
        """Withdraw pending items matching ``inbox_id`` and/or ``external_message_id``."""
        return await scheduler.withdraw(
            session,
            endpoint_id,
            inbox_id=inbox_id,
            external_message_id=external_message_id,
            wake_hook=self._wake_hook,
            now=now,
        )

    async def trigger_poll(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        now: datetime | None = None,
    ) -> SwitchboardPollResult:
        """Wake an endpoint to drain pending ``Tier B`` (``low``) items."""
        return await scheduler.trigger_poll(
            session,
            endpoint_id,
            wake_hook=self._wake_hook,
            now=now,
        )

    async def claim_mid_run_steer(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        now: datetime | None = None,
    ) -> list[SwitchboardClaimedBatch]:
        """Claim pending ``high`` items mid-run with Law 2 causal prefix promotion."""
        return await scheduler.claim_mid_run_steer(session, endpoint_id, now=now)

    async def claim_next_run_batch(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        allow_undue_low: bool = True,
        now: datetime | None = None,
    ) -> SwitchboardClaimedBatch | None:
        """Claim the next single-source ``Tier A`` or ``Tier B`` run batch."""
        return await scheduler.claim_next_run_batch(
            session,
            endpoint_id,
            allow_undue_low=allow_undue_low,
            now=now,
        )

    async def drop_pending_items(
        self,
        session: AsyncSession,
        endpoint_id: str,
        *,
        drop_reason: str,
        source_id: str | None = None,
    ) -> list[SwitchboardInboxItem]:
        """Mark pending inbox items as ``dropped`` with ``drop_reason``."""
        return await scheduler.drop_pending_items(
            session,
            endpoint_id,
            drop_reason=drop_reason,
            source_id=source_id,
        )


__all__ = ["SwitchboardService"]
