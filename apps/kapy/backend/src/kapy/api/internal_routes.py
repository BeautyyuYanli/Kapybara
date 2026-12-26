"""Internal callback routes invoked by Kaly's built-in config-driven adapters (D9).

- ``POST /internal/kaly/wake-admission``: called by Kaly ``HttpAdmissionProvider``
  with ``X-Kaly-Admission-Token`` / ``Authorization: Bearer``.
- ``POST /internal/kaly/callbacks``: called by Kaly ``OutboundCallbackWorker``
  with ``X-Kaly-Event-Id``, ``X-Kaly-Timestamp``, and ``X-Kaly-Signature: v1=...``.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse

from kapy.config import ADMISSION_CREDENTIAL_TTL_SECONDS, KapySettings
from kapy.rooms import RoomService
from kapy.storage import KapyRepository, SecretManager, SecretResolutionError

from .auth import require_admission_auth, verify_callback_request
from .deps import get_repository, get_room_service, get_secret_manager, get_settings
from .schemas import WakeAdmissionRequest, WakeAdmissionResponse

logger = logging.getLogger("kapy.api.internal")

router = APIRouter(prefix="/internal/kaly", tags=["internal-kaly"])


def _admission_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "reason": message})


@router.post(
    "/wake-admission",
    response_model=WakeAdmissionResponse,
    dependencies=[Depends(require_admission_auth)],
)
async def wake_admission(
    body: WakeAdmissionRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> WakeAdmissionResponse | JSONResponse:
    """Resolve active agent config snapshot & ephemeral credentials for Kaly (LD-6/LD-9)."""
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
            f"Provider '{agent.provider_id}' not found",
        )

    try:
        resolved_api_key = secrets.resolve(provider.api_key_ref)
    except SecretResolutionError as exc:
        logger.warning("wake_admission secret resolution failed for agent %s: %s", agent.id, exc)
        return _admission_error(
            status.HTTP_503_SERVICE_UNAVAILABLE, "secret_resolution_failed", str(exc)
        )

    runtime_config: dict[str, Any] = {
        "agent_id": agent.id,
        "agent_name": agent.name,
        "model": agent.model,
        "system_prompt": agent.system_prompt,
        "tool_policies": dict(agent.tool_policies_json),
        "mcp_servers": [dict(s) for s in agent.mcp_servers_json],
        "provider": {
            "id": provider.id,
            "name": provider.name,
            "type": provider.kind,
            "kind": provider.kind,
            "base_url": provider.base_url,
            "model": agent.model,
        },
        "machine_profile": (
            {
                "id": machine_profile.id,
                "profile_id": machine_profile.id,
                "name": machine_profile.name,
                "backend": machine_profile.backend,
                "ownership_mode": machine_profile.ownership_mode,
                "opensol_config": dict(machine_profile.opensol_config_json),
                "default_sandbox_spec": dict(machine_profile.default_sandbox_spec_json),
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

    return WakeAdmissionResponse(
        config_hash=agent.active_snapshot_hash,
        runtime_config=runtime_config,
        ephemeral_credentials=ephemeral_credentials,
        expires_at_epoch=time.time() + ADMISSION_CREDENTIAL_TTL_SECONDS,
    )


@router.post("/callbacks")
async def receive_kaly_callback(
    request: Request,
    settings: Annotated[KapySettings, Depends(get_settings)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    x_kaly_event_id: Annotated[str | None, Header(alias="X-Kaly-Event-Id")] = None,
    x_kaly_timestamp: Annotated[str | None, Header(alias="X-Kaly-Timestamp")] = None,
    x_kaly_signature: Annotated[str | None, Header(alias="X-Kaly-Signature")] = None,
    x_kapy_internal_token: Annotated[
        str | None, Header(alias="X-Kapy-Internal-Token")
    ] = None,
) -> dict[str, Any]:
    """Verify HMAC-SHA256 webhook signature and ingest committed Kaly callbacks idempotently."""
    raw_body = await request.body()
    verify_callback_request(
        settings,
        raw_body=raw_body,
        timestamp=x_kaly_timestamp,
        signature=x_kaly_signature,
        internal_token_header=x_kapy_internal_token,
    )
    try:
        envelope = json.loads(raw_body)
    except json.JSONDecodeError:
        return {"accepted": False, "error": "invalid_json"}

    event_id = x_kaly_event_id or str(envelope.get("event_id") or "")
    event_type = str(envelope.get("event_type") or "")
    thread_id = str(envelope.get("thread_id") or "")
    payload = envelope.get("payload")
    payload_map = payload if isinstance(payload, dict) else {}

    return await room_service.handle_kaly_callback(
        event_id=event_id,
        event_type=event_type,
        thread_id=thread_id,
        payload=payload_map,
    )
