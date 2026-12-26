"""Comprehensive Slice 1 test suite for standalone ``Switchboard v1`` & Thread/Channel decoupling.

Covers:
1. Strict AST & packaging isolation:
   - ``kaly.switchboard.*`` has zero imports of ``kaly.loop``, ``kaly.member``,
     ``kaly.egress``, or ``kaly.channel_switchboard``.
   - ``kaly.loop.*`` has zero imports of ``Channel``, ``ChannelMember``,
     ``ChannelMessage``, ``ChannelMemberService``, ``MessageRouter``, ``kaly.egress``,
     ``kaly.member``, or ``kaly.channel_switchboard``.
   - ``packages/kaly_member`` and ``apps/kapy/backend`` have zero imports of
     ``kaly``, ``kapy_integration``, or ``opensol``; ``kapy-backend.Dockerfile``
     and ``packages/kapy_integration/pyproject.toml`` preserve dependency boundaries.
2. Reversible Alembic migration ``0004 -> 0005 -> 0004 -> head`` on populated tables
   plus ``alembic check``.
3. 4-Law ``Priority × Timeline`` scheduler invariants (Law 1/4 out-of-order disclosure,
   Law 2 intra-source causal prefix promotion on run boundary & mid-run high steer,
   Law 3 ``low_max_defer_seconds`` deadline aging, Tier B ``coalesce_low`` True vs False).
4. Bounded intra-lease continuation loop (``max_contiguous_runs_per_lease``) with
   lease renewal, Tier B continuation, and fair yield via ``WAKE_CHANNEL``.
5. Channel <-> Switchboard v1 adapter rules: ``wake_priority``, ``priority_hint``
   authorization (``user``/``moderator`` only for ``high``; unconditional ``low``),
   and ``ambient_delivery`` (``context_on_wake`` | ``low`` | ``none``).
6. Zero-``Channel`` direct ``Thread`` mode end-to-end across HTTP
   (``/v3/switchboard/*``, ``/v3/threads/{id}/{inbox,poll,withdraw,events?turn_id=}``),
   ``ThreadLoopRunner`` -> ``DirectSwitchboardSink``, and ``WS /v3/stream``
   ``switchboard_reply`` live delivery with zero rows in ``kaly_channels``.
"""

from __future__ import annotations

import ast
import asyncio
import json
import socket
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from alembic import command as alembic_command
from fastapi import FastAPI
from sqlmodel import col, select
from websockets.asyncio.client import connect as ws_connect

from kaly.egress.router import ActorRef, DeliverInput, MessageContent
from kaly.gateway import GatewayDependencies, register_gateway
from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from kaly.loop.runner import ThreadLoopRunner
from kaly.loop.tools import KalyRuntimeToolExecutor
from kaly.spi.plumbing import AdmissionGuard
from kaly.spi.protocols import AdmissionRequest, AdmissionResult, ModelStreamChunk
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import BadRequestError, ForbiddenError
from kaly.storage.models import Channel, SwitchboardInboxItem
from kaly.storage.redis import WAKE_CHANNEL, RedisClient, thread_control_key
from kaly.switchboard.models import SwitchboardEnqueueInput

from .conftest import make_alembic_config, make_switchboard_stack

