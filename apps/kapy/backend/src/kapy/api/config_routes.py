"""Configuration CRUD routes for Providers, Machine Profiles, Agents, and OpenSOL Backends."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from kaly_client import KalyHTTPClient

from kapy.storage import (
    KapyAgent,
    KapyMachineProfile,
    KapyProvider,
    KapyRepository,
    SecretManager,
)

from .auth import require_web_auth
from .deps import get_kaly_client, get_repository, get_secret_manager
from .schemas import (
    AgentCreateRequest,
    AgentResponse,
    AgentUpdateRequest,
    MachineProfileCreateRequest,
    MachineProfileResponse,
    MachineProfileUpdateRequest,
    ProviderCreateRequest,
    ProviderResponse,
    ProviderUpdateRequest,
)

router = APIRouter(
    prefix="/api",
    tags=["config"],
    dependencies=[Depends(require_web_auth)],
)


def _to_provider_response(provider: KapyProvider, secrets: SecretManager) -> ProviderResponse:
    masked, has_key = secrets.redact(provider.api_key_ref)
    return ProviderResponse(
        id=provider.id,
        name=provider.name,
        kind=provider.kind,
        base_url=provider.base_url,
        api_key_ref=masked,
        has_api_key=has_key,
        extra_headers_json=dict(provider.extra_headers_json),
        updated_at=provider.updated_at,
    )


def _to_profile_response(profile: KapyMachineProfile) -> MachineProfileResponse:
    return MachineProfileResponse(
        id=profile.id,
        name=profile.name,
        backend=profile.backend,
        ownership_mode=profile.ownership_mode,
        opensol_config_json=dict(profile.opensol_config_json),
        default_sandbox_spec_json=dict(profile.default_sandbox_spec_json),
        opensol_connection_config_json=(
            dict(profile.opensol_connection_config_json)
            if profile.opensol_connection_config_json is not None
            else None
        ),
        opensol_process_manager_config_json=(
            dict(profile.opensol_process_manager_config_json)
            if profile.opensol_process_manager_config_json is not None
            else None
        ),
        idle_stop_ttl_seconds=profile.idle_stop_ttl_seconds,
        max_keep_awake_seconds=profile.max_keep_awake_seconds,
        updated_at=profile.updated_at,
    )


def _to_agent_response(agent: KapyAgent) -> AgentResponse:
    return AgentResponse(
        id=agent.id,
        name=agent.name,
        provider_id=agent.provider_id,
        model=agent.model,
        machine_profile_id=agent.machine_profile_id,
        system_prompt=agent.system_prompt,
        tool_policies_json=dict(agent.tool_policies_json),
        mcp_servers_json=[dict(s) for s in agent.mcp_servers_json],
        active_snapshot_hash=agent.active_snapshot_hash,
        status=agent.status,
        updated_at=agent.updated_at,
    )


# ---------------------------------------------------------------------------
# OpenSOL Backend Discovery
# ---------------------------------------------------------------------------


@router.get("/backends")
async def list_backends(
    kaly: Annotated[KalyHTTPClient, Depends(get_kaly_client)],
) -> dict[str, Any]:
    return await kaly.list_backends()


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


@router.get("/providers", response_model=list[ProviderResponse])
async def list_providers(
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> list[ProviderResponse]:
    return [_to_provider_response(p, secrets) for p in await repo.list_providers()]


@router.post("/providers", response_model=ProviderResponse, status_code=status.HTTP_201_CREATED)
async def create_provider(
    body: ProviderCreateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> ProviderResponse:
    created = await repo.create_provider(
        name=body.name,
        kind=body.kind,
        base_url=body.base_url,
        api_key_ref=body.api_key_ref,
        extra_headers_json=body.extra_headers_json,
    )
    return _to_provider_response(created, secrets)


@router.patch("/providers/{provider_id}", response_model=ProviderResponse)
async def update_provider(
    provider_id: str,
    body: ProviderUpdateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> ProviderResponse:
    patch = body.model_dump(exclude_unset=True)
    updated = await repo.update_provider(provider_id, **patch)
    return _to_provider_response(updated, secrets)


@router.delete("/providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider(
    provider_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_provider(provider_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Machine Profiles
# ---------------------------------------------------------------------------


@router.get("/machine-profiles", response_model=list[MachineProfileResponse])
async def list_machine_profiles(
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> list[MachineProfileResponse]:
    return [_to_profile_response(p) for p in await repo.list_machine_profiles()]


@router.post(
    "/machine-profiles",
    response_model=MachineProfileResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_machine_profile(
    body: MachineProfileCreateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> MachineProfileResponse:
    created = await repo.create_machine_profile(
        name=body.name,
        backend=body.backend,
        ownership_mode=body.ownership_mode,
        opensol_config_json=body.opensol_config_json,
        default_sandbox_spec_json=body.default_sandbox_spec_json,
        opensol_connection_config_json=body.opensol_connection_config_json,
        opensol_process_manager_config_json=body.opensol_process_manager_config_json,
        idle_stop_ttl_seconds=body.idle_stop_ttl_seconds,
        max_keep_awake_seconds=body.max_keep_awake_seconds,
    )
    return _to_profile_response(created)


@router.patch("/machine-profiles/{profile_id}", response_model=MachineProfileResponse)
async def update_machine_profile(
    profile_id: str,
    body: MachineProfileUpdateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> MachineProfileResponse:
    patch = body.model_dump(exclude_unset=True)
    updated = await repo.update_machine_profile(profile_id, **patch)
    return _to_profile_response(updated)


@router.delete("/machine-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_machine_profile(
    profile_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_machine_profile(profile_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


@router.get("/agents", response_model=list[AgentResponse])
async def list_agents(
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> list[AgentResponse]:
    return [_to_agent_response(a) for a in await repo.list_agents()]


@router.post("/agents", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent(
    body: AgentCreateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> AgentResponse:
    created = await repo.create_agent(
        name=body.name,
        provider_id=body.provider_id,
        model=body.model,
        machine_profile_id=body.machine_profile_id,
        system_prompt=body.system_prompt,
        tool_policies_json=body.tool_policies_json,
        mcp_servers_json=body.mcp_servers_json,
        status=body.status,
    )
    return _to_agent_response(created)


@router.patch("/agents/{agent_id}", response_model=AgentResponse)
async def update_agent(
    agent_id: str,
    body: AgentUpdateRequest,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> AgentResponse:
    patch = body.model_dump(exclude_unset=True)
    updated = await repo.update_agent(agent_id, **patch)
    return _to_agent_response(updated)


@router.delete("/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    agent_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_agent(agent_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
