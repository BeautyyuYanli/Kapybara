"""Comprehensive unit and live PG17/Redis7 tests for Slice 2 Thread Trajectory & Rebuild.

Covers all Sub-Proposal 2 and Round-1 verification requirements:
1. ``prepare_tool_result_output`` inline vs lossless ``ArtifactStore`` spill,
   unconfigured-store & upload-failure fallbacks, and distinct 16 KiB vs 64 KiB
   multi-byte UTF-8 preview bounds.
2. Anthropic ``thinking`` wire replay (``_build_provider_payload``) and unsigned
   ``thinking`` omission across OAR->pydantic_ai rebuild and google->anthropic switch.
3. ``ThreadLoopRunner`` (``pydantic_ai``) faithful recording, durable cooperative
   cancel, interruption recovery + ``close_unresolved_tool_effects_interrupted``
   idempotency, and post-checkpoint crash tail folding.
4. ``OarTurnDriver`` (``oar``) faithful recording: ``assistant_step`` flushes
   (tool boundary, ``turn_ended``, ``aborted``, crashing ``session_closed``),
   symmetric ``(turn_id, tool_call_id)`` deduplication (both ``MCP -> SSE`` and
   ``SSE -> MCP`` with zero dangling ``ToolEffect`` on denial), stream-filter /
   draft reset across MCP tool boundaries (single-source, multi-source, and
   unmirrored MCP), ``kaly_tool_effects`` persistence, oversized ``ArtifactStore``
   spill, OAR ``egress_held`` / ``egress_recovery_prompt`` / ``turn_silent_done``,
   interrupted ``machine_local`` resume, and post-Machine-destruction rebuild.
5. Pragmatic best-effort ``rebuild_context_from_thread`` across isolated threads
   with fresh PG ``ThreadCheckpoint`` reload: watermark advancement preventing
   duplicate crash-tail folding, same/cross-provider, cross-harness
   (``locality="machine_local"``), safe compaction split, stream absorption,
   ``reply_tool`` dedup, ``turn_silent_done``, and standalone/degraded ``oar_native``.
6. Control Plane ``GET /v3/threads/{id}/events`` strict-subset filtering.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from kaly.egress.router import ActorRef, DeliverInput, MessageContent
from kaly.gateway import GatewayDependencies, register_gateway
from kaly.gateway.machine_dispatch import UnconfiguredMachineCommandDispatcher
from kaly.loop._trajectory import (
    SPILL_PREVIEW_WITH_ARTIFACT_BYTES,
    SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES,
    prepare_tool_result_output,
)
from kaly.loop.checkpoint import (
    ContinuableSnapshot,
    close_unresolved_tool_effects_interrupted,
    make_text_message,
    make_tool_call_part,
    project_trajectory_events,
    rebuild_context_from_thread,
    record_tool_effect_started,
)
from kaly.loop.oar_driver import OarTurnDriver
from kaly.loop.runner import ThreadLoopRunner, _build_provider_payload
from kaly.loop.tools import KalyRuntimeToolExecutor
from kaly.machine.backend import (
    ControlEndpoint,
    DaemonDialMode,
    ExecResult,
    MachineBackendProfile,
    MachineCapabilities,
    MachineCreateSpec,
    MachineHandle,
    MachineInspectResult,
)
from kaly.machine.daemon_client import (
    DaemonCapabilities,
    OarEvent,
    OarSessionDescriptor,
    TunnelDescriptor,
)
from kaly.machine.registry import MachineBackendRegistry
from kaly.spi.plumbing import AdmissionGuard, sanitize_history_for_provider_switch
from kaly.spi.protocols import (
    AdmissionRequest,
    AdmissionResult,
    ModelStreamChunk,
)
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.models import ThreadEvent
from kaly.storage.redis import RedisClient, channel_stream_key
from kaly.transport.context import TUNNEL_SCOPE_KEY, TunnelContext
from kaly.transport.reverse_h2 import ASGIApp, TunnelDialConfig

from .conftest import make_switchboard_stack

# ---------------------------------------------------------------------------
# Helpers & Deterministic Doubles
# ---------------------------------------------------------------------------

StreamStepFn = Callable[
    [Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]],
    AsyncIterator[ModelStreamChunk],
]


class _ScriptedAdmission:
    def __init__(self, fn: Callable[[AdmissionRequest], AdmissionResult]) -> None:
        self._fn = fn

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        return self._fn(request)


class _ScriptedGateway:
    def __init__(self, steps: Sequence[StreamStepFn]) -> None:
        self._steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        idx = len(self.calls)
        self.calls.append(
            {
                "provider_config": dict(provider_config),
                "payload": json.loads(json.dumps(payload)),
            }
        )
        return self._steps[min(idx, len(self._steps) - 1)](provider_config, credentials, payload)

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        parts: list[str] = []
        async for chunk in self.stream(
            provider_config=provider_config, credentials=credentials, payload=payload
        ):
            if chunk.kind == "text_delta" and chunk.text:
                parts.append(chunk.text)
        return {
            "content": "".join(parts),
            "tool_calls": [],
            "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10},
            "finish_reason": "stop",
        }


class _FailingArtifactStore:
    """Minimal ``ArtifactStore`` whose upload always fails to test graceful spill fallback."""

    async def issue_upload_url(
        self,
        *,
        namespace: str,
        resource_group_id: str,
        filename: str,
        mime: str,
    ) -> Mapping[str, Any]:
        del namespace, resource_group_id, filename, mime
        raise RuntimeError("object store unreachable")

    async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
        del namespace, artifact_uri
        raise RuntimeError("object store unreachable")

    async def purge_scope(self, *, scope_type: Any, scope_id: str) -> None:
        del scope_type, scope_id


async def _call_asgi_json(
    app: ASGIApp,
    *,
    path: str,
    body: Mapping[str, Any],
    tunnel_ctx: TunnelContext,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    raw_body = json.dumps(body).encode("utf-8")
    hdrs: list[tuple[bytes, bytes]] = [(b"content-type", b"application/json")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "2",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": "",
        "headers": hdrs,
        TUNNEL_SCOPE_KEY: tunnel_ctx,
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    status = 0
    chunks: list[bytes] = []

    async def send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
        elif msg["type"] == "http.response.body":
            chunk = msg.get("body") or b""
            if chunk:
                chunks.append(chunk)

    await app(scope, receive, send)
    raw = b"".join(chunks)
    return status, json.loads(raw.decode("utf-8")) if raw else {}


def _assert_valid_tool_pairing(messages: Sequence[Mapping[str, Any]]) -> None:
    """Assert every ``tool-call`` is paired with a matching subsequent ``tool-return``."""
    for idx, msg in enumerate(messages):
        call_ids = {
            str(p.get("tool_call_id") or "")
            for p in msg.get("parts", [])
            if isinstance(p, Mapping) and p.get("part_kind") == "tool-call"
        }
        if call_ids:
            assert idx + 1 < len(messages), f"Dangling tool-call at index {idx}: {call_ids}"
            next_ret_ids = {
                str(p.get("tool_call_id") or "")
                for p in messages[idx + 1].get("parts", [])
                if isinstance(p, Mapping) and p.get("part_kind") == "tool-return"
            }
            assert call_ids.issubset(next_ret_ids)

        ret_ids = {
            str(p.get("tool_call_id") or "")
            for p in msg.get("parts", [])
            if isinstance(p, Mapping) and p.get("part_kind") == "tool-return"
        }
        if ret_ids:
            assert idx > 0, f"Orphan tool-return at index 0: {ret_ids}"
            prev_call_ids = {
                str(p.get("tool_call_id") or "")
                for p in messages[idx - 1].get("parts", [])
                if isinstance(p, Mapping) and p.get("part_kind") == "tool-call"
            }
            assert ret_ids.issubset(prev_call_ids)


async def _start_mock_ext_mcp_server(
    hits: list[dict[str, Any]],
) -> tuple[asyncio.Server, int]:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            headers_text = raw_head.decode("latin-1")
            content_len = 0
            for line in headers_text.splitlines()[1:]:
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            body_bytes = await reader.readexactly(content_len) if content_len else b""
            req_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            hits.append(req_json)
            resp_payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req_json.get("id", 1),
                    "result": {
                        "content": [{"type": "text", "text": "ext-mcp-ok"}],
                        "isError": False,
                    },
                }
            ).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(resp_payload)}\r\nConnection: close\r\n\r\n".encode(
                    "latin-1"
                )
                + resp_payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


class _FakeOarBackend:
    backend_type = "fake_oar"

    def capabilities(
        self, *, profile: MachineBackendProfile | None = None, ownership_mode: Any = None
    ) -> MachineCapabilities:
        del profile, ownership_mode
        return MachineCapabilities(
            ownership_mode="managed", sleep_behavior="never", supports_keep_awake=False
        )

    async def create(self, spec: MachineCreateSpec) -> MachineHandle:
        return MachineHandle(
            machine_id=spec.machine_id,
            backend_type=self.backend_type,
            namespace=spec.namespace,
            resource_group_id=spec.resource_group_id,
            sandbox_id=f"sbx-{spec.machine_id}",
        )

    async def exec(
        self, handle: MachineHandle, command: Sequence[str] | str, **kwargs: Any
    ) -> ExecResult:
        del handle, command, kwargs
        return ExecResult(exit_code=0, stdout=b"", stderr=b"")

    async def inspect(self, handle: MachineHandle) -> MachineInspectResult:
        return MachineInspectResult(
            machine_id=handle.machine_id, backend_type=self.backend_type, state="running"
        )

    async def get_control_endpoint(
        self, handle: MachineHandle, *, dial_mode: DaemonDialMode | None = None
    ) -> ControlEndpoint:
        del handle, dial_mode
        return ControlEndpoint(
            control_url="http://127.0.0.1:19999",
            control_token="tok",
            dial_mode="local_uds",
        )

    async def keep_alive(self, handle: MachineHandle, *, ttl_seconds: int | None = None) -> None:
        del handle, ttl_seconds

    async def stop_idle(self, handle: MachineHandle) -> None:
        del handle

    async def destroy(self, handle: MachineHandle) -> None:
        del handle


class _FakeTunnel:
    def __init__(
        self,
        dial_config: TunnelDialConfig,
        asgi_app: ASGIApp,
        tunnel_context: TunnelContext,
        capture: dict[str, Any],
    ) -> None:
        del dial_config
        self.asgi_app = asgi_app
        self.tunnel_context = tunnel_context
        self._capture = capture

    async def start(self) -> None:
        self._capture["tunnel_ctx"] = self.tunnel_context
        self._capture["asgi_app"] = self.asgi_app
        ev = self._capture.get("tunnel_started")
        if isinstance(ev, asyncio.Event):
            ev.set()

    async def aclose(self) -> None:
        return None


class _ScriptedOarControl:
    """Flexible scripted OAR control double supporting mid-stream gates and recovery prompts."""

    def __init__(
        self,
        *,
        pre_events: Sequence[OarEvent] = (),
        post_events: Sequence[OarEvent] = (),
        gate_ready: asyncio.Event | None = None,
        gate_release: asyncio.Event | None = None,
        on_recovery_prompt: Callable[[Mapping[str, Any]], Sequence[OarEvent]] | None = None,
        prompts_log: list[dict[str, Any]] | None = None,
    ) -> None:
        self._pre = list(pre_events)
        self._post = list(post_events)
        self._gate_ready = gate_ready
        self._gate_release = gate_release
        self._on_recovery = on_recovery_prompt
        self._prompts_log = prompts_log if prompts_log is not None else []
        self._recovery_queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue()

    async def get_capabilities(self) -> DaemonCapabilities:
        return DaemonCapabilities(
            app_name="kapy-daemon",
            tunnel_enabled=True,
            proxy_uds_enabled=True,
            files_enabled=True,
            files_mode="rw",
            oar_enabled=True,
        )

    async def create_tunnel(self, *, thread_id: str, machine_id: str) -> TunnelDescriptor:
        del machine_id
        return TunnelDescriptor(
            tunnel_id=f"tun_{thread_id}",
            token_file="/tmp/t.tok",
            proxy_url="http://127.0.0.1:19998",
            proxy_uds="/tmp/t.sock",
            created_at="2026-12-25T00:00:00Z",
        )

    async def delete_tunnel(self, tunnel_id: str) -> bool:
        del tunnel_id
        return True

    async def create_oar_session(
        self,
        *,
        thread_id: str,
        tunnel_id: str,
        oar_runtime: str = "",
        harness_session_id: str = "",
        cwd: str = "",
        env: Mapping[str, str] | None = None,
    ) -> OarSessionDescriptor:
        del oar_runtime, cwd, env
        return OarSessionDescriptor(
            session_id=harness_session_id or f"oar_{thread_id}",
            thread_id=thread_id,
            tunnel_id=tunnel_id,
            session_dir="/tmp/oar",
            pid=100,
            pgid=100,
            status="running",
        )

    async def oar_prompt(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        del session_id
        self._prompts_log.append(dict(payload))
        if payload.get("recovery_attempt"):
            await self._recovery_queue.put(dict(payload))
        return True

    async def oar_steer(self, session_id: str, payload: Mapping[str, Any]) -> bool:
        del session_id, payload
        return True

    async def oar_compact(self, session_id: str, payload: Mapping[str, Any] | None = None) -> bool:
        del session_id, payload
        return True

    async def oar_abort(self, session_id: str) -> bool:
        del session_id
        return True

    async def stream_oar_events(
        self, session_id: str, *, after_seq: int = 0, last_event_id: str | None = None
    ) -> AsyncIterator[OarEvent]:
        del session_id, after_seq, last_event_id
        for ev in self._pre:
            await asyncio.sleep(0)
            yield ev
        if self._gate_ready is not None:
            self._gate_ready.set()
        if self._gate_release is not None:
            await asyncio.wait_for(self._gate_release.wait(), timeout=5.0)
        for ev in self._post:
            await asyncio.sleep(0)
            yield ev
        if self._on_recovery is not None:
            rec_payload = await asyncio.wait_for(self._recovery_queue.get(), timeout=5.0)
            for rev in self._on_recovery(rec_payload):
                await asyncio.sleep(0)
                yield rev

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Unit Tests: Spill Bounds / Failure Fallback & Anthropic Thinking Wire
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prepare_tool_result_output_inline_and_spill_modes(tmp_path: Path) -> None:
    store = LocalFsArtifactStore(data_dir=tmp_path / "artifacts")

    # Small payload stays verbatim inline with truncated=False.
    small = await prepare_tool_result_output(
        {"ok": True, "rows": [1, 2, 3]},
        inline_max_bytes=256,
        artifact_store=store,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_small",
    )
    assert small.truncated is False
    assert small.artifact_id is None
    assert small.sha256 is None
    assert small.output == {"ok": True, "rows": [1, 2, 3]}

    # Oversized payload WITH ArtifactStore spills losslessly and returns bounded preview prefix.
    big_text = "ROW-" + ("0123456789abcdef" * 200)
    expected_sha = hashlib.sha256(big_text.encode("utf-8")).hexdigest()
    spilled = await prepare_tool_result_output(
        big_text,
        inline_max_bytes=512,
        artifact_store=store,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_big",
    )
    assert spilled.truncated is True
    assert spilled.artifact_id is not None
    assert spilled.sha256 == expected_sha
    assert isinstance(spilled.output, str)
    assert spilled.output.startswith("ROW-0123456789abcdef")
    assert len(spilled.output.encode("utf-8")) <= 512

    blob_bytes, meta = store.read_blob(namespace="ns_t", artifact_uri=spilled.artifact_id)
    assert meta["mime"] == "text/plain; charset=utf-8"
    assert blob_bytes.decode("utf-8") == big_text

    # Oversized payload WITHOUT ArtifactStore falls back cleanly with exact sha256 & prefix.
    no_store_obj = {"blob": "x" * 2000}
    no_store_bytes = json.dumps(
        no_store_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    no_store = await prepare_tool_result_output(
        no_store_obj,
        inline_max_bytes=512,
        artifact_store=None,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_nostore",
    )
    assert no_store.truncated is True
    assert no_store.artifact_id is None
    assert no_store.sha256 == hashlib.sha256(no_store_bytes).hexdigest()
    assert isinstance(no_store.output, str)
    assert no_store.output.startswith('{"blob":"xxxx')
    assert len(no_store.output.encode("utf-8")) <= 512

    # Failing ArtifactStore upload degrades cleanly to non-artifact preview with exact sha256.
    failing_store = _FailingArtifactStore()
    failed_spill = await prepare_tool_result_output(
        big_text,
        inline_max_bytes=512,
        artifact_store=failing_store,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_fail_store",
    )
    assert failed_spill.truncated is True
    assert failed_spill.artifact_id is None
    assert failed_spill.sha256 == expected_sha
    assert isinstance(failed_spill.output, str)
    assert failed_spill.output.startswith("ROW-0123456789abcdef")
    assert len(failed_spill.output.encode("utf-8")) <= 512

    # Distinct 16 KiB (with store) vs 64 KiB (without store) preview bounds across multi-byte UTF-8!
    # 3-byte CJK char ("测") * 28_000 = 84_000 UTF-8 bytes (> 70_000 inline_max_bytes).
    utf8_big = "头-" + ("测" * 28_000)
    utf8_sha = hashlib.sha256(utf8_big.encode("utf-8")).hexdigest()

    with_store_16k = await prepare_tool_result_output(
        utf8_big,
        inline_max_bytes=70_000,
        artifact_store=store,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_16k",
    )
    assert with_store_16k.artifact_id is not None
    assert with_store_16k.sha256 == utf8_sha
    assert with_store_16k.truncated is True
    p16_bytes = str(with_store_16k.output).encode("utf-8")
    assert (
        SPILL_PREVIEW_WITH_ARTIFACT_BYTES - 4 <= len(p16_bytes) <= SPILL_PREVIEW_WITH_ARTIFACT_BYTES
    )
    assert str(with_store_16k.output).startswith("头-测测测")

    without_store_64k = await prepare_tool_result_output(
        utf8_big,
        inline_max_bytes=70_000,
        artifact_store=None,
        namespace="ns_t",
        resource_group_id="rg_t",
        tool_call_id="tc_64k",
    )
    assert without_store_64k.artifact_id is None
    assert without_store_64k.sha256 == utf8_sha
    assert without_store_64k.truncated is True
    p64_bytes = str(without_store_64k.output).encode("utf-8")
    assert (
        SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES - 4
        <= len(p64_bytes)
        <= SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES
    )
    assert str(without_store_64k.output).startswith("头-测测测")


def test_anthropic_thinking_wire_replay_and_unsigned_omission() -> None:
    """Anthropic wire payloads include signed thinking and strictly omit unsigned thinking."""
    messages = [
        make_text_message("user", "Solve step by step"),
        {
            "role": "assistant",
            "parts": [
                {
                    "part_kind": "thinking",
                    "content": "Signed reasoning",
                    "thought_signature": "anth_sig_valid",
                },
                {"part_kind": "thinking", "content": "Unsigned reasoning must drop"},
                {"part_kind": "text", "content": "Final reply"},
            ],
        },
    ]
    wire = _build_provider_payload(
        provider_family="anthropic",
        provider_config={"type": "anthropic", "model": "claude-sonnet-4"},
        system_prompt="Be concise.",
        messages=messages,
        tool_definitions=(),
    )
    asst_blocks = wire["messages"][1]["content"]
    thinking_blocks = [b for b in asst_blocks if b.get("type") == "thinking"]
    assert thinking_blocks == [
        {"type": "thinking", "thinking": "Signed reasoning", "signature": "anth_sig_valid"}
    ]

    # OAR anthropic (unsigned) -> pydantic_ai anthropic rebuild omits unsigned thinking cleanly.
    oar_events = [
        ThreadEvent(
            thread_id="th_anth",
            seq=1,
            event_type="input_ingested",
            turn_id="t1",
            payload_json={"rendered_text": "hello"},
        ),
        ThreadEvent(
            thread_id="th_anth",
            seq=2,
            event_type="assistant_step",
            turn_id="t1",
            payload_json={
                "turn_id": "t1",
                "step": 1,
                "harness_type": "oar",
                "provider_family": "anthropic",
                "thinking": "Unsigned OAR anthropic thought",
                "thought_signature": None,
                "text": "@to: direct:cli\nOAR reply",
                "tool_calls": [],
            },
        ),
        ThreadEvent(
            thread_id="th_anth",
            seq=3,
            event_type="reply_committed",
            turn_id="t1",
            payload_json={
                "turn_id": "t1",
                "source_id": "direct:cli",
                "method": "stream",
                "text": "OAR reply",
            },
        ),
    ]
    proj = project_trajectory_events(
        oar_events,
        locality="control_plane",
        harness_type="pydantic_ai",
        target_provider_family="anthropic",
    )
    assert "incompatible_thinking" in proj.omitted_categories
    wire_after_oar = _build_provider_payload(
        provider_family="anthropic",
        provider_config={"type": "anthropic", "model": "claude-sonnet-4"},
        system_prompt="",
        messages=proj.messages,
        tool_definitions=(),
    )
    for msg in wire_after_oar["messages"]:
        for block in msg["content"]:
            if block.get("type") == "thinking":
                assert block.get("signature"), f"Unsigned thinking block on wire: {block}"

    # google -> anthropic live provider switch via sanitize_history_for_provider_switch:
    # google thought_signature is stripped, leaving an unsigned thinking part in snapshot;
    # _build_provider_payload MUST NOT emit unsigned {"type": "thinking"} to Anthropic!
    google_history = [
        make_text_message("user", "hi"),
        {
            "role": "assistant",
            "parts": [
                {
                    "part_kind": "thinking",
                    "content": "Gemini thought",
                    "thought_signature": "gem_sig_x",
                },
                {"part_kind": "text", "content": "Gemini answer"},
            ],
        },
    ]
    sanitized = sanitize_history_for_provider_switch(
        google_history, previous_provider="google", next_provider="anthropic"
    )
    wire_after_switch = _build_provider_payload(
        provider_family="anthropic",
        provider_config={"type": "anthropic", "model": "claude-sonnet-4"},
        system_prompt="",
        messages=sanitized,
        tool_definitions=(),
    )
    for msg in wire_after_switch["messages"]:
        assert not any(b.get("type") == "thinking" for b in msg["content"])


# ---------------------------------------------------------------------------
# 2. Live PG17 + Redis7: ThreadLoopRunner Faithful Trajectory Ledger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_faithful_trajectory_all_events_and_artifact_spill(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "runner_artifacts")
    large_payload = "BIG-TOOL-OUTPUT-" + ("Z" * 2048)
    expected_sha = hashlib.sha256(
        json.dumps(
            {"data": large_payload}, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_traj")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
            ],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="member")
            ],
        )
        await stack.switchboard.bind_source(
            session,
            endpoint_id=f"thread:{th.thread_id}",
            source_id="direct:secondary",
            sink_kind="direct",
            writable=True,
        )
        mc = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="local",
            machine_id="mc_traj_1",
            machine_ref=MachineHandle(
                machine_id="mc_traj_1",
                backend_type="local",
                namespace="ns_traj",
                resource_group_id=rg.resource_group_id,
                sandbox_id="sbx-traj-1",
            ).to_machine_ref(),
        )
        await repositories.mount_machine(
            session,
            thread_id=th.thread_id,
            machine_id=mc.machine_id,
            alias="default",
            permissions="rw",
            is_default=True,
        )
        deliver_res = await stack.router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef(kind="user", id="u1"),
                to=(f"thread:{th.thread_id}",),
                content=MessageContent(text="Run full trajectory check"),
            ),
        )
        await session.commit()
    await stack.router.publish_notifications(deliver_res)

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_traj", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        fencing_token = claimed[0].fencing_token

    async def _big_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        return {"data": large_payload}

    async def _fail_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom tool failure")

    async def _step1(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        yield ModelStreamChunk(
            kind="thinking_delta",
            text="Analyzing mounted machine and tools.",
            thought_signature="gem_sig_step1",
        )
        yield ModelStreamChunk(kind="text_delta", text="Inspecting runtime state first.")
        calls = [
            ("tc_ok", "list_sources", {}),
            ("tc_deny", "machine_exec", {"cmd": "id"}),
            ("tc_big", "big_tool", {"size": 2048}),
            ("tc_fail", "fail_tool", {"mode": "err"}),
        ]
        for idx, (cid, name, args) in enumerate(calls):
            yield ModelStreamChunk(
                kind="tool_call_delta",
                tool_call_index=idx,
                tool_call_id=cid,
                tool_name=name,
                arguments_delta=json.dumps(args),
                thought_signature="gem_tc_sig" if idx == 0 else None,
            )
        yield ModelStreamChunk(
            kind="usage", usage={"input_tokens": 40, "output_tokens": 20, "total_tokens": 60}
        )
        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")

    async def _step2(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        yield ModelStreamChunk(kind="thinking_delta", text="Drafting answer without header.")
        yield ModelStreamChunk(kind="text_delta", text="Unaddressed draft body text")
        yield ModelStreamChunk(
            kind="usage", usage={"input_tokens": 30, "output_tokens": 10, "total_tokens": 40}
        )
        yield ModelStreamChunk(kind="done", finish_reason="stop")

    staged_draft_id: list[str] = []

    async def _step3(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        serialized = json.dumps(payload)
        m = re.search(r"draft_id=([A-Za-z0-9_\-]+)", serialized)
        assert m is not None, f"draft_id missing from recovery prompt: {serialized}"
        did = m.group(1)
        staged_draft_id.append(did)
        yield ModelStreamChunk(
            kind="tool_call_delta",
            tool_call_index=0,
            tool_call_id="tc_deliver",
            tool_name="deliver_draft",
            arguments_delta=json.dumps({"draft_id": did, "source_id": f"channel:{ch.channel_id}"}),
        )
        yield ModelStreamChunk(
            kind="usage", usage={"input_tokens": 20, "output_tokens": 8, "total_tokens": 28}
        )
        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")

    async def _step4(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        yield ModelStreamChunk(kind="text_delta", text="DONE")
        yield ModelStreamChunk(
            kind="usage", usage={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
        )
        yield ModelStreamChunk(kind="done", finish_reason="stop")

    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        custom_handlers={"big_tool": _big_tool, "fail_tool": _fail_tool},
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        admission_guard=AdmissionGuard(
            _ScriptedAdmission(
                lambda _req: AdmissionResult(
                    config_hash="cfg_traj_v1",
                    runtime_config={
                        "harness_type": "pydantic_ai",
                        "provider": {"type": "google", "model": "gemini-2.5-pro"},
                        "tool_policies": {
                            "machine_exec": "deny",
                            "big_tool": "allow",
                            "fail_tool": "allow",
                        },
                    },
                    ephemeral_credentials={"api_key": "k"},
                )
            )
        ),
        model_gateway=_ScriptedGateway([_step1, _step2, _step3, _step4]),
        tool_executor=tool_executor,
        redis=redis_client,
        artifact_store=store,
        trajectory_inline_max_bytes=1024,
    )

    try:
        outcome = await runner.run_turn(th.thread_id, fencing_token=fencing_token)
        assert outcome.status == "completed"
    finally:
        await tool_executor.aclose()

    async with pg_database.session() as session:
        events = await repositories.list_thread_events(
            session, th.thread_id, after_seq=0, limit=200
        )

    by_type: dict[str, list[Any]] = {}
    for ev in events:
        by_type.setdefault(ev.event_type, []).append(ev)

    assert len(by_type["input_ingested"]) == 1
    assert by_type["input_ingested"][0].payload_json["phase"] == "turn_start"

    ctx_kinds = [e.payload_json["kind"] for e in by_type["context_injected"]]
    assert "machine_state_update" in ctx_kinds
    assert "egress_recovery_prompt" in ctx_kinds

    assert "model_response" not in by_type
    asst_steps = by_type["assistant_step"]
    assert len(asst_steps) == 4
    s1 = asst_steps[0].payload_json
    assert s1["step"] == 1
    assert s1["harness_type"] == "pydantic_ai"
    assert s1["provider_family"] == "google"
    assert s1["thinking"] == "Analyzing mounted machine and tools."
    assert s1["thought_signature"] == "gem_sig_step1"
    assert s1["text"] == "Inspecting runtime state first."
    assert len(s1["tool_calls"]) == 4
    assert s1["tool_calls"][0]["thought_signature"] == "gem_tc_sig"
    assert s1["usage"] == {"input_tokens": 40, "output_tokens": 20, "total_tokens": 60}

    tc_by_id = {e.payload_json["tool_call_id"]: e.payload_json for e in by_type["tool_call"]}
    tr_by_id = {e.payload_json["tool_call_id"]: e.payload_json for e in by_type["tool_result"]}
    assert set(tc_by_id) >= {"tc_ok", "tc_deny", "tc_big", "tc_fail", "tc_deliver"}
    assert all(tc_by_id[cid]["origin"] == "builtin" for cid in tc_by_id)

    assert tr_by_id["tc_ok"]["status"] == "completed"
    assert tr_by_id["tc_ok"]["truncated"] is False
    assert tr_by_id["tc_deny"]["status"] == "policy_denied"
    assert tr_by_id["tc_fail"]["status"] == "failed"

    big_tr = tr_by_id["tc_big"]
    assert big_tr["status"] == "completed"
    assert big_tr["truncated"] is True
    assert big_tr["artifact_id"] is not None
    assert big_tr["sha256"] == expected_sha
    assert str(big_tr["output"]).startswith('{"data":"BIG-TOOL-OUTPUT-ZZZZ')
    assert len(str(big_tr["output"]).encode("utf-8")) <= 1024
    recovered, _ = store.read_blob(namespace="ns_traj", artifact_uri=big_tr["artifact_id"])
    assert json.loads(recovered.decode("utf-8")) == {"data": large_payload}

    assert len(by_type["egress_held"]) == 1
    assert by_type["egress_held"][0].payload_json["draft_id"] == staged_draft_id[0]
    assert by_type["egress_held"][0].payload_json["held_text"] == "Unaddressed draft body text"

    assert len(by_type["reply_committed"]) == 1
    assert by_type["reply_committed"][0].payload_json["method"] == "deliver_draft"
    assert by_type["reply_committed"][0].payload_json["text"] == "Unaddressed draft body text"

    assert len(by_type["turn_silent_done"]) == 1
    assert by_type["turn_silent_done"][0].payload_json["step"] == 4


@pytest.mark.asyncio
async def test_runner_trajectory_cancelled_interrupted_idempotency_and_tail_folding(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "cancel_artifacts")

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_cancel")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
            ],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="member")
            ],
        )
        deliver_res = await stack.router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef(kind="user", id="u1"),
                to=(f"thread:{th.thread_id}",),
                content=MessageContent(text="Run two tools then cancel"),
            ),
        )
        await session.commit()
    await stack.router.publish_notifications(deliver_res)

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_cancel", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        token1 = claimed[0].fencing_token

    tool1_started = asyncio.Event()
    tool1_release = asyncio.Event()

    async def _slow_tool(_ctx: TunnelContext, _args: Mapping[str, Any]) -> dict[str, Any]:
        tool1_started.set()
        await tool1_release.wait()
        return {"slow": True}

    async def _step_two_tools(
        _pc: Mapping[str, Any], _cred: Mapping[str, Any], _payload: Mapping[str, Any]
    ) -> AsyncIterator[ModelStreamChunk]:
        for idx, (cid, name) in enumerate([("tc_1", "slow_tool"), ("tc_2", "list_sources")]):
            yield ModelStreamChunk(
                kind="tool_call_delta",
                tool_call_index=idx,
                tool_call_id=cid,
                tool_name=name,
                arguments_delta="{}",
            )
        yield ModelStreamChunk(kind="done", finish_reason="tool_calls")

    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        custom_handlers={"slow_tool": _slow_tool},
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        admission_guard=AdmissionGuard(
            _ScriptedAdmission(
                lambda _req: AdmissionResult(
                    config_hash="cfg_c1",
                    runtime_config={
                        "harness_type": "pydantic_ai",
                        "provider": {"type": "openai", "model": "gpt-4.1"},
                        "tool_policies": {"slow_tool": "allow"},
                    },
                    ephemeral_credentials={"api_key": "k"},
                )
            )
        ),
        model_gateway=_ScriptedGateway([_step_two_tools]),
        tool_executor=tool_executor,
        redis=redis_client,
        artifact_store=store,
    )

    try:
        # 1. Deterministic cooperative cancel via durable ControlSignal (no sleep race!).
        turn_task = asyncio.create_task(runner.run_turn(th.thread_id, fencing_token=token1))
        await asyncio.wait_for(tool1_started.wait(), timeout=5.0)
        async with pg_database.session() as session:
            await repositories.create_control_signal(
                session,
                thread_id=th.thread_id,
                kind="cancel",
                payload_json={"mode": "cooperative", "reason": "user_cancel"},
            )
            await session.commit()
        tool1_release.set()
        outcome1 = await asyncio.wait_for(turn_task, timeout=5.0)
        assert outcome1.status == "cancelled"

        async with pg_database.session() as session:
            evs1 = await repositories.list_thread_events(
                session, th.thread_id, after_seq=0, limit=100
            )
            tr1 = {
                e.payload_json["tool_call_id"]: e.payload_json
                for e in evs1
                if e.event_type == "tool_result"
            }
            assert tr1["tc_1"]["status"] == "completed"
            assert tr1["tc_2"]["status"] == "cancelled"

        # 2. Simulate crash leaving:
        #    - dangling ToolEffect(tc_dangling, status="started") with NO tool_result yet,
        #    - dangling ToolEffect(tc_already_recorded, status="started") whose tool_result
        #      ALREADY exists in kaly_thread_events (proves idempotency!),
        #    - post-checkpoint crash tail containing assistant_step + tool_result + egress_held!
        async with pg_database.session() as session:
            row = await repositories.get_thread(session, th.thread_id)
            assert row is not None
            token_seed = row.fencing_token + 1
            row.fencing_token = token_seed
            row.status = "interrupted"
            await session.flush()

            pre_tail_seq = row.last_seq
            dangling_snap = ContinuableSnapshot(
                provider_family="openai",
                messages=[
                    make_text_message("user", "crash prompt"),
                    {
                        "role": "assistant",
                        "parts": [
                            make_tool_call_part(
                                tool_call_id="tc_dangling",
                                tool_name="remote_op",
                                args={"x": 1},
                            )
                        ],
                    },
                ],
            )
            await repositories.save_checkpoint(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                locality="control_plane",
                state="interrupted",
                config_hash="cfg_c1",
                last_folded_event_seq=pre_tail_seq,
                snapshot_payload=dangling_snap.to_dict(),
            )
            await record_tool_effect_started(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                tool_call_id="tc_dangling",
                tool_name="remote_op",
                turn_id="turn_crashed",
            )
            # Pre-existing tool_result for tc_already_recorded + started ToolEffect -> idempotent!
            await record_tool_effect_started(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                tool_call_id="tc_already_recorded",
                tool_name="ping",
                turn_id="turn_crashed",
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                event_type="assistant_step",
                turn_id="turn_tail",
                payload_json={
                    "turn_id": "turn_tail",
                    "step": 1,
                    "harness_type": "pydantic_ai",
                    "provider_family": "openai",
                    "text": "Tail step before crash",
                    "tool_calls": [
                        {"tool_call_id": "tc_tail_ok", "tool_name": "check_tail", "args": {}}
                    ],
                },
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                event_type="tool_result",
                turn_id="turn_tail",
                payload_json={
                    "turn_id": "turn_tail",
                    "step": 1,
                    "tool_call_id": "tc_tail_ok",
                    "tool_name": "check_tail",
                    "status": "completed",
                    "output": {"tail_marker": "TAIL_FOLDED_OK"},
                },
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                event_type="tool_result",
                turn_id="turn_crashed",
                payload_json={
                    "turn_id": "turn_crashed",
                    "tool_call_id": "tc_already_recorded",
                    "tool_name": "ping",
                    "status": "interrupted",
                    "output": {"status": "interrupted_without_observed_result"},
                },
            )
            await repositories.append_thread_event(
                session,
                thread_id=th.thread_id,
                expected_token=token_seed,
                event_type="egress_held",
                turn_id="turn_tail",
                payload_json={
                    "turn_id": "turn_tail",
                    "step": 2,
                    "draft_id": "draft_tail_held",
                    "reason": "missing_header",
                    "held_text": "TAIL_HELD_MUST_NOT_LEAK",
                },
            )
            deliver2 = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Continue after crash"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(deliver2)

        async with pg_database.session() as session:
            claimed2 = await repositories.claim_pending_threads(
                session, worker_id="wk_cancel", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            token2 = claimed2[0].fencing_token

        gw2 = _ScriptedGateway(
            [lambda _pc, _cr, _pl: _single_text_stream(f"@to: channel:{ch.channel_id}\nBack!")]
        )
        runner2 = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _req: AdmissionResult(
                        config_hash="cfg_c1",
                        runtime_config={
                            "harness_type": "pydantic_ai",
                            "provider": {"type": "openai", "model": "gpt-4.1"},
                        },
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=gw2,
            tool_executor=tool_executor,
            redis=redis_client,
            artifact_store=store,
        )
        outcome2 = await runner2.run_turn(th.thread_id, fencing_token=token2)
        assert outcome2.status == "completed"
    finally:
        await tool_executor.aclose()

    # Check post-checkpoint crash tail folding in actual LLM payload:
    # TAIL_FOLDED_OK folded cleanly, while egress_held text was omitted!
    sent_payload = json.dumps(gw2.calls[0]["payload"])
    assert "TAIL_FOLDED_OK" in sent_payload
    assert "TAIL_HELD_MUST_NOT_LEAK" not in sent_payload

    async with pg_database.session() as session:
        evs2 = await repositories.list_thread_events(session, th.thread_id, after_seq=0, limit=200)
    interrupted_dangling = [
        e.payload_json
        for e in evs2
        if e.event_type == "tool_result" and e.payload_json.get("tool_call_id") == "tc_dangling"
    ]
    assert len(interrupted_dangling) == 1
    assert interrupted_dangling[0]["status"] == "interrupted"

    # Idempotency check: tc_already_recorded already had a tool_result row, so repair did NOT
    # append a second duplicate tool_result row!
    already_trs = [
        e.payload_json
        for e in evs2
        if e.event_type == "tool_result"
        and e.payload_json.get("tool_call_id") == "tc_already_recorded"
    ]
    assert len(already_trs) == 1

    # Also test close_unresolved_tool_effects_interrupted directly for idempotency on live PG.
    async with pg_database.session() as session:
        trow = await repositories.get_thread(session, th.thread_id)
        assert trow is not None
        emitted_again: list[ThreadEvent] = []
        await record_tool_effect_started(
            session,
            thread_id=th.thread_id,
            expected_token=trow.fencing_token,
            tool_call_id="tc_dangling_idemp",
            tool_name="noop",
            turn_id="turn_idemp",
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=trow.fencing_token,
            event_type="tool_result",
            turn_id="turn_idemp",
            payload_json={
                "turn_id": "turn_idemp",
                "tool_call_id": "tc_dangling_idemp",
                "tool_name": "noop",
                "status": "interrupted",
                "output": {"status": "interrupted_without_observed_result"},
            },
        )
        effs_started = await repositories.list_tool_effects(session, th.thread_id, status="started")
        repaired = await close_unresolved_tool_effects_interrupted(
            session,
            thread_id=th.thread_id,
            expected_token=trow.fencing_token,
            unresolved_effects=effs_started,
            reason="idemp_check",
            emitted_events=emitted_again,
        )
        await session.commit()
        assert "tc_dangling_idemp" in repaired
        assert emitted_again == []

    recovery_notices = [
        e.payload_json
        for e in evs2
        if e.event_type == "context_injected" and e.payload_json.get("kind") == "recovery_notice"
    ]
    assert len(recovery_notices) >= 1
    assert "tc_dangling" in recovery_notices[-1]["text"]
    assert "tc_dangling" in recovery_notices[-1]["details"]["unresolved_call_ids"]


async def _single_text_stream(text: str) -> AsyncIterator[ModelStreamChunk]:
    yield ModelStreamChunk(kind="text_delta", text=text)
    yield ModelStreamChunk(
        kind="usage", usage={"input_tokens": 5, "output_tokens": 5, "total_tokens": 10}
    )
    yield ModelStreamChunk(kind="done", finish_reason="stop")


# ---------------------------------------------------------------------------
# 3. Live PG17 + Redis7: OarTurnDriver Faithful Trajectory, Dedup, Spill & Rebuild
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oar_driver_faithful_trajectory_dedup_ext_mcp_spill_and_machine_loss_survival(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "oar_artifacts")
    upstream_hits: list[dict[str, Any]] = []
    server, ext_port = await _start_mock_ext_mcp_server(upstream_hits)

    big_oar_output = "OAR-BIG-OUTPUT-" + ("Q" * 2048)
    big_oar_sha = hashlib.sha256(big_oar_output.encode("utf-8")).hexdigest()

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_oar_traj")
        ch = await repositories.create_channel(
            session,
            resource_group_id=rg.resource_group_id,
            initial_members=[
                repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
            ],
        )
        th = await repositories.create_thread(
            session,
            resource_group_id=rg.resource_group_id,
            channel_memberships=[
                repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="member")
            ],
            harness_config={"type": "oar", "oar_runtime": "codex"},
        )
        mc = await repositories.create_machine(
            session,
            resource_group_id=rg.resource_group_id,
            backend_type="fake_oar",
            machine_id="mc_oar_host_1",
            machine_ref=MachineHandle(
                machine_id="mc_oar_host_1",
                backend_type="fake_oar",
                namespace="ns_oar_traj",
                resource_group_id=rg.resource_group_id,
                sandbox_id="sbx-host-1",
            ).to_machine_ref(),
        )
        await repositories.mount_machine(
            session,
            thread_id=th.thread_id,
            machine_id=mc.machine_id,
            alias="host",
            permissions="rw",
            is_default=True,
            is_execution_host=True,
        )
        dres = await stack.router.deliver(
            session,
            DeliverInput(
                channel_id=ch.channel_id,
                from_actor=ActorRef(kind="user", id="u1"),
                to=(f"thread:{th.thread_id}",),
                content=MessageContent(text="Run OAR trajectory test"),
            ),
        )
        await session.commit()
    await stack.router.publish_notifications(dres)

    async with pg_database.session() as session:
        claimed = await repositories.claim_pending_threads(
            session, worker_id="wk_oar", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        fencing_token = claimed[0].fencing_token

    mcp_ready = asyncio.Event()
    mcp_done = asyncio.Event()
    capture: dict[str, Any] = {"tunnel_started": asyncio.Event()}

    pre_events = [
        OarEvent(
            seq=1,
            event_type="thinking_delta",
            data={"text": "OAR thinking before MCP calls."},
            raw_data="{}",
        ),
        OarEvent(
            seq=2,
            event_type="text_delta",
            data={"text": "Calling runtime and ext MCP tools..."},
            raw_data="{}",
        ),
        OarEvent(
            seq=3,
            event_type="usage",
            data={"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
            raw_data="{}",
        ),
    ]
    post_events = [
        # Duplicate SSE for tc_rt_1 already executed over /mcp/runtime -> dedup!
        OarEvent(
            seq=4,
            event_type="tool_call",
            data={"tool_call_id": "tc_rt_1", "tool_name": "list_sources", "args": {}},
            raw_data="{}",
        ),
        OarEvent(
            seq=5,
            event_type="tool_result",
            data={
                "tool_call_id": "tc_rt_1",
                "tool_name": "list_sources",
                "status": "completed",
                "output": {"dup": True},
            },
            raw_data="{}",
        ),
        # Native OAR local tool -> recorded with origin="oar_native" + ArtifactStore spill!
        OarEvent(
            seq=6,
            event_type="tool_call",
            data={
                "tool_call_id": "tc_native_1",
                "tool_name": "bash",
                "args": {"command": "cat big.log"},
            },
            raw_data="{}",
        ),
        OarEvent(
            seq=7,
            event_type="tool_result",
            data={
                "tool_call_id": "tc_native_1",
                "tool_name": "bash",
                "status": "completed",
                "output": big_oar_output,
            },
            raw_data="{}",
        ),
        OarEvent(
            seq=8,
            event_type="thinking_delta",
            data={"text": "Summarizing OAR results."},
            raw_data="{}",
        ),
        OarEvent(
            seq=9,
            event_type="text_delta",
            data={"text": f"@to: channel:{ch.channel_id}\nOAR all done!"},
            raw_data="{}",
        ),
        OarEvent(
            seq=10,
            event_type="usage",
            data={"input_tokens": 22, "output_tokens": 13, "total_tokens": 35},
            raw_data="{}",
        ),
        OarEvent(seq=11, event_type="turn_ended", data={"status": "completed"}, raw_data="{}"),
    ]

    control = _ScriptedOarControl(
        pre_events=pre_events,
        post_events=post_events,
        gate_ready=mcp_ready,
        gate_release=mcp_done,
    )
    registry = MachineBackendRegistry()
    registry.register(_FakeOarBackend())
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )
    driver = OarTurnDriver(
        database=pg_database,
        switchboard=stack.switchboard,
        registry=registry,
        tool_executor=tool_executor,
        artifact_store=store,
        redis=redis_client,
        control_client_factory=lambda _ep: control,  # type: ignore[arg-type,return-value]
        tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, capture),  # type: ignore[arg-type,return-value]
        trajectory_inline_max_bytes=1024,
    )
    runner = ThreadLoopRunner(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        admission_guard=AdmissionGuard(
            _ScriptedAdmission(
                lambda _req: AdmissionResult(
                    config_hash="cfg_oar_v1",
                    runtime_config={
                        "harness_type": "oar",
                        "oar_runtime": "codex",
                        "provider": {"type": "openai", "model": "gpt-4.1"},
                        "tool_policies": {
                            "remote_machine_exec": "deny",
                            "demo__secret_op": "deny",
                        },
                        "mcp_servers": {
                            "demo": {"url": f"http://127.0.0.1:{ext_port}/mcp"},
                        },
                    },
                    ephemeral_credentials={"api_key": "k"},
                )
            )
        ),
        model_gateway=_ScriptedGateway([]),
        tool_executor=tool_executor,
        oar_driver=driver,
        redis=redis_client,
        artifact_store=store,
    )

    try:
        turn_task = asyncio.create_task(runner.run_turn(th.thread_id, fencing_token=fencing_token))
        await asyncio.wait_for(mcp_ready.wait(), timeout=5.0)
        tunnel_ctx: TunnelContext = capture["tunnel_ctx"]
        asgi_app: ASGIApp = capture["asgi_app"]

        st_ok, body_ok = await _call_asgi_json(
            asgi_app,
            path="/mcp/runtime",
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_sources", "arguments": {}},
            },
            tunnel_ctx=tunnel_ctx,
            headers={"X-Tool-Call-Id": "tc_rt_1"},
        )
        assert st_ok == 200 and body_ok["result"]["isError"] is False

        st_deny, body_deny = await _call_asgi_json(
            asgi_app,
            path="/mcp/runtime",
            body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "remote_machine_exec",
                    "arguments": {"cmd": "rm -rf /"},
                    "tool_call_id": "tc_rt_deny",
                },
            },
            tunnel_ctx=tunnel_ctx,
        )
        assert st_deny == 200 and body_deny["result"]["isError"] is True

        st_ext, body_ext = await _call_asgi_json(
            asgi_app,
            path="/mcp/ext/demo",
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "lookup",
                    "arguments": {"q": "status"},
                    "tool_call_id": "tc_ext_1",
                },
            },
            tunnel_ctx=tunnel_ctx,
        )
        assert st_ext == 200 and body_ext["result"]["isError"] is False
        assert len(upstream_hits) == 1

        st_ext_deny, body_ext_deny = await _call_asgi_json(
            asgi_app,
            path="/mcp/ext/demo",
            body={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "secret_op",
                    "arguments": {"k": "v"},
                    "tool_call_id": "tc_ext_deny",
                },
            },
            tunnel_ctx=tunnel_ctx,
        )
        assert st_ext_deny == 200 and body_ext_deny["result"]["isError"] is True
        assert len(upstream_hits) == 1

        mcp_done.set()
        outcome = await asyncio.wait_for(turn_task, timeout=5.0)
        assert outcome.status == "completed"
    finally:
        server.close()
        await server.wait_closed()
        await driver.aclose()
        await tool_executor.aclose()

    # Retire/destroy the host Machine to prove trajectory & ToolEffects survive Machine loss!
    async with pg_database.session() as session:
        await repositories.retire_machine(session, mc.machine_id)
        m_row = await repositories.get_machine(session, mc.machine_id)
        assert m_row is not None
        m_row.status = "destroyed"
        await session.commit()

    async with pg_database.session() as session:
        events = await repositories.list_thread_events(
            session, th.thread_id, after_seq=0, limit=200
        )
        effects = await repositories.list_tool_effects(session, th.thread_id)
        thread_now = await repositories.get_thread(session, th.thread_id)
        assert thread_now is not None
        rebuild_token = thread_now.fencing_token

    # Verify kaly_tool_effects rows persisted for all 3 executed origins (runtime_mcp, ext_mcp,
    # oar_native) with zero dangling started rows!
    eff_by_id = {e.tool_call_id: e for e in effects}
    assert eff_by_id["tc_rt_1"].status == "completed"
    assert eff_by_id["tc_ext_1"].status == "completed"
    assert eff_by_id["tc_native_1"].status == "completed"
    assert not any(e.status == "started" for e in effects)

    asst_steps = [e.payload_json for e in events if e.event_type == "assistant_step"]
    assert len(asst_steps) >= 2
    assert any(
        s.get("harness_type") == "oar"
        and s.get("thinking") == "OAR thinking before MCP calls."
        and s.get("text") == "Calling runtime and ext MCP tools..."
        and s.get("usage", {}).get("total_tokens") == 18
        for s in asst_steps
    )
    assert any(
        s.get("harness_type") == "oar"
        and s.get("thinking") == "Summarizing OAR results."
        and "OAR all done!" in str(s.get("text") or "")
        for s in asst_steps
    )

    tc_events = [e.payload_json for e in events if e.event_type == "tool_call"]
    tr_events = [e.payload_json for e in events if e.event_type == "tool_result"]

    # Deduplication + surviving output check: tc_rt_1 keeps REAL /mcp/runtime list_sources output!
    tc_rt1 = [e for e in tc_events if e["tool_call_id"] == "tc_rt_1"]
    tr_rt1 = [e for e in tr_events if e["tool_call_id"] == "tc_rt_1"]
    assert len(tc_rt1) == 1 and tc_rt1[0]["origin"] == "runtime_mcp"
    assert len(tr_rt1) == 1 and tr_rt1[0]["status"] == "completed"
    assert tr_rt1[0]["output"] != {"dup": True}
    assert isinstance(tr_rt1[0]["output"], dict) and "sources" in tr_rt1[0]["output"]

    # External MCP surviving output contains real upstream response "ext-mcp-ok"!
    tc_ext1 = [e for e in tc_events if e["tool_call_id"] == "tc_ext_1"]
    tr_ext1 = [e for e in tr_events if e["tool_call_id"] == "tc_ext_1"]
    assert len(tc_ext1) == 1 and tc_ext1[0]["origin"] == "ext_mcp"
    assert len(tr_ext1) == 1 and tr_ext1[0]["status"] == "completed"
    assert "ext-mcp-ok" in json.dumps(tr_ext1[0]["output"])

    # Oversized OAR native tool output spilled losslessly to ArtifactStore!
    tc_nat = [e for e in tc_events if e["tool_call_id"] == "tc_native_1"]
    tr_nat = [e for e in tr_events if e["tool_call_id"] == "tc_native_1"]
    assert len(tc_nat) == 1 and tc_nat[0]["origin"] == "oar_native"
    assert len(tr_nat) == 1 and tr_nat[0]["truncated"] is True
    assert tr_nat[0]["artifact_id"] is not None
    assert tr_nat[0]["sha256"] == big_oar_sha
    assert str(tr_nat[0]["output"]).startswith("OAR-BIG-OUTPUT-QQQQ")
    spilled_oar_bytes, _ = store.read_blob(
        namespace="ns_oar_traj", artifact_uri=tr_nat[0]["artifact_id"]
    )
    assert spilled_oar_bytes.decode("utf-8") == big_oar_output

    # Directly run rebuild_context_from_thread onto BOTH pydantic_ai (control_plane) AND
    # oar (machine_local) over the REAL post-Machine-destruction OAR trajectory!
    async with pg_database.session() as session:
        reb_pyd = await rebuild_context_from_thread(
            session,
            thread_id=th.thread_id,
            expected_token=rebuild_token,
            config_hash="cfg_after_loss_pyd",
            locality="control_plane",
            harness_type="pydantic_ai",
            provider_family="openai",
            reason="post_machine_loss_to_pydantic",
        )
        await session.commit()
    async with pg_database.session() as session:
        ckpt_pyd = await repositories.get_latest_checkpoint(session, th.thread_id)
    assert ckpt_pyd is not None
    assert ckpt_pyd.locality == "control_plane"
    assert ckpt_pyd.harness_type == "pydantic_ai"
    loaded_pyd = ContinuableSnapshot.from_dict(ckpt_pyd.snapshot_payload)
    assert loaded_pyd is not None
    _assert_valid_tool_pairing(loaded_pyd.messages)
    assert "OAR all done!" in json.dumps(loaded_pyd.messages)
    assert reb_pyd.degraded_step_count >= 1

    async with pg_database.session() as session:
        reb_oar = await rebuild_context_from_thread(
            session,
            thread_id=th.thread_id,
            expected_token=rebuild_token,
            config_hash="cfg_after_loss_oar",
            locality="machine_local",
            harness_type="oar",
            provider_family="openai",
            reason="post_machine_loss_to_oar",
            event_type="harness_session_rebuilt",
        )
        await session.commit()
    async with pg_database.session() as session:
        ckpt_oar = await repositories.get_latest_checkpoint(session, th.thread_id)
    assert ckpt_oar is not None
    assert ckpt_oar.locality == "machine_local"
    assert ckpt_oar.harness_type == "oar"
    assert ckpt_oar.snapshot_payload is None
    assert "OAR all done!" in reb_oar.replay_prompt_text
    assert "bash" in reb_oar.replay_prompt_text


@pytest.mark.asyncio
async def test_oar_stream_filter_reset_across_mcp_boundaries_and_sse_to_mcp_dedup(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Verify Findings #1 & #2:

    (a) Single-source pre-tool commentary + unmirrored /mcp/runtime resets active draft
        (``tool_call_superseded``) and commits only the post-tool reply.
    (b) Multi-source (``default_source_id=None``) pre-tool commentary + unmirrored /mcp/ext/*
        resets ``SourceStreamFilter`` out of ``VIOLATION_HOLD`` so subsequent ``@to:`` commits.
    (c) ``SSE tool_call -> /mcp/runtime (allowed & policy_denied) -> SSE tool_result`` emits
        strictly one ``tool_call`` & ``tool_result`` per call, zero spurious ``assistant_step``
        flushes, and zero dangling ``ToolEffect(status="started")`` rows.
    """
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "oar_reset_artifacts")
    ext_hits: list[dict[str, Any]] = []
    server, ext_port = await _start_mock_ext_mcp_server(ext_hits)
    registry = MachineBackendRegistry()
    registry.register(_FakeOarBackend())
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )

    try:
        # --- (a) Single-source endpoint + unmirrored /mcp/runtime resets draft ---
        async with pg_database.session() as session:
            rg_a = await repositories.create_resource_group(session, namespace="ns_oar_a")
            ch_a = await repositories.create_channel(
                session,
                resource_group_id=rg_a.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th_a = await repositories.create_thread(
                session,
                resource_group_id=rg_a.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch_a.channel_id, role="member")
                ],
                harness_config={"type": "oar", "oar_runtime": "codex"},
            )
            mc_a = await repositories.create_machine(
                session,
                resource_group_id=rg_a.resource_group_id,
                backend_type="fake_oar",
                machine_id="mc_oar_a",
                machine_ref=MachineHandle(
                    machine_id="mc_oar_a",
                    backend_type="fake_oar",
                    namespace="ns_oar_a",
                    resource_group_id=rg_a.resource_group_id,
                    sandbox_id="sbx-a",
                ).to_machine_ref(),
            )
            await repositories.mount_machine(
                session,
                thread_id=th_a.thread_id,
                machine_id=mc_a.machine_id,
                alias="host",
                permissions="rw",
                is_default=True,
                is_execution_host=True,
            )
            dres_a = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch_a.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_a.thread_id}",),
                    content=MessageContent(text="Single source test"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres_a)
        async with pg_database.session() as session:
            claimed_a = await repositories.claim_pending_threads(
                session, worker_id="wk_a", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok_a = claimed_a[0].fencing_token

        # Subscribe to channel Redis stream to verify reset_draft(tool_call_superseded) frame!
        channel_frames: list[dict[str, Any]] = []
        pubsub = redis_client.raw.pubsub()
        await pubsub.subscribe(channel_stream_key(ch_a.channel_id))
        # Consume the subscribe confirmation frame so later drains do not stop on it.
        await pubsub.get_message(ignore_subscribe_messages=False, timeout=1.0)

        async def _drain_pubsub() -> None:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=False, timeout=0.05)
                if msg is None:
                    break
                if msg.get("type") == "message" and isinstance(msg.get("data"), (str, bytes)):
                    channel_frames.append(json.loads(msg["data"]))

        gate_a_ready = asyncio.Event()
        gate_a_done = asyncio.Event()
        cap_a: dict[str, Any] = {}
        ctrl_a = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={"text": "Let me check...\nWorking on it..."},
                    raw_data="{}",
                )
            ],
            post_events=[
                # NO mirrored SSE tool_call! Just post-tool final reply directly!
                OarEvent(
                    seq=2,
                    event_type="text_delta",
                    data={"text": "Final clean answer."},
                    raw_data="{}",
                ),
                OarEvent(seq=3, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            gate_ready=gate_a_ready,
            gate_release=gate_a_done,
        )
        driver_a = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_a,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, cap_a),  # type: ignore[arg-type,return-value]
        )
        runner_a = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _req: AdmissionResult(
                        config_hash="cfg_a",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_a,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            task_a = asyncio.create_task(runner_a.run_turn(th_a.thread_id, fencing_token=tok_a))
            await asyncio.wait_for(gate_a_ready.wait(), timeout=5.0)
            st_rt, _ = await _call_asgi_json(
                cap_a["asgi_app"],
                path="/mcp/runtime",
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_sources", "arguments": {}},
                },
                tunnel_ctx=cap_a["tunnel_ctx"],
            )
            assert st_rt == 200
            gate_a_done.set()
            out_a = await asyncio.wait_for(task_a, timeout=5.0)
            assert out_a.status == "completed"
            await _drain_pubsub()
        finally:
            await pubsub.unsubscribe(channel_stream_key(ch_a.channel_id))
            await pubsub.aclose()
            await driver_a.aclose()

        pre_delta_idxs = [
            i
            for i, f in enumerate(channel_frames)
            if f.get("type") == "ephemeral_delta"
            and isinstance(f.get("delta"), dict)
            and f["delta"].get("kind") == "text_delta"
            and "Let me check..." in str(f["delta"].get("text") or "")
        ]
        reset_idxs = [
            i
            for i, f in enumerate(channel_frames)
            if f.get("type") == "ephemeral_delta"
            and isinstance(f.get("delta"), dict)
            and f["delta"].get("kind") == "reset"
            and f["delta"].get("reason") == "tool_call_superseded"
        ]
        assert pre_delta_idxs and reset_idxs and pre_delta_idxs[0] < reset_idxs[0]
        async with pg_database.session() as session:
            msgs_a = await repositories.list_channel_messages(session, ch_a.channel_id)
        assert msgs_a[-1].body_text == "Final clean answer."

        # --- (b) Multi-source (default_source_id=None) + unmirrored /mcp/ext/* resets filter ---
        async with pg_database.session() as session:
            rg_b = await repositories.create_resource_group(session, namespace="ns_oar_b")
            ch_b = await repositories.create_channel(
                session,
                resource_group_id=rg_b.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th_b = await repositories.create_thread(
                session,
                resource_group_id=rg_b.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch_b.channel_id, role="member")
                ],
                harness_config={"type": "oar", "oar_runtime": "codex"},
            )
            # Second writable source makes default_source_id=None so unaddressed pre-tool text
            # enters VIOLATION_HOLD inside SourceStreamFilter before MCP runs!
            await stack.switchboard.bind_source(
                session,
                endpoint_id=f"thread:{th_b.thread_id}",
                source_id="direct:other",
                sink_kind="direct",
                writable=True,
            )
            mc_b = await repositories.create_machine(
                session,
                resource_group_id=rg_b.resource_group_id,
                backend_type="fake_oar",
                machine_id="mc_oar_b",
                machine_ref=MachineHandle(
                    machine_id="mc_oar_b",
                    backend_type="fake_oar",
                    namespace="ns_oar_b",
                    resource_group_id=rg_b.resource_group_id,
                    sandbox_id="sbx-b",
                ).to_machine_ref(),
            )
            await repositories.mount_machine(
                session,
                thread_id=th_b.thread_id,
                machine_id=mc_b.machine_id,
                alias="host",
                permissions="rw",
                is_default=True,
                is_execution_host=True,
            )
            dres_b = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch_b.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_b.thread_id}",),
                    content=MessageContent(text="Multi source test"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres_b)
        async with pg_database.session() as session:
            claimed_b = await repositories.claim_pending_threads(
                session, worker_id="wk_b", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok_b = claimed_b[0].fencing_token

        gate_b_ready = asyncio.Event()
        gate_b_done = asyncio.Event()
        cap_b: dict[str, Any] = {}
        ctrl_b = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={"text": "Thinking aloud before external MCP call..."},
                    raw_data="{}",
                )
            ],
            post_events=[
                # NO mirrored SSE tool_call — valid @to: reply must commit cleanly!
                OarEvent(
                    seq=2,
                    event_type="text_delta",
                    data={"text": f"@to: channel:{ch_b.channel_id}\nMulti-source reply OK!"},
                    raw_data="{}",
                ),
                OarEvent(seq=3, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            gate_ready=gate_b_ready,
            gate_release=gate_b_done,
        )
        driver_b = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_b,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, cap_b),  # type: ignore[arg-type,return-value]
        )
        runner_b = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _req: AdmissionResult(
                        config_hash="cfg_b",
                        runtime_config={
                            "harness_type": "oar",
                            "oar_runtime": "codex",
                            "mcp_servers": {"demo": {"url": f"http://127.0.0.1:{ext_port}/mcp"}},
                        },
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_b,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            task_b = asyncio.create_task(runner_b.run_turn(th_b.thread_id, fencing_token=tok_b))
            await asyncio.wait_for(gate_b_ready.wait(), timeout=5.0)
            st_ext, _ = await _call_asgi_json(
                cap_b["asgi_app"],
                path="/mcp/ext/demo",
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "lookup", "arguments": {}, "tool_call_id": "tc_b_ext"},
                },
                tunnel_ctx=cap_b["tunnel_ctx"],
            )
            assert st_ext == 200
            gate_b_done.set()
            out_b = await asyncio.wait_for(task_b, timeout=5.0)
            assert out_b.status == "completed"
        finally:
            await driver_b.aclose()

        async with pg_database.session() as session:
            msgs_b = await repositories.list_channel_messages(session, ch_b.channel_id)
            evs_b = await repositories.list_thread_events(
                session, th_b.thread_id, after_seq=0, limit=100
            )
        assert msgs_b[-1].body_text == "Multi-source reply OK!"
        assert not any(e.event_type == "egress_held" for e in evs_b)

        # --- (c) SSE tool_call -> /mcp/runtime (allowed & policy_denied) -> SSE tool_result ---
        async with pg_database.session() as session:
            rg_c = await repositories.create_resource_group(session, namespace="ns_oar_c")
            ch_c = await repositories.create_channel(
                session,
                resource_group_id=rg_c.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th_c = await repositories.create_thread(
                session,
                resource_group_id=rg_c.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch_c.channel_id, role="member")
                ],
                harness_config={"type": "oar", "oar_runtime": "codex"},
            )
            mc_c = await repositories.create_machine(
                session,
                resource_group_id=rg_c.resource_group_id,
                backend_type="fake_oar",
                machine_id="mc_oar_c",
                machine_ref=MachineHandle(
                    machine_id="mc_oar_c",
                    backend_type="fake_oar",
                    namespace="ns_oar_c",
                    resource_group_id=rg_c.resource_group_id,
                    sandbox_id="sbx-c",
                ).to_machine_ref(),
            )
            await repositories.mount_machine(
                session,
                thread_id=th_c.thread_id,
                machine_id=mc_c.machine_id,
                alias="host",
                permissions="rw",
                is_default=True,
                is_execution_host=True,
            )
            dres_c = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch_c.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_c.thread_id}",),
                    content=MessageContent(text="SSE before MCP dedup test"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres_c)
        async with pg_database.session() as session:
            claimed_c = await repositories.claim_pending_threads(
                session, worker_id="wk_c", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok_c = claimed_c[0].fencing_token

        gate_c_ready = asyncio.Event()
        gate_c_done = asyncio.Event()
        cap_c: dict[str, Any] = {}
        ctrl_c = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="thinking_delta",
                    data={"text": "Calling tools"},
                    raw_data="{}",
                ),
                # SSE tool_call arrives BEFORE /mcp/runtime!
                OarEvent(
                    seq=2,
                    event_type="tool_call",
                    data={"tool_call_id": "tc_sse_allow", "tool_name": "list_sources", "args": {}},
                    raw_data="{}",
                ),
                OarEvent(
                    seq=3,
                    event_type="tool_call",
                    data={
                        "tool_call_id": "tc_sse_deny",
                        "tool_name": "remote_machine_exec",
                        "args": {"cmd": "whoami"},
                    },
                    raw_data="{}",
                ),
            ],
            post_events=[
                # Mirrored SSE tool_result arrives AFTER /mcp/runtime already recorded results!
                OarEvent(
                    seq=4,
                    event_type="tool_result",
                    data={
                        "tool_call_id": "tc_sse_allow",
                        "tool_name": "list_sources",
                        "status": "completed",
                        "output": {"sse_dup": True},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=5,
                    event_type="tool_result",
                    data={
                        "tool_call_id": "tc_sse_deny",
                        "tool_name": "remote_machine_exec",
                        "status": "failed",
                        "output": {"sse_dup": True},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=6, event_type="text_delta", data={"text": "Dedup done."}, raw_data="{}"
                ),
                OarEvent(seq=7, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            gate_ready=gate_c_ready,
            gate_release=gate_c_done,
        )
        driver_c = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_c,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, cap_c),  # type: ignore[arg-type,return-value]
        )
        runner_c = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _req: AdmissionResult(
                        config_hash="cfg_c",
                        runtime_config={
                            "harness_type": "oar",
                            "oar_runtime": "codex",
                            "tool_policies": {"remote_machine_exec": "deny"},
                        },
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_c,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            task_c = asyncio.create_task(runner_c.run_turn(th_c.thread_id, fencing_token=tok_c))
            await asyncio.wait_for(gate_c_ready.wait(), timeout=5.0)
            st1, b1 = await _call_asgi_json(
                cap_c["asgi_app"],
                path="/mcp/runtime",
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "list_sources",
                        "arguments": {},
                        "tool_call_id": "tc_sse_allow",
                    },
                },
                tunnel_ctx=cap_c["tunnel_ctx"],
            )
            assert st1 == 200 and b1["result"]["isError"] is False

            st2, b2 = await _call_asgi_json(
                cap_c["asgi_app"],
                path="/mcp/runtime",
                body={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "remote_machine_exec",
                        "arguments": {"cmd": "whoami"},
                        "tool_call_id": "tc_sse_deny",
                    },
                },
                tunnel_ctx=cap_c["tunnel_ctx"],
            )
            assert st2 == 200 and b2["result"]["isError"] is True

            gate_c_done.set()
            out_c = await asyncio.wait_for(task_c, timeout=5.0)
            assert out_c.status == "completed"
        finally:
            await driver_c.aclose()

        async with pg_database.session() as session:
            evs_c = await repositories.list_thread_events(
                session, th_c.thread_id, after_seq=0, limit=100
            )
            effs_c = await repositories.list_tool_effects(session, th_c.thread_id)

        # Strictly ONE tool_call and ONE tool_result per tool_call_id!
        for cid, expected_status in (
            ("tc_sse_allow", "completed"),
            ("tc_sse_deny", "policy_denied"),
        ):
            tcs = [
                e
                for e in evs_c
                if e.event_type == "tool_call" and e.payload_json["tool_call_id"] == cid
            ]
            trs = [
                e
                for e in evs_c
                if e.event_type == "tool_result" and e.payload_json["tool_call_id"] == cid
            ]
            assert len(tcs) == 1
            assert len(trs) == 1
            assert trs[0].payload_json["status"] == expected_status
            assert trs[0].payload_json["output"] != {"sse_dup": True}

        # Zero dangling ToolEffect(status="started") rows (even for tc_sse_deny)!
        assert not any(e.status == "started" for e in effs_c)
        eff_c_by_id = {e.tool_call_id: e for e in effs_c}
        assert eff_c_by_id["tc_sse_allow"].status == "completed"
        assert eff_c_by_id["tc_sse_deny"].status == "failed"
    finally:
        server.close()
        await server.wait_closed()
        await tool_executor.aclose()


