"""Real Go-to-Python Reverse-H2 & OAR E2E integration tests against ``apps/kapy/daemon``.

Compiles and launches the real Go ``kapy`` executable (``kapy daemon ...``,
embedding ``packages/kaly-machine`` with ``--oar-sessions-root`` strictly
outside ``$HOME``), exercising:
- ``OpenSolMachineRuntime`` ``local`` ``get_control_endpoint(dial_mode="local_uds")``
  including foreign-daemon port-collision rejection
- ``MachineDaemonClient`` Forward Control Plane (``/healthz``, ``/v1/tunnels``,
  ``/v1/files/*`` round-trip & path-escape rejection)
- Python ``ReverseH2TunnelClient`` connecting outbound to ``GET /v1/tunnels/{id}/stream``
- Real HTTP + event-gated unbuffered SSE streaming through Go ``kapy daemon`` loopback
  TCP & UDS local proxies -> Go ``h2c`` -> binary WS -> Python ``h2`` -> ASGI
  ``TransportRouter`` (``/llm/*``, ``/mcp/runtime``, ``/artifacts/*``, ``/host/*``,
  double-decode traversal rejection ``400``/``403``)
- Inbound H2 connection-window replenishment after >65 KiB of rejected unread POSTs
- Mid-flight WebSocket disconnect (Go ``502 tunnel_disconnected``, single handler
  execution with zero auto-retry, Worker ASGI task cancellation) + automatic reconnect
  within Go's 30s grace window + 2-stream rendezvous barrier proving concurrent H2
  multiplexing + immediate token revocation on ``DELETE /v1/tunnels/{id}``
- Real Go ``kapy daemon`` OAR lifecycle E2E (``create_oar_session``,
  ``oar_prompt``/``steer``/``compact``, live SSE ``stream_oar_events``,
  ``after_seq``/``Last-Event-ID`` replay, ``oar_abort``, ``session_closed``, and
  ``delete_oar_session(cleanup=True)``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from kaly.machine import (
    DaemonDialConfig,
    MachineBackendProfile,
    MachineCreateSpec,
    MachineDaemonClient,
    MachineDaemonError,
    MachineUnavailableError,
    OpenSolMachineRuntime,
)
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.transport import (
    ArtifactsProxyApp,
    DefaultRuntimeToolExecutor,
    LlmProxyApp,
    ReverseH2TunnelClient,
    RuntimeMcpApp,
    TransportRouter,
    TunnelContext,
    TunnelDialConfig,
)

KAPY_DAEMON_GO_DIR = Path(__file__).resolve().parents[3] / "kapy" / "daemon"


def _is_under_home(path: Path) -> bool:
    raw_home = os.environ.get("HOME", "").strip()
    if not raw_home:
        return False
    return path.resolve().is_relative_to(Path(raw_home).resolve())


def _create_dir_outside_home(prefix: str) -> tempfile.TemporaryDirectory[str]:
    for base in (Path("/tmp"), Path("/var/tmp")):
        if base.is_dir() and not _is_under_home(base):
            return tempfile.TemporaryDirectory(prefix=prefix, dir=str(base))
    return tempfile.TemporaryDirectory(prefix=prefix)


def _read_token_file(path_str: str, *, check_mode_0600: bool = False) -> str:
    path = Path(path_str)
    assert path.is_file()
    if check_mode_0600:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return path.read_text(encoding="utf-8").strip()


def _file_exists(path_str: str) -> bool:
    return Path(path_str).exists()


def _write_executable_script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _mkdir_p(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def daemon_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile the real Go ``kapy`` binary (embedding kaly-machine) once per test module."""
    go_bin = shutil.which("go")
    if go_bin is None:
        pytest.skip("go toolchain not found on PATH")
    assert (KAPY_DAEMON_GO_DIR / "cmd" / "kapy" / "main.go").is_file()

    out_dir = tmp_path_factory.mktemp("kapy-daemon-bin")
    binary_path = out_dir / "kapy"
    env = dict(os.environ)
    env["CGO_ENABLED"] = "0"
    subprocess.run(
        [go_bin, "build", "-o", str(binary_path), "./cmd/kapy"],
        cwd=str(KAPY_DAEMON_GO_DIR),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert binary_path.is_file()
    return binary_path


@pytest.fixture
def outside_home_root() -> Iterator[Path]:
    """Provide a temporary directory strictly outside ``$HOME`` for OAR sessions & runtime."""
    with _create_dir_outside_home("kaly-e2e-") as tmpdir:
        root = Path(tmpdir)
        assert not _is_under_home(root)
        yield root


def _build_test_router(
    artifact_store: LocalFsArtifactStore,
    llm_client: httpx.AsyncClient,
    *,
    host_app_override: Any = None,
) -> TransportRouter:
    async def list_machines_handler(ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        return {"thread_id": ctx.thread_id, "machine_id": ctx.machine_id, "ok": True}

    async def default_host_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope["path"]
        if path == "/echo":
            chunks: list[bytes] = []
            while True:
                ev = await receive()
                if ev["type"] == "http.request":
                    chunks.append(ev.get("body") or b"")
                    if not ev.get("more_body", False):
                        break
                else:
                    break
            body = b"".join(chunks)
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/octet-stream"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return

        payload = json.dumps(
            {"host_route": True, "path": path, "root_path": scope["root_path"]}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def create_machine_handler(
        ctx: TunnelContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "created": True,
            "alias": args.get("alias"),
            "resource_group_id": ctx.resource_group_id,
        }

    executor = DefaultRuntimeToolExecutor(
        handlers={
            "list_attached_machines": list_machines_handler,
            "create_machine": create_machine_handler,
        },
    )
    return TransportRouter(
        llm_app=LlmProxyApp(client=llm_client),
        runtime_mcp_app=RuntimeMcpApp(executor=executor, sse_keepalive_seconds=0.05),
        artifacts_app=ArtifactsProxyApp(artifact_store),
        host_asgi_app=host_app_override or default_host_app,
    )


def _build_mock_llm_client(
    captured_llm: list[dict[str, Any]],
    *,
    sse_chunk1_ack: asyncio.Event | None = None,
) -> httpx.AsyncClient:
    async def sse_chunks() -> AsyncIterator[bytes]:
        yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
        if sse_chunk1_ack is not None:
            # Chunk 2 MUST NOT be emitted until the real Go proxy client receives chunk 1!
            async with asyncio.timeout(5.0):
                await sse_chunk1_ack.wait()
        yield b'data: {"choices":[{"delta":{"content":" Reverse-H2"}}]}\n\n'
        yield b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        captured_llm.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content,
            }
        )
        if b'"stream":true' in request.content or b'"stream": true' in request.content:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
                content=sse_chunks(),
            )
        return httpx.Response(
            200,
            json={"id": "cmpl_e2e", "choices": [{"message": {"content": "pong-llm"}}]},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_real_go_daemon_e2e_h2_sse_window_mcp_artifacts_files_and_traversal(
    daemon_binary: Path,
    outside_home_root: Path,
) -> None:
    local_root = outside_home_root / "machines"
    oar_root = outside_home_root / "harness-sessions"
    artifacts_dir = outside_home_root / "artifacts"

    profile = MachineBackendProfile(
        profile_id="local-e2e",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            port=0,
            daemon_binary=str(daemon_binary),
            daemon_args=("daemon",),
            oar_sessions_root=str(oar_root),
        ),
        local_root=str(local_root),
        readiness_timeout_seconds=15.0,
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_e2e_1",
            namespace="ns_e2e",
            resource_group_id="rg_e2e",
            backend_type="local",
        )
    )

    captured_llm: list[dict[str, Any]] = []
    sse_chunk1_ack = asyncio.Event()
    artifact_store = LocalFsArtifactStore(data_dir=artifacts_dir)

    try:
        # 1. Lazily bootstrap real Go kapy daemon and verify /healthz.
        endpoint = await backend.get_control_endpoint(handle)
        assert endpoint.dial_mode == "local_uds"
        assert endpoint.proxy_uds is not None

        async with MachineDaemonClient(endpoint) as td:
            assert await td.healthz() is True
            dcaps = await td.get_capabilities()
            assert dcaps.tunnel_enabled is True
            assert dcaps.files_enabled is True
            assert dcaps.oar_enabled is True
            dstate = await td.get_state()
            assert dstate.active_tunnels == 0
            assert dstate.active_oar_sessions == 0

            # 2. Verify real Go /v1/files/* round-trip (write/list/read/upload/download/escape).
            write_res = await td.write_file("hello/world.txt", b"hello-kaly", mkdir=True)
            assert write_res.path == "hello/world.txt"
            assert write_res.bytes_written == len(b"hello-kaly")

            entries = await td.list_files("hello")
            assert [e.name for e in entries] == ["world.txt"]
            assert await td.read_file("hello/world.txt", offset=6, limit=9) == b"kaly"

            up_mp = await td.upload_file(
                "uploads/mp.bin", b"multipart-data", mkdir=True, multipart=True
            )
            assert up_mp.path == "uploads/mp.bin"
            assert up_mp.bytes_written == len(b"multipart-data")

            up_raw = await td.upload_file(
                "uploads/raw.bin", b"raw-stream-data", mkdir=True, multipart=False
            )
            assert up_raw.path == "uploads/raw.bin"
            assert up_raw.bytes_written == len(b"raw-stream-data")

            dl_bytes = b"".join([chunk async for chunk in td.download_file("hello/world.txt")])
            assert dl_bytes == b"hello-kaly"

            with pytest.raises(MachineDaemonError) as escape_err:
                await td.read_file("../etc/passwd")
            assert escape_err.value.status_code == 403
            assert escape_err.value.code == "path_escape"

            # 3. Create tunnel and read 0600 token file written by Go kapy daemon.
            tunnel = await td.create_tunnel(thread_id="th_e2e", machine_id=handle.machine_id)
            tunnel_token = _read_token_file(tunnel.token_file, check_mode_0600=True)
            assert len(tunnel_token) == 64

            tunnel_ctx = TunnelContext(
                tunnel_id=tunnel.tunnel_id,
                namespace="ns_e2e",
                resource_group_id="rg_e2e",
                thread_id="th_e2e",
                machine_id=handle.machine_id,
                turn_id="turn_e2e_1",
                fencing_token=1,
                runtime_config={"providers": {"openai": {"base_url": "https://openai.mock/v1"}}},
                ephemeral_credentials={"openai": "sk-real-ephemeral-worker-key"},
                tool_policies={"create_machine": "allow"},
            )

            async with _build_mock_llm_client(
                captured_llm, sse_chunk1_ack=sse_chunk1_ack
            ) as mock_llm:
                router = _build_test_router(artifact_store, mock_llm)
                dial_cfg = TunnelDialConfig(
                    ws_url=endpoint.tunnel_stream_ws_url(tunnel.tunnel_id),
                    control_token=endpoint.control_token,
                    reconnect_grace_seconds=10.0,
                    reconnect_initial_backoff=0.05,
                    reconnect_max_backoff=0.2,
                )
                async with ReverseH2TunnelClient(
                    dial_cfg, asgi_app=router, tunnel_context=tunnel_ctx
                ) as h2_client:
                    assert h2_client.is_connected
                    auth_hdr = {"Authorization": f"Bearer {tunnel_token}"}

                    async with httpx.AsyncClient(
                        base_url=tunnel.proxy_url, timeout=15.0
                    ) as proxy_http:
                        # 4a. Unauthenticated proxy call fails closed (401 tunnel_unauthorized).
                        r_unauth = await proxy_http.get("/host/ping")
                        assert r_unauth.status_code == 401
                        assert r_unauth.json()["error"] == "tunnel_unauthorized"

                        # 4b. /llm/openai non-streaming JSON + auth stripping / key injection.
                        r_llm = await proxy_http.post(
                            "/llm/openai/v1/chat/completions",
                            headers={
                                **auth_hdr,
                                "x-api-key": "spoofed-sandbox-key",
                                "content-type": "application/json",
                            },
                            json={"model": "gpt-4o", "messages": [], "stream": False},
                        )
                        assert r_llm.status_code == 200
                        assert r_llm.json()["choices"][0]["message"]["content"] == "pong-llm"
                        assert captured_llm[-1]["headers"]["authorization"] == (
                            "Bearer sk-real-ephemeral-worker-key"
                        )
                        assert "x-api-key" not in captured_llm[-1]["headers"]

                        # 4c. Event-gated unbuffered SSE streaming over real Go proxy -> H2 -> WS!
                        # Chunk 2 is blocked on sse_chunk1_ack until client receives chunk 1.
                        received_sse: list[bytes] = []
                        async with proxy_http.stream(
                            "POST",
                            "/llm/openai/v1/chat/completions",
                            headers=auth_hdr,
                            json={"model": "gpt-4o", "messages": [], "stream": True},
                        ) as r_sse:
                            assert r_sse.status_code == 200
                            assert "text/event-stream" in r_sse.headers["content-type"]
                            async for chunk in r_sse.aiter_bytes():
                                if chunk:
                                    received_sse.append(chunk)
                                    if b"Hello" in chunk and not sse_chunk1_ack.is_set():
                                        sse_chunk1_ack.set()
                        assert sse_chunk1_ack.is_set()
                        full_sse = b"".join(received_sse)
                        assert b"Hello" in full_sse
                        assert b"Reverse-H2" in full_sse
                        assert b"[DONE]" in full_sse

                        # 4d. Inbound H2 connection-window regression: 6 x 20 KiB (>65,535 B)
                        # rejected POSTs (missing anthropic creds -> 503 without draining body)
                        # MUST replenish the shared H2 connection window so a subsequent POST
                        # succeeds without deadlocking!
                        rejected_body = b"R" * 20_480
                        for _ in range(6):
                            r_rej = await proxy_http.post(
                                "/llm/anthropic/v1/messages",
                                headers={**auth_hdr, "content-type": "application/json"},
                                content=rejected_body,
                            )
                            assert r_rej.status_code == 503

                        r_after_rej = await proxy_http.post(
                            "/host/echo",
                            headers=auth_hdr,
                            content=b"window-replenished-ok",
                        )
                        assert r_after_rej.status_code == 200
                        assert r_after_rej.content == b"window-replenished-ok"

                        # 4e. /mcp/runtime initialize -> tools/call (standard / deny / allow).
                        r_init = await proxy_http.post(
                            "/mcp/runtime",
                            headers=auth_hdr,
                            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                        )
                        assert r_init.status_code == 200
                        mcp_sid = r_init.headers["mcp-session-id"]
                        mcp_hdrs = {**auth_hdr, "Mcp-Session-Id": mcp_sid}

                        r_allow = await proxy_http.post(
                            "/mcp/runtime",
                            headers=mcp_hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "list_attached_machines", "arguments": {}},
                            },
                        )
                        assert r_allow.status_code == 200
                        allow_res = r_allow.json()["result"]
                        assert allow_res["isError"] is False
                        allow_payload = json.loads(allow_res["content"][0]["text"])
                        assert allow_payload["machine_id"] == "m_e2e_1"

                        r_deny = await proxy_http.post(
                            "/mcp/runtime",
                            headers=mcp_hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "retire_machine",
                                    "arguments": {"machine_id": "m_e2e_1"},
                                },
                            },
                        )
                        assert r_deny.status_code == 200
                        deny_res = r_deny.json()["result"]
                        assert deny_res["isError"] is True
                        deny_payload = json.loads(deny_res["content"][0]["text"])
                        assert deny_payload["error"] == "policy_denied"

                        r_allowed_override = await proxy_http.post(
                            "/mcp/runtime",
                            headers=mcp_hdrs,
                            json={
                                "jsonrpc": "2.0",
                                "id": 4,
                                "method": "tools/call",
                                "params": {"name": "create_machine", "arguments": {"alias": "gpu"}},
                            },
                        )
                        assert r_allowed_override.status_code == 200
                        override_res = r_allowed_override.json()["result"]
                        assert override_res["isError"] is False
                        assert json.loads(override_res["content"][0]["text"]) == {
                            "created": True,
                            "alias": "gpu",
                            "resource_group_id": "rg_e2e",
                        }

                        r_del_mcp = await proxy_http.delete("/mcp/runtime", headers=mcp_hdrs)
                        assert r_del_mcp.status_code == 204

                        # 4f. /artifacts/* >200 KiB upload + download round-trip.
                        art_payload = b"artifact-e2e-payload-0123456789\n" * 8000
                        assert len(art_payload) > 200_000
                        r_art_up = await proxy_http.post(
                            "/artifacts/upload",
                            params={"filename": "bundle.bin", "mime": "application/octet-stream"},
                            headers=auth_hdr,
                            content=art_payload,
                        )
                        assert r_art_up.status_code == 201
                        art_meta = r_art_up.json()
                        assert art_meta["sha256"] == hashlib.sha256(art_payload).hexdigest()

                        r_art_dl = await proxy_http.get(
                            "/artifacts/download",
                            params={"uri": art_meta["artifact_uri"]},
                            headers=auth_hdr,
                        )
                        assert r_art_dl.status_code == 200
                        assert r_art_dl.content == art_payload

                        # 4g. /host/* mounted route & double-decode traversal rejection (403/400).
                        r_host = await proxy_http.get("/host/ping", headers=auth_hdr)
                        assert r_host.status_code == 200
                        assert r_host.json() == {
                            "host_route": True,
                            "path": "/ping",
                            "root_path": "/host",
                        }

                        for bad_raw_path, expected_status in (
                            ("/artifacts/%252e%252e/secret", 403),
                            ("/artifacts/%2e%2e/secret", 403),
                            ("/artifacts/foo%5cbar", 403),
                            ("/artifacts/bad%00name", 400),
                        ):
                            raw_url = httpx.URL(f"{tunnel.proxy_url}{bad_raw_path}")
                            r_bad = await proxy_http.get(raw_url, headers=auth_hdr)
                            assert r_bad.status_code == expected_status, (
                                f"Expected {expected_status} for {bad_raw_path}, "
                                f"got {r_bad.status_code}"
                            )

                    # 4h. Real Go UDS reverse proxy listener works identically.
                    uds_transport = httpx.AsyncHTTPTransport(uds=endpoint.proxy_uds)
                    async with httpx.AsyncClient(
                        transport=uds_transport,
                        base_url="http://localhost",
                        timeout=10.0,
                    ) as uds_http:
                        r_uds = await uds_http.get(
                            "/host/uds-check",
                            headers={"X-Tunnel-Token": tunnel_token},
                        )
                        assert r_uds.status_code == 200
                        assert r_uds.json()["path"] == "/uds-check"

            assert await td.delete_tunnel(tunnel.tunnel_id) is True
    finally:
        await backend.destroy(handle)
        await backend.aclose()


