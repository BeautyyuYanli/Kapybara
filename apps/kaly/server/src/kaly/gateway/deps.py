"""Dependency container, FastAPI dependency helpers, and post-commit fan-out helpers.

``GatewayDependencies`` bundles the stateless resources required by all HTTP
Control Plane (``/v3/*``), Member Plane (``/v3/member/*``), ``WS /v3/stream``,
and full-duplex ``WS /v3/member/stream`` routes. It avoids reading environment
variables implicitly so multi-app tests and ``app.py`` wiring stay explicit and
isolated.

Shared post-commit helpers (``publish_cancel_nudges``,
``publish_subscription_control``, ``publish_membership_changed``,
``best_effort_retire_machines``) centralize Redis control fan-out and
Worker-GC-backed retirement dispatch so route modules do not duplicate
best-effort error handling.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from kaly.egress.router import MessageRouter
from kaly.member.service import ChannelMemberService
from kaly.member.tokens import derive_member_signing_key
from kaly.spi.plumbing import KalyMetrics
from kaly.spi.protocols import ArtifactStore
from kaly.storage.db import Database
from kaly.storage.models import Machine
from kaly.storage.redis import (
    RedisClient,
    channel_stream_key,
    member_control_key,
    thread_control_key,
    thread_events_key,
)
from kaly.switchboard.service import SwitchboardService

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
    return f"kaly:resource_group:{resource_group_id}:control"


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


async def publish_membership_changed(
    redis: RedisClient,
    *,
    namespace: str,
    channel_id: str,
    action: Literal["joined", "left"],
    members: Sequence[tuple[str, str]],
) -> None:
    """Publish post-commit ``membership_changed`` frames to affected non-thread members."""
    for actor_kind, actor_id in members:
        if actor_kind == "thread":
            continue
        await safe_publish_json(
            redis,
            member_control_key(namespace, actor_kind, actor_id),
            {
                "type": "membership_changed",
                "action": action,
                "channel_id": channel_id,
            },
        )


async def publish_keep_awake_cancel(
    redis: RedisClient,
    machine_ids: Sequence[str],
    *,
    replace_before: datetime | None = None,
) -> None:
    """Best-effort broadcast ``keep_awake_cancel`` across Workers for ``machine_ids``."""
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
    dispatcher: MachineCommandDispatcher,
    machines: Sequence[Machine | tuple[str, str, str]],
) -> None:
    """Best-effort dispatch physical ``retire_machine`` or ``detach_machine`` after PG commit.

    - ``ownership_mode == "attached"`` -> calls ``detach_machine`` (NEVER destroys external host).
    - ``ownership_mode == "managed"`` (or tuple) -> calls ``retire_machine`` (GC retries).
    """
    for item in machines:
        if isinstance(item, Machine):
            machine_id, machine_ref, backend_type = (
                item.machine_id,
                item.machine_ref,
                item.backend_type,
            )
            ownership_mode = item.ownership_mode
        else:
            machine_id, machine_ref, backend_type = item
            ownership_mode = "managed"
        try:
            if ownership_mode == "attached":
                await dispatcher.detach_machine(
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    backend_type=backend_type,
                )
            else:
                await dispatcher.retire_machine(
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    backend_type=backend_type,
                    ownership_mode=ownership_mode,
                )
        except GatewayHTTPError as exc:
            logger.info(
                "Best-effort %s for '%s' deferred (HTTP %d: %s)",
                "detach_machine" if ownership_mode == "attached" else "retire_machine",
                machine_id,
                exc.status_code,
                exc.code,
            )
        except Exception:
            logger.warning(
                "Best-effort %s for '%s' failed",
                "detach_machine" if ownership_mode == "attached" else "retire_machine",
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
        switchboard: SwitchboardService | None = None,
        message_router: MessageRouter | None = None,
        member_service: ChannelMemberService | None = None,
        machine_dispatcher: MachineCommandDispatcher | None = None,
        artifact_store: ArtifactStore | None = None,
        metrics: KalyMetrics | None = None,
        stream_registry: GatewayStreamRegistry | None = None,
        api_token: str | None = None,
        member_signing_secret: str | None = None,
        member_token_max_ttl_seconds: int = 86400,
        member_callback_allowed_hosts: Sequence[str] | None = None,
        member_ws_writable_cache_ttl_seconds: float = 5.0,
        mode: str = "gateway",
        integration: str = "standalone",
        max_keep_awake_seconds: int = 3600,
        max_artifact_bytes: int = 100 * 1024 * 1024,
        ws_sub_queue_size: int = 256,
        ws_conn_queue_size: int = 1024,
        ws_replay_batch_size: int = 200,
        on_revocation: Callable[[Mapping[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        from kaly.channel_switchboard import build_switchboard_channel_stack

        from .stream import GatewayStreamRegistry

        self.database: Database = database
        self.redis: RedisClient = redis
        stack = build_switchboard_channel_stack(
            redis=redis,
            switchboard=switchboard,
            router=message_router,
            member_service=member_service,
            callback_allowed_hosts=member_callback_allowed_hosts,
        )
        self.switchboard: SwitchboardService = stack.switchboard
        self.message_router: MessageRouter = stack.router
        self.member_service: ChannelMemberService = stack.member_service
        self.machine_dispatcher: MachineCommandDispatcher = (
            machine_dispatcher
            if machine_dispatcher is not None
            else UnconfiguredMachineCommandDispatcher()
        )
        self.artifact_store: ArtifactStore | None = artifact_store
        self.metrics: KalyMetrics = metrics if metrics is not None else KalyMetrics()
        self.stream_registry: GatewayStreamRegistry = (
            stream_registry
            if stream_registry is not None
            else GatewayStreamRegistry(metrics=self.metrics)
        )
        self.api_token: str | None = api_token
        self.member_signing_key: bytes = derive_member_signing_key(
            member_signing_secret=member_signing_secret,
            api_token=api_token,
        )
        self.member_token_max_ttl_seconds: int = max(1, member_token_max_ttl_seconds)
        self.member_ws_writable_cache_ttl_seconds: float = max(
            0.0, member_ws_writable_cache_ttl_seconds
        )
        self.mode: str = mode
        self.integration: str = integration
        self.max_keep_awake_seconds: int = max_keep_awake_seconds
        self.max_artifact_bytes: int = max_artifact_bytes
        self.ws_sub_queue_size: int = ws_sub_queue_size
        self.ws_conn_queue_size: int = ws_conn_queue_size
        self.ws_replay_batch_size: int = ws_replay_batch_size
        self.on_revocation: Callable[[Mapping[str, Any]], Awaitable[None] | None] | None = (
            on_revocation
        )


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
    "publish_keep_awake_cancel",
    "publish_membership_changed",
    "publish_subscription_control",
    "resource_group_control_key",
    "safe_publish_json",
]