@pytest.mark.asyncio
async def test_oar_lifecycle_aborted_crash_egress_recovery_and_interrupted_resume(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """Verify Finding #6 OAR lifecycle trajectories:

    - ``aborted`` & crashing ``session_closed`` flush buffered ``assistant_step``.
    - OAR violation recovery persists ``egress_held``, ``context_injected(egress_recovery_prompt)``,
      and ``turn_silent_done``.
    - Interrupted ``machine_local`` resume emits ``context_injected(recovery_notice)`` and
      ``tool_result(status="interrupted")``.
    """
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "oar_life_artifacts")
    registry = MachineBackendRegistry()
    registry.register(_FakeOarBackend())
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )

    async def _make_oar_thread(ns: str, *, multi_source: bool = False) -> tuple[str, str, str, int]:
        async with pg_database.session() as session:
            rg = await repositories.create_resource_group(session, namespace=ns)
            ch = await repositories.create_channel(
                session,
                resource_group_id=rg.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th = await repositories.create_thread(
                session,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="member")
                ],
                harness_config={"type": "oar", "oar_runtime": "codex"},
            )
            if multi_source:
                await stack.switchboard.bind_source(
                    session,
                    endpoint_id=f"thread:{th.thread_id}",
                    source_id="direct:second",
                    sink_kind="direct",
                    writable=True,
                )
            mc = await repositories.create_machine(
                session,
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
                machine_id=f"mc_{ns}",
                machine_ref=MachineHandle(
                    machine_id=f"mc_{ns}",
                    backend_type="fake_oar",
                    namespace=ns,
                    resource_group_id=rg.resource_group_id,
                    sandbox_id=f"sbx-{ns}",
                ).to_machine_ref(),
            )
            await repositories.mount_machine(
                session,
                thread_id=th.thread_id,
                machine_id=mc.machine_id,
                alias="host",
                permissions="rw",
                is_default=True,
                is_execution_host=True,
            )
            dres = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text=f"Run {ns}"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres)
        async with pg_database.session() as session:
            claimed = await repositories.claim_pending_threads(
                session, worker_id=f"wk_{ns}", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            return ch.channel_id, th.thread_id, mc.machine_id, claimed[0].fencing_token

    try:
        # 1. OAR aborted flushes buffered thinking & text into assistant_step!
        _, th_ab, _, tok_ab = await _make_oar_thread("ns_oar_ab")
        ctrl_ab = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="thinking_delta",
                    data={"text": "Aborted thought"},
                    raw_data="{}",
                ),
                OarEvent(
                    seq=2, event_type="text_delta", data={"text": "Partial text"}, raw_data="{}"
                ),
                OarEvent(seq=3, event_type="aborted", data={}, raw_data="{}"),
            ]
        )
        driver_ab = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_ab,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner_ab = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_ab",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_ab,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            await runner_ab.run_turn(th_ab, fencing_token=tok_ab)
        finally:
            await driver_ab.aclose()
        async with pg_database.session() as session:
            evs_ab = await repositories.list_thread_events(session, th_ab, after_seq=0, limit=50)
        assert any(
            e.event_type == "assistant_step"
            and e.payload_json.get("thinking") == "Aborted thought"
            and e.payload_json.get("finish_reason") == "aborted"
            for e in evs_ab
        )

        # 2. OAR crashing session_closed(exit_code=1) flushes assistant_step AND interrupted
        #    machine_local resume emits recovery_notice + tool_result(interrupted)!
        ch_cr, th_cr, mc_cr, tok_cr = await _make_oar_thread("ns_oar_cr")
        ctrl_cr = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="thinking_delta",
                    data={"text": "Crash thought"},
                    raw_data="{}",
                ),
                OarEvent(
                    seq=2,
                    event_type="tool_call",
                    data={"tool_call_id": "tc_cr_dangle", "tool_name": "bash", "args": {"c": "x"}},
                    raw_data="{}",
                ),
                OarEvent(
                    seq=3, event_type="thinking_delta", data={"text": "Final gasp"}, raw_data="{}"
                ),
                OarEvent(seq=4, event_type="session_closed", data={"exit_code": 1}, raw_data="{}"),
            ]
        )
        driver_cr = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_cr,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner_cr = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_cr",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_cr,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            out_cr = await runner_cr.run_turn(th_cr, fencing_token=tok_cr)
            assert out_cr.status == "failed"
        finally:
            await driver_cr.aclose()

        async with pg_database.session() as session:
            evs_cr1 = await repositories.list_thread_events(session, th_cr, after_seq=0, limit=50)
        assert any(
            e.event_type == "assistant_step"
            and e.payload_json.get("thinking") == "Final gasp"
            and e.payload_json.get("finish_reason") == "session_closed"
            for e in evs_cr1
        )

        # Resume interrupted machine_local thread -> emits recovery_notice + interrupted tool!
        async with pg_database.session() as session:
            trow = await repositories.get_thread(session, th_cr)
            assert trow is not None
            trow.status = "interrupted"
            await session.flush()
            dres_cr2 = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch_cr,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th_cr}",),
                    content=MessageContent(text="Resume OAR after crash"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres_cr2)
        async with pg_database.session() as session:
            claimed_cr2 = await repositories.claim_pending_threads(
                session, worker_id="wk_cr2", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok_cr2 = claimed_cr2[0].fencing_token

        prompts_cr2: list[dict[str, Any]] = []
        ctrl_cr2 = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1, event_type="text_delta", data={"text": "Resumed cleanly!"}, raw_data="{}"
                ),
                OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            prompts_log=prompts_cr2,
        )
        driver_cr2 = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_cr2,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner_cr2 = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_cr",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_cr2,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            out_cr2 = await runner_cr2.run_turn(th_cr, fencing_token=tok_cr2)
            assert out_cr2.status == "completed"
        finally:
            await driver_cr2.aclose()

        async with pg_database.session() as session:
            evs_cr2 = await repositories.list_thread_events(session, th_cr, after_seq=0, limit=100)
        assert any(
            e.event_type == "tool_result"
            and e.payload_json.get("tool_call_id") == "tc_cr_dangle"
            and e.payload_json.get("status") == "interrupted"
            for e in evs_cr2
        )
        assert any(
            e.event_type == "context_injected"
            and e.payload_json.get("kind") == "recovery_notice"
            and "tc_cr_dangle" in str(e.payload_json.get("text") or "")
            for e in evs_cr2
        )
        del mc_cr

        # 3. OAR VIOLATION_HOLD -> egress_held + context_injected(egress_recovery_prompt) -> DONE!
        _, th_eg, _, tok_eg = await _make_oar_thread("ns_oar_eg", multi_source=True)
        ctrl_eg = _ScriptedOarControl(
            pre_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={"text": "Unaddressed OAR violation draft"},
                    raw_data="{}",
                ),
                OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            on_recovery_prompt=lambda _p: [
                OarEvent(seq=3, event_type="text_delta", data={"text": "DONE"}, raw_data="{}"),
                OarEvent(seq=4, event_type="turn_ended", data={}, raw_data="{}"),
            ],
        )
        driver_eg = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl_eg,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner_eg = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_eg",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver_eg,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            out_eg = await runner_eg.run_turn(th_eg, fencing_token=tok_eg)
            assert out_eg.status == "completed"
        finally:
            await driver_eg.aclose()

        async with pg_database.session() as session:
            evs_eg = await repositories.list_thread_events(session, th_eg, after_seq=0, limit=100)
        assert any(
            e.event_type == "egress_held"
            and e.payload_json.get("held_text") == "Unaddressed OAR violation draft"
            for e in evs_eg
        )
        assert any(
            e.event_type == "context_injected"
            and e.payload_json.get("kind") == "egress_recovery_prompt"
            for e in evs_eg
        )
        assert any(e.event_type == "turn_silent_done" for e in evs_eg)
    finally:
        await tool_executor.aclose()