@pytest.mark.asyncio
async def test_real_go_daemon_midflight_502_reconnect_rendezvous_mux_and_revocation(
    daemon_binary: Path,
    outside_home_root: Path,
) -> None:
    profile = MachineBackendProfile(
        profile_id="local-reconnect",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            port=0,
            daemon_binary=str(daemon_binary),
            daemon_args=("daemon",),
            oar_sessions_root=str(outside_home_root / "harness-sessions"),
        ),
        local_root=str(outside_home_root / "machines"),
        readiness_timeout_seconds=15.0,
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_e2e_reconn",
            namespace="ns_reconn",
            resource_group_id="rg_reconn",
            backend_type="local",
        )
    )

    midflight_entered = asyncio.Event()
    midflight_cancelled = asyncio.Event()
    midflight_invocations = 0

    rendezvous_count = 0
    rendezvous_barrier = asyncio.Event()

    async def custom_host_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        nonlocal midflight_invocations, rendezvous_count
        path = scope["path"]
        if path == "/block-midflight":
            midflight_invocations += 1
            midflight_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                midflight_cancelled.set()
                raise
            return

        if path == "/rendezvous":
            # Both streams MUST enter concurrently inside the single WS to release the barrier!
            rendezvous_count += 1
            if rendezvous_count >= 2:
                rendezvous_barrier.set()
            async with asyncio.timeout(5.0):
                await rendezvous_barrier.wait()
            payload = json.dumps({"rendezvous": True, "count": rendezvous_count}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})
            return

        payload = json.dumps({"path": path}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    captured_llm: list[dict[str, Any]] = []
    artifact_store = LocalFsArtifactStore(data_dir=outside_home_root / "artifacts")

    try:
        endpoint = await backend.get_control_endpoint(handle)
        async with MachineDaemonClient(endpoint) as td:
            tunnel = await td.create_tunnel(thread_id="th_reconn", machine_id=handle.machine_id)
            tunnel_token = _read_token_file(tunnel.token_file)
            auth_hdr = {"Authorization": f"Bearer {tunnel_token}"}

            tunnel_ctx = TunnelContext(
                tunnel_id=tunnel.tunnel_id,
                namespace="ns_reconn",
                resource_group_id="rg_reconn",
                thread_id="th_reconn",
                machine_id=handle.machine_id,
            )

            async with _build_mock_llm_client(captured_llm) as mock_llm:
                router = _build_test_router(
                    artifact_store, mock_llm, host_app_override=custom_host_app
                )
                dial_cfg = TunnelDialConfig(
                    ws_url=endpoint.tunnel_stream_ws_url(tunnel.tunnel_id),
                    control_token=endpoint.control_token,
                    reconnect_grace_seconds=15.0,
                    reconnect_initial_backoff=0.05,
                    reconnect_max_backoff=0.2,
                )
                async with ReverseH2TunnelClient(
                    dial_cfg, asgi_app=router, tunnel_context=tunnel_ctx
                ) as h2_client:
                    assert h2_client.connection_count == 1

                    async with httpx.AsyncClient(
                        base_url=tunnel.proxy_url, timeout=15.0
                    ) as proxy_http:
                        # 1. Request before drop succeeds on generation 1.
                        r1 = await proxy_http.get("/host/before-drop", headers=auth_hdr)
                        assert r1.status_code == 200
                        assert r1.json()["path"] == "/before-drop"

                        # 2. Mid-flight disconnect: drop WS while request is in flight.
                        inflight_req = asyncio.create_task(
                            proxy_http.get("/host/block-midflight", headers=auth_hdr)
                        )
                        async with asyncio.timeout(5.0):
                            await midflight_entered.wait()

                        await h2_client.drop_active_connection()
                        r_mid = await inflight_req
                        assert r_mid.status_code == 502
                        assert r_mid.json()["error"] == "tunnel_disconnected"
                        assert midflight_invocations == 1  # Zero auto-retry on Go side.
                        async with asyncio.timeout(5.0):
                            await midflight_cancelled.wait()

                        # 3. Wait for generation 2 connection to establish within grace window.
                        async with asyncio.timeout(5.0):
                            await h2_client.wait_for_connection_count(2)
                        assert h2_client.reconnect_count >= 1

                        # 4. Same tunnel_token succeeds after reconnect.
                        r2 = await proxy_http.get("/host/after-reconnect", headers=auth_hdr)
                        assert r2.status_code == 200
                        assert r2.json()["path"] == "/after-reconnect"

                        # 5. 2-stream rendezvous barrier proves true concurrent H2 multiplexing!
                        async with asyncio.timeout(5.0):
                            res_pair = await asyncio.gather(
                                proxy_http.get("/host/rendezvous", headers=auth_hdr),
                                proxy_http.get("/host/rendezvous", headers=auth_hdr),
                            )
                        assert [r.status_code for r in res_pair] == [200, 200]
                        assert all(r.json()["rendezvous"] is True for r in res_pair)

                        # 6. Deleting tunnel immediately revokes token & removes 0600 token file.
                        assert await td.delete_tunnel(tunnel.tunnel_id) is True
                        assert not _file_exists(tunnel.token_file)
                        r_revoked = await proxy_http.get("/host/after-delete", headers=auth_hdr)
                        assert r_revoked.status_code == 401
                        assert r_revoked.json()["error"] == "tunnel_unauthorized"
    finally:
        await backend.destroy(handle)
        await backend.aclose()


@pytest.mark.asyncio
async def test_real_go_daemon_oar_session_lifecycle_sse_replay_and_cleanup(
    daemon_binary: Path,
    outside_home_root: Path,
) -> None:
    """Real Go kapy daemon OAR E2E with a minimal Python NDJSON runner script."""
    runner_script = outside_home_root / "stub-oar-runner.py"
    _write_executable_script(
        runner_script,
        """#!/usr/bin/env python3
import json, signal, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
    sys.stdout.flush()

def on_sigterm(_signum, _frame):
    emit({"type": "aborted", "via": "sigterm"})
    sys.exit(0)

signal.signal(signal.SIGTERM, on_sigterm)

for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    ctype = cmd.get("type")
    if ctype == "prompt":
        emit({"type": "prompt_ack", "payload": cmd.get("payload")})
    elif ctype == "steer":
        emit({"type": "steer_ack", "payload": cmd.get("payload")})
    elif ctype == "compact":
        emit({"type": "compact_ack"})
    elif ctype == "abort":
        emit({"type": "aborted", "via": "stdin"})
        sys.exit(0)
""",
    )

    oar_root = outside_home_root / "harness-sessions"
    profile = MachineBackendProfile(
        profile_id="local-oar-e2e",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            port=0,
            daemon_binary=str(daemon_binary),
            daemon_args=("daemon",),
            oar_sessions_root=str(oar_root),
            oar_runner_cmd=str(runner_script),
        ),
        local_root=str(outside_home_root / "machines"),
        readiness_timeout_seconds=15.0,
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_e2e_oar",
            namespace="ns_oar",
            resource_group_id="rg_oar",
            backend_type="local",
        )
    )

    try:
        endpoint = await backend.get_control_endpoint(handle)
        async with MachineDaemonClient(endpoint) as td:
            tunnel = await td.create_tunnel(thread_id="th_oar_e2e", machine_id=handle.machine_id)
            sess = await td.create_oar_session(
                thread_id="th_oar_e2e",
                tunnel_id=tunnel.tunnel_id,
            )
            assert sess.session_id
            assert sess.thread_id == "th_oar_e2e"
            assert sess.pid > 0
            assert _file_exists(sess.session_dir)

            # Drive prompt -> steer -> compact -> abort synchronously via live SSE stream!
            prompt_seen = asyncio.Event()
            steer_seen = asyncio.Event()
            compact_seen = asyncio.Event()
            live_events: list[tuple[int, str, dict[str, Any]]] = []

            async def _consume_live() -> None:
                async for ev in td.stream_oar_events(sess.session_id):
                    live_events.append((ev.seq, ev.event_type, dict(ev.data)))
                    if ev.event_type == "prompt_ack":
                        prompt_seen.set()
                    elif ev.event_type == "steer_ack":
                        steer_seen.set()
                    elif ev.event_type == "compact_ack":
                        compact_seen.set()
                    elif ev.event_type == "session_closed":
                        break

            consumer = asyncio.create_task(_consume_live())
            try:
                assert await td.oar_prompt(sess.session_id, {"text": "hello-oar"}) is True
                async with asyncio.timeout(5.0):
                    await prompt_seen.wait()

                assert await td.oar_steer(sess.session_id, {"hint": "stay-focused"}) is True
                async with asyncio.timeout(5.0):
                    await steer_seen.wait()

                assert await td.oar_compact(sess.session_id) is True
                async with asyncio.timeout(5.0):
                    await compact_seen.wait()

                assert await td.oar_abort(sess.session_id) is True
                async with asyncio.timeout(5.0):
                    await consumer
            finally:
                if not consumer.done():
                    consumer.cancel()
                    try:
                        await consumer
                    except asyncio.CancelledError:
                        pass

            # Verify live sequence order, event types, payloads, and terminal session_closed.
            seqs = [s for s, _, _ in live_events]
            assert seqs == list(range(1, len(live_events) + 1))
            types = [t for _, t, _ in live_events]
            assert types[:3] == ["prompt_ack", "steer_ack", "compact_ack"]
            assert types[-1] == "session_closed"
            assert live_events[0][2]["payload"] == {"text": "hello-oar"}
            assert live_events[1][2]["payload"] == {"hint": "stay-focused"}

            # Verify after_seq / Last-Event-ID replay skips seq 1 and finishes at session_closed.
            replayed = [
                ev
                async for ev in td.stream_oar_events(
                    sess.session_id, after_seq=1, last_event_id="1"
                )
            ]
            assert [e.seq for e in replayed] == seqs[1:]
            assert replayed[0].event_type == "steer_ack"
            assert replayed[-1].event_type == "session_closed"

            # Verify delete_oar_session(cleanup=True) removes the session directory on disk.
            assert await td.delete_oar_session(sess.session_id, cleanup=True) is True
            assert not _file_exists(sess.session_dir)
            assert await td.delete_tunnel(tunnel.tunnel_id) is True
    finally:
        await backend.destroy(handle)
        await backend.aclose()


