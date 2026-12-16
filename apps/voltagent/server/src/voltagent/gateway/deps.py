"""Dependency container, FastAPI dependency helpers, and post-commit fan-out helpers.

``GatewayDependencies`` bundles the stateless resources required by all HTTP
``/v3/*`` routes and ``WS /v3/stream``. It avoids reading environment variables
implicitly so multi-app tests and Wave 3 ``app.py`` wiring stay explicit and
isolated.

Shared post-commit helpers (``publish_cancel_nudges``,
``publish_subscription_control``, ``best_effort_retire_machines``) centralize
Redis control fan-out and Worker-GC-backed retirement dispatch so route modules
do not duplicate best-effort error handling.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from voltagent.egress.router import MessageRouter
from voltagent.spi.plumbing import VoltAgentMetrics
from voltagent.spi.protocols import ArtifactStore
from voltagent.storage.db import Database
from voltagent.storage.models import Machine
from voltagent.storage.redis import (
    RedisClient,
    channel_stream_key,
    thread_control_key,
    thread_events_key,
)

from .errors import GatewayHTTPError
from .machine_dispatch import (
    MachineCommandDispatcher,
    UnconfiguredMachineCommandDispatcher,
)

if TYPE_CHECKING:
    from .stream import GatewayStreamRegistry

logger = logging.getLogger(__name__)


def resource_group_control_key(resource_group_id: str) -> str:
    """Pub/Sub channel for ResourceGroup-wide ``retired`` / ``revoked`` control frames."""
    return f"voltagent:resource_group:{resource_group_id}:control"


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
    """Publish post-commit ``cancel`` control nudges to each Thread's control topic."""
    for tid in thread_ids:
        await safe_publish_json(
            redis,
            thread_control_key(tid),
            {"type": "cancel", "thread_id": tid, "mode": mode, "reason": reason},
        )


async def publish_subscription_control(
    redis: RedisClient,
    *,
    action: Literal["retired", "revoked"],
    reason: str,
    resource_group_ids: Sequence[str] = (),
    channel_ids: Sequence[str] = (),
    thread_ids: Sequence[str] = (),
) -> None:
    """Publish post-commit ``subscription_control`` frames for affected WS targets."""
    for rg_id in resource_group_ids:
        await safe_publish_json(
            redis,
            resource_group_control_key(rg_id),
            {
                "type": "subscription_control",
                "action": action,
                "resource_group_id": rg_id,
                "reason": reason,
            },
        )
    for ch_id in channel_ids:
        await safe_publish_json(
            redis,
            channel_stream_key(ch_id),
            {
                "type": "subscription_control",
                "action": action,
                "channel_id": ch_id,
                "reason": reason,
            },
        )
    for tid in thread_ids:
        await safe_publish_json(
            redis,
            thread_events_key(tid),
            {
                "type": "subscription_control",
                "action": action,
                "thread_id": tid,
                "reason": reason,
            },
        )


async def best_effort_retire_machines(
    dispatcher: MachineCommandDispatcher,
    machines: Sequence[Machine | tuple[str, str, str]],
) -> None:
    """Best-effort dispatch physical ``retire_machine`` after PG retirement commit.

    Failures (including ``503 machine_worker_unavailable`` or ``504`` timeouts)
    are logged and suppressed because Worker GC guarantees idempotent physical
    destruction for all ``status='retired'`` Machines.
    """
    for item in machines:
        if isinstance(item, Machine):
            machine_id, machine_ref, backend_type = (
                item.machine_id,
                item.machine_ref,
                item.backend_type,
            )
        else:
            machine_id, machine_ref, backend_type = item
        try:
            await dispatcher.retire_machine(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
        except GatewayHTTPError as exc:
            logger.info(
                "Best-effort retire_machine for '%s' deferred to Worker GC (HTTP %d: %s)",
                machine_id,
                exc.status_code,
                exc.code,
            )
        except Exception:
            logger.warning(
                "Best-effort retire_machine for '%s' failed; Worker GC will retry",
                machine_id,
                exc_info=True,
            )


class GatewayDependencies:
    """Runtime dependencies injected into ``create_gateway_router`` / ``register_gateway``.

    Initializes non-optional ``message_router``, ``machine_dispatcher``,
    ``metrics``, and ``stream_registry`` attributes with sensible defaults when
    omitted.
    """

    def __init__(
        self,
        database: Database,
        redis: RedisClient,
        *,
        message_router: MessageRouter | None = None,
        machine_dispatcher: MachineCommandDispatcher | None = None,
        artifact_store: ArtifactStore | None = None,
        metrics: VoltAgentMetrics | None = None,
        stream_registry: GatewayStreamRegistry | None = None,
        api_token: str | None = None,
        mode: str = "gateway",
        integration: str = "standalone",
        max_keep_awake_seconds: int = 3600,
        max_artifact_bytes: int = 100 * 1024 * 1024,
        ws_sub_queue_size: int = 256,
        ws_conn_queue_size: int = 1024,
        ws_replay_batch_size: int = 200,
    ) -> None:
        from .stream import GatewayStreamRegistry

        self.database: Database = database
        self.redis: RedisClient = redis
        self.message_router: MessageRouter = (
            message_router if message_router is not None else MessageRouter(redis)
        )
        self.machine_dispatcher: MachineCommandDispatcher = (
            machine_dispatcher
            if machine_dispatcher is not None
            else UnconfiguredMachineCommandDispatcher()
        )
        self.artifact_store: ArtifactStore | None = artifact_store
        self.metrics: VoltAgentMetrics = metrics if metrics is not None else VoltAgentMetrics()
        self.stream_registry: GatewayStreamRegistry = (
            stream_registry
            if stream_registry is not None
            else GatewayStreamRegistry(metrics=self.metrics)
        )
        self.api_token: str | None = api_token
        self.mode: str = mode
        self.integration: str = integration
        self.max_keep_awake_seconds: int = max_keep_awake_seconds
        self.max_artifact_bytes: int = max_artifact_bytes
        self.ws_sub_queue_size: int = ws_sub_queue_size
        self.ws_conn_queue_size: int = ws_conn_queue_size
        self.ws_replay_batch_size: int = ws_replay_batch_size


def get_gateway_deps(connection: HTTPConnection) -> GatewayDependencies:
    """Resolve ``GatewayDependencies`` from ``app.state`` or router-bound connection state.

    Accepts Starlette ``HTTPConnection`` so the same FastAPI dependency works
    uniformly for both HTTP ``Request`` and ``WebSocket`` endpoints.
    """
    deps = getattr(connection.app.state, "gateway_deps", None) or getattr(
        connection.state, "gateway_deps", None
    )
    if not isinstance(deps, GatewayDependencies):
        raise RuntimeError(
            "GatewayDependencies not configured; call register_gateway(app, deps) or "
            "include create_gateway_router(deps)"
        )
    return deps


async def get_db_session(
    deps: Annotated[GatewayDependencies, Depends(get_gateway_deps)],
) -> AsyncGenerator[AsyncSession]:
    """Yield a request-scoped SQLAlchemy ``AsyncSession`` with automatic rollback on error."""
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
    "publish_subscription_control",
    "resource_group_control_key",
    "safe_publish_json",
]
