"""Internal SPI callback endpoints called by ``packages/kapy_integration``.

All routes under ``/internal/kaly/*`` are protected fail-closed by
``X-Kapy-Internal-Token``. Neither endpoint imports ``kaly.*`` or
``kapy_integration.*``, keeping Kapy and Kaly decoupled across an explicit
HTTP boundary.
"""

from __future__ import annotations

import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse

from kapy.config import ADMISSION_CREDENTIAL_TTL_SECONDS
from kapy.storage import KapyRepository, SecretManager, SecretResolutionError

from .auth import require_internal_auth
from .deps import get_repository, get_secret_manager
from .schemas import (
    ActorCallbackRequest,
    ActorCallbackResponse,
    WakeAdmissionRequest,
    WakeAdmissionResponse,
)

logger = logging.getLogger("kapy.api.internal")

router = APIRouter(
    prefix="/internal/kaly",
    tags=["internal-kaly"],
    dependencies=[Depends(require_internal_auth)],
)


def _admission_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "detail": message},
    )


@router.post(
    "/wake-admission",
    response_model=WakeAdmissionResponse,
)
async def wake_admission(
    body: WakeAdmissionRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> WakeAdmissionResponse | JSONResponse:
    """Resolve active agent config snapshot and ephemeral credentials for Kaly (LD-6/LD-9).

    Error codes:
    - ``404`` ``agent_not_found``: ``profile_id`` omitted or unknown in ``kapy_agents``
      (permanent denial -> Kaly ``admission_denied``).
    - ``403`` ``agent_archived``: agent ``status != "active"``
      (permanent denial -> Kaly ``admission_denied``).
    - ``404`` ``provider_not_found``: linked ``kapy_providers`` record missing
      (permanent denial).
    - ``503`` ``secret_resolution_failed``: ``env://``, ``file://``, or Fernet
      ``enc:v1:`` resolution failed (transient -> Kaly exponential backoff).

    Success (``200``) response shape enforces LD-6 separation:
    - ``runtime_config["provider"]`` carries only ``{id, name, kind, base_url}``
      and strictly omits ``api_key`` and ``extra_headers``.
    - ``ephemeral_credentials`` carries ``{provider_kind, api_key, base_url, extra_headers}``
      with TTL ``ADMISSION_CREDENTIAL_TTL_SECONDS`` for Worker-memory-only use.
    - Any legacy ``snapshot_ref`` key inside ``default_sandbox_spec_json`` is stripped
      out before forwarding ``default_sandbox_spec`` to OpenSOL ``SandboxSpec.from_dict()``.
    """
    if not body.profile_id:
        return _admission_error(
            status.HTTP_404_NOT_FOUND,
            "agent_not_found",
            "profile_id is required for Kapy wake admission",
        )

    bundle = await repo.get_agent_bundle(body.profile_id)
    if bundle is None:
        return _admission_error(
            status.HTTP_404_NOT_FOUND,
            "agent_not_found",
            f"Agent '{body.profile_id}' not found",
        )

    agent, provider, machine_profile = bundle
    if agent.status != "active":
        return _admission_error(
            status.HTTP_403_FORBIDDEN,
            "agent_archived",
            f"Agent '{agent.id}' is archived",
        )

    if provider is None:
        return _admission_error(
            status.HTTP_404_NOT_FOUND,
            "provider_not_found",
            f"Provider '{agent.provider_id}' referenced by agent '{agent.id}' not found",
        )

    try:
        resolved_api_key = secrets.resolve(provider.api_key_ref)
    except SecretResolutionError as exc:
        logger.warning(
            "wake_admission_secret_resolution_failed",
            extra={
                "agent_id": agent.id,
                "provider_id": provider.id,
                "thread_id": body.thread_id,
                "purpose": body.purpose,
                "error": str(exc),
            },
        )
        return _admission_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "secret_resolution_failed",
            str(exc),
        )

    clean_default_sandbox_spec: dict[str, Any] = {}
    raw_snapshot_ref: Any = None
    if machine_profile is not None:
        clean_default_sandbox_spec = dict(machine_profile.default_sandbox_spec_json)
        raw_snapshot_ref = clean_default_sandbox_spec.pop("snapshot_ref", None)

    runtime_config: dict[str, Any] = {
        "agent_id": agent.id,
        "agent_name": agent.name,
        "model": agent.model,
        "harness": agent.harness,
        "system_prompt": agent.system_prompt,
        "tool_policies": dict(agent.tool_policies_json),
        "mcp_servers": [dict(server) for server in agent.mcp_servers_json],
        "provider": {
            "id": provider.id,
            "name": provider.name,
            "kind": provider.kind,
            "base_url": provider.base_url,
        },
        "machine_profile": (
            {
                "id": machine_profile.id,
                "profile_id": machine_profile.id,
                "name": machine_profile.name,
                "backend": machine_profile.backend,
                "ownership_mode": machine_profile.ownership_mode,
                "opensol_config": dict(machine_profile.opensol_config_json),
                "default_sandbox_spec": clean_default_sandbox_spec,
                "opensol_connection_config": (
                    dict(machine_profile.opensol_connection_config_json)
                    if machine_profile.opensol_connection_config_json is not None
                    else None
                ),
                "opensol_process_manager_config": (
                    dict(machine_profile.opensol_process_manager_config_json)
                    if machine_profile.opensol_process_manager_config_json is not None
                    else None
                ),
                "daemon_dial": dict(machine_profile.daemon_dial_json),
                "idle_stop_ttl_seconds": machine_profile.idle_stop_ttl_seconds,
                "max_keep_awake_seconds": machine_profile.max_keep_awake_seconds,
            }
            if machine_profile is not None
            else None
        ),
    }

    ephemeral_credentials: dict[str, Any] = {
        "provider_kind": provider.kind,
        "api_key": resolved_api_key,
        "base_url": provider.base_url,
        "extra_headers": dict(provider.extra_headers_json),
    }

    snapshot_ref = raw_snapshot_ref if isinstance(raw_snapshot_ref, str) else None
    expires_at_epoch = time.time() + ADMISSION_CREDENTIAL_TTL_SECONDS

    logger.info(
        "wake_admission_granted",
        extra={
            "namespace": body.namespace,
            "resource_group_id": body.resource_group_id,
            "thread_id": body.thread_id,
            "agent_id": agent.id,
            "purpose": body.purpose,
            "config_hash": agent.active_snapshot_hash,
            "config_changed": (
                body.last_config_hash is not None
                and body.last_config_hash != agent.active_snapshot_hash
            ),
        },
    )

    return WakeAdmissionResponse(
        config_hash=agent.active_snapshot_hash,
        runtime_config=runtime_config,
        ephemeral_credentials=ephemeral_credentials,
        expires_at_epoch=expires_at_epoch,
        snapshot_ref=snapshot_ref,
    )


@router.post("/actor-callbacks", response_model=ActorCallbackResponse)
async def actor_callbacks(body: ActorCallbackRequest) -> ActorCallbackResponse:
    """Receive and log Kaly ExecutionActor callbacks idempotently without DB persistence."""
    logger.info(
        "kaly_actor_callback_received",
        extra={
            "event_type": body.event_type,
            "event_id": body.event_id,
            "idempotency_key": body.idempotency_key,
            "payload_keys": sorted(body.payload.keys()),
        },
    )
    return ActorCallbackResponse(
        status="accepted",
        event_type=body.event_type,
        idempotency_key=body.idempotency_key,
    )