@pytest.mark.asyncio
async def test_real_go_daemon_refuses_foreign_daemon_port_collision(
    daemon_binary: Path,
    outside_home_root: Path,
) -> None:
    """Real Go foreign daemon on an explicit control_port MUST be rejected, never attached."""
    port = _free_loopback_port()
    foreign_runtime = outside_home_root / "foreign-rt"
    foreign_files = outside_home_root / "foreign-files"
    foreign_oar = outside_home_root / "foreign-oar"
    _mkdir_p(foreign_runtime)
    _mkdir_p(foreign_files)
    _mkdir_p(foreign_oar)

    foreign_proc = await asyncio.create_subprocess_exec(
        str(daemon_binary),
        "daemon",
        "--control-listen",
        f"127.0.0.1:{port}",
        "--control-token",
        "foreign-daemon-secret-token",
        "--proxy-listen",
        "127.0.0.1:0",
        "--proxy-uds",
        str(foreign_runtime / "proxy.sock"),
        "--runtime-dir",
        str(foreign_runtime),
        "--files-root",
        str(foreign_files),
        "--oar-sessions-root",
        str(foreign_oar),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )

    try:
        # Wait until foreign Go daemon is listening on 127.0.0.1:{port}.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as hc:
            async with asyncio.timeout(10.0):
                while True:
                    try:
                        resp = await hc.get("/healthz")
                        if resp.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.05)

        runtime = OpenSolMachineRuntime(
            profiles={
                "local": MachineBackendProfile(
                    profile_id="local-collide",
                    backend="local",
                    ownership_mode="managed",
                    daemon_dial=DaemonDialConfig(
                        mode="local_uds",
                        port=port,
                        control_token="our-own-different-token",
                        daemon_binary=str(daemon_binary),
                        daemon_args=("daemon",),
                        oar_sessions_root=str(outside_home_root / "our-oar"),
                    ),
                    local_root=str(outside_home_root / "machines"),
                    readiness_timeout_seconds=5.0,
                )
            }
        )
        backend = runtime.backend_view("local")
        handle = await backend.create(
            MachineCreateSpec(
                machine_id="m_collide",
                namespace="ns_col",
                resource_group_id="rg_col",
                backend_type="local",
            )
        )
        try:
            with pytest.raises(MachineUnavailableError, match="already in use"):
                await backend.get_control_endpoint(handle)
        finally:
            await backend.destroy(handle)
            await runtime.aclose()
    finally:
        if foreign_proc.returncode is None:
            foreign_proc.terminate()
            try:
                await asyncio.wait_for(foreign_proc.wait(), timeout=5.0)
            except TimeoutError:
                foreign_proc.kill()
                await foreign_proc.wait()