@pytest.mark.asyncio
async def test_oar_sse_cancelled_and_denied_tool_results_close_effects_cleanly(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    """SSE ``tool_result`` with ``cancelled``/``policy_denied`` closes ``ToolEffect`` cleanly."""
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "oar_sse_term_artifacts")
    registry = MachineBackendRegistry()
    registry.register(_FakeOarBackend())
    tool_executor = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )

    try:
        async with pg_database.session() as session:
            rg = await repositories.create_resource_group(session, namespace="ns_oar_sse_term")
            ch = await repositories.create_channel(
                session,
                resource_group_id=rg.resource_group_id,
                initial_members=[
                    repositories.MemberSpec(actor_kind="user", actor_id="u1", role="member")
                ],
            )
            th = await repositories.create_thread(
                session,
                resource_group_id=rg.resource_group_id,
                channel_memberships=[
                    repositories.ChannelMembershipSpec(channel_id=ch.channel_id, role="member")
                ],
                harness_config={"type": "oar", "oar_runtime": "codex"},
            )
            mc = await repositories.create_machine(
                session,
                resource_group_id=rg.resource_group_id,
                backend_type="fake_oar",
                machine_id="mc_oar_sse_term",
                machine_ref=MachineHandle(
                    machine_id="mc_oar_sse_term",
                    backend_type="fake_oar",
                    namespace="ns_oar_sse_term",
                    resource_group_id=rg.resource_group_id,
                    sandbox_id="sbx-sse-term",
                ).to_machine_ref(),
            )
            await repositories.mount_machine(
                session,
                thread_id=th.thread_id,
                machine_id=mc.machine_id,
                alias="host",
                permissions="rw",
                is_default=True,
                is_execution_host=True,
            )
            dres1 = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Run native tools that get cancelled/denied"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres1)
        async with pg_database.session() as session:
            claimed1 = await repositories.claim_pending_threads(
                session, worker_id="wk_sse_term_1", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok1 = claimed1[0].fencing_token

        ctrl1 = _ScriptedOarControl(
            post_events=[
                OarEvent(
                    seq=1,
                    event_type="tool_call",
                    data={
                        "tool_call_id": "tc_sse_cancel",
                        "tool_name": "bash",
                        "args": {"cmd": "sleep 60"},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=2,
                    event_type="tool_result",
                    data={
                        "tool_call_id": "tc_sse_cancel",
                        "tool_name": "bash",
                        "status": "cancelled",
                        "output": {"reason": "cancelled_by_runtime"},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=3,
                    event_type="tool_call",
                    data={
                        "tool_call_id": "tc_sse_denied",
                        "tool_name": "restricted_op",
                        "args": {"target": "prod"},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=4,
                    event_type="tool_result",
                    data={
                        "tool_call_id": "tc_sse_denied",
                        "tool_name": "restricted_op",
                        "status": "policy_denied",
                        "output": {"error": "policy_denied"},
                    },
                    raw_data="{}",
                ),
                OarEvent(
                    seq=5,
                    event_type="text_delta",
                    data={"text": "Turn 1 complete."},
                    raw_data="{}",
                ),
                OarEvent(seq=6, event_type="turn_ended", data={}, raw_data="{}"),
            ]
        )
        driver1 = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl1,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner1 = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_sse_term",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver1,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            out1 = await runner1.run_turn(th.thread_id, fencing_token=tok1)
            assert out1.status == "completed"
        finally:
            await driver1.aclose()

        async with pg_database.session() as session:
            effs1 = await repositories.list_tool_effects(session, th.thread_id)
            evs1 = await repositories.list_thread_events(
                session, th.thread_id, after_seq=0, limit=100
            )

        assert not any(e.status == "started" for e in effs1)
        eff_by_id = {e.tool_call_id: e for e in effs1}
        assert eff_by_id["tc_sse_cancel"].status == "failed"
        assert eff_by_id["tc_sse_cancel"].result_summary == {
            "ok": False,
            "status": "cancelled",
        }
        assert eff_by_id["tc_sse_denied"].status == "failed"
        assert eff_by_id["tc_sse_denied"].result_summary == {
            "ok": False,
            "status": "policy_denied",
        }
        tr_by_id = {
            e.payload_json["tool_call_id"]: e.payload_json
            for e in evs1
            if e.event_type == "tool_result"
        }
        assert tr_by_id["tc_sse_cancel"]["status"] == "cancelled"
        assert tr_by_id["tc_sse_denied"]["status"] == "policy_denied"

        # Subsequent turn must NOT trigger a false [system:recovery] notice!
        async with pg_database.session() as session:
            dres2 = await stack.router.deliver(
                session,
                DeliverInput(
                    channel_id=ch.channel_id,
                    from_actor=ActorRef(kind="user", id="u1"),
                    to=(f"thread:{th.thread_id}",),
                    content=MessageContent(text="Follow-up turn"),
                ),
            )
            await session.commit()
        await stack.router.publish_notifications(dres2)
        async with pg_database.session() as session:
            claimed2 = await repositories.claim_pending_threads(
                session, worker_id="wk_sse_term_2", batch_size=1, lease_ttl_seconds=30
            )
            await session.commit()
            tok2 = claimed2[0].fencing_token

        prompts_log_2: list[dict[str, Any]] = []
        ctrl2 = _ScriptedOarControl(
            post_events=[
                OarEvent(
                    seq=1,
                    event_type="text_delta",
                    data={"text": "Turn 2 clean."},
                    raw_data="{}",
                ),
                OarEvent(seq=2, event_type="turn_ended", data={}, raw_data="{}"),
            ],
            prompts_log=prompts_log_2,
        )
        driver2 = OarTurnDriver(
            database=pg_database,
            switchboard=stack.switchboard,
            registry=registry,
            tool_executor=tool_executor,
            artifact_store=store,
            redis=redis_client,
            control_client_factory=lambda _ep: ctrl2,  # type: ignore[arg-type,return-value]
            tunnel_client_factory=lambda dc, app, ctx: _FakeTunnel(dc, app, ctx, {}),  # type: ignore[arg-type,return-value]
        )
        runner2 = ThreadLoopRunner(
            database=pg_database,
            switchboard=stack.switchboard,
            egress_gate=stack.egress_gate,
            admission_guard=AdmissionGuard(
                _ScriptedAdmission(
                    lambda _r: AdmissionResult(
                        config_hash="cfg_sse_term",
                        runtime_config={"harness_type": "oar", "oar_runtime": "codex"},
                        ephemeral_credentials={"api_key": "k"},
                    )
                )
            ),
            model_gateway=_ScriptedGateway([]),
            tool_executor=tool_executor,
            oar_driver=driver2,
            redis=redis_client,
            artifact_store=store,
        )
        try:
            out2 = await runner2.run_turn(th.thread_id, fencing_token=tok2)
            assert out2.status == "completed"
        finally:
            await driver2.aclose()

        assert prompts_log_2
        assert "[system:recovery]" not in json.dumps(prompts_log_2)
        async with pg_database.session() as session:
            evs2 = await repositories.list_thread_events(
                session, th.thread_id, after_seq=0, limit=100
            )
        assert not any(
            e.event_type == "context_injected" and e.payload_json.get("kind") == "recovery_notice"
            for e in evs2
        )
        assert not any(
            e.event_type == "tool_result" and e.payload_json.get("status") == "interrupted"
            for e in evs2
        )
    finally:
        await tool_executor.aclose()


# ---------------------------------------------------------------------------
# 4. Live PG17: Best-Effort Rebuild Watermarks, Variants & PG Reload
# ---------------------------------------------------------------------------


async def _seed_rich_rebuild_thread(
    pg_database: Database, *, namespace: str, with_dangling_effect: bool = True
) -> tuple[str, int]:
    """Create an isolated Thread seeded with multi-turn faithful trajectory events."""
    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace=namespace)
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        token = th.fencing_token + 1
        th.fencing_token = token
        await session.flush()

        # Turn 1: google pydantic_ai turn with thinking, signature, paired oversized tool call,
        # egress_held + recovery prompt + deliver_draft, and clean reply_committed.
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="input_ingested",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "phase": "turn_start",
                "source_id": "direct:cli",
                "items": [],
                "rendered_text": "[source: direct:cli] Inspect database health",
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="assistant_step",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 1,
                "harness_type": "pydantic_ai",
                "provider_family": "google",
                "model": "gemini-2.5-pro",
                "thinking": "Need to run health tool first.",
                "thought_signature": "g_sig_step1",
                "text": "Running DB health check.",
                "tool_calls": [
                    {
                        "tool_call_id": "tc_db",
                        "tool_name": "check_db",
                        "args": {"verbose": True},
                        "thought_signature": "g_sig_tc_db",
                    }
                ],
                "finish_reason": "tool_calls",
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="tool_call",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 1,
                "tool_call_id": "tc_db",
                "tool_name": "check_db",
                "args": {"verbose": True},
                "origin": "builtin",
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="tool_result",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 1,
                "tool_call_id": "tc_db",
                "tool_name": "check_db",
                "status": "completed",
                "output": "HEALTHY-" + ("X" * 20000),
                "artifact_id": None,
                "sha256": None,
                "truncated": False,
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="assistant_step",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 2,
                "harness_type": "pydantic_ai",
                "provider_family": "google",
                "text": "DB is healthy (forgot header)",
                "tool_calls": [],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="egress_held",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 2,
                "draft_id": "draft_1",
                "reason": "missing_header",
                "held_text": "DB is healthy (forgot header)",
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="context_injected",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "kind": "egress_recovery_prompt",
                "text": "[system:egress_recovery] call deliver_draft",
                "details": {"draft_id": "draft_1"},
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="assistant_step",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 3,
                "harness_type": "pydantic_ai",
                "provider_family": "google",
                "tool_calls": [
                    {
                        "tool_call_id": "tc_deliv",
                        "tool_name": "deliver_draft",
                        "args": {"draft_id": "draft_1", "source_id": "direct:cli"},
                    }
                ],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="tool_result",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "step": 3,
                "tool_call_id": "tc_deliv",
                "tool_name": "deliver_draft",
                "status": "completed",
                "output": {"committed": True},
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="reply_committed",
            turn_id="turn_1",
            payload_json={
                "turn_id": "turn_1",
                "source_id": "direct:cli",
                "method": "deliver_draft",
                "text": "DB is healthy!",
                "attachments": [],
                "receipt": {},
            },
        )

        # Turn 2: OAR step with an unpaired oar_native tool call -> must degrade cleanly!
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="input_ingested",
            turn_id="turn_2",
            payload_json={
                "turn_id": "turn_2",
                "phase": "turn_start",
                "source_id": "direct:cli",
                "items": [],
                "rendered_text": "[source: direct:cli] Run local build in OAR",
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="assistant_step",
            turn_id="turn_2",
            payload_json={
                "turn_id": "turn_2",
                "step": 1,
                "harness_type": "oar",
                "provider_family": "anthropic",
                "thinking": "Running cargo check locally.",
                "thought_signature": "anth_sig_oar",
                "text": "Starting build...",
                "tool_calls": [
                    {
                        "tool_call_id": "tc_oar_unpaired",
                        "tool_name": "local_shell",
                        "args": {"cmd": "cargo check"},
                    }
                ],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=token,
            event_type="reply_committed",
            turn_id="turn_2",
            payload_json={
                "turn_id": "turn_2",
                "source_id": "direct:cli",
                "method": "stream",
                "text": "Build succeeded.",
                "attachments": [],
                "receipt": {},
            },
        )

        if with_dangling_effect:
            await record_tool_effect_started(
                session,
                thread_id=th.thread_id,
                expected_token=token,
                tool_call_id="tc_orphan_eff",
                tool_name="deploy_job",
                turn_id="turn_2",
            )
        await session.commit()
        return th.thread_id, token


@pytest.mark.asyncio
async def test_best_effort_rebuild_watermarks_variants_and_pg_persistence(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    # --- Subcase A: Same-provider google rebuild + watermark check + subsequent real turn ---
    th_a, tok_a = await _seed_rich_rebuild_thread(pg_database, namespace="ns_reb_a")
    async with pg_database.session() as session:
        res_a = await rebuild_context_from_thread(
            session,
            thread_id=th_a,
            expected_token=tok_a,
            config_hash="cfg_g",
            locality="control_plane",
            harness_type="pydantic_ai",
            provider_family="google",
            reason="same_provider_rebuild",
        )
        await session.commit()

    # Reload persisted ThreadCheckpoint from PG in a fresh session!
    async with pg_database.session() as session:
        ckpt_a = await repositories.get_latest_checkpoint(session, th_a)
        evs_a = await repositories.list_thread_events(session, th_a, after_seq=0, limit=200)
    assert ckpt_a is not None
    assert ckpt_a.locality == "control_plane"
    assert ckpt_a.harness_type == "pydantic_ai"
    loaded_a = ContinuableSnapshot.from_dict(ckpt_a.snapshot_payload)
    assert loaded_a is not None
    _assert_valid_tool_pairing(loaded_a.messages)

    repaired_ev_a = [
        e
        for e in evs_a
        if e.event_type == "tool_result" and e.payload_json.get("tool_call_id") == "tc_orphan_eff"
    ][-1]
    ctx_ev_a = [
        e
        for e in evs_a
        if e.event_type == "context_injected"
        and e.payload_json.get("kind") == "context_rebuilt_notice"
    ][-1]
    # Finding #3: last_folded_event_seq MUST cover rebuild-emitted tool_result + context_injected!
    assert ckpt_a.last_folded_event_seq >= max(repaired_ev_a.seq, ctx_ev_a.seq)
    assert res_a.last_folded_event_seq == ckpt_a.last_folded_event_seq

    all_parts_a = [p for m in loaded_a.messages for p in m.get("parts", [])]
    assert any(
        p.get("part_kind") == "thinking"
        and p.get("content") == "Need to run health tool first."
        and p.get("thought_signature") == "g_sig_step1"
        for p in all_parts_a
    )
    assert any(
        p.get("part_kind") == "tool-call"
        and p.get("tool_call_id") == "tc_db"
        and p.get("thought_signature") == "g_sig_tc_db"
        for p in all_parts_a
    )
    db_returns = [
        p
        for p in all_parts_a
        if p.get("part_kind") == "tool-return" and p.get("tool_call_id") == "tc_db"
    ]
    assert len(db_returns) == 1
    assert "oversized_tool_outputs" in res_a.omitted_categories
    assert isinstance(db_returns[0]["content"], dict) and db_returns[0]["content"]["truncated"]
    serialized_a = json.dumps(loaded_a.messages)
    assert "deliver_draft" not in serialized_a
    assert "[system:egress_recovery]" not in serialized_a
    assert "forgot header" not in serialized_a
    assert "DB is healthy!" in serialized_a
    assert "Build succeeded." in serialized_a

    # Run a subsequent real ThreadLoopRunner turn after rebuild -> ZERO duplicated [tool_activity]!
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "reb_artifacts")
    async with pg_database.session() as session:
        await stack.switchboard.enqueue(
            session,
            __import__(
                "kaly.switchboard.models", fromlist=["SwitchboardEnqueueInput"]
            ).SwitchboardEnqueueInput(
                endpoint_id=f"thread:{th_a}",
                source_id="direct:cli",
                body_text="Follow up after rebuild",
                priority="normal",
                auto_bind_direct=True,
            ),
        )
        await session.commit()
    async with pg_database.session() as session:
        claimed_next = await repositories.claim_pending_threads(
            session, worker_id="wk_reb_next", batch_size=1, lease_ttl_seconds=30
        )
        await session.commit()
        next_tok = claimed_next[0].fencing_token

    gw_next = _ScriptedGateway(
        [lambda _pc, _cr, _pl: _single_text_stream("@to: direct:cli\nFollow-up OK")]
    )
    texec = KalyRuntimeToolExecutor(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
    )
    runner_next = ThreadLoopRunner(
        database=pg_database,
        switchboard=stack.switchboard,
        egress_gate=stack.egress_gate,
        admission_guard=AdmissionGuard(
            _ScriptedAdmission(
                lambda _r: AdmissionResult(
                    config_hash="cfg_g",
                    runtime_config={
                        "harness_type": "pydantic_ai",
                        "provider": {"type": "google", "model": "gemini-2.5-pro"},
                    },
                    ephemeral_credentials={"api_key": "k"},
                )
            )
        ),
        model_gateway=gw_next,
        tool_executor=texec,
        redis=redis_client,
        artifact_store=store,
    )
    try:
        next_out = await runner_next.run_turn(th_a, fencing_token=next_tok)
        assert next_out.status == "completed"
    finally:
        await texec.aclose()
    next_wire = json.dumps(gw_next.calls[0]["payload"])
    assert "[tool_activity] deploy_job" not in next_wire

    # --- Subcase B: Isolated cross-provider google -> openai rebuild + PG reload ---
    th_b, tok_b = await _seed_rich_rebuild_thread(pg_database, namespace="ns_reb_b")
    async with pg_database.session() as session:
        res_b = await rebuild_context_from_thread(
            session,
            thread_id=th_b,
            expected_token=tok_b,
            config_hash="cfg_oai",
            locality="control_plane",
            harness_type="pydantic_ai",
            provider_family="openai",
            reason="cross_provider_rebuild",
        )
        await session.commit()
    async with pg_database.session() as session:
        ckpt_b = await repositories.get_latest_checkpoint(session, th_b)
    assert ckpt_b is not None
    loaded_b = ContinuableSnapshot.from_dict(ckpt_b.snapshot_payload)
    assert loaded_b is not None
    _assert_valid_tool_pairing(loaded_b.messages)
    assert "incompatible_thinking" in res_b.omitted_categories
    assert "incompatible_thought_signatures" in res_b.omitted_categories
    oai_parts = [p for m in loaded_b.messages for p in m.get("parts", [])]
    assert not any(p.get("part_kind") == "thinking" for p in oai_parts)
    assert not any("thought_signature" in p for p in oai_parts)
    assert any(
        p.get("part_kind") == "tool-call" and p.get("tool_call_id") == "tc_db" for p in oai_parts
    )
    assert any(
        p.get("part_kind") == "tool-return" and p.get("tool_call_id") == "tc_db" for p in oai_parts
    )

    # --- Subcase C: Isolated cross-harness pydantic_ai -> oar (locality="machine_local") ---
    th_c, tok_c = await _seed_rich_rebuild_thread(pg_database, namespace="ns_reb_c")
    async with pg_database.session() as session:
        res_c = await rebuild_context_from_thread(
            session,
            thread_id=th_c,
            expected_token=tok_c,
            config_hash="cfg_oar",
            locality="machine_local",
            harness_type="oar",
            provider_family="openai",
            reason="harness_switch_to_oar",
            event_type="harness_switched",
        )
        await session.commit()
    async with pg_database.session() as session:
        ckpt_c = await repositories.get_latest_checkpoint(session, th_c)
        evs_c = await repositories.list_thread_events(session, th_c, after_seq=0, limit=200)
    assert ckpt_c is not None
    assert ckpt_c.locality == "machine_local"
    assert ckpt_c.harness_type == "oar"
    assert ckpt_c.snapshot_payload is None
    hs_ev = [e for e in evs_c if e.event_type == "harness_switched"][-1]
    assert hs_ev.payload_json["locality"] == "machine_local"
    assert "Inspect database health" in res_c.replay_prompt_text
    assert "check_db" in res_c.replay_prompt_text
    assert "DB is healthy!" in res_c.replay_prompt_text
    assert "Build succeeded." in res_c.replay_prompt_text
    assert "g_sig_step1" not in res_c.replay_prompt_text

    # --- Subcase D: Isolated compaction boundary never splits tool-call from tool-return ---
    th_d, tok_d = await _seed_rich_rebuild_thread(
        pg_database, namespace="ns_reb_d", with_dangling_effect=False
    )
    async with pg_database.session() as session:
        # Append Turn 3 so th_d projects to 10 alternating messages (0..9) with tc_recent's
        # assistant[tool-call] at index 7 and user[tool-return] at index 8. Rebuilding with
        # max_verbatim_messages=2 puts desired_split = 10 - 2 = 8 directly on user[tool-return],
        # forcing _find_safe_split_index to step back to index 7 and preserve the tc_recent pair!
        await repositories.append_thread_event(
            session,
            thread_id=th_d,
            expected_token=tok_d,
            event_type="input_ingested",
            turn_id="turn_3",
            payload_json={"turn_id": "turn_3", "rendered_text": "Turn 3 input"},
        )
        await repositories.append_thread_event(
            session,
            thread_id=th_d,
            expected_token=tok_d,
            event_type="assistant_step",
            turn_id="turn_3",
            payload_json={
                "turn_id": "turn_3",
                "step": 1,
                "harness_type": "pydantic_ai",
                "provider_family": "google",
                "tool_calls": [{"tool_call_id": "tc_recent", "tool_name": "stat", "args": {}}],
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th_d,
            expected_token=tok_d,
            event_type="tool_result",
            turn_id="turn_3",
            payload_json={
                "turn_id": "turn_3",
                "step": 1,
                "tool_call_id": "tc_recent",
                "tool_name": "stat",
                "status": "completed",
                "output": {"ok": True},
            },
        )
        await repositories.append_thread_event(
            session,
            thread_id=th_d,
            expected_token=tok_d,
            event_type="reply_committed",
            turn_id="turn_3",
            payload_json={"turn_id": "turn_3", "source_id": "direct:cli", "text": "Turn 3 done"},
        )
        await session.commit()

    async with pg_database.session() as session:
        await rebuild_context_from_thread(
            session,
            thread_id=th_d,
            expected_token=tok_d,
            config_hash="cfg_compact",
            locality="control_plane",
            harness_type="pydantic_ai",
            provider_family="google",
            max_verbatim_messages=2,
            reason="safe_split_check",
        )
        await session.commit()
    async with pg_database.session() as session:
        ckpt_d = await repositories.get_latest_checkpoint(session, th_d)
    assert ckpt_d is not None
    loaded_d = ContinuableSnapshot.from_dict(ckpt_d.snapshot_payload)
    assert loaded_d is not None
    _assert_valid_tool_pairing(loaded_d.messages)
    assert "[system:compacted_summary]" in json.dumps(loaded_d.messages[0])
    # Stepping back from index 8 to index 7 retains 3 verbatim tail messages (tool-call,
    # tool-return, final assistant reply) instead of 2, followed by [system:context_rebuilt].
    assert loaded_d.messages[1]["role"] == "assistant"
    assert any(
        p.get("part_kind") == "tool-call" and p.get("tool_call_id") == "tc_recent"
        for p in loaded_d.messages[1].get("parts", [])
    )
    assert loaded_d.messages[2]["role"] == "user"
    assert any(
        p.get("part_kind") == "tool-return" and p.get("tool_call_id") == "tc_recent"
        for p in loaded_d.messages[2].get("parts", [])
    )
    assert "Turn 3 done" in json.dumps(loaded_d.messages[3])

    # --- Subcase E: Stream absorption, reply_tool dedup, silent DONE & standalone oar_native ---
    sub_e_events = [
        # Turn s1: streamed assistant_step + reply_committed(method="stream") (same provider)
        ThreadEvent(
            thread_id="th_e",
            seq=1,
            event_type="input_ingested",
            turn_id="s1",
            payload_json={"rendered_text": "Stream question"},
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=2,
            event_type="assistant_step",
            turn_id="s1",
            payload_json={
                "turn_id": "s1",
                "step": 1,
                "harness_type": "pydantic_ai",
                "provider_family": "anthropic",
                "thinking": "Anthropic stream thought",
                "thought_signature": "anth_sig_s1",
                "text": "@to: direct:cli\nStreamed reply",
                "tool_calls": [],
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=3,
            event_type="reply_committed",
            turn_id="s1",
            payload_json={
                "turn_id": "s1",
                "source_id": "direct:cli",
                "method": "stream",
                "text": "Streamed reply",
            },
        ),
        # Turn s2: reply tool call + reply_committed(method="reply_tool") + silent DONE
        ThreadEvent(
            thread_id="th_e",
            seq=4,
            event_type="input_ingested",
            turn_id="s2",
            payload_json={"rendered_text": "Reply tool question"},
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=5,
            event_type="assistant_step",
            turn_id="s2",
            payload_json={
                "turn_id": "s2",
                "step": 1,
                "harness_type": "pydantic_ai",
                "provider_family": "anthropic",
                "tool_calls": [
                    {
                        "tool_call_id": "tc_reply_1",
                        "tool_name": "reply",
                        "args": {"source_id": "direct:cli", "content": "Via reply tool"},
                    }
                ],
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=6,
            event_type="tool_result",
            turn_id="s2",
            payload_json={
                "turn_id": "s2",
                "step": 1,
                "tool_call_id": "tc_reply_1",
                "tool_name": "reply",
                "status": "completed",
                "output": {"committed": True},
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=7,
            event_type="reply_committed",
            turn_id="s2",
            payload_json={
                "turn_id": "s2",
                "source_id": "direct:cli",
                "method": "reply_tool",
                "text": "Via reply tool",
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=8,
            event_type="assistant_step",
            turn_id="s2",
            payload_json={
                "turn_id": "s2",
                "step": 2,
                "harness_type": "pydantic_ai",
                "provider_family": "anthropic",
                "text": "DONE",
                "tool_calls": [],
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=9,
            event_type="turn_silent_done",
            turn_id="s2",
            payload_json={"turn_id": "s2", "step": 2},
        ),
        # Turn s3: pure silent DONE (no reply_committed) -> keeps "DONE" assistant message!
        ThreadEvent(
            thread_id="th_e",
            seq=10,
            event_type="input_ingested",
            turn_id="s3",
            payload_json={"rendered_text": "Ack only"},
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=11,
            event_type="assistant_step",
            turn_id="s3",
            payload_json={
                "turn_id": "s3",
                "step": 1,
                "harness_type": "pydantic_ai",
                "provider_family": "anthropic",
                "text": "DONE",
                "tool_calls": [],
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=12,
            event_type="turn_silent_done",
            turn_id="s3",
            payload_json={"turn_id": "s3", "step": 1},
        ),
        # Turn s4: standalone oar_native tool_call/tool_result WITHOUT reply_committed -> kept!
        ThreadEvent(
            thread_id="th_e",
            seq=13,
            event_type="input_ingested",
            turn_id="s4",
            payload_json={"rendered_text": "Run standalone native tool"},
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=14,
            event_type="tool_call",
            turn_id="s4",
            payload_json={
                "turn_id": "s4",
                "tool_call_id": "tc_nat_only",
                "tool_name": "grep",
                "origin": "oar_native",
                "args": {},
            },
        ),
        ThreadEvent(
            thread_id="th_e",
            seq=15,
            event_type="tool_result",
            turn_id="s4",
            payload_json={
                "turn_id": "s4",
                "tool_call_id": "tc_nat_only",
                "tool_name": "grep",
                "status": "completed",
                "output": "3 matches",
            },
        ),
    ]
    proj_e_same = project_trajectory_events(
        sub_e_events,
        locality="control_plane",
        harness_type="pydantic_ai",
        target_provider_family="anthropic",
    )
    _assert_valid_tool_pairing(proj_e_same.messages)
    json_e_same = json.dumps(proj_e_same.messages)
    # Streamed reply appears ONCE (absorbed) WITH signed Anthropic thinking preserved!
    assert json_e_same.count("Streamed reply") == 1
    assert "Anthropic stream thought" in json_e_same
    assert "anth_sig_s1" in json_e_same
    # reply_tool reply is NOT duplicated by reply_committed(method="reply_tool")!
    assert json_e_same.count("Via reply tool") == 1
    # Pure silent turn s3 preserves "DONE", while s2 (which committed a reply) omitted "DONE"!
    done_texts = [
        p.get("content")
        for m in proj_e_same.messages
        for p in m.get("parts", [])
        if p.get("part_kind") == "text" and p.get("content") == "DONE"
    ]
    assert len(done_texts) == 1
    # Standalone oar_native without reply_committed degraded & summarized cleanly!
    assert "unpaired_oar_native_steps" in proj_e_same.omitted_categories
    assert "[tool_activity] grep (completed): 3 matches" in json_e_same

    # Cross-provider projection absorbs reply_committed WITHOUT Anthropic thinking!
    proj_e_cross = project_trajectory_events(
        sub_e_events,
        locality="control_plane",
        harness_type="pydantic_ai",
        target_provider_family="openai",
    )
    json_e_cross = json.dumps(proj_e_cross.messages)
    assert "Anthropic stream thought" not in json_e_cross
    assert "anth_sig_s1" not in json_e_cross
    assert "incompatible_thinking" in proj_e_cross.omitted_categories


# ---------------------------------------------------------------------------
# 5. Live PG17 + Redis7: Control Plane GET /v3/threads/{id}/events Filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_control_plane_thread_events_turn_id_and_event_types_filter(
    pg_database: Database,
    redis_client: RedisClient,
    tmp_path: Path,
) -> None:
    stack = make_switchboard_stack(redis=redis_client)
    store = LocalFsArtifactStore(data_dir=tmp_path / "gw_artifacts")
    deps = GatewayDependencies(
        database=pg_database,
        redis=redis_client,
        switchboard=stack.switchboard,
        message_router=stack.router,
        artifact_store=store,
        machine_dispatcher=UnconfiguredMachineCommandDispatcher(),
        api_token="tok-traj",
    )
    app = FastAPI()
    register_gateway(app, deps)

    async with pg_database.session() as session:
        rg = await repositories.create_resource_group(session, namespace="ns_gw")
        th = await repositories.create_thread(session, resource_group_id=rg.resource_group_id)
        tok = th.fencing_token + 1
        th.fencing_token = tok
        await session.flush()
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=tok,
            event_type="assistant_step",
            turn_id="turn_A",
            payload_json={"turn_id": "turn_A", "step": 1, "text": "step A"},
        )
        # 3rd event type on turn_A so event_types filter proves strict-subset selection!
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=tok,
            event_type="tool_call",
            turn_id="turn_A",
            payload_json={"turn_id": "turn_A", "tool_call_id": "tc_A", "tool_name": "ls"},
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=tok,
            event_type="tool_result",
            turn_id="turn_A",
            payload_json={"turn_id": "turn_A", "tool_call_id": "tc_A", "status": "completed"},
        )
        await repositories.append_thread_event(
            session,
            thread_id=th.thread_id,
            expected_token=tok,
            event_type="assistant_step",
            turn_id="turn_B",
            payload_json={"turn_id": "turn_B", "step": 1, "text": "step B"},
        )
        await session.commit()

    auth = {"Authorization": "Bearer tok-traj"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp_a = await client.get(
            f"/v3/threads/{th.thread_id}/events",
            params=[
                ("turn_id", "turn_A"),
                ("event_types", "assistant_step"),
                ("event_types", "tool_result"),
            ],
            headers=auth,
        )
        assert resp_a.status_code == 200
        evs_a = resp_a.json()["events"]
        assert len(evs_a) == 2
        assert all(e["turn_id"] == "turn_A" for e in evs_a)
        assert [e["event_type"] for e in evs_a] == ["assistant_step", "tool_result"]

        # Blank turn_id is normalized to unfiltered (all 4 events returned).
        resp_all = await client.get(
            f"/v3/threads/{th.thread_id}/events",
            params=[("turn_id", "   ")],
            headers=auth,
        )
        assert resp_all.status_code == 200
        assert len(resp_all.json()["events"]) == 4
