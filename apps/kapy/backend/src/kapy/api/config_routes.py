"""CRUD routes for Kapy's own configuration and thin sidebar bookmarks.

Exposes ``/api/providers``, ``/api/machine-profiles``, ``/api/agents``, and
``/api/bookmarks`` protected by optional ``KAPY_WEB_TOKEN``.

Key route contracts:
- All ``/api/providers`` responses redact ``api_key_ref`` via
  ``SecretManager.redact``; plaintext API keys are never returned.
- ``DELETE /api/providers/{provider_id}`` returns ``409`` when referenced by
  any agent.
- ``DELETE /api/machine-profiles/{profile_id}`` clears ``machine_profile_id``
  and recomputes ``active_snapshot_hash`` on referencing agents in one
  transaction.
- ``PATCH`` endpoints pass ``model_dump(exclude_unset=True)`` so omitted fields
  stay unchanged while explicit ``null`` on nullable fields clears them.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from kapy.storage import KapyProvider, KapyRepository, NotFoundError, SecretManager

from .auth import require_web_auth
from .deps import get_repository, get_secret_manager
from .schemas import (
    AgentCreate,
    AgentResponse,
    AgentStatus,
    AgentUpdate,
    BookmarkCreate,
    BookmarkResponse,
    BookmarkUpdate,
    DaemonDialConfigSchema,
    MachineProfileCreate,
    MachineProfileResponse,
    MachineProfileUpdate,
    ProviderCreate,
    ProviderResponse,
    ProviderUpdate,
)


def _dump_daemon_dial(dial: DaemonDialConfigSchema) -> dict[str, Any]:
    """Serialize ``DaemonDialConfigSchema`` preserving only explicitly set fields plus ``mode``."""
    dumped = dial.model_dump(exclude_unset=True, exclude_none=True)
    dumped["mode"] = dial.mode
    return dumped

router = APIRouter(
    prefix="/api",
    tags=["config"],
    dependencies=[Depends(require_web_auth)],
)


def _to_provider_response(provider: KapyProvider, secrets: SecretManager) -> ProviderResponse:
    masked_ref, has_api_key = secrets.redact(provider.api_key_ref)
    return ProviderResponse(
        id=provider.id,
        name=provider.name,
        kind=provider.kind,
        base_url=provider.base_url,
        api_key_ref=masked_ref,
        has_api_key=has_api_key,
        extra_headers_json=dict(provider.extra_headers_json),
        updated_at=provider.updated_at,
    )


# ------------------------------------------------------------------
# Providers
# ------------------------------------------------------------------


@router.get("/providers", response_model=list[ProviderResponse])
async def list_providers(
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> list[ProviderResponse]:
    providers = await repo.list_providers()
    return [_to_provider_response(provider, secrets) for provider in providers]


@router.post(
    "/providers",
    response_model=ProviderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_provider(
    body: ProviderCreate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> ProviderResponse:
    provider = await repo.create_provider(
        provider_id=body.id,
        name=body.name,
        kind=body.kind,
        base_url=body.base_url,
        api_key_ref=body.api_key_ref,
        extra_headers_json=body.extra_headers_json,
    )
    return _to_provider_response(provider, secrets)


@router.get("/providers/{provider_id}", response_model=ProviderResponse)
async def get_provider(
    provider_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> ProviderResponse:
    provider = await repo.get_provider(provider_id)
    if provider is None:
        raise NotFoundError(f"Provider '{provider_id}' not found")
    return _to_provider_response(provider, secrets)


@router.patch("/providers/{provider_id}", response_model=ProviderResponse)
async def update_provider(
    provider_id: str,
    body: ProviderUpdate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
    secrets: Annotated[SecretManager, Depends(get_secret_manager)],
) -> ProviderResponse:
    provider = await repo.update_provider(provider_id, **body.model_dump(exclude_unset=True))
    return _to_provider_response(provider, secrets)


@router.delete("/providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider(
    provider_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_provider(provider_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------
# Machine Profiles
# ------------------------------------------------------------------


@router.get("/machine-profiles", response_model=list[MachineProfileResponse])
async def list_machine_profiles(
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> list[MachineProfileResponse]:
    profiles = await repo.list_machine_profiles()
    return [MachineProfileResponse.model_validate(profile) for profile in profiles]


@router.post(
    "/machine-profiles",
    response_model=MachineProfileResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_machine_profile(
    body: MachineProfileCreate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> MachineProfileResponse:
    profile = await repo.create_machine_profile(
        profile_id=body.id,
        name=body.name,
        backend=body.backend,
        ownership_mode=body.ownership_mode,
        opensol_config_json=body.opensol_config_json,
        default_sandbox_spec_json=body.default_sandbox_spec_json,
        opensol_connection_config_json=body.opensol_connection_config_json,
        opensol_process_manager_config_json=body.opensol_process_manager_config_json,
        daemon_dial_json=_dump_daemon_dial(body.daemon_dial_json),
        idle_stop_ttl_seconds=body.idle_stop_ttl_seconds,
        max_keep_awake_seconds=body.max_keep_awake_seconds,
    )
    return MachineProfileResponse.model_validate(profile)


@router.get("/machine-profiles/{profile_id}", response_model=MachineProfileResponse)
async def get_machine_profile(
    profile_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> MachineProfileResponse:
    profile = await repo.get_machine_profile(profile_id)
    if profile is None:
        raise NotFoundError(f"Machine profile '{profile_id}' not found")
    return MachineProfileResponse.model_validate(profile)


@router.patch("/machine-profiles/{profile_id}", response_model=MachineProfileResponse)
async def update_machine_profile(
    profile_id: str,
    body: MachineProfileUpdate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> MachineProfileResponse:
    patch_data = body.model_dump(exclude_unset=True)
    if "daemon_dial_json" in patch_data and body.daemon_dial_json is not None:
        patch_data["daemon_dial_json"] = _dump_daemon_dial(body.daemon_dial_json)
    profile = await repo.update_machine_profile(profile_id, **patch_data)
    return MachineProfileResponse.model_validate(profile)


@router.delete("/machine-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_machine_profile(
    profile_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_machine_profile(profile_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------
# Agents
# ------------------------------------------------------------------


@router.get("/agents", response_model=list[AgentResponse])
async def list_agents(
    repo: Annotated[KapyRepository, Depends(get_repository)],
    agent_status: Annotated[AgentStatus | None, Query(alias="status")] = None,
) -> list[AgentResponse]:
    agents = await repo.list_agents(status=agent_status)
    return [AgentResponse.model_validate(agent) for agent in agents]


@router.post(
    "/agents",
    response_model=AgentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent(
    body: AgentCreate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> AgentResponse:
    agent = await repo.create_agent(
        agent_id=body.id,
        name=body.name,
        provider_id=body.provider_id,
        model=body.model,
        harness=body.harness,
        machine_profile_id=body.machine_profile_id,
        system_prompt=body.system_prompt,
        tool_policies_json=body.tool_policies_json,
        mcp_servers_json=body.mcp_servers_json,
        status=body.status,
    )
    return AgentResponse.model_validate(agent)


@router.get("/agents/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> AgentResponse:
    agent = await repo.get_agent(agent_id)
    if agent is None:
        raise NotFoundError(f"Agent '{agent_id}' not found")
    return AgentResponse.model_validate(agent)


@router.patch("/agents/{agent_id}", response_model=AgentResponse)
async def update_agent(
    agent_id: str,
    body: AgentUpdate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> AgentResponse:
    agent = await repo.update_agent(agent_id, **body.model_dump(exclude_unset=True))
    return AgentResponse.model_validate(agent)


@router.delete("/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    agent_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_agent(agent_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------
# Thin Channel Bookmarks
# ------------------------------------------------------------------


@router.get("/bookmarks", response_model=list[BookmarkResponse])
async def list_bookmarks(
    repo: Annotated[KapyRepository, Depends(get_repository)],
    resource_group_id: Annotated[str | None, Query()] = None,
) -> list[BookmarkResponse]:
    bookmarks = await repo.list_bookmarks(resource_group_id=resource_group_id)
    return [BookmarkResponse.model_validate(bookmark) for bookmark in bookmarks]


@router.post(
    "/bookmarks",
    response_model=BookmarkResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_bookmark(
    body: BookmarkCreate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> BookmarkResponse:
    bookmark = await repo.create_bookmark(
        channel_id=body.channel_id,
        resource_group_id=body.resource_group_id,
        title=body.title,
    )
    return BookmarkResponse.model_validate(bookmark)


@router.get("/bookmarks/{channel_id}", response_model=BookmarkResponse)
async def get_bookmark(
    channel_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> BookmarkResponse:
    bookmark = await repo.get_bookmark(channel_id)
    if bookmark is None:
        raise NotFoundError(f"Bookmark '{channel_id}' not found")
    return BookmarkResponse.model_validate(bookmark)


@router.patch("/bookmarks/{channel_id}", response_model=BookmarkResponse)
async def update_bookmark(
    channel_id: str,
    body: BookmarkUpdate,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> BookmarkResponse:
    bookmark = await repo.update_bookmark(channel_id, **body.model_dump(exclude_unset=True))
    return BookmarkResponse.model_validate(bookmark)


@router.delete("/bookmarks/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bookmark(
    channel_id: str,
    repo: Annotated[KapyRepository, Depends(get_repository)],
) -> Response:
    await repo.delete_bookmark(channel_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