@pytest.mark.asyncio
async def test_real_go_daemon_state_and_reset_ephemeral_wire_contract(
    daemon_binary: Path,
    outside_home_root: Path,
) -> None:
    """Real Go daemon /v1/state & /v1/reset-ephemeral match Python client wire keys & purge dirs."""
    oar_root = outside_home_root / "reset-oar-sessions"
    runner_script = outside_home_root / "oar-sleep-runner.sh"

    def _write_runner() -> None:
        runner_script.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
        runner_script.chmod(0o755)

    await asyncio.to_thread(_write_runner)

    profile = MachineBackendProfile(
        profile_id="local-reset-ephemeral",
        backend="local",
        ownership_mode="managed",
        daemon_dial=DaemonDialConfig(
            mode="local_uds",
            port=0,
            daemon_binary=str(daemon_binary),
            daemon_args=("daemon",),
            oar_sessions_root=str(oar_root),
            oar_runner_cmd=str(runner_script),
        ),
        local_root=str(outside_home_root / "reset-machines"),
        readiness_timeout_seconds=15.0,
    )
    runtime = OpenSolMachineRuntime(profiles={"local": profile})
    backend = runtime.backend_view("local")
    handle = await backend.create(
        MachineCreateSpec(
            machine_id="m_reset_wire",
            namespace="ns_reset",
            resource_group_id="rg_reset",
            backend_type="local",
        )
    )
    try:
        endpoint = await backend.get_control_endpoint(handle)
        async with MachineDaemonClient(endpoint) as td:
            # 1. Open both a live tunnel AND a live long-running OAR session.
            tunnel = await td.create_tunnel(thread_id="th_rst", machine_id=handle.machine_id)
            oar_sess = await td.create_oar_session(
                thread_id="th_rst",
                tunnel_id=tunnel.tunnel_id,
                oar_runtime="sleep",
                cwd=handle.local_layout["workspace_dir"] if handle.local_layout else "",
            )
            session_dir = Path(oar_sess.session_dir)
            assert await asyncio.to_thread(session_dir.is_dir)

            # 2. GET /v1/state reports >=1 active tunnel AND >=1 active OAR session.
            busy_state = await td.get_state()
            assert busy_state.active_tunnels >= 1
            assert busy_state.active_oar_sessions >= 1

            # 3. POST /v1/reset-ephemeral(purge_oar_session_dirs=True) parses exact Go wire keys!
            reset = await td.reset_ephemeral(purge_oar_session_dirs=True)
            assert reset.tunnels_cleared >= 1
            assert reset.oar_sessions_terminated >= 1
            assert reset.oar_session_dirs_purged is True
            assert not await asyncio.to_thread(session_dir.exists)

            # 4. Subsequent GET /v1/state reports (0, 0) while daemon remains healthy.
            clean_state = await td.get_state()
            assert clean_state.active_tunnels == 0
            assert clean_state.active_oar_sessions == 0
            assert await td.healthz() is True
    finally:
        await backend.destroy(handle)
        await runtime.aclose()
