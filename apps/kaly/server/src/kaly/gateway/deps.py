"""Dependency container, FastAPI dependencies, and post-commit Redis fan-out helpers."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from kaly.machine.service import MachineService
from kaly.spi.plumbing import KalyMetrics
from kaly.spi.protocols import ArtifactStore
from kaly.storage.db import Database
from kaly.storage.models import Machine
from kaly.storage.redis import (
    RedisClient,
    resource_group_control_key,
    thread_control_key,
    thread_events_key,
)
from kaly.switchboard.service import SwitchboardService

if TYPE_CHECKING:
    from .stream import SseStreamRegistry

logger = logging.getLogger(__name__)


async def safe_publish_json(
    redis: RedisClient,
    topic: str,
    payload: Mapping[str, Any],
) -> None:
    """Best-effort publish to Redis after PostgreSQL commit, logging on failure."""
    try:
        await redis.publish_json(topic, payload)
    except Exception:
        logger.warning("Failed to publish Redis message to topic %s", topic, exc_info=True)


async def publish_cancel_nudges(
    redis: RedisClient,
    thread_ids: Sequence[str],
    *,
    mode: Literal["cooperative", "force"] = "force",
    reason: str,
) -> None:
    """Publish post-commit ``cancel`` nudges to each affected Thread's control channel."""
    for tid in thread_ids:
        await safe_publish_json(
            redis,
            thread_control_key(tid),
            {"type": "cancel", "thread_id": tid, "mode": mode, "reason": reason},
        )


async def publish_stream_control(
    redis: RedisClient,
    *,
    action: Literal["retired", "revoked"],
    reason: str,
    resource_group_ids: Sequence[str] = (),
    thread_ids: Sequence[str] = (),
) -> None:
    """Publish post-commit ``retired`` / ``revoked`` termination notices to active SSE streams."""
    for rg_id in resource_group_ids:
        await safe_publish_json(
            redis,
            resource_group_control_key(rg_id),
            {
                "type": "stream_control",
                "action": action,
                "resource_group_id": rg_id,
                "reason": reason,
            },
        )
    for tid in thread_ids:
        await safe_publish_json(
            redis,
            thread_events_key(tid),
            {
                "type": "stream_control",
                "action": action,
                "thread_id": tid,
                "reason": reason,
            },
        )


async def publish_keep_awake_cancel(
    redis: RedisClient,
    machine_ids: Sequence[str],
    *,
    replace_before: datetime | None = None,
) -> None:
    """Best-effort broadcast ``keep_awake_cancel`` across processes for ``machine_ids``."""
    ids = [mid for mid in dict.fromkeys(machine_ids) if mid]
    if not ids:
        return
    payload: dict[str, Any] = {
        "type": "keep_awake_cancel",
        "machine_id": ids[0],
        "machine_ids": ids,
    }
    if replace_before is not None:
        payload["replace_before"] = replace_before.isoformat()
    try:
        await redis.publish_machine_revocation(payload)
    except Exception:
        logger.warning(
            "Failed to publish keep_awake_cancel for %d machine(s)", len(ids), exc_info=True
        )


async def best_effort_retire_machines(
    machine_service: MachineService | None,
    machines: Sequence[Machine],
) -> None:
    """Best-effort direct physical retire/detach after PG commit (GC handles managed retries)."""
    if machine_service is None:
        return
    for machine in machines:
        try:
            await machine_service.retire_machine(machine)
        except Exception:
            logger.info(
                "Best-effort %s for machine '%s' deferred",
                "detach" if machine.ownership_mode == "attached" else "destroy",
                machine.machine_id,
                exc_info=True,
            )


class GatewayDependencies:
    """Stateless runtime dependencies for ``create_gateway_router`` / ``register_gateway``."""

    def __init__(
        self,
        database: Database,
        redis: RedisClient,
        *,
        switchboard: SwitchboardService | None = None,
        machine_service: MachineService | None = None,
        artifact_store: ArtifactStore | None = None,
        metrics: KalyMetrics | None = None,
        sse_registry: SseStreamRegistry | None = None,
        api_token: str | None = None,
        mode: str = "gateway",
        integration: str = "builtin",
        max_keep_awake_seconds: int = 3600,
        max_artifact_bytes: int = 100 * 1024 * 1024,
        sse_keepalive_seconds: float = 15.0,
        sse_queue_size: int = 256,
        sse_replay_batch_size: int = 200,
        enqueue_callbacks: bool = True,
        on_revocation: Callable[[Mapping[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        from .stream import SseStreamRegistry

        self.database: Database = database
        self.redis: RedisClient = redis
        self.switchboard: SwitchboardService = (
            switchboard if switchboard is not None else SwitchboardService(redis=redis)
        )
        self.machine_service: MachineService | None = machine_service
        self.artifact_store: ArtifactStore | None = artifact_store
        self.metrics: KalyMetrics = metrics if metrics is not None else KalyMetrics()
        self.sse_registry: SseStreamRegistry = (
            sse_registry if sse_registry is not None else SseStreamRegistry(metrics=self.metrics)
        )
        self.api_token: str | None = api_token
        self.mode: str = mode
        self.integration: str = integration
        self.max_keep_awake_seconds: int = max_keep_awake_seconds
        self.max_artifact_bytes: int = max_artifact_bytes
        self.sse_keepalive_seconds: float = max(1.0, sse_keepalive_seconds)
        self.sse_queue_size: int = max(16, sse_queue_size)
        self.sse_replay_batch_size: int = max(1, sse_replay_batch_size)
        self.enqueue_callbacks: bool = enqueue_callbacks
        self.on_revocation = on_revocation


def get_gateway_deps(connection: HTTPConnection) -> GatewayDependencies:
    """Resolve ``GatewayDependencies`` from ``app.state`` or router-bound connection state."""
    deps = getattr(connection.app.state, "gateway_deps", None) or getattr(
        connection.state, "gateway_deps", None
    )
    if not isinstance(deps, GatewayDependencies):
        raise RuntimeError(
            "GatewayDependencies not configured; call register_gateway(app, deps)"
        )
    return deps


async def get_db_session(
    deps: Annotated[GatewayDependencies, Depends(get_gateway_deps)],
) -> AsyncGenerator[AsyncSession]:
    """Yield a request-scoped SQLAlchemy ``AsyncSession``."""
    async with deps.database.session() as session:
        yield session


GatewayDepsDep = Annotated[GatewayDependencies, Depends(get_gateway_deps)]
DbSessionDep = Annotated[AsyncSession, Depends(get_db_session)]


__all__ = [
    "DbSessionDep",
    "GatewayDependencies",
    "GatewayDepsDep",
    "best_effort_retire_machines",
    "get_db_session",
    "get_gateway_deps",
    "publish_cancel_nudges",
    "publish_keep_awake_cancel",
    "publish_stream_control",
    "resource_group_control_key",
    "safe_publish_json",
]