KALY_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
KALY_SRC = KALY_SRC_ROOT / "kaly"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _collect_ast_imports(
    py_file: Path, *, src_root: Path = KALY_SRC_ROOT
) -> tuple[set[str], set[str]]:
    """Return ``(resolved_module_paths, imported_names)`` including relative imports."""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    rel_parts = list(py_file.relative_to(src_root).with_suffix("").parts)
    if rel_parts and rel_parts[-1] == "__init__":
        pkg_parts = rel_parts[:-1]
    else:
        pkg_parts = rel_parts[:-1]

    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
                names.add(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            base_module = node.module or ""
            if node.level > 0:
                up = node.level - 1
                prefix = pkg_parts[:-up] if up > 0 else list(pkg_parts)
                resolved_parts = [*prefix, *[p for p in base_module.split(".") if p]]
                resolved = ".".join(resolved_parts)
            else:
                resolved = base_module
            if resolved:
                modules.add(resolved)
            for alias in node.names:
                names.add(alias.name)
                if resolved:
                    modules.add(f"{resolved}.{alias.name}")
    return modules, names


@asynccontextmanager
async def _run_gateway_server(app: FastAPI) -> AsyncGenerator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started, "uvicorn test server failed to start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with suppress(Exception):
            await asyncio.wait_for(task, timeout=5.0)
        sock.close()


class _ScriptedTextGateway:
    """Minimal ``StreamingModelGateway`` returning scripted text replies per invocation."""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        del provider_config, credentials
        idx = len(self.calls)
        self.calls.append(json.loads(json.dumps(payload)))
        reply = self._replies[min(idx, len(self._replies) - 1)]

        async def _gen() -> AsyncIterator[ModelStreamChunk]:
            yield ModelStreamChunk(kind="text_delta", text=reply)
            yield ModelStreamChunk(
                kind="usage",
                usage={"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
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
        del provider_config, credentials, payload
        return {"content": "ok", "tool_calls": [], "usage": {}, "finish_reason": "stop"}


class _StaticAdmission:
    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        del request
        return AdmissionResult(
            config_hash="cfg_sb_v1",
            runtime_config={"provider": {"type": "openai", "model": "gpt-4o-mini"}},
            ephemeral_credentials={"api_key": "sk-sb"},
        )


# ---------------------------------------------------------------------------
# 1. Strict AST & Packaging Isolation Tests (Constraint #3)
# ---------------------------------------------------------------------------


def test_ast_import_collector_resolves_relative_imports(tmp_path: Path) -> None:
    """Verify ``_collect_ast_imports`` resolves ``node.level > 0`` relative imports."""
    sample = tmp_path / "kaly" / "switchboard" / "probe.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "from ..loop.wake_hook import ThreadWakeHook\n"
        "from .. import egress\n"
        "from .models import SwitchboardEnqueueInput\n",
        encoding="utf-8",
    )
    modules, names = _collect_ast_imports(sample, src_root=tmp_path)
    assert "kaly.loop.wake_hook" in modules
    assert "kaly.loop.wake_hook.ThreadWakeHook" in modules
    assert "kaly.egress" in modules
    assert "kaly.switchboard.models" in modules
    assert {"ThreadWakeHook", "egress", "SwitchboardEnqueueInput"}.issubset(names)


def test_ast_switchboard_package_isolation() -> None:
    """``kaly/switchboard/`` has zero imports of ``kaly.loop``, ``kaly.member``, or egress;
    ``kaly/egress/router.py`` has zero imports of ``kaly.loop``."""
    sb_dir = KALY_SRC / "switchboard"
    py_files = sorted(sb_dir.rglob("*.py"))
    assert py_files, f"No Python files found under {sb_dir}"

    forbidden_prefixes = (
        "kaly.loop",
        "kaly.member",
        "kaly.egress.router",
        "kaly.egress",
        "kaly.channel_switchboard",
    )
    for py_file in py_files:
        modules, _ = _collect_ast_imports(py_file)
        for mod in modules:
            for prefix in forbidden_prefixes:
                assert mod != prefix and not mod.startswith(f"{prefix}."), (
                    f"Forbidden Switchboard import '{mod}' in {py_file}"
                )

    router_modules, _ = _collect_ast_imports(KALY_SRC / "egress" / "router.py")
    for mod in router_modules:
        assert mod != "kaly.loop" and not mod.startswith("kaly.loop."), (
            f"Forbidden kaly.loop import '{mod}' in egress/router.py"
        )


def test_ast_thread_loop_kernel_channel_decoupling() -> None:
    """``kaly/loop/`` and ``kaly/transport/runtime_mcp.py`` have zero Channel/Router imports."""
    loop_dir = KALY_SRC / "loop"
    runtime_mcp = KALY_SRC / "transport" / "runtime_mcp.py"
    py_files = [*sorted(loop_dir.rglob("*.py")), runtime_mcp]
    assert py_files and runtime_mcp.exists()

    forbidden_names = {
        "Channel",
        "ChannelMember",
        "ChannelMessage",
        "ChannelMemberService",
        "MessageRouter",
    }
    forbidden_prefixes = (
        "kaly.egress",
        "kaly.member",
        "kaly.channel_switchboard",
    )
    for py_file in py_files:
        modules, names = _collect_ast_imports(py_file)
        leaked_names = names & forbidden_names
        assert not leaked_names, f"Forbidden Channel/Router symbols {leaked_names} in {py_file}"
        for mod in modules:
            for prefix in forbidden_prefixes:
                assert mod != prefix and not mod.startswith(f"{prefix}."), (
                    f"Forbidden Thread-kernel import '{mod}' in {py_file}"
                )


# ---------------------------------------------------------------------------
# 2. Reversible Alembic Migration 0004 -> 0005 -> 0004 -> head on Populated DB
# ---------------------------------------------------------------------------


def test_alembic_0005_populated_rows_upgrade_downgrade_and_check_roundtrip(pg_url: str) -> None:
    """Verify 0004 -> 0005 -> 0004 -> head preserves data, backfills Switchboard, and checks."""
    cfg = make_alembic_config(pg_url)
    alembic_command.downgrade(cfg, "0004_member_plane_and_callbacks")

    sync_engine = sa.create_engine(pg_url)
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_resource_groups "
                    "(resource_group_id, namespace, status, credit_pool_group_id) "
                    "VALUES ('rg_m5', 'ns_m5', 'active', 'rg_m5')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_threads "
                    "(thread_id, resource_group_id, namespace, status) VALUES "
                    "('th_m5', 'rg_m5', 'ns_m5', 'idle'), "
                    "('th_m5_arch', 'rg_m5', 'ns_m5', 'archived')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channels "
                    "(channel_id, resource_group_id, namespace, status, dispatch_policy, last_seq) "
                    "VALUES "
                    "('ch_m5_rw', 'rg_m5', 'ns_m5', 'active', 'targeted', 2), "
                    "('ch_m5_ro', 'rg_m5', 'ns_m5', 'active', 'targeted', 0), "
                    "('ch_m5_arch', 'rg_m5', 'ns_m5', 'archived', 'targeted', 0)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channel_members "
                    "(channel_id, actor_kind, actor_id, thread_id, role, auto_wake) VALUES "
                    "('ch_m5_rw', 'thread', 'th_m5', 'th_m5', 'member', true), "
                    "('ch_m5_ro', 'thread', 'th_m5', 'th_m5', 'observer', false), "
                    "('ch_m5_arch', 'thread', 'th_m5', 'th_m5', 'member', true), "
                    "('ch_m5_rw', 'thread', 'th_m5_arch', 'th_m5_arch', 'member', true)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_channel_messages "
                    "(message_id, channel_id, seq, from_kind, from_id, body_text) VALUES "
                    "('msg_m5_1', 'ch_m5_rw', 1, 'user', 'alice', 'pending 0004 msg 1'), "
                    "('msg_m5_2', 'ch_m5_rw', 2, 'user', 'alice', 'pending 0004 msg 2')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_inbox_deliveries "
                    "(delivery_id, target_thread_id, channel_message_id, status, created_at) "
                    "VALUES "
                    "('dlv_m5_1', 'th_m5', 'msg_m5_1', 'pending', '2026-12-25T00:00:01+00:00'), "
                    "('dlv_m5_2', 'th_m5', 'msg_m5_2', 'pending', '2026-12-25T00:00:02+00:00')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_thread_checkpoints "
                    "(checkpoint_id, thread_id, checkpoint_seq, state, locality, "
                    "last_transcript_event_seq, snapshot_payload, harness_type, config_hash) "
                    "VALUES ('ck_m5', 'th_m5', 1, 'complete', 'control_plane', 2, '{}', "
                    "'pydantic_ai', 'h_m5')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO kaly_thread_events "
                    "(event_id, thread_id, seq, event_type, payload_json) VALUES "
                    "('ev_m5_1', 'th_m5', 1, 'transcript_input', :p1), "
                    "('ev_m5_2', 'th_m5', 2, 'transcript_output', :p2)"
                ),
                {
                    "p1": json.dumps({"channel_id": "ch_m5_rw", "text": "hello from 0004"}),
                    "p2": json.dumps({"channel_id": "ch_m5_rw", "text": "reply from 0004"}),
                },
            )

        # Upgrade 0004 -> 0005 on populated tables.
        alembic_command.upgrade(cfg, "0005_switchboard_v1_trajectory")

        with sync_engine.begin() as conn:
            insp = sa.inspect(conn)
            tables = set(insp.get_table_names())
            assert "kaly_inbox_deliveries" not in tables
            assert {
                "kaly_switchboard_endpoints",
                "kaly_switchboard_sources",
                "kaly_switchboard_inbox",
            }.issubset(tables)

            ep_row = conn.execute(
                sa.text(
                    "SELECT status, protocol_version, last_inbox_seq "
                    "FROM kaly_switchboard_endpoints WHERE endpoint_id = 'thread:th_m5'"
                )
            ).one()
            assert ep_row == ("active", "v1", 2)

            # Archived thread backfills as retired endpoint with zero sources!
            ep_arch = conn.execute(
                sa.text(
                    "SELECT status, last_inbox_seq "
                    "FROM kaly_switchboard_endpoints WHERE endpoint_id = 'thread:th_m5_arch'"
                )
            ).one()
            assert ep_arch == ("retired", 0)
            arch_srcs = conn.execute(
                sa.text(
                    "SELECT source_id FROM kaly_switchboard_sources "
                    "WHERE endpoint_id = 'thread:th_m5_arch'"
                )
            ).all()
            assert arch_srcs == []

            # Active thread excludes archived ch_m5_arch from source backfill!
            src_rows = {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    sa.text(
                        "SELECT source_id, writable, sink_kind "
                        "FROM kaly_switchboard_sources WHERE endpoint_id = 'thread:th_m5'"
                    )
                ).all()
            }
            assert src_rows == {
                "channel:ch_m5_rw": (True, "channel"),
                "channel:ch_m5_ro": (False, "channel"),
            }

            cm_row = conn.execute(
                sa.text(
                    "SELECT wake_priority, ambient_delivery FROM kaly_channel_members "
                    "WHERE channel_id = 'ch_m5_rw' AND actor_id = 'th_m5'"
                )
            ).one()
            assert cm_row == ("normal", "context_on_wake")

            inb_rows = [
                tuple(r)
                for r in conn.execute(
                    sa.text(
                        "SELECT inbox_seq, source_id, external_message_id, status, priority "
                        "FROM kaly_switchboard_inbox WHERE endpoint_id = 'thread:th_m5' "
                        "ORDER BY inbox_seq ASC"
                    )
                ).all()
            ]
            assert inb_rows == [
                (1, "channel:ch_m5_rw", "msg_m5_1", "pending", "normal"),
                (2, "channel:ch_m5_rw", "msg_m5_2", "pending", "normal"),
            ]

            last_folded = conn.execute(
                sa.text(
                    "SELECT last_folded_event_seq FROM kaly_thread_checkpoints "
                    "WHERE checkpoint_id = 'ck_m5'"
                )
            ).scalar_one()
            assert last_folded == 2

            ev_types = [
                r[0]
                for r in conn.execute(
                    sa.text(
                        "SELECT event_type FROM kaly_thread_events "
                        "WHERE thread_id = 'th_m5' ORDER BY seq ASC"
                    )
                ).all()
            ]
            assert ev_types == ["input_ingested", "reply_committed"]

        # Downgrade 0005 -> 0004 reverses renames and restores kaly_inbox_deliveries.
        alembic_command.downgrade(cfg, "0004_member_plane_and_callbacks")

        with sync_engine.begin() as conn:
            insp_down = sa.inspect(conn)
            tables_down = set(insp_down.get_table_names())
            assert "kaly_inbox_deliveries" in tables_down
            assert "kaly_switchboard_endpoints" not in tables_down

            restored_seq = conn.execute(
                sa.text(
                    "SELECT last_transcript_event_seq FROM kaly_thread_checkpoints "
                    "WHERE checkpoint_id = 'ck_m5'"
                )
            ).scalar_one()
            assert restored_seq == 2

            ev_types_down = [
                r[0]
                for r in conn.execute(
                    sa.text(
                        "SELECT event_type FROM kaly_thread_events "
                        "WHERE thread_id = 'th_m5' ORDER BY seq ASC"
                    )
                ).all()
            ]
            assert ev_types_down == ["transcript_input", "transcript_output"]

        alembic_command.upgrade(cfg, "head")
        alembic_command.check(cfg)
    finally:
        sync_engine.dispose()
        alembic_command.upgrade(cfg, "head")
        cleanup = sa.create_engine(pg_url)
        try:
            with cleanup.begin() as conn:
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_switchboard_inbox "
                        "WHERE endpoint_id IN ('thread:th_m5', 'thread:th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_switchboard_sources "
                        "WHERE endpoint_id IN ('thread:th_m5', 'thread:th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_switchboard_endpoints "
                        "WHERE endpoint_id IN ('thread:th_m5', 'thread:th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_thread_events "
                        "WHERE thread_id IN ('th_m5', 'th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_thread_checkpoints "
                        "WHERE thread_id IN ('th_m5', 'th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_channel_messages "
                        "WHERE channel_id IN ('ch_m5_rw', 'ch_m5_ro', 'ch_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_channel_members "
                        "WHERE channel_id IN ('ch_m5_rw', 'ch_m5_ro', 'ch_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_threads WHERE thread_id IN ('th_m5', 'th_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_channels "
                        "WHERE channel_id IN ('ch_m5_rw', 'ch_m5_ro', 'ch_m5_arch')"
                    )
                )
                conn.execute(
                    sa.text(
                        "DELETE FROM kaly_resource_groups WHERE resource_group_id = 'rg_m5'"
                    )
                )
        finally:
            cleanup.dispose()


