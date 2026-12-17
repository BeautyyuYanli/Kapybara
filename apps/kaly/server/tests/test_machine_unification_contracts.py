"""Contract & PostgreSQL integration tests for Machine + OpenSOL unification.

Verifies:
- Frozen per-session LLM ``tools`` schema and ``CAPABILITY_TOOL_FAMILIES`` wiring
- ``<machine_state_update>`` Prompt delta injection driven by ``last_machine_state_digest``
  (zero injection when unchanged; ``Removed since last turn:`` on detach/retire/same-alias rebind;
  ``(unmounted)`` label for active unmounted machines)
- Real PG-backed fail-closed ``capabilities ∩ mount.permissions ∩ tool_policies`` enforcement
  in ``KalyRuntimeToolExecutor`` & ``RuntimeMcpApp`` (including ``deny`` / ``require_approval``
  gates and ``CallToolResult(isError=True)`` passthrough)
- Happy-path ``KalyRuntimeToolExecutor`` flows for ``create_machine`` (``machine``/``snapshot``),
  ``machine_fork`` (child alias, ``keep_awake_seconds``, ``409 machine_busy``, DB rollback),
  and Layer-3 ``machine_process_*``/``machine_terminal_*`` against compiled ``opensol`` (``tmux``)
- Real ``LocalFsArtifactStore`` + ``LocalMachineCommandDispatcher`` snapshot deletion idempotency
- Cross-ResourceGroup authorization fail-closed across ``machine_fork``, ``machine_snapshot``,
  ``attach_machine``, ``create_machine`` (``source.kind="machine"`` & ``"snapshot"``), and
  ``machine_keep_awake`` (cross-RG & ``ro`` mount)
- End-to-end error propagation from real ``KalyRuntimeToolExecutor`` through ``RuntimeMcpApp``
  (``isError=True``) and ``execute_approved_action`` (``succeeded=False``, failed ``ToolEffect``)
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from kaly.egress.gate import EgressGate
from kaly.egress.router import MessageRouter
from kaly.gateway.deps import GatewayDependencies
from kaly.gateway.errors import GatewayHTTPError
from kaly.gateway.router import register_gateway
from kaly.loop.checkpoint import (
    build_machine_state_entries,
    compute_machine_state_digest,
    format_machine_state_update,
)
from kaly.loop.pending_actions import PendingActionGate, execute_approved_action
from kaly.loop.tools import (
    CAPABILITY_TOOL_FAMILIES,
    PROCESS_RUNTIME_TOOLS,
    KalyRuntimeToolExecutor,
    build_effective_tool_policies,
    get_active_tool_definitions,
)
from kaly.machine.backend import (
    DaemonDialConfig,
    FilesCapabilitiesProjection,
    MachineBackendProfile,
    MachineCapabilities,
    MachineCreateSpec,
    MachineHandle,
)
from kaly.machine.keepalive import KeepAwakeManager
from kaly.machine.opensol_runtime import OpenSolMachineRuntime
from kaly.machine.registry import MachineBackendRegistry
from kaly.machine.snapshots import PortableSnapshotBackend
from kaly.spi.protocols import AdmissionResult
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, ForbiddenError, NotFoundError
from kaly.storage.models import Machine, ThreadMachine
from kaly.storage.redis import RedisClient
from kaly.transport.context import TUNNEL_SCOPE_KEY, TunnelContext
from kaly.transport.runtime_mcp import RuntimeMcpApp
from kaly.worker.machine_rpc import LocalMachineCommandDispatcher


def _fake_machine(
    *,
    machine_id: str,
    backend_type: str,
    ownership_mode: str = "managed",
    status: str = "active",
    caps: MachineCapabilities | None = None,
) -> Machine:
    handle = MachineHandle(
        machine_id=machine_id,
        backend_type=backend_type,
        namespace="ns1",
        resource_group_id="rg1",
        ownership_mode=ownership_mode,  # type: ignore[arg-type]
        capabilities=caps,
    )
    now = datetime.now(UTC)
    return Machine(
        machine_id=machine_id,
        resource_group_id="rg1",
        namespace="ns1",
        backend_type=backend_type,
        ownership_mode=ownership_mode,  # type: ignore[arg-type]
        machine_ref=handle.to_machine_ref(),
        status=status,  # type: ignore[arg-type]
        last_used_at=now,
        created_at=now,
        updated_at=now,
    )


def _fake_mount(
    *,
    machine_id: str,
    alias: str,
    is_default: bool = False,
    permissions: str = "rw",
) -> ThreadMachine:
    return ThreadMachine(
        thread_id="th_1",
        machine_id=machine_id,
        alias=alias,
        is_default=is_default,
        is_execution_host=False,
        permissions=permissions,  # type: ignore[arg-type]
        mounted_at=datetime.now(UTC),
    )


def test_capability_family_catalog_gates_process_tools_and_preserves_schema_stability() -> None:
    """Process tools are gated by enabled_capability_families and schemas stay deterministic."""
    pol_default = build_effective_tool_policies({})
    defs_default = get_active_tool_definitions(pol_default)
    default_names = {d["name"] for d in defs_default}
    for proc_tool in PROCESS_RUNTIME_TOOLS:
        assert proc_tool not in default_names

    pol_proc = build_effective_tool_policies({"enabled_capability_families": ["processes"]})
    defs_proc = get_active_tool_definitions(pol_proc)
    proc_names = {d["name"] for d in defs_proc}
    for proc_tool in PROCESS_RUNTIME_TOOLS:
        assert proc_tool in proc_names

    # Explicit tool_policies override flips a default-allowed tool to "deny" and removes it.
    assert "machine_exec" in default_names
    pol_denied_exec = build_effective_tool_policies(
        {"tool_policies": {"machine_exec": "deny", "machine_fork": "allow"}}
    )
    denied_names = {d["name"] for d in get_active_tool_definitions(pol_denied_exec)}
    assert "machine_exec" not in denied_names
    assert "machine_fork" in denied_names
    assert "machine_keep_awake" in CAPABILITY_TOOL_FAMILIES["liveness"]


def test_admission_result_repr_redacts_machine_profile_tokens() -> None:
    """repr(AdmissionResult) must never leak tokens embedded in runtime_config/machine_profile."""
    secret_tok = "tok_ultra_secret_machine_999"
    api_key = "sk_live_secret_credential_888"
    res = AdmissionResult(
        config_hash="cfg_redacted",
        runtime_config={
            "model": "gpt-5",
            "machine_profile": {
                "backend": "e2b",
                "opensol_config": {"api_key": secret_tok},
                "daemon_dial": {"mode": "opensol_expose", "control_token": secret_tok},
            },
        },
        ephemeral_credentials={"api_key": api_key},
    )
    rendered = repr(res)
    assert secret_tok not in rendered
    assert api_key not in rendered
    assert "cfg_redacted" in rendered


def test_machine_state_digest_and_xml_delta_rendering() -> None:
    """Digest is deterministic and renders <machine_state_update> + removed/rebound section."""
    e2b_caps = MachineCapabilities(
        ownership_mode="managed",
        sleep_behavior="hibernate_on_idle",
        supports_keep_awake=True,
        max_keep_awake_seconds=3600,
        fork_fidelity="memory_and_fs",
        snapshot_fidelity="filesystem_only",
        files=FilesCapabilitiesProjection(
            enabled=True, mode="rw", supports_list=False, via="opensol_transfer"
        ),
        processes={"enabled": False},
    )
    ssh_caps = MachineCapabilities(
        ownership_mode="attached",
        sleep_behavior="never",
        supports_keep_awake=False,
        fork_fidelity="none",
        snapshot_fidelity="none",
        files=FilesCapabilitiesProjection(
            enabled=True, mode="rw", supports_list=False, via="opensol_transfer"
        ),
        processes={"enabled": True},
    )

    m1 = _fake_machine(machine_id="mc_1", backend_type="e2b", caps=e2b_caps)
    m2 = _fake_machine(
        machine_id="mc_2", backend_type="ssh", ownership_mode="attached", caps=ssh_caps
    )
    m3 = _fake_machine(
        machine_id="mc_3", backend_type="ssh", ownership_mode="attached", caps=ssh_caps
    )
    mounts_turn1 = [
        _fake_mount(machine_id="mc_1", alias="workspace", is_default=True, permissions="rw"),
        _fake_mount(machine_id="mc_2", alias="gpu-box", permissions="ro"),
    ]
    entries_t1 = build_machine_state_entries(mounts_turn1, {"mc_1": m1, "mc_2": m2})
    digest_t1 = compute_machine_state_digest(entries_t1)
    assert digest_t1.startswith("sha256:")

    # Order-independent digest guarantees zero delta injection when mounts are unchanged.
    entries_t1_reordered = build_machine_state_entries(
        list(reversed(mounts_turn1)), {"mc_1": m1, "mc_2": m2}
    )
    assert compute_machine_state_digest(entries_t1_reordered) == digest_t1

    xml_t1 = format_machine_state_update([], entries_t1, reason="initial_mounts")
    assert '<machine_state_update reason="initial_mounts">' in xml_t1
    assert 'alias="workspace" (default, rw, managed)' in xml_t1
    assert "sleep=hibernate_on_idle" in xml_t1
    assert "fork=memory_and_fs" in xml_t1
    assert "files=rw,no_list" in xml_t1
    assert 'alias="gpu-box" (ro, attached)' in xml_t1
    assert "keep_awake=unsupported" in xml_t1
    assert "files=ro,no_list" in xml_t1
    assert "processes=enabled" in xml_t1

    # Same-alias rebind (gpu-box: mc_2 -> mc_3) MUST report mc_2 under Removed since last turn!
    entries_rebound = build_machine_state_entries(
        [
            mounts_turn1[0],
            _fake_mount(machine_id="mc_3", alias="gpu-box", permissions="ro"),
        ],
        {"mc_1": m1, "mc_3": m3},
    )
    assert compute_machine_state_digest(entries_rebound) != digest_t1
    xml_rebound = format_machine_state_update(
        entries_t1,
        entries_rebound,
        removed_statuses={"mc_2": "unmounted"},
        reason="mount_changed",
    )
    assert "Removed since last turn:" in xml_rebound
    assert '- alias="gpu-box" (unmounted)' in xml_rebound


@pytest.mark.asyncio
async def test_pg_cross_rg_isolation_fail_closed_capabilities_mcp_and_pending_action(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """PG-backed tests for P0-1 cross-RG isolation, P1-8 MCP/PendingAction errors, and gating."""
    dispatched: list[str] = []

    class _StubDispatcher:
        async def create_machine(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("create_machine")
            return {}

        async def fork_machine(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("fork_machine")
            return {}

        async def create_snapshot(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("create_snapshot")
            return {}

        async def keep_awake(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("keep_awake")
            return {}

        async def list_files(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("list_files")
            return {}

        async def write_file(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("write_file")
            return {}

        async def process_operation(self, **_kw: Any) -> dict[str, Any]:
            dispatched.append("process_operation")
            return {}

    daemonless_caps = MachineCapabilities(
        ownership_mode="managed",
        sleep_behavior="ephemeral",
        supports_keep_awake=True,
        fork_fidelity="filesystem_only",
        snapshot_fidelity="filesystem_only",
        files=FilesCapabilitiesProjection(
            enabled=True, mode="rw", supports_list=False, via="opensol_transfer"
        ),
        processes={"enabled": False},
    )
    attached_caps = MachineCapabilities(
        ownership_mode="attached",
        sleep_behavior="never",
        supports_keep_awake=False,
        fork_fidelity="none",
        snapshot_fidelity="none",
        files=FilesCapabilitiesProjection(
            enabled=True, mode="rw", supports_list=False, via="opensol_transfer"
        ),
        processes={"enabled": False},
    )

    async with pg_database.session() as s:
        rg_a = await repositories.create_resource_group(s, namespace="ns_sec")
        rg_b = await repositories.create_resource_group(s, namespace="ns_sec")
        rg_other_ns = await repositories.create_resource_group(s, namespace="ns_other")
        ch_a = await repositories.create_channel(s, resource_group_id=rg_a.resource_group_id)
        th_a = await repositories.create_thread(
            s, resource_group_id=rg_a.resource_group_id, channel_id=ch_a.channel_id
        )

        # Own machine (mounted ro) + own attached machine
        h_own = MachineHandle(
            machine_id="mc_own_ro",
            backend_type="docker",
            namespace="ns_sec",
            resource_group_id=rg_a.resource_group_id,
            ownership_mode="managed",
            capabilities=daemonless_caps,
        )
        mc_own = await repositories.create_machine(
            s,
            resource_group_id=rg_a.resource_group_id,
            backend_type="docker",
            ownership_mode="managed",
            machine_ref=h_own.to_machine_ref(),
            machine_id=h_own.machine_id,
        )
        await repositories.mount_machine(
            s,
            thread_id=th_a.thread_id,
            machine_id=mc_own.machine_id,
            alias="box",
            is_default=True,
            permissions="ro",
        )

        h_att = MachineHandle(
            machine_id="mc_own_att",
            backend_type="ssh",
            namespace="ns_sec",
            resource_group_id=rg_a.resource_group_id,
            ownership_mode="attached",
            capabilities=attached_caps,
        )
        mc_att = await repositories.create_machine(
            s,
            resource_group_id=rg_a.resource_group_id,
            backend_type="ssh",
            ownership_mode="attached",
            machine_ref=h_att.to_machine_ref(),
            machine_id=h_att.machine_id,
        )
        await repositories.mount_machine(
            s,
            thread_id=th_a.thread_id,
            machine_id=mc_att.machine_id,
            alias="att",
            permissions="rw",
        )

        # Foreign-RG shared machine (mounted on th_a with allow_cross_group_mount=True) to verify
        # fork/snapshot/keep_awake still enforce owner RG even when mounted!
        h_foreign_shared = MachineHandle(
            machine_id="mc_foreign_shared",
            backend_type="docker",
            namespace="ns_sec",
            resource_group_id=rg_b.resource_group_id,
            ownership_mode="managed",
            capabilities=daemonless_caps,
        )
        mc_foreign_shared = await repositories.create_machine(
            s,
            resource_group_id=rg_b.resource_group_id,
            backend_type="docker",
            ownership_mode="managed",
            machine_ref=h_foreign_shared.to_machine_ref(),
            machine_id=h_foreign_shared.machine_id,
            allow_cross_group_mount=True,
        )
        await repositories.mount_machine(
            s,
            thread_id=th_a.thread_id,
            machine_id=mc_foreign_shared.machine_id,
            alias="foreign_shared",
            permissions="rw",
        )

        # Foreign-RG private machine (allow_cross_group_mount=False) + foreign-NS snapshot
        h_foreign = MachineHandle(
            machine_id="mc_foreign_b",
            backend_type="docker",
            namespace="ns_sec",
            resource_group_id=rg_b.resource_group_id,
            ownership_mode="managed",
            capabilities=daemonless_caps,
        )
        mc_foreign = await repositories.create_machine(
            s,
            resource_group_id=rg_b.resource_group_id,
            backend_type="docker",
            ownership_mode="managed",
            machine_ref=h_foreign.to_machine_ref(),
            machine_id=h_foreign.machine_id,
            allow_cross_group_mount=False,
        )
        h_foreign_ns = MachineHandle(
            machine_id="mc_foreign_ns",
            backend_type="docker",
            namespace="ns_other",
            resource_group_id=rg_other_ns.resource_group_id,
            ownership_mode="managed",
            capabilities=daemonless_caps,
        )
        mc_foreign_ns = await repositories.create_machine(
            s,
            resource_group_id=rg_other_ns.resource_group_id,
            backend_type="docker",
            ownership_mode="managed",
            machine_ref=h_foreign_ns.to_machine_ref(),
            machine_id=h_foreign_ns.machine_id,
        )
        snap_foreign_ns = await repositories.create_snapshot_record(
            s,
            resource_group_id=rg_other_ns.resource_group_id,
            namespace="ns_other",
            backend_type="docker",
            snapshot_ref="artifact://ns_other/snap.tar.zst",
            source_machine_id=mc_foreign_ns.machine_id,
            actual_fidelity="filesystem_only",
        )
        await s.commit()

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=_StubDispatcher(),  # type: ignore[arg-type]
    )

    effective_policies = build_effective_tool_policies(
        {
            "enabled_capability_families": ["processes"],
            "tool_policies": {
                "machine_files_write": "allow",
                "machine_exec": "deny",
                "machine_fork": "require_approval",
                "create_machine": "allow",
            },
        }
    )
    ctx = TunnelContext(
        tunnel_id="tun_sec",
        thread_id=th_a.thread_id,
        resource_group_id=rg_a.resource_group_id,
        namespace="ns_sec",
        machine_id="",
        fencing_token=1,
        turn_id="turn_sec",
        tool_policies=effective_policies,
    )

    # ------------------------------------------------------------------
    # 1. P0-1: Cross-RG authorization fail-closed on every Machine tool!
    # ------------------------------------------------------------------
    for bad_target in ({"machine": "foreign_shared"}, {"machine_id": mc_foreign.machine_id}):
        res_fork_xrg = await executor.call_tool(ctx, "machine_fork", bad_target)
        assert res_fork_xrg["error"] == "permission_denied"
        assert res_fork_xrg["reason"] == "cross_group_fork_forbidden"

        res_snap_xrg = await executor.call_tool(ctx, "machine_snapshot", bad_target)
        assert res_snap_xrg["error"] == "permission_denied"

        res_ka_xrg = await executor.call_tool(
            ctx,
            "machine_keep_awake",
            {**bad_target, "duration_seconds": 300},
        )
        assert res_ka_xrg["error"] == "permission_denied"

    with pytest.raises(ForbiddenError):
        await executor.call_tool(
            ctx, "attach_machine", {"machine_id": mc_foreign.machine_id, "alias": "stolen"}
        )

    # Even with machine_fork="allow", create_machine(source.kind="machine") rejects foreign RG!
    ctx_fork_allowed = TunnelContext(
        tunnel_id=ctx.tunnel_id,
        thread_id=th_a.thread_id,
        resource_group_id=rg_a.resource_group_id,
        namespace="ns_sec",
        machine_id="",
        fencing_token=1,
        turn_id="turn_sec",
        tool_policies={**effective_policies, "machine_fork": "allow"},
    )
    with pytest.raises(ForbiddenError) as xrg_create_exc:
        await executor.call_tool(
            ctx_fork_allowed,
            "create_machine",
            {
                "backend_type": "docker",
                "source": {"kind": "machine", "machine_id": mc_foreign.machine_id},
            },
        )
    assert xrg_create_exc.value.code == "cross_group_fork_forbidden"

    with pytest.raises(NotFoundError):
        await executor.call_tool(
            ctx,
            "create_machine",
            {
                "backend_type": "docker",
                "source": {"kind": "snapshot", "snapshot_id": snap_foreign_ns.snapshot_id},
            },
        )

    # Legacy snapshot_ref & unknown source.kind rejected fail-closed!
    with pytest.raises(ValueError, match="snapshot_ref"):
        await executor.call_tool(
            ctx, "create_machine", {"backend_type": "docker", "snapshot_ref": "snap_legacy"}
        )

    with pytest.raises(ValueError, match="source.kind"):
        await executor.call_tool(
            ctx,
            "create_machine",
            {"backend_type": "docker", "source": {"kind": "tarball"}},
        )

    # ------------------------------------------------------------------
    # 2. Fail-closed capabilities ∩ mount.permissions intersection (real PG!)
    # ------------------------------------------------------------------
    res_list = await executor.call_tool(ctx, "machine_files_list", {"path": "."})
    assert res_list["error"] == "capability_unsupported"

    res_write = await executor.call_tool(
        ctx, "machine_files_write", {"path": "a.txt", "content": "x"}
    )
    assert res_write["error"] == "permission_denied"

    # ro mount blocks machine_keep_awake!
    res_ka_ro = await executor.call_tool(
        ctx, "machine_keep_awake", {"machine": "box", "duration_seconds": 300}
    )
    assert res_ka_ro["error"] == "permission_denied"

    # processes=disabled blocks machine_process_list fail-closed!
    res_proc = await executor.call_tool(ctx, "machine_process_list", {})
    assert res_proc["error"] == "capability_unsupported"

    # attached rw machine keep_awake returns honest supported=False without hitting dispatcher!
    res_ka_att = await executor.call_tool(
        ctx, "machine_keep_awake", {"machine": "att", "duration_seconds": 300}
    )
    assert res_ka_att["supported"] is False

    # ------------------------------------------------------------------
    # 3. P1-8 & P2-4: RuntimeMcpApp enforces deny / require_approval / isError passthrough!
    # ------------------------------------------------------------------
    async def _raw_mcp_error_tool(_c: TunnelContext, _a: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": "raw preformatted error"}],
            "isError": True,
        }

    executor_with_custom = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=_StubDispatcher(),  # type: ignore[arg-type]
        custom_handlers={"custom_preformatted_err": _raw_mcp_error_tool},
    )
    mcp_ctx = TunnelContext(
        tunnel_id=ctx.tunnel_id,
        thread_id=th_a.thread_id,
        resource_group_id=rg_a.resource_group_id,
        namespace="ns_sec",
        machine_id="",
        fencing_token=1,
        turn_id="turn_sec",
        tool_policies={**effective_policies, "custom_preformatted_err": "allow"},
    )
    mcp_app = RuntimeMcpApp(executor=executor_with_custom)

    async def _asgi_with_ctx(scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope = dict(scope)
        scope[TUNNEL_SCOPE_KEY] = mcp_ctx
        await mcp_app(scope, receive, send)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_with_ctx),  # type: ignore[arg-type]
        base_url="http://mcp.test",
    ) as client:
        init_r = await client.post(
            "/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert init_r.status_code == 200
        sid = init_r.headers["mcp-session-id"]
        call_r = await client.post(
            "/",
            headers={"Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "machine_files_write",
                    "arguments": {"path": "blocked.txt", "content": "x"},
                },
            },
        )
        assert call_r.status_code == 200
        mcp_res = call_r.json()["result"]
        assert mcp_res["isError"] is True
        assert json.loads(mcp_res["content"][0]["text"])["error"] == "permission_denied"

        # "deny" policy blocks tool fail-closed at RuntimeMcpApp boundary.
        deny_r = await client.post(
            "/",
            headers={"Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "machine_exec", "arguments": {"cmd": "id"}},
            },
        )
        assert deny_r.status_code == 200
        deny_res = deny_r.json()["result"]
        assert deny_res["isError"] is True
        assert json.loads(deny_res["content"][0]["text"])["error"] == "policy_denied"

        # Pre-formatted MCP CallToolResult(isError=True) passes through WITHOUT double-wrapping!
        raw_r = await client.post(
            "/",
            headers={"Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "custom_preformatted_err", "arguments": {}},
            },
        )
        assert raw_r.status_code == 200
        raw_res = raw_r.json()["result"]
        assert raw_res == {
            "content": [{"type": "text", "text": "raw preformatted error"}],
            "isError": True,
        }

        # "require_approval" policy creates a PendingAction instead of calling the tool directly.
        async with pg_database.session() as s:
            th_row_pre = await repositories.get_thread(s, th_a.thread_id)
            assert th_row_pre is not None
            th_row_pre.has_pending_work = True
            await s.commit()
        async with pg_database.session() as s:
            cl_pre = await repositories.claim_pending_threads(
                s, worker_id="wk_mcp_pa", batch_size=1, lease_ttl_seconds=30
            )
            mcp_tok = cl_pre[0].fencing_token
            await s.commit()
        mcp_ctx = TunnelContext(
            tunnel_id=ctx.tunnel_id,
            thread_id=th_a.thread_id,
            resource_group_id=rg_a.resource_group_id,
            namespace="ns_sec",
            machine_id="",
            fencing_token=mcp_tok,
            turn_id="turn_sec",
            tool_policies={**effective_policies, "custom_preformatted_err": "allow"},
        )
        appr_r = await client.post(
            "/",
            headers={"Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "machine_fork", "arguments": {"machine": "box"}},
            },
        )
        assert appr_r.status_code == 200
        appr_res = appr_r.json()["result"]
        assert appr_res["isError"] is False
        appr_body = json.loads(appr_res["content"][0]["text"])
        assert appr_body["status"] == "pending_approval"
        assert appr_body["tool_name"] == "machine_fork"

        # Release lease before Step 4 claims again.
        async with pg_database.session() as s:
            await repositories.release_lease(
                s, thread_id=th_a.thread_id, expected_token=mcp_tok
            )
            await s.commit()

    # ------------------------------------------------------------------
    # 4. P1-8: execute_approved_action marks structured fail-closed errors as failed!
    # ------------------------------------------------------------------
    async with pg_database.session() as s:
        th_row = await repositories.get_thread(s, th_a.thread_id)
        assert th_row is not None
        th_row.has_pending_work = True
        await s.commit()

    async with pg_database.session() as s:
        claimed = await repositories.claim_pending_threads(
            s, worker_id="wk_pa_sec", batch_size=1, lease_ttl_seconds=30
        )
        tok = claimed[0].fencing_token
        action, _ = await repositories.create_or_get_pending_action(
            s,
            thread_id=th_a.thread_id,
            expected_token=tok,
            tool_name="machine_fork",
            args_hash="hash_xrg_fork",
            validated_args={"machine_id": mc_foreign.machine_id},
            turn_id="turn_sec",
            tool_call_id="tc_xrg_fork",
        )
        await repositories.resolve_pending_action(
            s,
            action_id=action.action_id,
            status="approved",
            answered_by="user_1",
        )
        await s.commit()

    ctx_claimed = TunnelContext(
        tunnel_id=ctx.tunnel_id,
        thread_id=th_a.thread_id,
        resource_group_id=rg_a.resource_group_id,
        namespace="ns_sec",
        machine_id="",
        fencing_token=tok,
        turn_id="turn_sec",
        tool_policies=ctx.tool_policies,
    )
    outcome = await execute_approved_action(
        database=pg_database,
        egress_gate=egress,
        tool_executor=executor,
        tunnel_ctx=ctx_claimed,
        action_id=action.action_id,
        channel_id=ch_a.channel_id,
        turn_id="turn_sec",
    )
    assert outcome.status == "failed"
    assert outcome.result["error"] == "permission_denied"
    async with pg_database.session() as s:
        effects = await repositories.list_tool_effects(s, th_a.thread_id)
        assert any(e.tool_name == "machine_fork" and e.status == "failed" for e in effects)

    # Zero dispatcher calls were ever issued!
    assert dispatched == []


def _assert_args_match_schema(
    tool_defs: list[dict[str, Any]], tool_name: str, args: dict[str, Any]
) -> None:
    """Strictly validate that every argument key is declared in the active tool JSON Schema."""
    schema_map = {d["name"]: d["inputSchema"] for d in tool_defs}
    assert tool_name in schema_map, f"Tool '{tool_name}' missing from active catalog"
    schema = schema_map[tool_name]
    allowed_props = set(schema.get("properties", {}).keys())
    required_props = set(schema.get("required", []))
    assert set(args.keys()) <= allowed_props, (
        f"Out-of-schema args for {tool_name}: {set(args.keys()) - allowed_props}"
    )
    assert required_props <= set(args.keys()), (
        f"Missing required args for {tool_name}: {required_props - set(args.keys())}"
    )


@pytest.mark.asyncio
async def test_pg_agent_machine_fork_create_from_source_and_real_tmux_layer3(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P0-3: Happy-path create_machine(machine|snapshot), machine_fork, & real tmux Layer-3."""
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")
    snap_backend = PortableSnapshotBackend(art_store)
    local_root = tmp_path / "local_machines"
    tmux_available = shutil.which("tmux") is not None
    tmux_sock = str(tmp_path / "tmux_p03.sock")

    local_profile = MachineBackendProfile(
        profile_id="prof_local_p03",
        backend="local",
        ownership_mode="managed",
        opensol_config={},
        local_root=str(local_root),
        opensol_process_manager_config=(
            {"backend": "tmux", "config": {"socket_path": tmux_sock}}
            if tmux_available
            else None
        ),
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"local": local_profile},
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        default_local_root=str(local_root),
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        database=pg_database,
    )
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=dispatcher,
        artifact_store=art_store,
        redis=redis_client,
    )

    try:
        if tmux_available:
            proc = await asyncio.create_subprocess_exec(
                "tmux",
                "-S",
                tmux_sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "kaly-host",
                "sleep",
                "infinity",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            rc = await proc.wait()
            assert rc == 0

        async with pg_database.session() as s:
            rg_a = await repositories.create_resource_group(s, namespace="ns_p03")
            rg_b = await repositories.create_resource_group(s, namespace="ns_p03")
            ch_a = await repositories.create_channel(
                s,
                resource_group_id=rg_a.resource_group_id,
                initial_members=[("user", "u1", "chat_user")],
            )
            th_a = await repositories.create_thread(
                s,
                resource_group_id=rg_a.resource_group_id,
                channel_id=ch_a.channel_id,
                addressing_mode="implicit_default_recipient",
            )
            # Same-namespace foreign-RG snapshot for cross-RG ForbiddenError check
            h_other = MachineHandle(
                machine_id="mc_other_rg_p03",
                backend_type="local",
                namespace="ns_p03",
                resource_group_id=rg_b.resource_group_id,
                ownership_mode="managed",
            )
            await repositories.create_machine(
                s,
                resource_group_id=rg_b.resource_group_id,
                backend_type="local",
                machine_ref=h_other.to_machine_ref(),
                machine_id=h_other.machine_id,
            )
            snap_other_rg = await repositories.create_snapshot_record(
                s,
                namespace="ns_p03",
                resource_group_id=rg_b.resource_group_id,
                source_machine_id=h_other.machine_id,
                backend_type="local",
                snapshot_ref="artifact://ns_p03/other.tar.zst",
                actual_fidelity="filesystem_only",
            )
            await s.commit()

        policies = build_effective_tool_policies(
            {
                "enabled_capability_families": ["processes"],
                "tool_policies": {
                    "create_machine": "allow",
                    "machine_fork": "allow",
                    "machine_snapshot": "allow",
                    "retire_machine": "allow",
                },
            }
        )
        active_defs = get_active_tool_definitions(policies)
        ctx = TunnelContext(
            tunnel_id="tun_p03",
            thread_id=th_a.thread_id,
            resource_group_id=rg_a.resource_group_id,
            namespace="ns_p03",
            machine_id="",
            fencing_token=1,
            turn_id="turn_p03",
            tool_policies=policies,
        )

        # 1. Create fresh managed local machine mounted as alias="dev" (alias != machine_id!)
        create_args = {"backend_type": "local", "alias": "dev"}
        _assert_args_match_schema(active_defs, "create_machine", create_args)
        parent_res = await executor.call_tool(ctx, "create_machine", create_args)
        parent_id = parent_res["machine_id"]
        assert parent_res["alias"] == "dev"
        assert parent_res["mounted"] is True

        # Seed a file in parent workspace
        write_args = {"machine": "dev", "path": "hello.txt", "content": "from-parent\n"}
        _assert_args_match_schema(active_defs, "machine_files_write", write_args)
        w_res = await executor.call_tool(ctx, "machine_files_write", write_args)
        assert w_res["bytes_written"] == len(b"from-parent\n")

        # 2. machine_fork with alias="forked_child" MUST NOT overwrite alias with parent "dev"!
        fork_args = {
            "machine": "dev",
            "fidelity": "filesystem_only",
            "alias": "forked_child",
            "keep_awake_seconds": 120,
        }
        _assert_args_match_schema(active_defs, "machine_fork", fork_args)
        fork_res = await executor.call_tool(ctx, "machine_fork", fork_args)
        assert fork_res["parent_machine_id"] == parent_id
        assert fork_res["alias"] == "forked_child"
        assert fork_res["source_alias"] == "dev"
        assert fork_res["mounted"] is True
        assert fork_res["actual_fidelity"] == "filesystem_only"

        # Mutate child using result["alias"] and prove parent is UNTOUCHED!
        await executor.call_tool(
            ctx,
            "machine_files_write",
            {"machine": fork_res["alias"], "path": "hello.txt", "content": "mutated-child\n"},
        )
        parent_read = await executor.call_tool(
            ctx, "machine_files_read", {"machine": "dev", "path": "hello.txt"}
        )
        child_read = await executor.call_tool(
            ctx, "machine_files_read", {"machine": fork_res["alias"], "path": "hello.txt"}
        )
        assert parent_read["content"] == "from-parent\n"
        assert child_read["content"] == "mutated-child\n"

        # 3. create_machine(source={"kind": "machine", "machine_id": parent_id}) works even though
        #    parent alias ("dev") != parent_id, AND forwards access_mode!
        derived_args = {
            "backend_type": "local",
            "source": {"kind": "machine", "machine_id": parent_id, "fidelity": "filesystem_only"},
            "alias": "derived_box",
            "access_mode": "exclusive_shell",
        }
        _assert_args_match_schema(active_defs, "create_machine", derived_args)
        derived_res = await executor.call_tool(ctx, "create_machine", derived_args)
        assert derived_res["parent_machine_id"] == parent_id
        assert derived_res["alias"] == "derived_box"
        assert derived_res["access_mode"] == "exclusive_shell"
        async with pg_database.session() as s:
            derived_row = await repositories.get_machine(s, derived_res["machine_id"])
            assert derived_row is not None
            assert derived_row.parent_machine_id == parent_id
            assert derived_row.access_mode == "exclusive_shell"

        # Backend mismatch rejected fail-closed
        with pytest.raises(ValueError, match="Cannot live-fork backend"):
            await executor.call_tool(
                ctx,
                "create_machine",
                {
                    "backend_type": "docker",
                    "source": {"kind": "machine", "machine_id": parent_id},
                },
            )

        # Policy consistency: machine_fork="deny" blocks create_machine(source.kind="machine")!
        ctx_no_fork = TunnelContext(
            tunnel_id=ctx.tunnel_id,
            thread_id=th_a.thread_id,
            resource_group_id=rg_a.resource_group_id,
            namespace="ns_p03",
            machine_id="",
            fencing_token=1,
            turn_id="turn_p03",
            tool_policies={**policies, "machine_fork": "deny"},
        )
        with pytest.raises(ForbiddenError):
            await executor.call_tool(
                ctx_no_fork,
                "create_machine",
                {
                    "backend_type": "local",
                    "source": {"kind": "machine", "machine_id": parent_id},
                },
            )

        # 4. Snapshot capture + create_machine(source.kind="snapshot") + cross-RG ForbiddenError
        snap_args = {"machine": "dev", "fidelity": "auto", "label": "checkpoint-1"}
        _assert_args_match_schema(active_defs, "machine_snapshot", snap_args)
        snap_res = await executor.call_tool(ctx, "machine_snapshot", snap_args)
        assert snap_res["actual_fidelity"] == "filesystem_only"
        snap_id = snap_res["snapshot_id"]

        restore_args = {
            "backend_type": "local",
            "source": {"kind": "snapshot", "snapshot_id": snap_id},
            "alias": "restored_box",
        }
        _assert_args_match_schema(active_defs, "create_machine", restore_args)
        restored_res = await executor.call_tool(ctx, "create_machine", restore_args)
        assert restored_res["base_snapshot_id"] == snap_id
        assert restored_res["alias"] == "restored_box"
        restored_read = await executor.call_tool(
            ctx, "machine_files_read", {"machine": "restored_box", "path": "hello.txt"}
        )
        assert restored_read["content"] == "from-parent\n"

        # Same-namespace cross-RG snapshot rejected with ForbiddenError!
        with pytest.raises(ForbiddenError):
            await executor.call_tool(
                ctx,
                "create_machine",
                {
                    "backend_type": "local",
                    "source": {"kind": "snapshot", "snapshot_id": snap_other_rg.snapshot_id},
                },
            )

        # 5. machine_fork 409 machine_busy & DB-rollback compensating retire_machine
        retired_orphans: list[str] = []

        class _BusyAndRollbackDispatcher:
            def __init__(self, mode: str) -> None:
                self._mode = mode

            async def fork_machine(self, **kw: Any) -> dict[str, Any]:
                if self._mode == "busy":
                    raise GatewayHTTPError(409, "machine_busy", "Active OAR session running")
                return {
                    "machine_id": kw["target_machine_id"],
                    "machine_ref": MachineHandle(
                        machine_id=kw["target_machine_id"],
                        backend_type="local",
                        namespace="ns_p03",
                        resource_group_id=rg_a.resource_group_id,
                    ).to_machine_ref(),
                    "actual_fidelity": "filesystem_only",
                }

            async def retire_machine(self, **kw: Any) -> dict[str, Any]:
                retired_orphans.append(str(kw["machine_id"]))
                return {"destroyed": True}

        busy_exec = KalyRuntimeToolExecutor(
            database=pg_database,
            egress_gate=egress,
            pending_action_gate=pending_gate,
            machine_dispatcher=_BusyAndRollbackDispatcher("busy"),  # type: ignore[arg-type]
        )
        busy_out = await busy_exec.call_tool(ctx, "machine_fork", {"machine": "dev"})
        assert busy_out["error"] == "machine_busy"

        # Duplicate mount alias triggers DB ConflictError -> compensating retire_machine!
        rb_exec = KalyRuntimeToolExecutor(
            database=pg_database,
            egress_gate=egress,
            pending_action_gate=pending_gate,
            machine_dispatcher=_BusyAndRollbackDispatcher("ok"),  # type: ignore[arg-type]
        )
        with pytest.raises(ConflictError):
            await rb_exec.call_tool(
                ctx, "machine_fork", {"machine": "dev", "alias": "dev"}
            )
        assert len(retired_orphans) == 1

        # 6. Real compiled OpenSOL Layer-3 tmux tools strictly validated against active schema!
        if tmux_available:
            spawn_args = {
                "machine": "dev",
                "cmd": ["/bin/sh", "-c", "cat"],
                "pty": True,
                "cols": 80,
                "rows": 4,
            }
            _assert_args_match_schema(active_defs, "machine_process_spawn", spawn_args)
            spawn_res = await executor.call_tool(ctx, "machine_process_spawn", spawn_args)
            pid = spawn_res["process_id"]
            assert pid

            list_args = {"machine": "dev"}
            _assert_args_match_schema(active_defs, "machine_process_list", list_args)
            list_res = await executor.call_tool(ctx, "machine_process_list", list_args)
            assert any(p["id"] == pid for p in list_res["processes"])

            inspect_args = {"machine": "dev", "process_id": pid}
            _assert_args_match_schema(active_defs, "machine_process_inspect", inspect_args)
            insp_res = await executor.call_tool(ctx, "machine_process_inspect", inspect_args)
            assert insp_res["process_id"] == pid

            # Omit pty -> runtime tracks (machine_id, pid) -> pty=True so real tmux accepts input!
            input_args = {"machine": "dev", "process_id": pid, "data": "PING_TMUX_P03\n"}
            _assert_args_match_schema(active_defs, "machine_process_input", input_args)
            in_res = await executor.call_tool(ctx, "machine_process_input", input_args)
            assert in_res["written"] == len("PING_TMUX_P03\n")

            # Explicit optional pty=True also matches schema cleanly; push past 4 rows into tail!
            payload2 = "LINE_A\nLINE_B\nLINE_C\nSECOND_LINE\n"
            input_pty_args = {
                "machine": "dev",
                "process_id": pid,
                "data": payload2,
                "pty": True,
            }
            _assert_args_match_schema(active_defs, "machine_process_input", input_pty_args)
            in_res2 = await executor.call_tool(ctx, "machine_process_input", input_pty_args)
            assert in_res2["written"] == len(payload2)

            screen_args = {"machine": "dev", "process_id": pid}
            _assert_args_match_schema(active_defs, "machine_terminal_screen", screen_args)
            scr_res: dict[str, Any] = {}
            for _ in range(30):
                scr_res = await executor.call_tool(ctx, "machine_terminal_screen", screen_args)
                if "SECOND_LINE" in str(scr_res.get("screen", "")):
                    break
                await asyncio.sleep(0.05)
            assert "SECOND_LINE" in str(scr_res.get("screen", ""))

            tail_args = {"machine": "dev", "process_id": pid, "lines": 20}
            _assert_args_match_schema(active_defs, "machine_terminal_tail", tail_args)
            tail_res: dict[str, Any] = {}
            for _ in range(20):
                tail_res = await executor.call_tool(ctx, "machine_terminal_tail", tail_args)
                if "PING_TMUX_P03" in str(tail_res.get("tail", "")):
                    break
                await asyncio.sleep(0.05)
            assert "PING_TMUX_P03" in str(tail_res.get("tail", ""))

            kill_args = {"machine": "dev", "process_id": pid}
            _assert_args_match_schema(active_defs, "machine_process_kill", kill_args)
            kill_res = await executor.call_tool(ctx, "machine_process_kill", kill_args)
            assert kill_res["killed"] is True

        # Clean up created machines
        for mid in (
            parent_id,
            fork_res["machine_id"],
            derived_res["machine_id"],
            restored_res["machine_id"],
        ):
            await executor.call_tool(ctx, "retire_machine", {"machine_id": mid})
    finally:
        await keep_awake.aclose()
        await registry.aclose()
        await executor.aclose()
        if tmux_available:
            kill_proc = await asyncio.create_subprocess_exec(
                "tmux",
                "-S",
                tmux_sock,
                "kill-server",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await kill_proc.wait()


@pytest.mark.asyncio
async def test_pg_snapshot_delete_real_artifact_store_idempotency_and_errors(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P1-1: Real LocalFsArtifactStore snapshot delete, pre-deleted idempotency, isolation & 501."""
    from fastapi import FastAPI

    art_store = LocalFsArtifactStore(data_dir=tmp_path / "snap_store")
    snap_backend = PortableSnapshotBackend(art_store)
    local_root = tmp_path / "snap_machines"
    runtime = OpenSolMachineRuntime(
        profiles={
            "local": MachineBackendProfile(
                profile_id="prof_local_snap",
                backend="local",
                ownership_mode="managed",
                opensol_config={},
                local_root=str(local_root),
                daemon_dial=DaemonDialConfig(mode="none"),
            )
        },
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        default_local_root=str(local_root),
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    keep_awake = KeepAwakeManager()
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        database=pg_database,
    )

    app = FastAPI()
    deps = GatewayDependencies(
        pg_database,
        redis_client,
        machine_dispatcher=dispatcher,
        artifact_store=art_store,
    )
    register_gateway(app, deps)

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_snap_del")
            rg_other = await repositories.create_resource_group(s, namespace="ns_snap_other")
            await s.commit()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://kaly.test",
        ) as client:
            mc_r = await client.post(
                f"/v3/resource-groups/{rg.resource_group_id}/machines",
                json={"backend_type": "local", "ownership_mode": "managed"},
            )
            assert mc_r.status_code == 201
            mid = mc_r.json()["machine_id"]

            # 1. Create snapshot -> DELETE returns 200 & removes blob; repeat DELETE returns 404!
            s1_r = await client.post(f"/v3/machines/{mid}/snapshots", json={"label": "s1"})
            assert s1_r.status_code == 201
            snap1_id = s1_r.json()["snapshot_id"]
            async with pg_database.session() as s:
                rec1 = await repositories.get_snapshot_record(s, snap1_id)
                assert rec1 is not None
                ref1 = rec1.snapshot_ref
            # Verify blob exists before delete
            assert art_store.read_blob(namespace="ns_snap_del", artifact_uri=ref1)

            del1 = await client.delete(f"/v3/snapshots/{snap1_id}")
            assert del1.status_code == 200
            assert del1.json() == {"snapshot_id": snap1_id, "deleted": True}
            with pytest.raises(FileNotFoundError):
                art_store.read_blob(namespace="ns_snap_del", artifact_uri=ref1)
            # Repeat DELETE -> 404
            del1_again = await client.delete(f"/v3/snapshots/{snap1_id}")
            assert del1_again.status_code == 404

            # 2. Pre-deleted blob on disk -> DELETE MUST return 200 (NOT 501) and delete PG row!
            s2_r = await client.post(f"/v3/machines/{mid}/snapshots", json={"label": "s2"})
            assert s2_r.status_code == 201
            snap2_id = s2_r.json()["snapshot_id"]
            async with pg_database.session() as s:
                rec2 = await repositories.get_snapshot_record(s, snap2_id)
                assert rec2 is not None
                ref2 = rec2.snapshot_ref
            # Manually pre-delete the blob before calling Gateway DELETE
            assert await art_store.delete_blob(
                namespace="ns_snap_del",
                artifact_uri=ref2,
                resource_group_id=rg.resource_group_id,
            )
            del2 = await client.delete(f"/v3/snapshots/{snap2_id}")
            assert del2.status_code == 200
            async with pg_database.session() as s:
                assert await repositories.get_snapshot_record(s, snap2_id) is None

            # 3. Cross-namespace isolation: deleting with wrong namespace MUST NOT delete blob!
            s3_r = await client.post(f"/v3/machines/{mid}/snapshots", json={"label": "s3"})
            assert s3_r.status_code == 201
            snap3_id = s3_r.json()["snapshot_id"]
            async with pg_database.session() as s:
                rec3 = await repositories.get_snapshot_record(s, snap3_id)
                assert rec3 is not None
                ref3 = rec3.snapshot_ref
            wrong_ns_res = await dispatcher.delete_snapshot(
                snapshot_id=snap3_id,
                snapshot_ref=ref3,
                namespace=rg_other.namespace,
                resource_group_id=rg_other.resource_group_id,
            )
            assert wrong_ns_res["deleted"] is False
            assert wrong_ns_res["already_missing"] is True
            # Real blob in ns_snap_del is STILL intact!
            assert art_store.read_blob(namespace="ns_snap_del", artifact_uri=ref3)

            # 4. Custom ArtifactStore raising NotImplementedError -> 501 & PG row preserved!
            class _NoDeleteStore:
                async def delete_blob(self, **_kw: Any) -> bool:
                    raise NotImplementedError("delete_blob unsupported")

            no_del_dispatcher = LocalMachineCommandDispatcher(
                registry=registry,
                keep_awake_manager=keep_awake,
                snapshot_backend=snap_backend,
                artifact_store=_NoDeleteStore(),  # type: ignore[arg-type]
                database=pg_database,
            )
            app_501 = FastAPI()
            register_gateway(
                app_501,
                GatewayDependencies(
                    pg_database,
                    redis_client,
                    machine_dispatcher=no_del_dispatcher,
                    artifact_store=_NoDeleteStore(),  # type: ignore[arg-type]
                ),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_501),
                base_url="http://kaly501.test",
            ) as client_501:
                del_501 = await client_501.delete(f"/v3/snapshots/{snap3_id}")
                assert del_501.status_code == 501
                assert del_501.json()["code"] == "snapshot_delete_unsupported"
            # PG row & blob still intact after 501!
            async with pg_database.session() as s:
                assert await repositories.get_snapshot_record(s, snap3_id) is not None
            # Clean up snap3 & machine
            assert (await client.delete(f"/v3/snapshots/{snap3_id}")).status_code == 200
            assert (await client.post(f"/v3/machines/{mid}/retire")).status_code == 200
    finally:
        await keep_awake.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_pg_create_machine_fork_policy_approval_lost_and_layer3_wait_signal_output(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P1-3 & P1-11: stricter-of-two fork policy, PendingAction approval, MachineLost & Layer-3."""
    from kaly.loop.pending_actions import execute_approved_action
    from kaly.machine.backend import MachineLostError
    from kaly.transport.runtime_mcp import resolve_effective_tool_policy

    art_store = LocalFsArtifactStore(data_dir=tmp_path / "p13_art")
    snap_backend = PortableSnapshotBackend(art_store)
    local_root = tmp_path / "p13_local"
    local_prof = MachineBackendProfile(
        profile_id="prof_local_p13",
        backend="local",
        ownership_mode="managed",
        opensol_config={},
        local_root=str(local_root),
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(
        profiles={"local": local_prof},
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        default_local_root=str(local_root),
    )
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    keep_awake = KeepAwakeManager(max_keep_awake_seconds=3600)
    dispatcher = LocalMachineCommandDispatcher(
        registry=registry,
        keep_awake_manager=keep_awake,
        snapshot_backend=snap_backend,
        artifact_store=art_store,
        database=pg_database,
    )
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=dispatcher,
        artifact_store=art_store,
        redis=redis_client,
    )

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_p13")
            ch = await repositories.create_channel(s, resource_group_id=rg.resource_group_id)
            th = await repositories.create_thread(
                s, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
            )
            await s.commit()

        # 1. Policy strictness matrix on resolve_effective_tool_policy:
        fork_args_probe = {
            "backend_type": "local",
            "source": {"kind": "machine", "machine_id": "mc_any"},
        }
        assert (
            resolve_effective_tool_policy(
                {"create_machine": "require_approval", "machine_fork": "deny"},
                "create_machine",
                fork_args_probe,
            )
            == "deny"
        )
        assert (
            resolve_effective_tool_policy(
                {"create_machine": "allow", "machine_fork": "require_approval"},
                "create_machine",
                fork_args_probe,
            )
            == "require_approval"
        )
        assert (
            resolve_effective_tool_policy(
                {"create_machine": "require_approval", "machine_fork": "require_approval"},
                "create_machine",
                fork_args_probe,
            )
            == "require_approval"
        )
        assert resolve_effective_tool_policy({}, "create_machine", fork_args_probe) == "deny"

        # Seed a real managed parent machine
        allow_ctx = TunnelContext(
            tunnel_id="tun_p13",
            thread_id=th.thread_id,
            resource_group_id=rg.resource_group_id,
            namespace="ns_p13",
            machine_id="",
            fencing_token=1,
            turn_id="turn_p13_1",
            tool_policies={"create_machine": "allow", "machine_fork": "allow"},
        )
        # P1-11: create_machine schema includes keep_awake_seconds!
        base_defs = get_active_tool_definitions(
            {"create_machine": "allow", "machine_fork": "allow"},
        )
        _assert_args_match_schema(
            base_defs,
            "create_machine",
            {"backend_type": "local", "alias": "src", "keep_awake_seconds": 0},
        )
        parent = await executor.call_tool(
            allow_ctx, "create_machine", {"backend_type": "local", "alias": "src"}
        )
        parent_id = parent["machine_id"]

        # 2. Empty ctx.tool_policies == {} fails CLOSED with ForbiddenError(policy_denied)!
        empty_ctx = TunnelContext(
            tunnel_id="tun_p13_empty",
            thread_id=th.thread_id,
            resource_group_id=rg.resource_group_id,
            namespace="ns_p13",
            machine_id="",
            fencing_token=1,
            turn_id="turn_p13_2",
            tool_policies={},
        )
        with pytest.raises(ForbiddenError) as empty_exc:
            await executor.call_tool(
                empty_ctx,
                "create_machine",
                {
                    "backend_type": "local",
                    "source": {"kind": "machine", "machine_id": parent_id},
                },
            )
        assert empty_exc.value.code == "policy_denied"

        # 3. RuntimeMcpApp rejects create_machine="require_approval" + machine_fork="deny"
        #    immediately with policy_denied (NO PendingAction created)!
        mcp_app = RuntimeMcpApp(executor)
        deny_fork_ctx = TunnelContext(
            tunnel_id="tun_p13_df",
            thread_id=th.thread_id,
            resource_group_id=rg.resource_group_id,
            namespace="ns_p13",
            machine_id="",
            fencing_token=1,
            turn_id="turn_p13_3",
            tool_policies={"create_machine": "require_approval", "machine_fork": "deny"},
        )
        async def _call_mcp_tool(
            app: RuntimeMcpApp,
            ctx_val: TunnelContext,
            name: str,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            async def _asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
                s = dict(scope)
                s[TUNNEL_SCOPE_KEY] = ctx_val
                await app(s, receive, send)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_asgi),  # type: ignore[arg-type]
                base_url="http://mcp.test",
            ) as c:
                init_r = await c.post(
                    "/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
                )
                assert init_r.status_code == 200
                sid = init_r.headers["mcp-session-id"]
                call_r = await c.post(
                    "/",
                    headers={"Mcp-Session-Id": sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert call_r.status_code == 200
                return call_r.json()["result"]

        df_res = await _call_mcp_tool(
            mcp_app,
            deny_fork_ctx,
            "create_machine",
            {"backend_type": "local", "source": {"kind": "machine", "machine_id": parent_id}},
        )
        assert df_res["isError"] is True
        assert json.loads(df_res["content"][0]["text"])["error"] == "policy_denied"

        # 4. Human-approved PendingAction with BOTH create_machine="require_approval" and
        #    machine_fork="require_approval" EXECUTES AND SUCCEEDS cleanly!
        #    (Plus config flip to machine_fork="deny" produces rejected_by_config_change!)
        async with pg_database.session() as s:
            th_row = await repositories.get_thread(s, th.thread_id)
            assert th_row is not None
            th_row.has_pending_work = True
            await s.commit()
        async with pg_database.session() as s:
            claimed = await repositories.claim_pending_threads(
                s, worker_id="wk_p13", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert claimed
        ftok = claimed[0].fencing_token

        req_args = {
            "backend_type": "local",
            "source": {"kind": "machine", "machine_id": parent_id, "fidelity": "auto"},
            "alias": "approved_fork",
            "keep_awake_seconds": 0,
        }
        approval = await pending_gate.request_approval(
            thread_id=th.thread_id,
            channel_id=ch.channel_id,
            expected_token=ftok,
            tool_name="create_machine",
            validated_args=req_args,
            turn_id="turn_p13_ap",
            tool_call_id="tc_p13_ap",
            yield_turn=True,
        )
        async with pg_database.session() as s:
            await repositories.resolve_pending_action(
                s,
                action_id=approval.action_id,
                status="approved",
                answered_by="human_1",
            )
            await s.commit()

        # First: if config flipped machine_fork="deny" before exec -> rejected_by_config_change!
        approval_denied = await pending_gate.request_approval(
            thread_id=th.thread_id,
            channel_id=ch.channel_id,
            expected_token=ftok,
            tool_name="create_machine",
            validated_args={**req_args, "alias": "flipped_deny"},
            turn_id="turn_p13_flip",
            tool_call_id="tc_p13_flip",
            yield_turn=True,
        )
        async with pg_database.session() as s:
            await repositories.resolve_pending_action(
                s,
                action_id=approval_denied.action_id,
                status="approved",
                answered_by="human_1",
            )
            await s.commit()
        flip_ctx = TunnelContext(
            tunnel_id="tun_p13_flip",
            thread_id=th.thread_id,
            resource_group_id=rg.resource_group_id,
            namespace="ns_p13",
            machine_id="",
            fencing_token=ftok,
            turn_id="turn_p13_flip",
            tool_policies={"create_machine": "require_approval", "machine_fork": "deny"},
        )
        flip_res = await execute_approved_action(
            database=pg_database,
            egress_gate=egress,
            tool_executor=executor,
            tunnel_ctx=flip_ctx,
            channel_id=ch.channel_id,
            turn_id="turn_p13_flip",
            action_id=approval_denied.action_id,
        )
        assert flip_res.status == "rejected_by_config_change"

        # Second: both require_approval -> human-approved action EXECUTES and forks cleanly!
        both_req_ctx = TunnelContext(
            tunnel_id="tun_p13_both",
            thread_id=th.thread_id,
            resource_group_id=rg.resource_group_id,
            namespace="ns_p13",
            machine_id="",
            fencing_token=ftok,
            turn_id="turn_p13_ap",
            tool_policies={
                "create_machine": "require_approval",
                "machine_fork": "require_approval",
            },
        )
        ok_res = await execute_approved_action(
            database=pg_database,
            egress_gate=egress,
            tool_executor=executor,
            tunnel_ctx=both_req_ctx,
            channel_id=ch.channel_id,
            turn_id="turn_p13_ap",
            action_id=approval.action_id,
        )
        assert ok_res.status == "executed"
        assert isinstance(ok_res.result, dict)
        assert ok_res.result["parent_machine_id"] == parent_id
        assert ok_res.result["alias"] == "approved_fork"
        approved_child_id = ok_res.result["machine_id"]

        # 5. MachineLostError during create_machine(source.kind="machine") maps to machine_lost!
        class _LostForkDispatcher:
            async def fork_machine(self, **_kw: Any) -> dict[str, Any]:
                raise MachineLostError("physical VM vanished")

        lost_exec = KalyRuntimeToolExecutor(
            database=pg_database,
            egress_gate=egress,
            pending_action_gate=pending_gate,
            machine_dispatcher=_LostForkDispatcher(),  # type: ignore[arg-type]
        )
        lost_out = await lost_exec.call_tool(
            allow_ctx,
            "create_machine",
            {"backend_type": "local", "source": {"kind": "machine", "machine_id": parent_id}},
        )
        assert lost_out["error"] == "machine_lost"
        assert lost_out["machine_id"] == parent_id

        # 6. P1-11: Schema-validated Layer-3 machine_process_{wait,signal,output_read} via executor!
        proc_calls: list[tuple[str, dict[str, Any]]] = []

        class _Layer3Dispatcher:
            async def process_operation(self, **kw: Any) -> dict[str, Any]:
                action = str(kw["action"])
                params = dict(kw.get("params") or {})
                proc_calls.append((action, params))
                if action == "wait":
                    return {
                        "process_id": params["process_id"],
                        "timed_out": False,
                        "exit_code": 0,
                        "signal": None,
                        "native_result": None,
                    }
                if action == "signal":
                    return {"process_id": params["process_id"], "signal": params.get("signal", 15)}
                if action == "output_read":
                    return {
                        "process_id": params["process_id"],
                        "data": "chunk-out",
                        "chunks": [{"channel": "stdout", "data": "chunk-out"}],
                        "before": None,
                        "after": "cur_1",
                        "at_head": True,
                        "at_tail": True,
                        "eof": True,
                    }
                return {"ok": True}

        l3_caps = MachineCapabilities(
            ownership_mode="managed",
            processes={
                "enabled": True,
                "spawn_modes": [{"pty": True, "stdin": True}, {"pty": False, "stdin": True}],
                "supports_signal": True,
                "supports_kill": True,
                "supports_input": True,
                "output": {"read": True},
                "terminal": {"screen": True, "tail": True},
            },
        )
        async with pg_database.session() as s:
            h_l3 = MachineHandle(
                machine_id="mc_l3_tools",
                backend_type="e2b",
                namespace="ns_p13",
                resource_group_id=rg.resource_group_id,
                ownership_mode="managed",
                capabilities=l3_caps,
            )
            await repositories.create_machine(
                s,
                resource_group_id=rg.resource_group_id,
                backend_type="e2b",
                machine_ref=h_l3.to_machine_ref(),
                machine_id=h_l3.machine_id,
            )
            await repositories.mount_machine(
                s,
                thread_id=th.thread_id,
                machine_id=h_l3.machine_id,
                alias="l3box",
                permissions="rw",
            )
            await s.commit()

        l3_defs = get_active_tool_definitions(
            build_effective_tool_policies({"enabled_capability_families": ["processes"]}),
        )
        l3_exec = KalyRuntimeToolExecutor(
            database=pg_database,
            egress_gate=egress,
            pending_action_gate=pending_gate,
            machine_dispatcher=_Layer3Dispatcher(),  # type: ignore[arg-type]
        )
        wait_args = {
            "machine": "l3box",
            "process_id": "p_42",
            "timeout_seconds": 2.5,
            "pty": False,
        }
        _assert_args_match_schema(l3_defs, "machine_process_wait", wait_args)
        w_out = await l3_exec.call_tool(allow_ctx, "machine_process_wait", wait_args)
        assert w_out["exit_code"] == 0

        sig_args = {"machine": "l3box", "process_id": "p_42", "signal": 15, "pty": False}
        _assert_args_match_schema(l3_defs, "machine_process_signal", sig_args)
        s_out = await l3_exec.call_tool(allow_ctx, "machine_process_signal", sig_args)
        assert s_out["signal"] == 15

        out_args = {
            "machine": "l3box",
            "process_id": "p_42",
            "direction": "forward",
            "max_bytes": 4096,
            "channel": "stdout",
            "pty": False,
        }
        _assert_args_match_schema(l3_defs, "machine_process_output_read", out_args)
        o_out = await l3_exec.call_tool(allow_ctx, "machine_process_output_read", out_args)
        assert o_out["data"] == "chunk-out"
        assert [op for op, _ in proc_calls] == ["wait", "signal", "output_read"]

        # Clean up created local machines
        for mid in (parent_id, approved_child_id):
            await executor.call_tool(
                TunnelContext(
                    tunnel_id="tun_p13_clean",
                    thread_id=th.thread_id,
                    resource_group_id=rg.resource_group_id,
                    namespace="ns_p13",
                    machine_id="",
                    fencing_token=ftok,
                    turn_id="turn_clean",
                    tool_policies={"retire_machine": "allow"},
                ),
                "retire_machine",
                {"machine_id": mid},
            )
    finally:
        await keep_awake.aclose()
        await registry.aclose()
        await executor.aclose()


@pytest.mark.asyncio
async def test_pg_thread_revocation_event_scopes_oar_credential_eviction(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P2-3 & P2-9: Behavioral scoped revocation across built-in (oar_driver=None), cross-RG
    mounted machines, and OAR _renew_admission() without private-dict assertions.
    """
    from kaly.egress.router import ActorRef, DeliverInput, MessageContent
    from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
    from kaly.loop.oar_driver import OarTurnDriver, OarTurnOutcome
    from kaly.loop.runner import ThreadLoopRunner
    from kaly.spi.plumbing import AdmissionGuard
    from kaly.spi.protocols import AdmissionDeniedError, AdmissionRequest, AdmissionResult
    from tests.test_machine_opensol_and_registry import _FakeOpenSolModule, _sample_descriptors

    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_e2b = MachineBackendProfile(
        profile_id="boot_e2b_p23",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"e2b": boot_e2b}, opensol_module=fake)
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "p23_art")
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=art_store,
    )
    oar_driver = OarTurnDriver(
        database=pg_database,
        redis=redis_client,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=art_store,
    )

    try:
        async with pg_database.session() as s:
            rg_a = await repositories.create_resource_group(s, namespace="ns_p23")
            rg_b = await repositories.create_resource_group(s, namespace="ns_p23_b")
            rg_c = await repositories.create_resource_group(s, namespace="ns_p23")
            ch_a = await repositories.create_channel(
                s,
                resource_group_id=rg_a.resource_group_id,
                initial_members=[("user", "u1", "chat_user")],
            )
            th_a = await repositories.create_thread(
                s,
                resource_group_id=rg_a.resource_group_id,
                channel_id=ch_a.channel_id,
                addressing_mode="implicit_default_recipient",
            )
            th_oar = await repositories.create_thread(
                s,
                resource_group_id=rg_a.resource_group_id,
                channel_id=ch_a.channel_id,
                harness_config={"type": "oar", "oar_runtime": "fake"},
            )
            await s.commit()

        prof_a = MachineBackendProfile(
            profile_id="prof_p23_a",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-rg-a"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        prof_cross = MachineBackendProfile(
            profile_id="prof_p23_cross",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-cross-rg-c"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        prof_b = MachineBackendProfile(
            profile_id="prof_p23_b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-rg-b"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_a = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p23_a",
                namespace="ns_p23",
                resource_group_id=rg_a.resource_group_id,
                backend_type="e2b",
                profile=prof_a,
            )
        )
        h_cross = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p23_cross",
                namespace="ns_p23",
                resource_group_id=rg_c.resource_group_id,
                backend_type="e2b",
                profile=prof_cross,
            )
        )
        h_b = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p23_b",
                namespace="ns_p23_b",
                resource_group_id=rg_b.resource_group_id,
                backend_type="e2b",
                profile=prof_b,
            )
        )
        assert runtime.pool_size == 3

        # Mount cross-RG machine mc_p23_cross onto both th_a and th_oar!
        async with pg_database.session() as s:
            await repositories.create_machine(
                s,
                resource_group_id=rg_c.resource_group_id,
                backend_type="e2b",
                machine_ref=h_cross.to_machine_ref(),
                machine_id=h_cross.machine_id,
                allow_cross_group_mount=True,
            )
            await repositories.mount_machine(
                s,
                thread_id=th_a.thread_id,
                machine_id=h_cross.machine_id,
                alias="shared_cross",
                permissions="ro",
            )
            await repositories.mount_machine(
                s,
                thread_id=th_oar.thread_id,
                machine_id=h_cross.machine_id,
                alias="shared_cross_oar",
                permissions="ro",
            )
            await s.commit()

        class _RevokingAdmission:
            async def admit(self, req: AdmissionRequest) -> AdmissionResult:
                if req.purpose == "renew":
                    raise AdmissionDeniedError(403, "revoked_by_test")
                if req.thread_id == th_a.thread_id:
                    async with pg_database.session() as sig_s:
                        await repositories.create_control_signal(
                            sig_s,
                            thread_id=th_a.thread_id,
                            kind="revocation_check",
                            payload_json={"reason": "rg_a_revoked"},
                        )
                        await sig_s.commit()
                return AdmissionResult(
                    config_hash="cfg_p23",
                    runtime_config={"harness": "pydantic_ai", "model": "mock"},
                    ephemeral_credentials={"api_key": "k"},
                )

        class _DummyGateway:
            async def complete(self, **_kw: Any) -> Any:
                raise AssertionError("Should not reach LLM after revocation")

        # 1. Built-in runner with oar_driver=None MUST still evict rg_a AND cross-RG mounted
        #    machine mc_p23_cross while leaving unrelated rg_b cached and preserving GC profiles!
        runner_no_oar = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            admission_guard=AdmissionGuard(_RevokingAdmission()),  # type: ignore[arg-type]
            model_gateway=_DummyGateway(),  # type: ignore[arg-type]
            egress_gate=egress,
            pending_action_gate=pending_gate,
            tool_executor=tool_executor,
            oar_driver=None,
            machine_registry=registry,
        )
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th_a.thread_id),
                    content=MessageContent(text="hello before built-in revoke"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed = await repositories.claim_pending_threads(
                s, worker_id="wk_p23_builtin", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert claimed and claimed[0].thread_id == th_a.thread_id
        outcome = await runner_no_oar.run_turn(th_a.thread_id, claimed[0].fencing_token)
        assert outcome.status == "admission_denied"
        assert outcome.reason == "revoked_by_test"

        # Behavioral proof: pool_size dropped from 3 -> 1 (only rg_b remains pooled!)
        assert runtime.pool_size == 1
        creations_before_b = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == creations_before_b  # rg_b served from cache!

        # Preserved GC bindings let inspect/destroy re-open with original tenant keys!
        await runtime.inspect(h_a)
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "key-rg-a"})
        await runtime.inspect(h_cross)
        assert fake.backend_creations[-1] == ("e2b", {"api_key": "key-cross-rg-c"})
        assert runtime.pool_size == 3

        # 2. OAR harness _renew_admission() MUST ALSO invoke scoped credential eviction!
        async def _fake_oar_execute_turn(**kwargs: Any) -> OarTurnOutcome:
            renew_cb = kwargs["renew_admission"]
            allowed = await renew_cb()
            assert allowed is False
            return OarTurnOutcome(
                status="failed",
                reason="revoked_during_oar",
                host_machine_id=h_cross.machine_id,
                last_consumed_channel_seq=int(kwargs.get("last_channel_seq") or 0),
            )

        oar_driver.execute_turn = _fake_oar_execute_turn  # type: ignore[method-assign]
        runner_oar = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            admission_guard=AdmissionGuard(_RevokingAdmission()),  # type: ignore[arg-type]
            model_gateway=_DummyGateway(),  # type: ignore[arg-type]
            egress_gate=egress,
            pending_action_gate=pending_gate,
            tool_executor=tool_executor,
            oar_driver=oar_driver,
            machine_registry=registry,
        )
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th_oar.thread_id),
                    content=MessageContent(text="hello before OAR renew revoke"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed_oar = await repositories.claim_pending_threads(
                s, worker_id="wk_p23_oar", batch_size=2, lease_ttl_seconds=30
            )
            await s.commit()
        oar_claim = next(c for c in claimed_oar if c.thread_id == th_oar.thread_id)
        oar_out = await runner_oar.run_turn(th_oar.thread_id, oar_claim.fencing_token)
        assert oar_out.status == "failed"
        assert oar_out.reason == "revoked_during_oar"

        # OAR _renew_admission evicted rg_a & cross-RG mounted machine while keeping rg_b cached!
        assert runtime.pool_size == 1
        creations_before_b2 = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == creations_before_b2

        # Stage-3 GC destroy succeeds for all machines and cleans up orphaned pool entries!
        await runtime.destroy(h_a)
        await runtime.destroy(h_cross)
        await runtime.destroy(h_b)
        assert runtime.pool_size == 0
    finally:
        await oar_driver.aclose()
        await tool_executor.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_pg_create_machine_keep_awake_and_source_machine_errors_rollback(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P1-6 & P2-7: keep_awake_seconds forwarding/clamping/bool-rejection on fresh & snapshot
    creates, plus source.kind='machine' GatewayHTTPError mapping & DB-rollback retire_machine.
    """
    from datetime import timedelta

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "p16_art")

    create_calls: list[dict[str, Any]] = []
    retire_calls: list[dict[str, Any]] = []
    fork_behavior: dict[str, Any] = {"error": None}

    class _RecordingDispatcher:
        async def create_machine(self, **kwargs: Any) -> dict[str, Any]:
            create_calls.append(dict(kwargs))
            mid = str((kwargs.get("options") or {}).get("machine_id") or "m_rec")
            ka = kwargs.get("keep_awake_seconds")
            awake_iso = (
                (datetime.now(UTC) + timedelta(seconds=int(ka))).isoformat()
                if isinstance(ka, int) and ka > 0
                else None
            )
            return {
                "machine_id": mid,
                "machine_ref": json.dumps(
                    {"machine_id": mid, "backend_type": kwargs["backend_type"]}
                ),
                "awake_until": awake_iso,
            }

        async def fork_machine(self, **kwargs: Any) -> dict[str, Any]:
            err = fork_behavior.get("error")
            if err is not None:
                raise err
            cid = str(kwargs.get("target_machine_id") or "m_fork_child")
            return {
                "machine_id": cid,
                "machine_ref": json.dumps({"machine_id": cid, "backend_type": "e2b"}),
                "actual_fidelity": "filesystem_only",
            }

        async def retire_machine(self, **kwargs: Any) -> dict[str, Any]:
            retire_calls.append(dict(kwargs))
            return {"retired": True}

    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=_RecordingDispatcher(),  # type: ignore[arg-type]
        artifact_store=art_store,
        max_keep_awake_seconds=1800,
    )

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_p16")
            ch = await repositories.create_channel(s, resource_group_id=rg.resource_group_id)
            th = await repositories.create_thread(
                s, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
            )
            src_m = await repositories.create_machine(
                s,
                resource_group_id=rg.resource_group_id,
                backend_type="e2b",
                machine_ref=json.dumps(
                    {
                        "machine_id": "mc_p16_src",
                        "backend_type": "e2b",
                        "capabilities": MachineCapabilities(
                            ownership_mode="managed",
                            sleep_behavior="hibernate_on_idle",
                            supports_keep_awake=True,
                            fork_fidelity="filesystem_only",
                            snapshot_fidelity="filesystem_only",
                        ).to_dict(),
                    }
                ),
                machine_id="mc_p16_src",
            )
            await repositories.mount_machine(
                s,
                thread_id=th.thread_id,
                machine_id=src_m.machine_id,
                alias="taken_alias",
                permissions="rw",
            )
            snap = await repositories.create_snapshot_record(
                s,
                namespace="ns_p16",
                resource_group_id=rg.resource_group_id,
                source_machine_id=src_m.machine_id,
                backend_type="e2b",
                snapshot_ref="artifact://ns_p16/snap_p16.tar.zst",
                actual_fidelity="filesystem_only",
            )
            await s.commit()

        ctx = TunnelContext(
            tunnel_id="tun_p16",
            namespace="ns_p16",
            resource_group_id=rg.resource_group_id,
            thread_id=th.thread_id,
            machine_id=src_m.machine_id,
            turn_id="turn_p16",
            fencing_token=th.fencing_token,
            tool_policies={"create_machine": "allow", "machine_fork": "allow"},
        )

        # 1. P1-6: Reject bool, negative, and non-int keep_awake_seconds strictly
        for bad_ka in (True, False, -5, "120"):
            with pytest.raises(ValueError, match="keep_awake_seconds"):
                await executor._tool_create_machine(
                    ctx, {"backend_type": "e2b", "keep_awake_seconds": bad_ka}
                )

        # 2. P1-6: Fresh create clamps keep_awake_seconds (9999 -> 1800), forwards & persists!
        fresh_res = await executor._tool_create_machine(
            ctx, {"backend_type": "e2b", "keep_awake_seconds": 9999}
        )
        assert create_calls[-1]["keep_awake_seconds"] == 1800
        assert fresh_res["awake_until"] is not None
        async with pg_database.session() as s:
            fresh_row = await repositories.get_machine(s, fresh_res["machine_id"])
            assert fresh_row is not None
            assert fresh_row.awake_until is not None

        # 3. P1-6: Snapshot-derived create clamps keep_awake_seconds, forwards & persists!
        snap_res = await executor._tool_create_machine(
            ctx,
            {
                "backend_type": "e2b",
                "source": {"kind": "snapshot", "snapshot_id": snap.snapshot_id},
                "keep_awake_seconds": 5000,
            },
        )
        assert create_calls[-1]["keep_awake_seconds"] == 1800
        assert snap_res["base_snapshot_id"] == snap.snapshot_id
        assert snap_res["awake_until"] is not None
        async with pg_database.session() as s:
            snap_row = await repositories.get_machine(s, snap_res["machine_id"])
            assert snap_row is not None
            assert snap_row.awake_until is not None

        # 4. P2-7: source.kind='machine' DB-rollback (duplicate alias ConflictError) triggers
        #    compensating retire_machine and leaves zero orphan child row!
        from kaly.storage.errors import ConflictError

        retires_before = len(retire_calls)
        with pytest.raises(ConflictError):
            await executor._tool_create_machine(
                ctx,
                {
                    "backend_type": "e2b",
                    "alias": "taken_alias",
                    "source": {"kind": "machine", "machine_id": src_m.machine_id},
                },
            )
        assert len(retire_calls) == retires_before + 1
        retired_child_id = retire_calls[-1]["machine_id"]
        async with pg_database.session() as s:
            assert await repositories.get_machine(s, retired_child_id) is None

        # 5. P2-7: source.kind='machine' maps GatewayHTTPError 409/400/410 cleanly!
        fork_behavior["error"] = GatewayHTTPError(409, "machine_busy", "active tunnel")
        busy_res = await executor._tool_create_machine(
            ctx,
            {"backend_type": "e2b", "source": {"kind": "machine", "machine_id": src_m.machine_id}},
        )
        assert busy_res["error"] == "machine_busy"

        fork_behavior["error"] = GatewayHTTPError(400, "unsupported", "memory_and_fs unsupported")
        unsup_res = await executor._tool_create_machine(
            ctx,
            {"backend_type": "e2b", "source": {"kind": "machine", "machine_id": src_m.machine_id}},
        )
        assert unsup_res["error"] == "capability_unsupported"

        fork_behavior["error"] = GatewayHTTPError(410, "machine_lost", "sandbox vanished")
        lost_res = await executor._tool_create_machine(
            ctx,
            {"backend_type": "e2b", "source": {"kind": "machine", "machine_id": src_m.machine_id}},
        )
        assert lost_res["error"] == "machine_lost"
        assert lost_res["machine_id"] == src_m.machine_id
        async with pg_database.session() as s:
            events = await repositories.list_thread_events(s, th.thread_id, limit=50)
        assert any(
            ev.event_type == "machine_lost"
            and ev.payload_json.get("machine_id") == src_m.machine_id
            for ev in events
        )
    finally:
        await executor.aclose()


@pytest.mark.asyncio
async def test_pg_runner_preturn_revocation_and_mid_batch_tool_revocation(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P1-4: Durable DB ``ControlSignal(kind='revocation_check')`` evicts pooled credentials
    pre-turn before ``_admit_turn()``, pre-turn admission denial evicts pooled credentials even
    without a control signal, and mid-batch revocation inside a multi-tool built-in turn blocks
    subsequent tool calls while evicting pooled credentials.
    """
    from collections.abc import AsyncIterator, Mapping

    from kaly.egress.router import ActorRef, DeliverInput, MessageContent
    from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
    from kaly.loop.runner import ThreadLoopRunner
    from kaly.spi.plumbing import AdmissionGuard
    from kaly.spi.protocols import (
        AdmissionDeniedError,
        AdmissionRequest,
        AdmissionResult,
        ModelStreamChunk,
    )
    from tests.test_machine_opensol_and_registry import _FakeOpenSolModule, _sample_descriptors

    fake = _FakeOpenSolModule(_sample_descriptors())
    boot_e2b = MachineBackendProfile(
        profile_id="boot_e2b_p14",
        backend="e2b",
        ownership_mode="managed",
        opensol_config={"api_key": "boot-key"},
        daemon_dial=DaemonDialConfig(mode="none"),
    )
    runtime = OpenSolMachineRuntime(profiles={"e2b": boot_e2b}, opensol_module=fake)
    registry = MachineBackendRegistry(opensol_runtime=runtime)
    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "p14_art")

    executed_tools: list[str] = []
    admit_state: dict[str, Any] = {
        "deny_wake": False,
        "deny_renew": False,
        "pool_size_at_wake_admit": None,
        "target_thread_id": "",
    }

    async def _tool_one(ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        executed_tools.append("batch_tool_1")
        # Trigger durable DB revocation_check + renew denial AFTER tool #1 runs!
        admit_state["deny_renew"] = True
        async with pg_database.session() as sig_s:
            await repositories.create_control_signal(
                sig_s,
                thread_id=ctx.thread_id,
                kind="revocation_check",
                payload_json={"reason": "mid_batch_revoked"},
            )
            await sig_s.commit()
        return {"ok": True, "step": args.get("step")}

    async def _tool_two(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        executed_tools.append("batch_tool_2")
        return {"ok": True}

    custom_schemas = [
        {
            "name": "batch_tool_1",
            "description": "First batch tool",
            "parameters": {"type": "object", "properties": {"step": {"type": "integer"}}},
        },
        {
            "name": "batch_tool_2",
            "description": "Second batch tool (must be blocked on mid-batch revocation)",
            "parameters": {"type": "object", "properties": {"step": {"type": "integer"}}},
        },
    ]
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        artifact_store=art_store,
        custom_handlers={"batch_tool_1": _tool_one, "batch_tool_2": _tool_two},
        custom_schemas=custom_schemas,
    )

    try:
        async with pg_database.session() as s:
            rg_a = await repositories.create_resource_group(s, namespace="ns_p14")
            rg_b = await repositories.create_resource_group(s, namespace="ns_p14_b")
            rg_c = await repositories.create_resource_group(s, namespace="ns_p14")
            ch_a = await repositories.create_channel(
                s,
                resource_group_id=rg_a.resource_group_id,
                initial_members=[("user", "u1", "chat_user")],
            )
            th_a = await repositories.create_thread(
                s,
                resource_group_id=rg_a.resource_group_id,
                channel_id=ch_a.channel_id,
                addressing_mode="implicit_default_recipient",
            )
            await s.commit()
        admit_state["target_thread_id"] = th_a.thread_id

        prof_a = MachineBackendProfile(
            profile_id="prof_p14_a",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-p14-a"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        prof_cross = MachineBackendProfile(
            profile_id="prof_p14_cross",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-p14-cross"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        prof_b = MachineBackendProfile(
            profile_id="prof_p14_b",
            backend="e2b",
            ownership_mode="managed",
            opensol_config={"api_key": "key-p14-b"},
            daemon_dial=DaemonDialConfig(mode="none"),
        )
        h_a = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p14_a",
                namespace="ns_p14",
                resource_group_id=rg_a.resource_group_id,
                backend_type="e2b",
                profile=prof_a,
            )
        )
        h_cross = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p14_cross",
                namespace="ns_p14",
                resource_group_id=rg_c.resource_group_id,
                backend_type="e2b",
                profile=prof_cross,
            )
        )
        h_b = await runtime.create(
            MachineCreateSpec(
                machine_id="mc_p14_b",
                namespace="ns_p14_b",
                resource_group_id=rg_b.resource_group_id,
                backend_type="e2b",
                profile=prof_b,
            )
        )
        assert runtime.pool_size == 3

        async with pg_database.session() as s:
            await repositories.create_machine(
                s,
                resource_group_id=rg_c.resource_group_id,
                backend_type="e2b",
                machine_ref=h_cross.to_machine_ref(),
                machine_id=h_cross.machine_id,
                allow_cross_group_mount=True,
            )
            await repositories.mount_machine(
                s,
                thread_id=th_a.thread_id,
                machine_id=h_cross.machine_id,
                alias="cross_p14",
                permissions="ro",
            )
            await s.commit()

        class _ScriptedAdmission:
            async def admit(self, req: AdmissionRequest) -> AdmissionResult:
                if req.purpose == "renew":
                    if admit_state["deny_renew"]:
                        raise AdmissionDeniedError(403, "revoked_mid_batch")
                else:
                    admit_state["pool_size_at_wake_admit"] = runtime.pool_size
                    if admit_state["deny_wake"]:
                        raise AdmissionDeniedError(403, "pre_turn_denied")
                return AdmissionResult(
                    config_hash="cfg_p14",
                    runtime_config={
                        "harness": "pydantic_ai",
                        "model": "mock",
                        "tool_policies": {
                            "batch_tool_1": "allow",
                            "batch_tool_2": "allow",
                        },
                    },
                    ephemeral_credentials={"api_key": "k"},
                )

        gw_mode: dict[str, str] = {"mode": "text"}

        class _ScriptedGateway:
            def stream(
                self,
                *,
                provider_config: Mapping[str, Any],
                credentials: Mapping[str, Any],
                payload: Mapping[str, Any],
            ) -> AsyncIterator[ModelStreamChunk]:
                mode = gw_mode["mode"]

                async def _gen() -> AsyncIterator[ModelStreamChunk]:
                    if mode == "two_tools":
                        yield ModelStreamChunk(
                            kind="tool_call_delta",
                            tool_call_index=0,
                            tool_call_id="tc_p14_1",
                            tool_name="batch_tool_1",
                            arguments_delta=json.dumps({"step": 1}),
                        )
                        yield ModelStreamChunk(
                            kind="tool_call_delta",
                            tool_call_index=1,
                            tool_call_id="tc_p14_2",
                            tool_name="batch_tool_2",
                            arguments_delta=json.dumps({"step": 2}),
                        )
                        yield ModelStreamChunk(
                            kind="usage",
                            usage={"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
                        )
                        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")
                    else:
                        yield ModelStreamChunk(kind="text_delta", text="ok")
                        yield ModelStreamChunk(
                            kind="usage",
                            usage={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                        )
                        yield ModelStreamChunk(kind="done", finish_reason="stop")

                return _gen()

            async def invoke(
                self,
                *,
                provider_config: Mapping[str, Any],
                credentials: Mapping[str, Any],
                payload: Mapping[str, Any],
            ) -> Mapping[str, Any]:
                return {"content": "ok", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

        runner = ThreadLoopRunner(
            database=pg_database,
            redis=redis_client,
            admission_guard=AdmissionGuard(_ScriptedAdmission()),  # type: ignore[arg-type]
            model_gateway=_ScriptedGateway(),  # type: ignore[arg-type]
            egress_gate=egress,
            pending_action_gate=pending_gate,
            tool_executor=tool_executor,
            oar_driver=None,
            machine_registry=registry,
        )

        # (a) Pre-turn DB ControlSignal(kind="revocation_check") evicts rg_a + mounted cross-RG
        #     BEFORE _admit_turn() even when wake admission succeeds, while keeping rg_b cached!
        async with pg_database.session() as s:
            await repositories.create_control_signal(
                s,
                thread_id=th_a.thread_id,
                kind="revocation_check",
                payload_json={"reason": "idle_revocation_check"},
            )
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th_a.thread_id),
                    content=MessageContent(text="hello after idle revocation_check"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed1 = await repositories.claim_pending_threads(
                s, worker_id="wk_p14_a", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert claimed1 and claimed1[0].thread_id == th_a.thread_id
        out_a = await runner.run_turn(th_a.thread_id, claimed1[0].fencing_token)
        assert out_a.status == "completed"
        assert admit_state["pool_size_at_wake_admit"] == 1
        assert runtime.pool_size == 1
        b_creations_1 = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == b_creations_1  # rg_b remained cached!

        # (b) Pre-turn admission denial WITHOUT a revocation_check signal STILL evicts rg_a +
        #     mounted cross-RG while keeping rg_b cached!
        await runtime.inspect(h_a)
        await runtime.inspect(h_cross)
        assert runtime.pool_size == 3
        admit_state["deny_wake"] = True
        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th_a.thread_id),
                    content=MessageContent(text="hello before pre-turn deny"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed2 = await repositories.claim_pending_threads(
                s, worker_id="wk_p14_b", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert claimed2 and claimed2[0].thread_id == th_a.thread_id
        out_b = await runner.run_turn(th_a.thread_id, claimed2[0].fencing_token)
        assert out_b.status == "admission_denied"
        assert out_b.reason == "pre_turn_denied"
        assert runtime.pool_size == 1
        b_creations_2 = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == b_creations_2

        # (c) Multi-tool built-in batch: DB revocation_check inserted during tool #1 MUST evict
        #     rg_a + mounted cross-RG and block tool #2 before execution!
        await runtime.inspect(h_a)
        await runtime.inspect(h_cross)
        assert runtime.pool_size == 3
        admit_state["deny_wake"] = False
        admit_state["deny_renew"] = False
        gw_mode["mode"] = "two_tools"
        executed_tools.clear()

        async with pg_database.session() as s:
            await router.deliver(
                s,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="external_actor", id="u1"),
                    to_actor=ActorRef(kind="thread", id=th_a.thread_id),
                    content=MessageContent(text="run two tools"),
                ),
            )
            await s.commit()
        async with pg_database.session() as s:
            claimed3 = await repositories.claim_pending_threads(
                s, worker_id="wk_p14_c", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert claimed3 and claimed3[0].thread_id == th_a.thread_id
        out_c = await runner.run_turn(th_a.thread_id, claimed3[0].fencing_token)
        assert out_c.status == "admission_denied"
        assert out_c.reason == "revoked_mid_batch"
        assert out_c.steps_executed == 1
        assert out_c.usage.get("total_tokens") == 10
        assert executed_tools == ["batch_tool_1"]
        assert runtime.pool_size == 1
        b_creations_3 = len(fake.backend_creations)
        await runtime.inspect(h_b)
        assert len(fake.backend_creations) == b_creations_3

        # P2-4: Saved checkpoint MUST have state=="complete", include tc1's real tool-return AND
        # tc2's revoked_before_execution return, pass is_provider_valid(), and never produce
        # interrupted_without_observed_result on subsequent repair!
        from kaly.loop.checkpoint import (
            ContinuableSnapshot,
            is_provider_valid,
            repair_interrupted_history,
        )

        async with pg_database.session() as s:
            ckpt = await repositories.get_latest_checkpoint(s, th_a.thread_id)
        assert ckpt is not None
        assert ckpt.state == "complete"
        snap = ContinuableSnapshot.from_dict(ckpt.snapshot_payload)
        assert snap is not None
        assert is_provider_valid(snap.messages)
        tool_returns_by_id = {
            part["tool_call_id"]: part["content"]
            for msg in snap.messages
            for part in (msg.get("parts") or [])
            if part.get("part_kind") == "tool-return"
        }
        assert tool_returns_by_id["tc_p14_1"] == {"ok": True, "step": 1}
        assert tool_returns_by_id["tc_p14_2"] == {"status": "revoked_before_execution"}
        repaired_snap, _notices = await repair_interrupted_history(
            None,
            thread_id=th_a.thread_id,
            expected_token=claimed3[0].fencing_token,
            snapshot=snap,
            unresolved_effects=[],
        )
        assert "interrupted_without_observed_result" not in json.dumps(repaired_snap.to_dict())

        # Preserved GC profiles still allow clean Stage-3 destroy!
        await runtime.destroy(h_a)
        await runtime.destroy(h_cross)
        await runtime.destroy(h_b)
        assert runtime.pool_size == 0
    finally:
        await tool_executor.aclose()
        await registry.aclose()


@pytest.mark.asyncio
async def test_pg_attached_machine_forces_null_keep_awake_tool_and_gateway(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P3-4: Both ``_tool_create_machine`` and Gateway ``POST /v3/resource-groups/{rg}/machines``
    force ``keep_awake_seconds=None`` and ``awake_until=None`` when ``ownership_mode=='attached'``
    (even if the caller supplies ``keep_awake_seconds`` or the backend reply carries an
    ``awake_until``), while preserving keep-awake forwarding & persistence for ``managed``.
    """
    from datetime import timedelta

    from fastapi import FastAPI

    router = MessageRouter(redis_client)
    egress = EgressGate(router=router, redis=redis_client)
    pending_gate = PendingActionGate(database=pg_database, router=router)
    art_store = LocalFsArtifactStore(data_dir=tmp_path / "p34_art")

    create_calls: list[dict[str, Any]] = []
    exec_calls: list[dict[str, Any]] = []
    fork_calls: list[dict[str, Any]] = []

    class _AlwaysReturnsAwakeDispatcher:
        async def create_machine(self, **kwargs: Any) -> dict[str, Any]:
            create_calls.append(dict(kwargs))
            opts = kwargs.get("options") or {}
            mid = str(opts.get("machine_id") or f"m_p34_{len(create_calls)}")
            return {
                "machine_id": mid,
                "machine_ref": json.dumps(
                    {
                        "machine_id": mid,
                        "backend_type": kwargs["backend_type"],
                        "ownership_mode": kwargs["ownership_mode"],
                    }
                ),
                # Deliberately return a non-null awake_until even when keep_awake_seconds=None
                # to prove both tool and gateway strip/ignore awake_until for attached machines!
                "awake_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }

        async def exec_machine(self, **kwargs: Any) -> dict[str, Any]:
            exec_calls.append(dict(kwargs))
            return {
                "exit_code": 0,
                "stdout": "ok\n",
                "stderr": "",
                "timed_out": False,
                "truncated": False,
                "awake_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }

        async def fork_machine(self, **kwargs: Any) -> dict[str, Any]:
            fork_calls.append(dict(kwargs))
            return {
                "machine_id": "m_should_never_fork",
                "machine_ref": json.dumps({"machine_id": "m_should_never_fork"}),
            }

    dispatcher = _AlwaysReturnsAwakeDispatcher()
    executor = KalyRuntimeToolExecutor(
        database=pg_database,
        egress_gate=egress,
        pending_action_gate=pending_gate,
        machine_dispatcher=dispatcher,  # type: ignore[arg-type]
        artifact_store=art_store,
        max_keep_awake_seconds=1800,
    )
    app = FastAPI()
    deps = GatewayDependencies(
        pg_database,
        redis_client,
        machine_dispatcher=dispatcher,  # type: ignore[arg-type]
        artifact_store=art_store,
        max_keep_awake_seconds=1800,
    )
    register_gateway(app, deps)

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_p34")
            ch = await repositories.create_channel(s, resource_group_id=rg.resource_group_id)
            th = await repositories.create_thread(
                s, resource_group_id=rg.resource_group_id, channel_id=ch.channel_id
            )
            await s.commit()

        ctx = TunnelContext(
            tunnel_id="tun_p34",
            namespace="ns_p34",
            resource_group_id=rg.resource_group_id,
            thread_id=th.thread_id,
            machine_id="mc_p34_host",
            turn_id="turn_p34",
            fencing_token=th.fencing_token,
            tool_policies={"create_machine": "allow"},
        )

        # 1. Agent tool: attached machine with keep_awake_seconds=600 -> None forwarded & persisted!
        tool_att = await executor._tool_create_machine(
            ctx,
            {
                "backend_type": "ssh",
                "ownership_mode": "attached",
                "keep_awake_seconds": 600,
            },
        )
        assert create_calls[-1]["keep_awake_seconds"] is None
        assert tool_att["ownership_mode"] == "attached"
        assert tool_att["awake_until"] is None
        async with pg_database.session() as s:
            att_row = await repositories.get_machine(s, tool_att["machine_id"])
            assert att_row is not None
            assert att_row.ownership_mode == "attached"
            assert att_row.awake_until is None

        # Discriminating positive control: managed machine DOES forward & persist keep_awake!
        tool_mng = await executor._tool_create_machine(
            ctx,
            {
                "backend_type": "e2b",
                "ownership_mode": "managed",
                "keep_awake_seconds": 600,
            },
        )
        assert create_calls[-1]["keep_awake_seconds"] == 600
        assert tool_mng["awake_until"] is not None
        async with pg_database.session() as s:
            mng_row = await repositories.get_machine(s, tool_mng["machine_id"])
            assert mng_row is not None
            assert mng_row.awake_until is not None

        # 2. Gateway POST /v3/resource-groups/{rg}/machines: attached -> None forwarded & persisted!
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://kaly.test",
        ) as client:
            gw_att = await client.post(
                f"/v3/resource-groups/{rg.resource_group_id}/machines",
                json={
                    "backend_type": "ssh",
                    "ownership_mode": "attached",
                    "keep_awake_seconds": 600,
                },
            )
            assert gw_att.status_code == 201
            gw_att_data = gw_att.json()
            assert create_calls[-1]["keep_awake_seconds"] is None
            assert gw_att_data["ownership_mode"] == "attached"
            assert gw_att_data["awake_until"] is None
            async with pg_database.session() as s:
                gw_att_row = await repositories.get_machine(s, gw_att_data["machine_id"])
                assert gw_att_row is not None
                assert gw_att_row.ownership_mode == "attached"
                assert gw_att_row.awake_until is None

            # Discriminating positive control on Gateway: managed forwards & persists keep_awake!
            gw_mng = await client.post(
                f"/v3/resource-groups/{rg.resource_group_id}/machines",
                json={
                    "backend_type": "e2b",
                    "ownership_mode": "managed",
                    "keep_awake_seconds": 600,
                },
            )
            assert gw_mng.status_code == 201
            gw_mng_data = gw_mng.json()
            assert create_calls[-1]["keep_awake_seconds"] == 600
            assert gw_mng_data["awake_until"] is not None
            async with pg_database.session() as s:
                gw_mng_row = await repositories.get_machine(s, gw_mng_data["machine_id"])
                assert gw_mng_row is not None
                assert gw_mng_row.awake_until is not None

            # 3. P1-3: Gateway POST /v3/machines/{id}/exec with keep_awake_seconds=600 on an
            #    attached machine MUST forward keep_awake_seconds=None, strip awake_until, and
            #    NEVER persist awake_until in PG (even when dispatcher returns awake_until)!
            gw_exec_att = await client.post(
                f"/v3/machines/{gw_att_data['machine_id']}/exec",
                json={"cmd": ["echo", "hi"], "keep_awake_seconds": 600},
            )
            assert gw_exec_att.status_code == 200
            assert exec_calls[-1]["keep_awake_seconds"] is None
            assert "awake_until" not in gw_exec_att.json()
            async with pg_database.session() as s:
                att_after_exec = await repositories.get_machine(s, gw_att_data["machine_id"])
                assert att_after_exec is not None
                assert att_after_exec.awake_until is None

            # Discriminating positive control: managed exec DOES forward & persist awake_until!
            gw_exec_mng = await client.post(
                f"/v3/machines/{gw_mng_data['machine_id']}/exec",
                json={"cmd": ["echo", "hi"], "keep_awake_seconds": 600},
            )
            assert gw_exec_mng.status_code == 200
            assert exec_calls[-1]["keep_awake_seconds"] == 600
            assert gw_exec_mng.json().get("awake_until") is not None

            # 4. P1-3: Gateway POST /v3/machines/{id}/fork AND create(source.kind="machine")
            #    MUST reject attached sources fail-closed with 400 unsupported without dispatching!
            fork_calls_before = len(fork_calls)
            gw_fork_att = await client.post(
                f"/v3/machines/{gw_att_data['machine_id']}/fork",
                json={"fidelity": "auto"},
            )
            assert gw_fork_att.status_code == 400
            assert gw_fork_att.json()["code"] == "unsupported"
            gw_create_from_att = await client.post(
                f"/v3/resource-groups/{rg.resource_group_id}/machines",
                json={
                    "backend_type": "ssh",
                    "ownership_mode": "managed",
                    "source": {
                        "kind": "machine",
                        "machine_id": gw_att_data["machine_id"],
                        "fidelity": "auto",
                    },
                },
            )
            assert gw_create_from_att.status_code == 400
            assert gw_create_from_att.json()["code"] == "unsupported"
            assert len(fork_calls) == fork_calls_before

        # 5. P1-3: LocalMachineCommandDispatcher.exec_machine(..., ownership_mode="attached")
        #    creates ZERO KeepAwakeManager leases and omits awake_until; fork_machine rejects
        #    attached sources with 400 unsupported!
        from tests.test_machine_opensol_and_registry import _FakeOpenSolModule, _sample_descriptors

        fake_rpc = _FakeOpenSolModule(_sample_descriptors())
        rt_rpc = OpenSolMachineRuntime(
            profiles={
                "ssh": MachineBackendProfile(
                    profile_id="ssh-att-p13",
                    backend="ssh",
                    ownership_mode="attached",
                    opensol_config={"destination": "u@h"},
                    daemon_dial=DaemonDialConfig(mode="none"),
                )
            },
            opensol_module=fake_rpc,
        )
        reg_rpc = MachineBackendRegistry(opensol_runtime=rt_rpc)
        ka_rpc = KeepAwakeManager()
        local_disp = LocalMachineCommandDispatcher(registry=reg_rpc, keep_awake_manager=ka_rpc)
        try:
            att_h = await rt_rpc.create(
                MachineCreateSpec(
                    machine_id="m_local_att_p13",
                    namespace="ns_p34",
                    resource_group_id=rg.resource_group_id,
                    backend_type="ssh",
                    ownership_mode="attached",
                )
            )
            exec_res = await local_disp.exec_machine(
                machine_id=att_h.machine_id,
                machine_ref=att_h.to_machine_ref(),
                backend_type="ssh",
                ownership_mode="attached",
                cmd=["echo", "hello"],
                keep_awake_seconds=600,
            )
            assert exec_res["exit_code"] == 0
            assert "awake_until" not in exec_res
            assert "keep_awake_supported" not in exec_res
            assert ka_rpc.get_state(att_h.machine_id) is None
            assert not ka_rpc.is_awake(att_h.machine_id)
            assert ka_rpc.tracked_lock_count == 0

            with pytest.raises(GatewayHTTPError) as att_fork_err:
                await local_disp.fork_machine(
                    source_machine_id=att_h.machine_id,
                    source_machine_ref=att_h.to_machine_ref(),
                    source_backend_type="ssh",
                    source_ownership_mode="attached",
                    target_resource_group_id=rg.resource_group_id,
                    target_namespace="ns_p34",
                )
            assert att_fork_err.value.status_code == 400
            assert att_fork_err.value.code == "unsupported"
        finally:
            await ka_rpc.aclose()
            await reg_rpc.aclose()
    finally:
        await executor.aclose()


@pytest.mark.asyncio
async def test_pg_omitted_ownership_mode_attached_snapshot_and_exec_awake_preservation(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """P2-3: Omitted ownership_mode honors embedded 'attached', attached snapshots fail closed
    before custom backends/RPC, and exec without keep_awake_seconds preserves managed awake_until.
    """
    from datetime import timedelta

    from fastapi import FastAPI

    from kaly.gateway.machine_dispatch import (
        MachineRpcRequest,
        MachineRpcResponse,
        RedisMachineCommandDispatcher,
        machine_rpc_reply_key,
    )
    from kaly.machine import project_machine_capabilities
    from kaly.storage.ids import new_id
    from kaly.worker.machine_rpc import MachineRpcWorker

    # 1. Custom MachineBackend recording destroy/detach/fork/snapshot invocations
    backend_calls: dict[str, int] = {"destroy": 0, "detach": 0, "fork": 0, "snapshot": 0}

    class _CustomTrackingBackend:
        backend_type = "custom_track"

        def capabilities(self) -> Any:
            return project_machine_capabilities(
                {"backend_name": "custom_track"},
                profile=MachineBackendProfile(
                    profile_id="custom-track",
                    backend="custom_track",
                    ownership_mode="attached",
                    daemon_dial=DaemonDialConfig(mode="none"),
                ),
            )

        async def destroy(self, _handle: MachineHandle) -> None:
            backend_calls["destroy"] += 1

        async def detach(self, _handle: MachineHandle) -> None:
            backend_calls["detach"] += 1

        async def fork_machine(self, *_args: Any, **_kwargs: Any) -> Any:
            backend_calls["fork"] += 1
            raise AssertionError("fork_machine must not be called on attached handle")

        async def create_snapshot(self, *_args: Any, **_kwargs: Any) -> Any:
            backend_calls["snapshot"] += 1
            raise AssertionError("create_snapshot must not be called on attached handle")

        async def aclose(self) -> None:
            return None

    reg = MachineBackendRegistry()
    reg.register(_CustomTrackingBackend())  # type: ignore[arg-type]
    ka = KeepAwakeManager()
    local_disp = LocalMachineCommandDispatcher(
        registry=reg, keep_awake_manager=ka, database=pg_database
    )

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_p23")
        att_handle = MachineHandle(
            machine_id="m_p23_att",
            backend_type="custom_track",
            namespace="ns_p23",
            resource_group_id=rg.resource_group_id,
            ownership_mode="attached",
        )
        att_ref_str = att_handle.to_machine_ref()
        await repositories.create_machine(
            s,
            resource_group_id=rg.resource_group_id,
            backend_type="custom_track",
            ownership_mode="attached",
            machine_ref=att_ref_str,
            machine_id=att_handle.machine_id,
        )
        await s.commit()

    rpc_queue = f"kaly:test:p23:rpc:{new_id('q')}"
    rpc_worker = MachineRpcWorker(
        redis=redis_client,
        dispatcher=local_disp,
        registry=reg,
        request_queue=rpc_queue,
        blpop_timeout_seconds=1,
    )
    rpc_worker.start()

    async def _send_raw_rpc(method: Any, payload: dict[str, Any]) -> MachineRpcResponse:
        req = MachineRpcRequest(request_id=new_id("mrpc"), method=method, payload=payload)
        reply_key = machine_rpc_reply_key(req.request_id)
        await redis_client.raw.rpush(rpc_queue, req.to_json())  # type: ignore[misc]
        raw_reply = await redis_client.raw.blpop([reply_key], timeout=5)  # type: ignore[misc]
        assert raw_reply is not None
        return MachineRpcResponse.from_json(raw_reply[1])

    try:
        # (a) LocalMachineCommandDispatcher with OMITTED ownership_mode honors embedded 'attached'
        retire_res = await local_disp.retire_machine(
            machine_id=att_handle.machine_id,
            machine_ref=att_ref_str,
            backend_type="custom_track",
        )
        assert retire_res["detached"] is True
        assert retire_res["destroyed"] is False
        assert backend_calls["detach"] == 1
        assert backend_calls["destroy"] == 0

        with pytest.raises(GatewayHTTPError) as fork_exc:
            await local_disp.fork_machine(
                source_machine_id=att_handle.machine_id,
                source_machine_ref=att_ref_str,
                source_backend_type="custom_track",
                target_resource_group_id=rg.resource_group_id,
                target_namespace="ns_p23",
            )
        assert fork_exc.value.status_code == 400
        assert fork_exc.value.code == "unsupported"
        assert backend_calls["fork"] == 0

        # Attached create_snapshot fails closed BEFORE backend.create_snapshot
        for explicit_mode in (None, "attached"):
            kwargs: dict[str, Any] = {
                "machine_id": att_handle.machine_id,
                "machine_ref": att_ref_str,
                "backend_type": "custom_track",
            }
            if explicit_mode is not None:
                kwargs["ownership_mode"] = explicit_mode
            with pytest.raises(GatewayHTTPError) as snap_exc:
                await local_disp.create_snapshot(**kwargs)
            assert snap_exc.value.status_code == 400
            assert snap_exc.value.code == "unsupported"
        assert backend_calls["snapshot"] == 0

        # (b) MachineRpcWorker over Redis preserves omitted ownership_mode / source_ownership_mode
        rpc_retire = await _send_raw_rpc(
            "retire_machine",
            {
                "machine_id": att_handle.machine_id,
                "machine_ref": att_ref_str,
                "backend_type": "custom_track",
            },
        )
        assert rpc_retire.ok is True
        assert rpc_retire.result is not None
        assert rpc_retire.result["detached"] is True
        assert backend_calls["detach"] == 2
        assert backend_calls["destroy"] == 0

        rpc_fork = await _send_raw_rpc(
            "fork_machine",
            {
                "source_machine_id": att_handle.machine_id,
                "source_machine_ref": att_ref_str,
                "source_backend_type": "custom_track",
                "target_resource_group_id": rg.resource_group_id,
                "target_namespace": "ns_p23",
            },
        )
        assert rpc_fork.ok is False
        assert rpc_fork.error is not None
        assert rpc_fork.error.status_code == 400
        assert rpc_fork.error.code == "unsupported"
        assert backend_calls["fork"] == 0

        rpc_snap = await _send_raw_rpc(
            "create_snapshot",
            {
                "machine_id": att_handle.machine_id,
                "machine_ref": att_ref_str,
                "backend_type": "custom_track",
            },
        )
        assert rpc_snap.ok is False
        assert rpc_snap.error is not None
        assert rpc_snap.error.status_code == 400
        assert rpc_snap.error.code == "unsupported"
        assert backend_calls["snapshot"] == 0

        # (c) P3-3: RedisMachineCommandDispatcher directly with OMITTED ownership_mode /
        #     source_ownership_mode preserves embedded 'attached' end-to-end across Redis RPC!
        redis_disp = RedisMachineCommandDispatcher(
            redis_client, request_queue=rpc_queue, default_timeout_seconds=5.0
        )
        rd_retire = await redis_disp.retire_machine(
            machine_id=att_handle.machine_id,
            machine_ref=att_ref_str,
            backend_type="custom_track",
        )
        assert rd_retire["detached"] is True
        assert rd_retire["destroyed"] is False
        assert backend_calls["detach"] == 3
        assert backend_calls["destroy"] == 0

        with pytest.raises(GatewayHTTPError) as rd_fork_exc:
            await redis_disp.fork_machine(
                source_machine_id=att_handle.machine_id,
                source_machine_ref=att_ref_str,
                source_backend_type="custom_track",
                target_resource_group_id=rg.resource_group_id,
                target_namespace="ns_p23",
            )
        assert rd_fork_exc.value.status_code == 400
        assert rd_fork_exc.value.code == "unsupported"
        assert backend_calls["fork"] == 0

        with pytest.raises(GatewayHTTPError) as rd_snap_exc:
            await redis_disp.create_snapshot(
                machine_id=att_handle.machine_id,
                machine_ref=att_ref_str,
                backend_type="custom_track",
            )
        assert rd_snap_exc.value.status_code == 400
        assert rd_snap_exc.value.code == "unsupported"
        assert backend_calls["snapshot"] == 0
    finally:
        await rpc_worker.stop()
        await ka.aclose()
        await reg.aclose()

    # 2. Gateway PG checks:
    #    (i) POST /v3/machines/{att_id}/snapshots fails closed BEFORE calling dispatcher
    #    (ii) POST /v3/machines/{mng_id}/exec WITHOUT keep_awake_seconds preserves existing
    #         managed awake_until even when dispatcher returns {"awake_until": None}
    gw_snap_calls = 0

    class _NullAwakeExecDispatcher:
        async def create_snapshot(self, **_kwargs: Any) -> dict[str, Any]:
            nonlocal gw_snap_calls
            gw_snap_calls += 1
            return {"snapshot_ref": "artifact://should-not-happen"}

        async def exec_machine(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "exit_code": 0,
                "stdout": "ok\n",
                "stderr": "",
                "timed_out": False,
                "truncated": False,
                "awake_until": None,
            }

    future_awake = (datetime.now(UTC) + timedelta(minutes=30)).replace(microsecond=0)
    async with pg_database.session() as s:
        mng_row = await repositories.create_machine(
            s,
            resource_group_id=rg.resource_group_id,
            backend_type="e2b",
            ownership_mode="managed",
            machine_ref=json.dumps({"v": 1, "ownership_mode": "managed"}),
            machine_id="m_p23_mng",
        )
        await repositories.update_machine_keep_awake(
            s, mng_row.machine_id, awake_until=future_awake
        )
        await s.commit()

    app = FastAPI()
    deps = GatewayDependencies(
        pg_database,
        redis_client,
        machine_dispatcher=_NullAwakeExecDispatcher(),  # type: ignore[arg-type]
        artifact_store=LocalFsArtifactStore(data_dir=tmp_path / "p23_art"),
        max_keep_awake_seconds=1800,
    )
    register_gateway(app, deps)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://kaly.test",
    ) as client:
        # Attached snapshot fails closed 400 unsupported BEFORE dispatcher RPC
        snap_resp = await client.post(
            f"/v3/machines/{att_handle.machine_id}/snapshots",
            json={"fidelity": "auto"},
        )
        assert snap_resp.status_code == 400
        assert snap_resp.json()["code"] == "unsupported"
        assert gw_snap_calls == 0

        # Managed exec WITHOUT keep_awake_seconds preserves existing DB awake_until
        exec_resp = await client.post(
            f"/v3/machines/{mng_row.machine_id}/exec",
            json={"cmd": ["echo", "keep"]},
        )
        assert exec_resp.status_code == 200
        async with pg_database.session() as s:
            reloaded = await repositories.get_machine(s, mng_row.machine_id)
            assert reloaded is not None
            assert reloaded.awake_until == future_awake

        # P3-3: Managed exec WITH keep_awake_seconds=0 clears persisted awake_until in PG!
        exec_clear_resp = await client.post(
            f"/v3/machines/{mng_row.machine_id}/exec",
            json={"cmd": ["echo", "clear"], "keep_awake_seconds": 0},
        )
        assert exec_clear_resp.status_code == 200
        async with pg_database.session() as s:
            cleared = await repositories.get_machine(s, mng_row.machine_id)
            assert cleared is not None
            assert cleared.awake_until is None