# ---------------------------------------------------------------------------
# 3. 4-Law Priority × Timeline Scheduler Invariants
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switchboard_four_laws_ordering_causal_prefix_deadline_aging_and_coalescing(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Prove all 4 Switchboard v1 laws + coalesce_low=True/False against live PostgreSQL."""
    sb = make_switchboard_stack(redis_client).switchboard
    t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=UTC)

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_4laws", now=t0)
        th = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            sources=[
                repositories.SwitchboardSourceSpec(source_id="direct:alpha", coalesce_low=True),
                repositories.SwitchboardSourceSpec(source_id="direct:beta", coalesce_low=True),
                repositories.SwitchboardSourceSpec(source_id="direct:single", coalesce_low=False),
            ],
            now=t0,
        )
        ep_id = f"thread:{th.thread_id}"

        # Law 1 & Law 4: Cross-source out-of-order disclosure.
        # low on alpha (seq=1), normal on beta (seq=2) -> beta runs first; alpha later carries
        # deferred_out_of_order=True, prior_max_inbox_seq=2, and explicit DEFERRED prompt framing!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:alpha", priority="low", body_text="alpha_low_1"
            ),
            now=t0,
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:beta",
                priority="normal",
                body_text="beta_norm_2",
            ),
            now=t0 + timedelta(seconds=1),
        )

        b1 = await sb.claim_next_run_batch(s, ep_id, now=t0 + timedelta(seconds=2))
        assert b1 is not None
        assert b1.source_id == "direct:beta"
        assert [it.inbox_seq for it in b1.items] == [2]
        assert b1.items[0].deferred_out_of_order is False

        b2 = await sb.claim_next_run_batch(
            s, ep_id, allow_undue_low=True, now=t0 + timedelta(seconds=3)
        )
        assert b2 is not None
        assert b2.source_id == "direct:alpha"
        assert [it.inbox_seq for it in b2.items] == [1]
        assert b2.items[0].deferred_out_of_order is True
        assert b2.items[0].prior_max_inbox_seq == 2
        assert "DEFERRED: occurred before already-processed seq <= 2" in b2.rendered_text

        # Law 2 (run boundary): Intra-source causal prefix promotion on normal wake.
        # seq=3 low(alpha), seq=4 low(beta), seq=5 normal(alpha) -> claims [3, 5] on alpha only!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:alpha", priority="low", body_text="alpha_low_3"
            ),
            now=t0 + timedelta(seconds=10),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:beta", priority="low", body_text="beta_low_4"
            ),
            now=t0 + timedelta(seconds=11),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:alpha",
                priority="normal",
                body_text="alpha_norm_5",
            ),
            now=t0 + timedelta(seconds=12),
        )

        b3 = await sb.claim_next_run_batch(s, ep_id, now=t0 + timedelta(seconds=13))
        assert b3 is not None
        assert b3.source_id == "direct:alpha"
        assert [it.inbox_seq for it in b3.items] == [3, 5]
        assert [it.body_text for it in b3.items] == ["alpha_low_3", "alpha_norm_5"]

        # Law 2 (mid-run high steer): promotes older low/normal on beta [4, 6, 7, 8] without
        # touching unrelated normal(alpha, seq=9)!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:beta", priority="low", body_text="beta_low_6"
            ),
            now=t0 + timedelta(seconds=14),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:beta",
                priority="normal",
                body_text="beta_norm_7",
            ),
            now=t0 + timedelta(seconds=15),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:beta",
                priority="high",
                body_text="beta_high_8",
            ),
            now=t0 + timedelta(seconds=16),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:alpha",
                priority="normal",
                body_text="alpha_norm_9",
            ),
            now=t0 + timedelta(seconds=17),
        )

        steers = await sb.claim_mid_run_steer(s, ep_id, now=t0 + timedelta(seconds=18))
        assert len(steers) == 1
        assert steers[0].source_id == "direct:beta"
        assert [it.inbox_seq for it in steers[0].items] == [4, 6, 7, 8]
        # seq=4 preceded max_consumed_inbox_seq=5, so Law 4 marks it deferred!
        assert steers[0].items[0].deferred_out_of_order is True
        assert steers[0].items[0].prior_max_inbox_seq == 5
        assert steers[0].items[1].deferred_out_of_order is False

        # Drain remaining alpha_norm_9.
        b_drain = await sb.claim_next_run_batch(s, ep_id, now=t0 + timedelta(seconds=19))
        assert b_drain is not None and [it.inbox_seq for it in b_drain.items] == [9]

        # Law 3 (Deadline aging): low_max_defer_seconds=60 prevents starvation vs normal traffic!
        await sb.update_endpoint(s, ep_id, low_max_defer_seconds=60, now=t0 + timedelta(seconds=20))
        t_age0 = t0 + timedelta(seconds=100)
        enq_aged = await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:alpha", priority="low", body_text="aged_low"
            ),
            now=t_age0,
        )
        assert enq_aged.item.due_at == t_age0 + timedelta(seconds=60)

        # Before due_at (t_age0 + 20s): normal on beta beats undue low on alpha.
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:beta",
                priority="normal",
                body_text="beta_before_due",
            ),
            now=t_age0 + timedelta(seconds=20),
        )
        b_before = await sb.claim_next_run_batch(s, ep_id, now=t_age0 + timedelta(seconds=25))
        assert b_before is not None and b_before.source_id == "direct:beta"

        # Past due_at (t_age0 + 65s): aged low (arrived at t_age0) beats newer normal on beta!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id,
                source_id="direct:beta",
                priority="normal",
                body_text="beta_after_due",
            ),
            now=t_age0 + timedelta(seconds=65),
        )
        b_aged = await sb.claim_next_run_batch(s, ep_id, now=t_age0 + timedelta(seconds=66))
        assert b_aged is not None
        assert b_aged.source_id == "direct:alpha"
        assert [it.body_text for it in b_aged.items] == ["aged_low"]

        b_beta2 = await sb.claim_next_run_batch(s, ep_id, now=t_age0 + timedelta(seconds=67))
        assert b_beta2 is not None and b_beta2.source_id == "direct:beta"

        # Tier B coalescing: coalesce_low=True merges 3 low items; coalesce_low=False returns 1!
        await sb.update_endpoint(
            s, ep_id, low_max_defer_seconds=None, now=t_age0 + timedelta(seconds=70)
        )
        for idx in range(3):
            await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_id,
                    source_id="direct:alpha",
                    priority="low",
                    body_text=f"coal_{idx}",
                ),
                now=t_age0 + timedelta(seconds=71 + idx),
            )
        for idx in range(3):
            await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_id,
                    source_id="direct:single",
                    priority="low",
                    body_text=f"single_{idx}",
                ),
                now=t_age0 + timedelta(seconds=80 + idx),
            )

        b_coal = await sb.claim_next_run_batch(
            s, ep_id, allow_undue_low=True, now=t_age0 + timedelta(seconds=90)
        )
        assert b_coal is not None and b_coal.source_id == "direct:alpha"
        assert [it.body_text for it in b_coal.items] == ["coal_0", "coal_1", "coal_2"]

        for expected_single in ("single_0", "single_1", "single_2"):
            b_one = await sb.claim_next_run_batch(
                s, ep_id, allow_undue_low=True, now=t_age0 + timedelta(seconds=91)
            )
            assert b_one is not None and b_one.source_id == "direct:single"
            assert [it.body_text for it in b_one.items] == [expected_single]

        assert (
            await sb.claim_next_run_batch(
                s, ep_id, allow_undue_low=True, now=t_age0 + timedelta(seconds=92)
            )
            is None
        )
        await s.commit()


# ---------------------------------------------------------------------------
# 4. Bounded Intra-Lease Continuation Loop & Fair Yield
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_intra_lease_continuation_and_fair_yield(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify bounded intra-lease Tier B continuation and fair yield at cap."""
    stack = make_switchboard_stack(redis_client)
    gw = _ScriptedTextGateway(
        [
            "@to: direct:cli\nReply 1 (normal)",
            "@to: direct:bg\nReply 2 (low #1)",
            "@to: direct:bg\nReply 3 (low #2)",
            "@to: direct:bg\nReply 4 (low #3)",
        ]
    )
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        redis=redis_client,
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=stack.switchboard,
        admission_guard=AdmissionGuard(_StaticAdmission()),
        model_gateway=gw,
        egress_gate=stack.egress_gate,
        tool_executor=tool_executor,
        max_contiguous_runs_per_lease=2,
        lease_ttl_seconds=30,
    )

    try:
        async with pg_database.session() as s:
            rg = await repositories.create_resource_group(s, namespace="ns_cont")
            th = await repositories.create_thread(
                s,
                resource_group_id=rg.resource_group_id,
                sources=[
                    repositories.SwitchboardSourceSpec(source_id="direct:cli", coalesce_low=True),
                    repositories.SwitchboardSourceSpec(source_id="direct:bg", coalesce_low=False),
                ],
            )
            ep_id = f"thread:{th.thread_id}"
            await stack.switchboard.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_id, source_id="direct:cli", priority="normal", body_text="norm_1"
                ),
            )
            for idx in range(1, 4):
                await stack.switchboard.enqueue(
                    s,
                    SwitchboardEnqueueInput(
                        endpoint_id=ep_id,
                        source_id="direct:bg",
                        priority="low",
                        body_text=f"bg_low_{idx}",
                    ),
                )
            await s.commit()

        # Listen for fair-yield WAKE_CHANNEL nudge on Lease 1 (deterministic event, no sleep).
        wake_frames: list[dict[str, Any]] = []
        sub_ready = asyncio.Event()
        wake_seen = asyncio.Event()

        async def _watch_wake() -> None:
            ps = redis_client.raw.pubsub()
            await ps.subscribe(WAKE_CHANNEL)
            sub_ready.set()
            try:
                async for m in ps.listen():
                    if m.get("type") == "message":
                        frame = json.loads(str(m["data"]))
                        wake_frames.append(frame)
                        if frame.get("thread_id") == th.thread_id:
                            wake_seen.set()
            finally:
                await ps.unsubscribe()
                await ps.aclose()

        watch_task = asyncio.create_task(_watch_wake())
        await sub_ready.wait()
        try:
            async with pg_database.session() as s:
                claimed1 = await repositories.claim_pending_threads(
                    s, worker_id="wk_cont_1", batch_size=1, lease_ttl_seconds=30
                )
                await s.commit()
            assert len(claimed1) == 1

            # Single run_turn executes 2 contiguous runs (norm_1 + bg_low_1) then yields fairly!
            out1 = await runner.run_turn(th.thread_id, claimed1[0].fencing_token)
            await asyncio.wait_for(wake_seen.wait(), timeout=3.0)
        finally:
            watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await watch_task

        assert out1.status == "completed"
        assert len(gw.calls) == 2
        assert any(f.get("thread_id") == th.thread_id for f in wake_frames)

        async with pg_database.session() as s:
            th_mid = await repositories.get_thread(s, th.thread_id)
            assert th_mid is not None
            assert th_mid.status == "idle"
            assert th_mid.has_pending_work is True
            remaining = (
                (
                    await s.execute(
                        select(SwitchboardInboxItem).where(
                            col(SwitchboardInboxItem.endpoint_id) == ep_id,
                            col(SwitchboardInboxItem.status) == "pending",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert [r.body_text for r in remaining] == ["bg_low_2", "bg_low_3"]

        # Lease 2 drains the remaining 2 bg_low items and clears has_pending_work!
        async with pg_database.session() as s:
            claimed2 = await repositories.claim_pending_threads(
                s, worker_id="wk_cont_2", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert len(claimed2) == 1
        out2 = await runner.run_turn(th.thread_id, claimed2[0].fencing_token)
        assert out2.status == "completed"
        assert len(gw.calls) == 4

        async with pg_database.session() as s:
            th_end = await repositories.get_thread(s, th.thread_id)
            assert th_end is not None
            assert th_end.status == "idle"
            assert th_end.has_pending_work is False
    finally:
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 5. Channel <-> Switchboard v1 Priority & Ambient Rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_switchboard_priority_hint_wake_priority_and_ambient_delivery_modes(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify wake_priority, priority_hint sender auth, and all 3 ambient_delivery modes."""
    stack = make_switchboard_stack(redis_client)
    router = stack.router

    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_ch_sb")
        ch = await repositories.create_channel(
            s,
            resource_group_id=rg.resource_group_id,
            dispatch_policy="targeted",
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="alice", role="member"),
                repositories.MemberSpec(actor_kind="bot", actor_id="mod_bot", role="moderator"),
                repositories.MemberSpec(actor_kind="bot", actor_id="reg_bot", role="member"),
            ],
        )
        t_ctx = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id,
                    role="member",
                    wake_priority="normal",
                    ambient_delivery="context_on_wake",
                )
            ],
        )
        t_low = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id,
                    role="member",
                    wake_priority="high",
                    ambient_delivery="low",
                )
            ],
        )
        t_none = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(
                    channel_id=ch.channel_id,
                    role="member",
                    wake_priority="normal",
                    ambient_delivery="none",
                )
            ],
        )

        # 1. Unwoken chatter:
        #    - t_low (ambient_delivery="low") gets immediate low inbox item WITHOUT waking!
        #    - t_ctx (context_on_wake) & t_none (none) get 0 inbox items yet.
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=["bot:reg_bot"],
                content=MessageContent(text="ambient_chatter_1"),
            ),
        )
        await s.flush()

        for tid, expected_count in (
            (t_ctx.thread_id, 0),
            (t_low.thread_id, 1),
            (t_none.thread_id, 0),
        ):
            items = (
                (
                    await s.execute(
                        select(SwitchboardInboxItem).where(
                            col(SwitchboardInboxItem.endpoint_id) == f"thread:{tid}"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(items) == expected_count
            if expected_count:
                assert items[0].priority == "low"
                assert items[0].body_text == "ambient_chatter_1"
            th_state = await repositories.get_thread(s, tid)
            assert th_state is not None and th_state.has_pending_work is False

        # 2. Regular bot sending priority_hint="high" MUST NOT elevate t_ctx (stays normal),
        #    while moderator & user priority_hint="high" DO elevate!
        #    Meanwhile t_low (wake_priority="high") gets "high", and priority_hint="low" always
        #    downgrades even t_low!
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "reg_bot"),
                to=[f"thread:{t_ctx.thread_id}", f"thread:{t_none.thread_id}"],
                content=MessageContent(text="reg_bot_claims_high"),
                priority_hint="high",
            ),
        )
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("bot", "mod_bot"),
                to=[f"thread:{t_ctx.thread_id}"],
                content=MessageContent(text="mod_bot_high"),
                priority_hint="high",
            ),
        )
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=[f"thread:{t_ctx.thread_id}"],
                content=MessageContent(text="user_elevates_ctx_to_high"),
                priority_hint="high",
            ),
        )
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=[f"thread:{t_low.thread_id}"],
                content=MessageContent(text="user_downgrades_high_member_to_low"),
                priority_hint="low",
            ),
        )
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef("user", "alice"),
                to=[f"thread:{t_low.thread_id}"],
                content=MessageContent(text="user_wakes_t_low_at_member_high"),
            ),
        )
        await s.commit()

    async with pg_database.session() as verify:
        ctx_items = (
            (
                await verify.execute(
                    select(SwitchboardInboxItem)
                    .where(col(SwitchboardInboxItem.endpoint_id) == f"thread:{t_ctx.thread_id}")
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                )
            )
            .scalars()
            .all()
        )
        # context_on_wake backfilled ambient_chatter_1 as low ahead of reg_bot_claims_high (normal)
        # followed by mod_bot_high (high) and user_elevates_ctx_to_high (high)!
        assert [(it.body_text, it.priority) for it in ctx_items] == [
            ("ambient_chatter_1", "low"),
            ("reg_bot_claims_high", "normal"),
            ("mod_bot_high", "high"),
            ("user_elevates_ctx_to_high", "high"),
        ]

        none_items = (
            (
                await verify.execute(
                    select(SwitchboardInboxItem)
                    .where(col(SwitchboardInboxItem.endpoint_id) == f"thread:{t_none.thread_id}")
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                )
            )
            .scalars()
            .all()
        )
        # ambient_delivery="none" NEVER backfills ambient_chatter_1!
        assert [(it.body_text, it.priority) for it in none_items] == [
            ("reg_bot_claims_high", "normal"),
        ]

        low_items = (
            (
                await verify.execute(
                    select(SwitchboardInboxItem)
                    .where(col(SwitchboardInboxItem.endpoint_id) == f"thread:{t_low.thread_id}")
                    .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                )
            )
            .scalars()
            .all()
        )
        # t_low received every unwoken message as "low", priority_hint="low" downgraded its
        # wake_priority="high" to "low", and an un-downgraded wake uses its wake_priority="high"!
        assert [(it.body_text, it.priority) for it in low_items] == [
            ("ambient_chatter_1", "low"),
            ("reg_bot_claims_high", "low"),
            ("mod_bot_high", "low"),
            ("user_elevates_ctx_to_high", "low"),
            ("user_downgrades_high_member_to_low", "low"),
            ("user_wakes_t_low_at_member_high", "high"),
        ]


# ---------------------------------------------------------------------------
# 6. Zero-Channel Direct Thread Mode End-to-End (HTTP + Runner + WS)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_channel_direct_thread_http_switchboard_ws_and_turn_id_filter(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Prove a Thread operates end-to-end with zero Channels via Switchboard v1 + WS."""
    stack = make_switchboard_stack(redis_client)
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        switchboard=stack.switchboard,
        message_router=stack.router,
        member_service=stack.member_service,
    )
    app = FastAPI()
    register_gateway(app, deps)

    gw = _ScriptedTextGateway(["Direct reply without any Channel!"])
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        redis=redis_client,
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=stack.switchboard,
        admission_guard=AdmissionGuard(_StaticAdmission()),
        model_gateway=gw,
        egress_gate=stack.egress_gate,
        tool_executor=tool_executor,
        delta_flush_interval_seconds=0.01,
    )

    try:
        async with _run_gateway_server(app) as base_url:
            async with httpx.AsyncClient(base_url=base_url) as client:
                rg_resp = await client.post(
                    "/v3/resource-groups", json={"namespace": "ns_zero"}
                )
                rg_id = rg_resp.json()["resource_group_id"]

                # Create standalone Thread with ZERO channels and one direct:cli source.
                th_resp = await client.post(
                    "/v3/threads",
                    json={
                        "resource_group_id": rg_id,
                        "low_max_defer_seconds": 300,
                        "sources": [
                            {
                                "source_id": "direct:cli",
                                "display_name": "CLI",
                                "writable": True,
                                "coalesce_low": True,
                            }
                        ],
                    },
                )
                assert th_resp.status_code == 201
                th_data = th_resp.json()
                th_id = th_data["thread_id"]
                ep_id = f"thread:{th_id}"
                assert th_data["channel_memberships"] == []
                assert th_data["low_max_defer_seconds"] == 300
                assert [src["source_id"] for src in th_data["sources"]] == ["direct:cli"]

                # Switchboard endpoint GET / PATCH / sources guard (channel:* rejected on direct).
                ep_get = await client.get(f"/v3/switchboard/endpoints/{ep_id}")
                assert ep_get.status_code == 200
                assert ep_get.json()["protocol_version"] == "v1"

                ep_patch = await client.patch(
                    f"/v3/switchboard/endpoints/{ep_id}",
                    json={"low_max_defer_seconds": None},
                )
                assert ep_patch.status_code == 200
                assert ep_patch.json()["low_max_defer_seconds"] is None

                bad_ch_bind = await client.post(
                    f"/v3/switchboard/endpoints/{ep_id}/sources",
                    json={"source_id": "channel:ch_fake"},
                )
                assert bad_ch_bind.status_code == 400

                # Enqueue low item -> withdraw by inbox_id -> enqueue low -> explicit /poll wakes!
                enq_drop = await client.post(
                    f"/v3/threads/{th_id}/inbox",
                    json={
                        "source_id": "direct:cli",
                        "priority": "low",
                        "content": {"text": "drop me"},
                    },
                )
                assert enq_drop.status_code == 200
                wd = await client.post(
                    f"/v3/threads/{th_id}/withdraw",
                    json={"inbox_id": enq_drop.json()["inbox_id"]},
                )
                assert wd.status_code == 200 and wd.json()["withdrawn_count"] == 1

                enq_keep = await client.post(
                    f"/v3/threads/{th_id}/inbox",
                    json={
                        "source_id": "direct:cli",
                        "priority": "low",
                        "content": {"text": "Hello direct Thread!"},
                        "sender": "cli:operator",
                    },
                )
                assert enq_keep.status_code == 200
                th_before_poll = (await client.get(f"/v3/threads/{th_id}")).json()
                assert th_before_poll["has_pending_work"] is False

                poll_resp = await client.post(f"/v3/threads/{th_id}/poll")
                assert poll_resp.status_code == 200
                assert poll_resp.json()["woken"] is True

                # Subscribe to WS /v3/stream target thread:<id> and execute the turn!
                ws_url = base_url.replace("http://", "ws://") + "/v3/stream"
                ws_frames: list[dict[str, Any]] = []
                async with ws_connect(ws_url) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "subscribe",
                                "sub_id": "s_direct",
                                "target": f"thread:{th_id}",
                                "after_seq": 0,
                                "include_ephemeral": True,
                            }
                        )
                    )
                    replay_end = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    assert replay_end["type"] == "replay_end"

                    async with pg_database.session() as s:
                        claimed = await repositories.claim_pending_threads(
                            s, worker_id="wk_zero_ch", batch_size=1, lease_ttl_seconds=30
                        )
                        await s.commit()
                    assert len(claimed) == 1

                    turn_task = asyncio.create_task(
                        runner.run_turn(th_id, claimed[0].fencing_token)
                    )
                    deadline = asyncio.get_running_loop().time() + 5.0
                    while asyncio.get_running_loop().time() < deadline:
                        if turn_task.done() and any(
                            f.get("type") == "switchboard_reply" for f in ws_frames
                        ):
                            break
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.2)
                            ws_frames.append(json.loads(str(raw)))
                        except TimeoutError:
                            if turn_task.done():
                                break

                    outcome = await asyncio.wait_for(turn_task, timeout=5.0)
                    assert outcome.status == "completed"

                # Verify switchboard_reply & source-tagged ephemeral_delta arrived over WS!
                reply_frames = [f for f in ws_frames if f.get("type") == "switchboard_reply"]
                assert len(reply_frames) == 1
                assert reply_frames[0]["source_id"] == "direct:cli"
                assert reply_frames[0]["content"]["text"] == "Direct reply without any Channel!"
                assert any(
                    f.get("type") == "ephemeral_delta" and f.get("source_id") == "direct:cli"
                    for f in ws_frames
                )

                # Verify GET /v3/threads/{id}/events?turn_id=... returns input_ingested &
                # reply_committed scoped strictly to outcome.turn_id!
                ev_resp = await client.get(
                    f"/v3/threads/{th_id}/events",
                    params={"turn_id": outcome.turn_id},
                )
                assert ev_resp.status_code == 200
                ev_types = [e["event_type"] for e in ev_resp.json()["events"]]
                assert "input_ingested" in ev_types
                assert "reply_committed" in ev_types
                assert all(e["turn_id"] == outcome.turn_id for e in ev_resp.json()["events"])

        # Assert ZERO rows were ever created in kaly_channels!
        async with pg_database.session() as verify:
            channels = (await verify.execute(select(Channel))).scalars().all()
            assert channels == []
    finally:
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 7. Missing Priority × Timeline Runtime, WakeHook, Preemption & P1-1 Regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_priority_timeline_runtime_wake_hook_preemption_and_recovery(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Cover mid-run normal non-preemption, low aging wake, P1-1 fixes, Tier A/steer ordering,
    and post-run Tier B preemption."""
    stack = make_switchboard_stack(redis_client)
    sb = stack.switchboard

    # ---- Part A: Scheduler Tier A high-precedence & multi-source mid-run steer ordering ----
    t0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)
    async with pg_database.session() as s:
        rg = await repositories.create_resource_group(s, namespace="ns_prio_rt", now=t0)
        th_ord = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            sources=[
                repositories.SwitchboardSourceSpec(source_id="direct:src_a"),
                repositories.SwitchboardSourceSpec(source_id="direct:src_b"),
            ],
            now=t0,
        )
        ep_ord = f"thread:{th_ord.thread_id}"

        # Older normal on src_a (seq=1) vs newer high on src_b (seq=2) -> Tier A picks src_b first!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_ord,
                source_id="direct:src_a",
                priority="normal",
                body_text="a_norm_1",
            ),
            now=t0,
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_ord, source_id="direct:src_b", priority="high", body_text="b_high_2"
            ),
            now=t0 + timedelta(seconds=1),
        )
        first_batch = await sb.claim_next_run_batch(s, ep_ord, now=t0 + timedelta(seconds=2))
        assert first_batch is not None and first_batch.source_id == "direct:src_b"
        second_batch = await sb.claim_next_run_batch(s, ep_ord, now=t0 + timedelta(seconds=3))
        assert second_batch is not None and second_batch.source_id == "direct:src_a"

        # Multi-source claim_mid_run_steer ordering:
        # seq=3 low(src_a), seq=4 high(src_b), seq=5 high(src_a)
        # -> min(high.inbox_seq) on src_b (4) < src_a (5); src_b runs first, src_a gets [3, 5]!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_ord, source_id="direct:src_a", priority="low", body_text="a_low_3"
            ),
            now=t0 + timedelta(seconds=4),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_ord, source_id="direct:src_b", priority="high", body_text="b_high_4"
            ),
            now=t0 + timedelta(seconds=5),
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_ord, source_id="direct:src_a", priority="high", body_text="a_high_5"
            ),
            now=t0 + timedelta(seconds=6),
        )
        steers = await sb.claim_mid_run_steer(s, ep_ord, now=t0 + timedelta(seconds=7))
        assert [b.source_id for b in steers] == ["direct:src_b", "direct:src_a"]
        assert [it.inbox_seq for it in steers[0].items] == [4]
        assert [it.inbox_seq for it in steers[1].items] == [3, 5]
        th_ord.has_pending_work = False
        await s.commit()

    # ---- Part B: low_max_defer_seconds -> ThreadWakeHook -> claim + P1-1 fixes ----
    async with pg_database.session() as s:
        th_age = await repositories.create_thread(
            s,
            resource_group_id=rg.resource_group_id,
            low_max_defer_seconds=60,
            sources=[repositories.SwitchboardSourceSpec(source_id="direct:aged")],
            now=t0,
        )
        ep_age = f"thread:{th_age.thread_id}"

        enq_low = await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_age, source_id="direct:aged", priority="low", body_text="aged_task"
            ),
            now=t0,
        )
        # Zero immediate WAKE_CHANNEL nudge for undue deferred low!
        assert not any(n.topic == WAKE_CHANNEL for n in enq_low.post_commit_events)
        th_row = await repositories.get_thread(s, th_age.thread_id)
        assert th_row is not None
        assert th_row.has_pending_work is True
        assert th_row.next_wake_at == t0 + timedelta(seconds=60)

        # Unclaimable at t0 + 30s, claimable and drained via Tier A at t0 + 60s!
        assert (
            await repositories.claim_pending_threads(
                s, worker_id="wk_early", batch_size=5, now=t0 + timedelta(seconds=30)
            )
            == []
        )
        claimed_due = await repositories.claim_pending_threads(
            s, worker_id="wk_due", batch_size=5, now=t0 + timedelta(seconds=60)
        )
        assert [t.thread_id for t in claimed_due] == [th_age.thread_id]
        due_batch = await sb.claim_next_run_batch(
            s, ep_age, allow_undue_low=False, now=t0 + timedelta(seconds=60)
        )
        assert due_batch is not None and [it.body_text for it in due_batch.items] == ["aged_task"]

        # While running, enqueuing another deferred low MUST NOT write a future next_wake_at!
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_age,
                source_id="direct:aged",
                priority="low",
                body_text="while_running",
            ),
            now=t0 + timedelta(seconds=65),
        )
        th_running = await repositories.get_thread(s, th_age.thread_id)
        assert th_running is not None and th_running.status == "running"
        assert th_running.next_wake_at is None

        # Simulate crashed lease (with future next_wake_at/wake_requested_at) -> reap_expired_leases
        # clears next_wake_at=None and clamps wake_requested_at <= reap_now!
        th_running.next_wake_at = t0 + timedelta(seconds=500)
        th_running.wake_requested_at = t0 + timedelta(seconds=500)
        reap_now = t0 + timedelta(seconds=200)
        reaped = await repositories.reap_expired_leases(s, now=reap_now, requeue=True)
        assert th_age.thread_id in [t.thread_id for t in reaped]
        th_reaped = await repositories.get_thread(s, th_age.thread_id)
        assert th_reaped is not None
        assert th_reaped.status == "interrupted"
        assert th_reaped.has_pending_work is True
        assert th_reaped.next_wake_at is None
        assert th_reaped.wake_requested_at is not None and th_reaped.wake_requested_at <= reap_now

        # Release back to idle with future deferred low, then prove compact & rebuild_context
        # clear next_wake_at and clamp future wake_requested_at so they are claimable immediately!
        for sig_kind in ("compact", "rebuild_context"):
            t_sig = reap_now + timedelta(seconds=10)
            th_reaped.status = "idle"
            th_reaped.has_pending_work = True
            th_reaped.next_wake_at = t_sig + timedelta(seconds=60)
            th_reaped.wake_requested_at = t_sig + timedelta(seconds=60)
            await s.flush()

            await repositories.create_control_signal(
                s,
                thread_id=th_age.thread_id,
                kind=sig_kind,  # type: ignore[arg-type]
                wake_thread=True,
                now=t_sig + timedelta(seconds=5),
            )
            th_after_sig = await repositories.get_thread(s, th_age.thread_id)
            assert th_after_sig is not None
            assert th_after_sig.next_wake_at is None
            assert th_after_sig.wake_requested_at == t_sig + timedelta(seconds=5)
            claimed_sig = await repositories.claim_pending_threads(
                s, worker_id=f"wk_{sig_kind}", batch_size=5, now=t_sig + timedelta(seconds=5)
            )
            assert [t.thread_id for t in claimed_sig] == [th_age.thread_id]
            await repositories.release_lease(
                s,
                thread_id=th_age.thread_id,
                expected_token=claimed_sig[0].fencing_token,
                status="idle",
                has_pending_work=False,
                now=t_sig + timedelta(seconds=6),
            )
        await s.commit()

    # ---- Part C: Mid-run normal non-preemption (Law 3) + Post-run Tier B preemption ----
    step1_entered = asyncio.Event()
    step1_release = asyncio.Event()
    tier_b_entered = asyncio.Event()
    tier_b_release = asyncio.Event()
    captured_payloads: list[dict[str, Any]] = []

    class _CoordinatedGateway:
        def __init__(self) -> None:
            self.call_count = 0

        def stream(
            self,
            *,
            provider_config: Mapping[str, Any],
            credentials: Mapping[str, Any],
            payload: Mapping[str, Any],
        ) -> AsyncIterator[ModelStreamChunk]:
            del provider_config, credentials
            idx = self.call_count
            self.call_count += 1
            captured_payloads.append(json.loads(json.dumps(payload)))

            async def _gen() -> AsyncIterator[ModelStreamChunk]:
                if idx == 0:
                    # Run 1 Step 1: call list_sources tool so we pause mid-run at step boundary.
                    yield ModelStreamChunk(
                        kind="tool_call_delta",
                        tool_call_index=0,
                        tool_call_id="tc_pause_1",
                        tool_name="list_sources",
                        arguments_delta="{}",
                    )
                    yield ModelStreamChunk(kind="done", finish_reason="tool_calls")
                elif idx == 1:
                    # Run 1 Step 2: finish Run 1 without having been preempted by mid-run normal!
                    yield ModelStreamChunk(kind="text_delta", text="@to: direct:cli\nRun1 done")
                    yield ModelStreamChunk(kind="done", finish_reason="stop")
                elif idx == 2:
                    # Run 2 (normal item that waited for run boundary!)
                    yield ModelStreamChunk(kind="text_delta", text="@to: direct:cli\nRun2 norm")
                    yield ModelStreamChunk(kind="done", finish_reason="stop")
                elif idx == 3:
                    # Run 3 (Tier B bg_low_1): pause while executing so a normal item arrives!
                    tier_b_entered.set()
                    await asyncio.wait_for(tier_b_release.wait(), timeout=5.0)
                    yield ModelStreamChunk(kind="text_delta", text="@to: direct:bg\nTierB low1")
                    yield ModelStreamChunk(kind="done", finish_reason="stop")
                else:
                    # Run 4+: finish promptly
                    yield ModelStreamChunk(
                        kind="text_delta", text=f"@to: direct:cli\nRun{idx + 1} done"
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
            del provider_config, credentials, payload
            return {"content": "ok", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    class _PausingToolExecutor(KalyRuntimeToolExecutor):
        async def call_tool(
            self, ctx: Any, tool_name: str, arguments: Mapping[str, Any]
        ) -> dict[str, Any]:
            if tool_name == "list_sources":
                step1_entered.set()
                await asyncio.wait_for(step1_release.wait(), timeout=5.0)
            return await super().call_tool(ctx, tool_name, arguments)

    tool_exec = _PausingToolExecutor(
        database=pg_database,
        switchboard=sb,
        egress_gate=stack.egress_gate,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        redis=redis_client,
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        redis=redis_client,
        switchboard=sb,
        admission_guard=AdmissionGuard(_StaticAdmission()),
        model_gateway=_CoordinatedGateway(),
        egress_gate=stack.egress_gate,
        tool_executor=tool_exec,
        max_contiguous_runs_per_lease=5,
        lease_ttl_seconds=30,
    )
    try:
        async with pg_database.session() as s:
            th_rt = await repositories.create_thread(
                s,
                resource_group_id=rg.resource_group_id,
                sources=[
                    repositories.SwitchboardSourceSpec(source_id="direct:cli", coalesce_low=True),
                    repositories.SwitchboardSourceSpec(source_id="direct:bg", coalesce_low=False),
                ],
            )
            ep_rt = f"thread:{th_rt.thread_id}"
            await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_rt,
                    source_id="direct:cli",
                    priority="normal",
                    body_text="RUN1_INIT",
                ),
            )
            await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_rt, source_id="direct:bg", priority="low", body_text="BG_LOW_1"
                ),
            )
            await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_rt, source_id="direct:bg", priority="low", body_text="BG_LOW_2"
                ),
            )
            await s.commit()

        async with pg_database.session() as s:
            c_rt = await repositories.claim_pending_threads(
                s, worker_id="wk_rt_preempt", batch_size=1, lease_ttl_seconds=30
            )
            await s.commit()
        assert len(c_rt) == 1

        turn_task = asyncio.create_task(runner.run_turn(th_rt.thread_id, c_rt[0].fencing_token))
        await asyncio.wait_for(step1_entered.wait(), timeout=5.0)

        # While Run 1 is running inside tool step, enqueue a `normal` item:
        # Law 3 -> ZERO steer notification on thread_control_key!
        async with pg_database.session() as s:
            mid_norm = await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_rt,
                    source_id="direct:cli",
                    priority="normal",
                    body_text="MID_RUN_NORMAL_WAIT",
                ),
            )
            assert not any(
                n.topic == thread_control_key(th_rt.thread_id) for n in mid_norm.post_commit_events
            )
            await s.commit()
        await sb.publish_notifications(mid_norm.post_commit_events)
        step1_release.set()

        # Wait until Tier B (Run 3: BG_LOW_1) starts, then enqueue a `normal` item that MUST
        # preempt remaining Tier B BG_LOW_2 on Run 4!
        await asyncio.wait_for(tier_b_entered.wait(), timeout=5.0)
        async with pg_database.session() as s:
            preempt_norm = await sb.enqueue(
                s,
                SwitchboardEnqueueInput(
                    endpoint_id=ep_rt,
                    source_id="direct:cli",
                    priority="normal",
                    body_text="PREEMPTS_TIER_B_LOW_2",
                ),
            )
            await s.commit()
        await sb.publish_notifications(preempt_norm.post_commit_events)
        tier_b_release.set()

        out_rt = await asyncio.wait_for(turn_task, timeout=10.0)
        assert out_rt.status == "completed"
        assert out_rt.runs_executed == 5

        # Verify step 2 of Run 1 did NOT see MID_RUN_NORMAL_WAIT (non-preemption!),
        # Run 2 received MID_RUN_NORMAL_WAIT, Run 3 received BG_LOW_1,
        # Run 4 received PREEMPTS_TIER_B_LOW_2 BEFORE BG_LOW_2, and Run 5 received BG_LOW_2!
        assert "MID_RUN_NORMAL_WAIT" not in json.dumps(captured_payloads[1])
        assert "MID_RUN_NORMAL_WAIT" in json.dumps(captured_payloads[2])
        assert "BG_LOW_1" in json.dumps(captured_payloads[3])
        run4_json = json.dumps(captured_payloads[4])
        assert "PREEMPTS_TIER_B_LOW_2" in run4_json
        assert "BG_LOW_2" not in run4_json
        assert "BG_LOW_2" in json.dumps(captured_payloads[5])
    finally:
        await tool_exec.aclose()


# ---------------------------------------------------------------------------
# 8. Channel Lifecycle Wake Resync (P2-1) & Direct Source Validation (P2-2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_lifecycle_wake_resync_and_direct_source_validation(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Verify detach/archive/RG-retire resync Thread wake state without waking undue low,
    and verify unified direct SwitchboardSource & defer validation."""
    stack = make_switchboard_stack(redis_client)
    sb = stack.switchboard
    router = stack.router
    t0 = datetime(2026, 12, 25, 14, 0, 0, tzinfo=UTC)

    async with pg_database.session() as s:
        rg1 = await repositories.create_resource_group(s, namespace="ns_resync", now=t0)
        rg2 = await repositories.create_resource_group(s, namespace="ns_resync", now=t0)
        ch_detach = await repositories.create_channel(
            s,
            resource_group_id=rg1.resource_group_id,
            initial_members=[repositories.MemberSpec("user", "u1", role="member")],
            now=t0,
        )
        ch_arch = await repositories.create_channel(
            s,
            resource_group_id=rg1.resource_group_id,
            initial_members=[repositories.MemberSpec("user", "u1", role="member")],
            now=t0,
        )
        ch_rg2 = await repositories.create_channel(
            s,
            resource_group_id=rg2.resource_group_id,
            initial_members=[repositories.MemberSpec("user", "u1", role="member")],
            now=t0,
        )

        # Validation (P2-2) on create_thread: whitespace, channel:*, sink_kind="channel", defer<=0.
        for bad_sid in ("", "   ", "direct:has space", "channel:fake"):
            with pytest.raises(BadRequestError) as exc_sid:
                await repositories.create_thread(
                    s,
                    resource_group_id=rg1.resource_group_id,
                    sources=[repositories.SwitchboardSourceSpec(source_id=bad_sid)],
                )
            assert exc_sid.value.code == "invalid_source_id"

        with pytest.raises(BadRequestError) as exc_sk:
            await repositories.create_thread(
                s,
                resource_group_id=rg1.resource_group_id,
                sources=[
                    repositories.SwitchboardSourceSpec(
                        source_id="direct:spoof", sink_kind="channel"
                    )
                ],
            )
        assert exc_sk.value.code == "invalid_sink_kind"

        with pytest.raises(BadRequestError) as exc_df:
            await repositories.create_thread(
                s,
                resource_group_id=rg1.resource_group_id,
                low_max_defer_seconds=0,
            )
        assert exc_df.value.code == "invalid_defer_seconds"

        # Thread with an undue due_at=NULL low item on direct:bg + 3 channel memberships.
        th = await repositories.create_thread(
            s,
            resource_group_id=rg1.resource_group_id,
            sources=[repositories.SwitchboardSourceSpec(source_id="direct:bg")],
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch_detach.channel_id),
                repositories.ChannelMembershipSpec(channel_id=ch_arch.channel_id),
                repositories.ChannelMembershipSpec(channel_id=ch_rg2.channel_id),
            ],
            now=t0,
        )
        ep_id = f"thread:{th.thread_id}"

        # bind_source(allow_channel_prefix=False) enforces the exact same validation!
        for bad_sid in ("", "direct:bad space", "channel:new_one"):
            with pytest.raises(BadRequestError) as exc_bsid:
                await sb.bind_source(
                    s, endpoint_id=ep_id, source_id=bad_sid, allow_channel_prefix=False
                )
            assert exc_bsid.value.code == "invalid_source_id"
        with pytest.raises(BadRequestError) as exc_bsk:
            await sb.bind_source(
                s,
                endpoint_id=ep_id,
                source_id="direct:fake_ch",
                sink_kind="channel",
                allow_channel_prefix=False,
            )
        assert exc_bsk.value.code == "invalid_sink_kind"

        # Seed undue low (due_at=NULL) on direct:bg -> thread stays asleep (has_pending_work=False).
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:bg", priority="low", body_text="undue_low"
            ),
            now=t0,
        )
        th_row = await repositories.get_thread(s, th.thread_id)
        assert th_row is not None and th_row.has_pending_work is False

        # 1. Deliver normal on ch_detach -> has_pending_work=True; remove_channel_member drops it
        #    and resets has_pending_work=False so undue_low is NEVER woken!
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch_detach.channel_id,
                from_actor=ActorRef("user", "u1"),
                to=[ep_id],
                content=MessageContent(text="detach me"),
            ),
            now=t0 + timedelta(seconds=1),
        )
        assert (await repositories.get_thread(s, th.thread_id)).has_pending_work is True  # type: ignore[union-attr]
        await repositories.remove_channel_member(
            s,
            channel_id=ch_detach.channel_id,
            actor_kind="thread",
            actor_id=th.thread_id,
            now=t0 + timedelta(seconds=2),
        )
        th_after_detach = await repositories.get_thread(s, th.thread_id)
        assert th_after_detach is not None
        assert th_after_detach.has_pending_work is False
        assert th_after_detach.next_wake_at is None

        # 2. Deliver normal on ch_arch -> archive_channel drops it & restores wake=False!
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch_arch.channel_id,
                from_actor=ActorRef("user", "u1"),
                to=[ep_id],
                content=MessageContent(text="archive ch"),
            ),
            now=t0 + timedelta(seconds=3),
        )
        assert (await repositories.get_thread(s, th.thread_id)).has_pending_work is True  # type: ignore[union-attr]
        await repositories.archive_channel(
            s, ch_arch.channel_id, now=t0 + timedelta(seconds=4)
        )
        th_after_arch = await repositories.get_thread(s, th.thread_id)
        assert th_after_arch is not None
        assert th_after_arch.has_pending_work is False
        assert th_after_arch.next_wake_at is None

        # 3. Also seed an aged low item (due_at = t0 + 70s) + normal on cross-RG ch_rg2;
        #    retiring rg2 drops ch_rg2's normal item and restores next_wake_at = t0 + 70s!
        await sb.update_endpoint(
            s, ep_id, low_max_defer_seconds=60, now=t0 + timedelta(seconds=5)
        )
        await sb.enqueue(
            s,
            SwitchboardEnqueueInput(
                endpoint_id=ep_id, source_id="direct:bg", priority="low", body_text="aged_low_bg"
            ),
            now=t0 + timedelta(seconds=10),
        )
        await router.deliver(
            s,
            DeliverInput(
                channel_id=ch_rg2.channel_id,
                from_actor=ActorRef("user", "u1"),
                to=[ep_id],
                content=MessageContent(text="cross-rg normal"),
            ),
            now=t0 + timedelta(seconds=11),
        )
        th_before_ret = await repositories.get_thread(s, th.thread_id)
        assert th_before_ret is not None
        assert th_before_ret.has_pending_work is True
        assert th_before_ret.next_wake_at is None

        await repositories.retire_resource_group(
            s, rg2.resource_group_id, now=t0 + timedelta(seconds=12)
        )
        th_after_ret = await repositories.get_thread(s, th.thread_id)
        assert th_after_ret is not None
        assert th_after_ret.has_pending_work is True
        assert th_after_ret.next_wake_at == t0 + timedelta(seconds=70)
        await s.commit()


# ---------------------------------------------------------------------------
# 9. Complete /v3/switchboard/* Routes, Scheduler Guards & Channel HTTP Priority (P1-4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switchboard_http_routes_guards_and_channel_priority_http(
    pg_database: Database,
    redis_client: RedisClient,
) -> None:
    """Exercise all 7 /v3/switchboard/* endpoints, enqueue/unbind/poll guards, and
    Channel HTTP wake_priority / ambient_delivery / priority_hint contracts."""
    stack = make_switchboard_stack(redis_client)
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        switchboard=stack.switchboard,
        message_router=stack.router,
        member_service=stack.member_service,
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with _run_gateway_server(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url) as client:
            rg_resp = await client.post("/v3/resource-groups", json={"namespace": "ns_sb_http"})
            assert rg_resp.status_code == 201
            rg_id = rg_resp.json()["resource_group_id"]

            ch_resp = await client.post(
                "/v3/channels",
                json={
                    "resource_group_id": rg_id,
                    "members": [
                        {"actor_kind": "user", "actor_id": "alice", "role": "member"},
                        {"actor_kind": "bot", "actor_id": "worker_bot", "role": "member"},
                    ],
                },
            )
            assert ch_resp.status_code == 201
            ch_id = ch_resp.json()["channel_id"]

            th_resp = await client.post(
                "/v3/threads",
                json={"resource_group_id": rg_id},
            )
            assert th_resp.status_code == 201
            th_id = th_resp.json()["thread_id"]
            ep_id = f"thread:{th_id}"

            # 1. Channel HTTP POST /members: wake_priority, ambient_delivery & omitted preserve.
            m1 = await client.post(
                f"/v3/channels/{ch_id}/members",
                json={
                    "actor_kind": "thread",
                    "actor_id": th_id,
                    "role": "member",
                    "auto_wake": True,
                    "wake_priority": "high",
                    "ambient_delivery": "low",
                },
            )
            assert m1.status_code == 200
            assert m1.json()["wake_priority"] == "high"
            assert m1.json()["ambient_delivery"] == "low"

            # Upserting without wake_priority/ambient_delivery preserves prior values.
            m2 = await client.post(
                f"/v3/channels/{ch_id}/members",
                json={
                    "actor_kind": "thread",
                    "actor_id": th_id,
                    "role": "member",
                    "auto_wake": True,
                },
            )
            assert m2.status_code == 200
            assert m2.json()["wake_priority"] == "high"
            assert m2.json()["ambient_delivery"] == "low"

            # Explicitly passing defaults resets wake_priority/ambient_delivery.
            m3 = await client.post(
                f"/v3/channels/{ch_id}/members",
                json={
                    "actor_kind": "thread",
                    "actor_id": th_id,
                    "role": "member",
                    "auto_wake": True,
                    "wake_priority": "normal",
                    "ambient_delivery": "context_on_wake",
                },
            )
            assert m3.status_code == 200
            assert m3.json()["wake_priority"] == "normal"
            assert m3.json()["ambient_delivery"] == "context_on_wake"

            # 2. Member Plane HTTP POST /v3/member/channels/{id}/messages with priority_hint!
            msg_hi = await client.post(
                f"/v3/member/channels/{ch_id}/messages",
                headers={"X-Kaly-Member": "user:alice", "X-Kaly-Namespace": "ns_sb_http"},
                json={
                    "to": [ep_id],
                    "content": "urgent via member http",
                    "priority_hint": "high",
                },
            )
            assert msg_hi.status_code == 200
            msg_lo = await client.post(
                f"/v3/member/channels/{ch_id}/messages",
                headers={"X-Kaly-Member": "user:alice", "X-Kaly-Namespace": "ns_sb_http"},
                json={
                    "to": [ep_id],
                    "content": "downgraded via member http",
                    "priority_hint": "low",
                },
            )
            assert msg_lo.status_code == 200

            async with pg_database.session() as s:
                ch_items = (
                    (
                        await s.execute(
                            select(SwitchboardInboxItem)
                            .where(col(SwitchboardInboxItem.endpoint_id) == ep_id)
                            .order_by(col(SwitchboardInboxItem.inbox_seq).asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert [(i.body_text, i.priority) for i in ch_items] == [
                    ("urgent via member http", "high"),
                    ("downgraded via member http", "low"),
                ]
            # Withdraw those 2 channel items via POST /v3/switchboard/endpoints/{id}/withdraw.
            wd_ch = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/withdraw",
                json={"external_message_id": msg_hi.json()["message_id"]},
            )
            assert wd_ch.status_code == 200 and wd_ch.json()["withdrawn_count"] == 1
            wd_ch2 = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/withdraw",
                json={"external_message_id": msg_lo.json()["message_id"]},
            )
            assert wd_ch2.status_code == 200 and wd_ch2.json()["withdrawn_count"] == 1

            # 3. POST /sources: bind direct, update channel:* display_name/coalesce_low
            #    (preserving sink_kind & writable), reject unbound channel:* & sink_kind=channel.
            bind_dir = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                json={
                    "source_id": "direct:ops",
                    "display_name": "Ops Console",
                    "writable": True,
                    "coalesce_low": False,
                },
            )
            assert bind_dir.status_code == 200
            assert bind_dir.json()["sink_kind"] == "direct"
            assert bind_dir.json()["display_name"] == "Ops Console"
            assert bind_dir.json()["coalesce_low"] is False

            upd_ch_src = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                json={
                    "source_id": f"channel:{ch_id}",
                    "display_name": "Main Room",
                    "writable": False,  # ignored for existing channel:* source!
                    "coalesce_low": False,
                    "sink_kind": "direct",  # ignored for existing channel:* source!
                },
            )
            assert upd_ch_src.status_code == 200
            assert upd_ch_src.json()["display_name"] == "Main Room"
            assert upd_ch_src.json()["coalesce_low"] is False
            assert upd_ch_src.json()["sink_kind"] == "channel"
            assert upd_ch_src.json()["writable"] is True

            bad_ch_bind = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                json={"source_id": "channel:unbound_ch"},
            )
            assert bad_ch_bind.status_code == 400
            bad_sk_bind = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                json={"source_id": "direct:bad_sink", "sink_kind": "channel"},
            )
            assert bad_sk_bind.status_code == 400

            # 4. POST /inbox: idempotency replay, auto_bind_direct=True for direct:*,
            #    403 source_not_bound for unbound channel:* or non-direct custom source.
            enq1 = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/inbox",
                json={
                    "source_id": "direct:auto_bound",
                    "priority": "normal",
                    "content": {"text": "first direct"},
                    "idempotency_key": "idem_sb_1",
                },
            )
            assert enq1.status_code == 200
            assert enq1.json()["created"] is True
            seq_after_1 = (await client.get(f"/v3/switchboard/endpoints/{ep_id}")).json()[
                "last_inbox_seq"
            ]

            enq1_dup = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/inbox",
                json={
                    "source_id": "direct:auto_bound",
                    "priority": "normal",
                    "content": {"text": "first direct"},
                    "idempotency_key": "idem_sb_1",
                },
            )
            assert enq1_dup.status_code == 200
            assert enq1_dup.json()["created"] is False
            assert enq1_dup.json()["inbox_id"] == enq1.json()["inbox_id"]
            assert (
                (await client.get(f"/v3/switchboard/endpoints/{ep_id}")).json()["last_inbox_seq"]
                == seq_after_1
            )

            for unbound_sid in ("channel:never_joined", "custom:unbound"):
                unb_resp = await client.post(
                    f"/v3/switchboard/endpoints/{ep_id}/inbox",
                    json={"source_id": unbound_sid, "content": {"text": "blocked"}},
                )
                assert unb_resp.status_code == 403
                assert unb_resp.json()["code"] == "source_not_bound"

            # 5. DELETE /sources: channel:* -> 400; direct unbind drops pending & resyncs wake!
            del_ch = await client.delete(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                params={"source_id": f"channel:{ch_id}"},
            )
            assert del_ch.status_code == 400

            del_dir = await client.delete(
                f"/v3/switchboard/endpoints/{ep_id}/sources",
                params={"source_id": "direct:auto_bound"},
            )
            assert del_dir.status_code == 200 and del_dir.json()["removed"] is True
            assert (await client.get(f"/v3/threads/{th_id}")).json()["has_pending_work"] is False

            # 6. POST /poll: empty -> woken=False, pending_low_count=0; with low item -> woken=True!
            poll_empty = await client.post(f"/v3/switchboard/endpoints/{ep_id}/poll")
            assert poll_empty.status_code == 200
            assert poll_empty.json() == {
                "endpoint_id": ep_id,
                "woken": False,
                "pending_low_count": 0,
            }

            enq_lo = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/inbox",
                json={
                    "source_id": "direct:ops",
                    "priority": "low",
                    "content": {"text": "low background item"},
                },
            )
            assert enq_lo.status_code == 200
            poll_wake = await client.post(f"/v3/switchboard/endpoints/{ep_id}/poll")
            assert poll_wake.status_code == 200
            assert poll_wake.json() == {
                "endpoint_id": ep_id,
                "woken": True,
                "pending_low_count": 1,
            }
            # Clean withdraw by inbox_id via /v3/switchboard/endpoints/{id}/withdraw.
            wd_lo = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/withdraw",
                json={"inbox_id": enq_lo.json()["inbox_id"]},
            )
            assert wd_lo.status_code == 200 and wd_lo.json()["withdrawn_count"] == 1

            # 7. Scheduler cross_namespace_forbidden & auto_bind_direct=False guards.
            async with pg_database.session() as s:
                with pytest.raises(ForbiddenError) as exc_ns:
                    await stack.switchboard.enqueue(
                        s,
                        SwitchboardEnqueueInput(
                            endpoint_id=ep_id,
                            source_id="direct:ops",
                            body_text="wrong ns",
                            expected_namespace="other_ns",
                        ),
                    )
                assert exc_ns.value.code == "cross_namespace_forbidden"

                with pytest.raises(ForbiddenError) as exc_nobind:
                    await stack.switchboard.enqueue(
                        s,
                        SwitchboardEnqueueInput(
                            endpoint_id=ep_id,
                            source_id="direct:new_no_autobind",
                            body_text="no autobind",
                            auto_bind_direct=False,
                        ),
                    )
                assert exc_nobind.value.code == "source_not_bound"

            # 8. Retired endpoint guards: archive -> PATCH {} & POST /inbox -> 409 endpoint_retired!
            arch_resp = await client.post(f"/v3/threads/{th_id}/archive")
            assert arch_resp.status_code == 200

            patch_empty_ret = await client.patch(
                f"/v3/switchboard/endpoints/{ep_id}",
                json={},
            )
            assert patch_empty_ret.status_code == 409
            assert patch_empty_ret.json()["code"] == "endpoint_retired"

            inbox_ret = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/inbox",
                json={"source_id": "direct:ops", "content": {"text": "too late"}},
            )
            assert inbox_ret.status_code == 409
            assert inbox_ret.json()["code"] == "endpoint_retired"

            # 9. Tombstoned scope returns 410 tombstoned!
            tomb_resp = await client.post(
                "/v3/tombstones",
                json={"scope_type": "resource_group", "scope_id": rg_id, "reason": "purge_test"},
            )
            assert tomb_resp.status_code == 200
            get_tomb = await client.get(f"/v3/switchboard/endpoints/{ep_id}")
            assert get_tomb.status_code == 410
            assert get_tomb.json()["code"] == "tombstoned"
            inbox_tomb = await client.post(
                f"/v3/switchboard/endpoints/{ep_id}/inbox",
                json={"source_id": "direct:ops", "content": {"text": "tombstoned"}},
            )
            assert inbox_tomb.status_code == 410
            assert inbox_tomb.json()["code"] == "tombstoned"
