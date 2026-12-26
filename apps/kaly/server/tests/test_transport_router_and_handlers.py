"""Unit tests for TransportRouter, traversal gate, LLM/MCP/Artifact proxies, and Reverse-H2."""

from __future__ import annotations

import ast
import asyncio
import gzip
import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.settings
import httpx
import pytest
import websockets.asyncio.server as ws_server
import websockets.exceptions as ws_exceptions
import websockets.http11 as ws_http11

from kaly.spi.protocols import ArtifactStore, TombstoneScopeType
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.transport import (
    POLICY_GATED_RUNTIME_TOOLS,
    STANDARD_RUNTIME_TOOLS,
    TUNNEL_SCOPE_KEY,
    ArtifactsProxyApp,
    DefaultRuntimeToolExecutor,
    DoubleDecodeTraversalMiddleware,
    ExternalMcpProxyApp,
    ExternalMcpServerConfig,
    LlmProxyApp,
    ReverseH2TunnelClient,
    RuntimeMcpApp,
    TransportRouter,
    TunnelContext,
    TunnelDialConfig,
    get_tunnel_context,
)

# ---------------------------------------------------------------------------
# Minimal ASGI Test Harness (N5-local; tests/conftest.py stays untouched)
# ---------------------------------------------------------------------------


async def _call_asgi(
    app: Any,
    *,
    method: str = "GET",
    path: str = "/",
    raw_path: bytes | None = None,
    query_string: bytes = b"",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    tunnel_ctx: TunnelContext | None = None,
) -> tuple[int, dict[str, str], bytes]:
    header_list = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "2",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": raw_path if raw_path is not None else path.encode("latin-1"),
        "query_string": query_string,
        "root_path": "",
        "headers": header_list,
    }
    if tunnel_ctx is not None:
        scope[TUNNEL_SCOPE_KEY] = tunnel_ctx

    sent_body = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers") or []:
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                chunks.append(chunk)

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def _sample_ctx(**overrides: Any) -> TunnelContext:
    base: dict[str, Any] = {
        "tunnel_id": "tun_test_1",
        "namespace": "ns_alpha",
        "resource_group_id": "rg_1",
        "thread_id": "th_1",
        "machine_id": "m_1",
        "turn_id": "turn_1",
        "fencing_token": 7,
    }
    base.update(overrides)
    return TunnelContext(**base)


def _list_tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Decoupling & TunnelContext Tests
# ---------------------------------------------------------------------------


def test_runtime_mcp_has_zero_machine_module_coupling() -> None:
    import kaly.transport.runtime_mcp as runtime_mcp_mod

    source = Path(runtime_mcp_mod.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("kaly.machine")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("kaly.machine")
            assert not (node.level >= 2 and mod.startswith("machine"))
            if node.level >= 2 and not mod:
                for alias in node.names:
                    assert alias.name != "machine" and not alias.name.startswith("machine.")

    ctx = _sample_ctx(ephemeral_credentials={"api_key": "top-secret-value"})
    assert "top-secret-value" not in repr(ctx)
    assert get_tunnel_context({TUNNEL_SCOPE_KEY: ctx}) is ctx
    assert get_tunnel_context({}) is None


# ---------------------------------------------------------------------------
# DoubleDecodeTraversalMiddleware, TransportRouter, 401 & 413 Caps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_path,decoded_path,expected_status",
    [
        (b"/artifacts/%00evil", "/artifacts/\x00evil", 400),
        (b"/artifacts/%2500evil", "/artifacts/%00evil", 400),
        (b"/artifacts/foo\\bar", "/artifacts/foo\\bar", 403),
        (b"/artifacts/foo%5cbar", "/artifacts/foo%5cbar", 403),
        (b"/artifacts/foo%255cbar", "/artifacts/foo%5cbar", 403),
        (b"/artifacts/foo%2fbar", "/artifacts/foo%2fbar", 403),
        (b"/artifacts/foo%252fbar", "/artifacts/foo%2fbar", 403),
        (b"/artifacts/%2e%2e/secret", "/artifacts/../secret", 403),
        (b"/artifacts/%252e%252e/secret", "/artifacts/%2e%2e/secret", 403),
        (b"/artifacts/%25252e%25252e/secret", "/artifacts/%252e%252e/secret", 403),
        (b"/llm/openai/../secret", "/llm/openai/../secret", 403),
    ],
)
async def test_double_decode_traversal_middleware_rejects_attacks(
    raw_path: bytes, decoded_path: str, expected_status: int
) -> None:
    called: list[str] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        called.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    app = DoubleDecodeTraversalMiddleware(inner)
    status, _, body = await _call_asgi(app, path=decoded_path, raw_path=raw_path)
    assert status == expected_status
    assert not called
    assert "error" in json.loads(body)


@pytest.mark.asyncio
async def test_transport_router_dispatch_host_mount_and_ext_mcp() -> None:
    seen_host_scopes: list[dict[str, Any]] = []

    async def host_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen_host_scopes.append(dict(scope))
        payload = json.dumps({"path": scope["path"], "root_path": scope["root_path"]}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    def ext_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ext_routed": True, "url": str(request.url)})

    router_no_host = TransportRouter()
    st_no_host, _, _ = await _call_asgi(router_no_host, path="/host/ping")
    assert st_no_host == 404
    st_unk, _, _ = await _call_asgi(router_no_host, path="/unknown/route")
    assert st_unk == 404

    async with httpx.AsyncClient(transport=httpx.MockTransport(ext_handler)) as ext_http:
        router = TransportRouter(
            ext_mcp_app=ExternalMcpProxyApp(client=ext_http),
            host_asgi_app=host_app,
        )
        st_ok, _, body = await _call_asgi(router, path="/host/custom/report..v2.txt")
        assert st_ok == 200
        assert json.loads(body) == {"path": "/custom/report..v2.txt", "root_path": "/host"}
        assert seen_host_scopes[0]["raw_path"] == b"/custom/report..v2.txt"

        ctx = _sample_ctx(
            mcp_servers={"linear": ExternalMcpServerConfig(server_id="linear", url="https://lin.io")}
        )
        st_ext, _, body_ext = await _call_asgi(
            router, method="POST", path="/mcp/ext/linear/rpc", body=b"{}", tunnel_ctx=ctx
        )
        assert st_ext == 200
        assert json.loads(body_ext) == {"ext_routed": True, "url": "https://lin.io/rpc"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route,method",
    [
        ("/llm/openai/v1/chat/completions", "POST"),
        ("/mcp/runtime", "POST"),
        ("/mcp/ext/github", "POST"),
        ("/artifacts/upload", "POST"),
    ],
)
async def test_all_transport_handlers_require_tunnel_context_and_enforce_413_caps(
    tmp_path: Path, route: str, method: str
) -> None:
    store = LocalFsArtifactStore(data_dir=tmp_path / "arts")
    router = TransportRouter(
        llm_app=LlmProxyApp(max_request_body_bytes=32),
        runtime_mcp_app=RuntimeMcpApp(max_request_body_bytes=32),
        ext_mcp_app=ExternalMcpProxyApp(max_request_body_bytes=32),
        artifacts_app=ArtifactsProxyApp(store, max_upload_bytes=32),
    )

    # Missing TunnelContext -> 401 across all 4 handlers.
    st_unauth, _, body_unauth = await _call_asgi(router, method=method, path=route, body=b"{}")
    assert st_unauth == 401
    assert json.loads(body_unauth)["error"] == "missing_tunnel_context"

    # Body > 32 bytes -> 413 across all 4 handlers.
    ctx = _sample_ctx(
        ephemeral_credentials={"openai": "sk-test"},
        mcp_servers={"github": ExternalMcpServerConfig(server_id="github", url="https://gh.test")},
    )
    st_413, _, body_413 = await _call_asgi(
        router, method=method, path=route, body=b"X" * 64, tunnel_ctx=ctx
    )
    assert st_413 == 413
    assert json.loads(body_413)["error"] == "payload_too_large"


# ---------------------------------------------------------------------------
# LlmProxyApp Tests (Providers, Event-Gated SSE, Isolation, Mid-Stream Errors)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_proxy_providers_header_stripping_and_event_gated_unbuffered_sse() -> None:
    captured: list[dict[str, Any]] = []
    chunk1_delivered = asyncio.Event()

    async def gated_sse_stream() -> AsyncIterator[bytes]:
        yield b'data: {"delta":"chunk-1"}\n\n'
        async with asyncio.timeout(3.0):
            await chunk1_delivered.wait()
        yield b'data: {"delta":"chunk-2"}\n\n'
        yield b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content,
            }
        )
        if b'"stream":true' in request.content:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=gated_sse_stream(),
            )
        compressed = gzip.compress(b'{"ok":true}')
        return httpx.Response(
            200,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
                "content-length": str(len(compressed)),
            },
            content=compressed,
        )

    ctx = _sample_ctx(
        runtime_config={
            "providers": {
                "openai": {"base_url": "https://openai.mock/v1"},
                "anthropic": {"base_url": "https://anthropic.mock"},
                "gemini": {"base_url": "https://gemini.mock"},
            }
        },
        ephemeral_credentials={
            "openai": "sk-ephemeral-openai",
            "anthropic": "sk-ant-ephemeral",
            "gemini": "AIza-ephemeral-gemini",
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        llm_app = LlmProxyApp(client=mock_client, max_request_body_bytes=1024)

        # Event-gated SSE: chunk 2 CANNOT be produced until send() receives chunk 1!
        received_chunks: list[bytes] = []
        sse_headers: dict[str, str] = {}
        sse_status = 0

        async def _recv_once() -> dict[str, Any]:
            return {
                "type": "http.request",
                "body": b'{"model":"gpt-4o","stream":true}',
                "more_body": False,
            }

        async def _send_sse(msg: dict[str, Any]) -> None:
            nonlocal sse_status
            if msg["type"] == "http.response.start":
                sse_status = int(msg["status"])
                for k, v in msg.get("headers") or []:
                    sse_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif msg["type"] == "http.response.body":
                chunk = msg.get("body") or b""
                if chunk:
                    received_chunks.append(chunk)
                    if b"chunk-1" in chunk:
                        chunk1_delivered.set()

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/llm/openai/v1/chat/completions",
            "query_string": b"",
            "headers": [
                (b"authorization", b"Bearer spoofed-client-token"),
                (b"x-api-key", b"spoofed-key"),
                (b"x-tunnel-token", b"leaked-tunnel-token"),
                (b"content-type", b"application/json"),
            ],
            TUNNEL_SCOPE_KEY: ctx,
        }
        await llm_app(scope, _recv_once, _send_sse)
        assert sse_status == 200
        assert sse_headers["content-type"] == "text/event-stream"
        assert chunk1_delivered.is_set()
        assert b"".join(received_chunks).count(b"data:") == 3
        assert captured[-1]["url"] == "https://openai.mock/v1/chat/completions"
        assert captured[-1]["headers"]["authorization"] == "Bearer sk-ephemeral-openai"
        assert "x-api-key" not in captured[-1]["headers"]
        assert "x-tunnel-token" not in captured[-1]["headers"]

        # Anthropic injects x-api-key + default anthropic-version; decompressed gzip headers
        # (content-encoding / stale compressed content-length) MUST be stripped.
        status_a, hdrs_a, body_a = await _call_asgi(
            llm_app,
            method="POST",
            path="/llm/anthropic/v1/messages",
            headers={"authorization": "Bearer spoofed"},
            body=b"{}",
            tunnel_ctx=ctx,
        )
        assert status_a == 200
        assert json.loads(body_a) == {"ok": True}
        assert "content-encoding" not in hdrs_a
        assert "content-length" not in hdrs_a
        assert captured[-1]["url"] == "https://anthropic.mock/v1/messages"
        assert captured[-1]["headers"]["x-api-key"] == "sk-ant-ephemeral"
        assert captured[-1]["headers"]["anthropic-version"] == "2023-06-01"
        assert "authorization" not in captured[-1]["headers"]

        # Gemini / Google alias injects x-goog-api-key and preserves query string.
        status_g, _, _ = await _call_asgi(
            llm_app,
            method="POST",
            path="/llm/google/v1beta/models/gemini-2.5:streamGenerateContent",
            query_string=b"alt=sse",
            body=b"{}",
            tunnel_ctx=ctx,
        )
        assert status_g == 200
        assert (
            captured[-1]["url"]
            == "https://gemini.mock/v1beta/models/gemini-2.5:streamGenerateContent?alt=sse"
        )
        assert captured[-1]["headers"]["x-goog-api-key"] == "AIza-ephemeral-gemini"

        # Unknown provider -> 404; missing credentials -> 503.
        st_unk, _, _ = await _call_asgi(
            llm_app, method="POST", path="/llm/unknown/v1/x", tunnel_ctx=ctx
        )
        assert st_unk == 404


@pytest.mark.asyncio
async def test_llm_proxy_file_admission_provider_shape_and_cross_provider_isolation() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers)))
        return httpx.Response(200, json={"ok": True})

    # FileAdmissionProvider shape: primary provider is openai_compatible with nested + fallback key.
    ctx = _sample_ctx(
        runtime_config={
            "provider": {
                "type": "openai_compatible",
                "base_url": "https://vllm.internal/v1",
            }
        },
        ephemeral_credentials={
            "provider": {"api_key": "sk-openai-compat-secret"},
            "api_key": "sk-top-level-fallback",
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
        llm_app = LlmProxyApp(client=mock_client)

        st_oai, _, _ = await _call_asgi(
            llm_app,
            method="POST",
            path="/llm/openai/chat/completions",
            body=b"{}",
            tunnel_ctx=ctx,
        )
        assert st_oai == 200
        assert len(seen) == 1
        req_url, req_headers = seen[0]
        assert req_url == "https://vllm.internal/v1/chat/completions"
        assert req_headers["authorization"] == "Bearer sk-openai-compat-secret"
        assert req_headers["accept-encoding"] == "identity"

        # Anthropic & Gemini MUST fail closed with 503 and NEVER receive the OpenAI key.
        for other_path in ("/llm/anthropic/v1/messages", "/llm/gemini/v1beta/models/g:gen"):
            st_other, _, body_other = await _call_asgi(
                llm_app, method="POST", path=other_path, body=b"{}", tunnel_ctx=ctx
            )
            assert st_other == 503
            assert json.loads(body_other)["error"] == "credentials_unavailable"
        assert len(seen) == 1


@pytest.mark.asyncio
async def test_streaming_proxies_map_pre_header_errors_and_reraise_mid_stream_errors() -> None:
    async def broken_sse() -> AsyncIterator[bytes]:
        yield b"data: partial\n\n"
        raise httpx.ReadError("upstream TCP reset mid-stream")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/timeout"):
            raise httpx.ReadTimeout("upstream timed out before headers")
        if path.endswith("/connect-err"):
            raise httpx.ConnectError("upstream refused connection")
        if path.endswith("/mid-stream-fail"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=broken_sse(),
            )
        return httpx.Response(200, content=b"ok")

    ctx = _sample_ctx(
        runtime_config={"providers": {"openai": {"base_url": "https://up.test"}}},
        ephemeral_credentials={"openai": "sk-k"},
        mcp_servers={
            "s1": ExternalMcpServerConfig(server_id="s1", url="https://up.test"),
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        llm_app = LlmProxyApp(client=mock_http)
        ext_app = ExternalMcpProxyApp(client=mock_http)

        # Pre-header errors map cleanly to 504 (timeout) and 502 (connect/HTTP error).
        st_504, _, _ = await _call_asgi(
            llm_app, method="POST", path="/llm/openai/timeout", body=b"{}", tunnel_ctx=ctx
        )
        assert st_504 == 504
        st_502, _, _ = await _call_asgi(
            llm_app, method="POST", path="/llm/openai/connect-err", body=b"{}", tunnel_ctx=ctx
        )
        assert st_502 == 502
        st_ext_504, _, _ = await _call_asgi(
            ext_app, method="POST", path="/mcp/ext/s1/timeout", body=b"{}", tunnel_ctx=ctx
        )
        assert st_ext_504 == 504
        st_ext_502, _, _ = await _call_asgi(
            ext_app, method="POST", path="/mcp/ext/s1/connect-err", body=b"{}", tunnel_ctx=ctx
        )
        assert st_ext_502 == 502

        # Mid-stream upstream error after response_started=True MUST re-raise (never clean 200).
        with pytest.raises(httpx.ReadError, match="mid-stream"):
            await _call_asgi(
                llm_app,
                method="POST",
                path="/llm/openai/mid-stream-fail",
                body=b"{}",
                tunnel_ctx=ctx,
            )
        with pytest.raises(httpx.ReadError, match="mid-stream"):
            await _call_asgi(
                ext_app,
                method="GET",
                path="/mcp/ext/s1/mid-stream-fail",
                tunnel_ctx=ctx,
            )


# ---------------------------------------------------------------------------
# RuntimeMcpApp Tests (/mcp/runtime)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_mcp_lifecycle_policies_session_isolation_and_custom_executor() -> None:
    invoked: list[tuple[str, dict[str, Any]]] = []

    async def handle_list_machines(ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        invoked.append(("list_attached_machines", dict(args)))
        return {"machines": [ctx.machine_id]}

    async def handle_create_machine(ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        invoked.append(("create_machine", dict(args)))
        return {"machine_id": "m_new"}

    async def handle_broken(ctx: TunnelContext, args: Mapping[str, Any]) -> dict[str, Any]:
        raise RuntimeError("backend explosion")

    executor = DefaultRuntimeToolExecutor(
        handlers={
            "list_attached_machines": handle_list_machines,
            "create_machine": handle_create_machine,
            "machine_keep_awake": handle_broken,
        },
    )
    mcp_app = RuntimeMcpApp(executor=executor, sse_keepalive_seconds=0.02)

    ctx_a = _sample_ctx(
        tunnel_id="tun_a",
        tool_policies={
            "create_machine": "allow",
            "deliver_draft": "deny",
        },
    )
    ctx_b = _sample_ctx(tunnel_id="tun_b")

    # 1. initialize -> issues Mcp-Session-Id bound strictly to tun_a.
    st_init, hdr_init, body_init = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_init == 200
    sid_a = hdr_init["mcp-session-id"]
    assert json.loads(body_init)["result"]["serverInfo"]["name"] == "kaly-runtime"

    # Cross-tunnel session reuse MUST fail closed (404) and DELETE from tun_b MUST NOT evict tun_a.
    st_cross_post, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode(),
        tunnel_ctx=ctx_b,
    )
    assert st_cross_post == 404
    st_cross_get, _, _ = await _call_asgi(
        mcp_app,
        method="GET",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        tunnel_ctx=ctx_b,
    )
    assert st_cross_get == 404
    await _call_asgi(
        mcp_app,
        method="DELETE",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        tunnel_ctx=ctx_b,
    )
    st_still_ok, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps({"jsonrpc": "2.0", "id": 100, "method": "ping"}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_still_ok == 200

    # 2. notifications/initialized -> 202.
    st_notif, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_notif == 202

    # 3. tools/list reflects exact 6 standard + 6 policy-gated catalog + overrides.
    assert len(STANDARD_RUNTIME_TOOLS) == 6
    assert len(POLICY_GATED_RUNTIME_TOOLS) == 6
    assert STANDARD_RUNTIME_TOOLS.isdisjoint(POLICY_GATED_RUNTIME_TOOLS)
    st_list, _, body_list = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_list == 200
    listed_names = {t["name"] for t in json.loads(body_list)["result"]["tools"]}
    assert "list_attached_machines" in listed_names
    assert "list_sources" in listed_names
    assert "reply" in listed_names
    assert "discard_draft" in listed_names
    assert "list_joined_channels" not in listed_names
    assert "create_machine" in listed_names
    assert "deliver_draft" not in listed_names
    assert "retire_machine" not in listed_names

    # 4. Allowed standard tool + SSE POST negotiation + executor exception wrapping.
    st_ok, _, body_ok = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_attached_machines", "arguments": {}},
            }
        ).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_ok == 200
    assert json.loads(json.loads(body_ok)["result"]["content"][0]["text"]) == {"machines": ["m_1"]}

    st_exc, _, body_exc = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "machine_keep_awake", "arguments": {"duration_seconds": 30}},
            }
        ).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_exc == 200
    exc_res = json.loads(body_exc)["result"]
    assert exc_res["isError"] is True
    assert json.loads(exc_res["content"][0]["text"])["error"] == "tool_execution_error"

    st_post_sse, hdr_post_sse, body_post_sse = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a, "accept": "text/event-stream"},
        body=json.dumps({"jsonrpc": "2.0", "id": 31, "method": "ping"}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_post_sse == 200
    assert hdr_post_sse["content-type"] == "text/event-stream"
    assert b"event: message\ndata: " in body_post_sse

    # 5. Policy deny + policy-allowed create_machine invocation.
    _, _, body_deny = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "retire_machine", "arguments": {"machine_id": "m_1"}},
            }
        ).encode(),
        tunnel_ctx=ctx_a,
    )
    assert json.loads(json.loads(body_deny)["result"]["content"][0]["text"]) == {
        "error": "policy_denied",
        "tool_name": "retire_machine",
    }

    _, _, body_allow = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "create_machine", "arguments": {"alias": "gpu"}},
            }
        ).encode(),
        tunnel_ctx=ctx_a,
    )
    assert json.loads(json.loads(body_allow)["result"]["content"][0]["text"]) == {
        "machine_id": "m_new",
    }
    assert ("create_machine", {"alias": "gpu"}) in invoked

    # 6. GET SSE keepalive + clear_tunnel_sessions + DELETE cleanup.
    st_sse, hdr_sse, body_sse = await _call_asgi(
        mcp_app,
        method="GET",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        tunnel_ctx=ctx_a,
    )
    assert st_sse == 200
    assert hdr_sse["content-type"] == "text/event-stream"
    assert b": keepalive\n\n" in body_sse

    _, hdr_b, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode(),
        tunnel_ctx=ctx_b,
    )
    sid_b = hdr_b["mcp-session-id"]

    assert mcp_app.clear_tunnel_sessions("tun_a") == 1
    st_gone_a, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_a},
        body=json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_gone_a == 404
    st_b_alive, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_b},
        body=json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}).encode(),
        tunnel_ctx=ctx_b,
    )
    assert st_b_alive == 200

    st_del_b, _, _ = await _call_asgi(
        mcp_app,
        method="DELETE",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_b},
        tunnel_ctx=ctx_b,
    )
    assert st_del_b == 204
    st_after_b, _, _ = await _call_asgi(
        mcp_app,
        method="POST",
        path="/mcp/runtime",
        headers={"mcp-session-id": sid_b},
        body=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode(),
        tunnel_ctx=ctx_b,
    )
    assert st_after_b == 404


@pytest.mark.asyncio
async def test_runtime_mcp_jsonrpc_errors_and_custom_protocol_executor_default_deny() -> None:
    class _CustomExecutor:
        def extra_tool_definitions(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "custom_ping",
                    "description": "Custom host tool",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]

        async def call_tool(
            self, ctx: TunnelContext, tool_name: str, arguments: Mapping[str, Any]
        ) -> Any:
            return {"custom": tool_name, "echo": dict(arguments)}

        async def request_approval(
            self, ctx: TunnelContext, tool_name: str, arguments: Mapping[str, Any]
        ) -> None:
            return None

    app = RuntimeMcpApp(executor=_CustomExecutor())
    ctx_default = _sample_ctx()

    # Wrong HTTP method -> 405.
    st_405, _, _ = await _call_asgi(app, method="PUT", path="/mcp/runtime", tunnel_ctx=ctx_default)
    assert st_405 == 405

    # JSON-RPC -32700 / -32600 / -32601 / -32602.
    st_parse, _, b_parse = await _call_asgi(
        app, method="POST", path="/mcp/runtime", body=b"{bad json", tunnel_ctx=ctx_default
    )
    assert st_parse == 400 and json.loads(b_parse)["error"]["code"] == -32700

    st_inv, _, b_inv = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"}).encode(),
        tunnel_ctx=ctx_default,
    )
    assert st_inv == 400 and json.loads(b_inv)["error"]["code"] == -32600

    st_nometh, _, b_nometh = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 1}).encode(),
        tunnel_ctx=ctx_default,
    )
    assert st_nometh == 400 and json.loads(b_nometh)["error"]["code"] == -32600

    st_unk_m, _, b_unk_m = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "no/such/method"}).encode(),
        tunnel_ctx=ctx_default,
    )
    assert st_unk_m == 200 and json.loads(b_unk_m)["error"]["code"] == -32601

    st_bad_p, _, b_bad_p = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": 123}}
        ).encode(),
        tunnel_ctx=ctx_default,
    )
    assert st_bad_p == 200 and json.loads(b_bad_p)["error"]["code"] == -32602

    st_bad_args, _, b_bad_args = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "list_attached_machines", "arguments": "not-a-dict"},
            }
        ).encode(),
        tunnel_ctx=ctx_default,
    )
    assert st_bad_args == 200 and json.loads(b_bad_args)["error"]["code"] == -32602

    # Unknown tool -> CallToolResult(isError=True, unknown_tool).
    _, _, b_unk_tool = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "totally_fake"}}
        ).encode(),
        tunnel_ctx=ctx_default,
    )
    assert json.loads(json.loads(b_unk_tool)["result"]["content"][0]["text"])["error"] == (
        "unknown_tool"
    )

    # Custom executor tool defaults to deny (absent from tools/list, denied on tools/call).
    _, _, b_list_deny = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/list"}).encode(),
        tunnel_ctx=ctx_default,
    )
    assert "custom_ping" not in {t["name"] for t in json.loads(b_list_deny)["result"]["tools"]}

    _, _, b_call_deny = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "custom_ping"}}
        ).encode(),
        tunnel_ctx=ctx_default,
    )
    assert json.loads(json.loads(b_call_deny)["result"]["content"][0]["text"])["error"] == (
        "policy_denied"
    )

    # Enabling custom_ping in tool_policies exposes it in tools/list and invokes custom executor.
    ctx_allow = _sample_ctx(tool_policies={"custom_ping": "allow"})
    _, _, b_list_allow = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/list"}).encode(),
        tunnel_ctx=ctx_allow,
    )
    assert "custom_ping" in {t["name"] for t in json.loads(b_list_allow)["result"]["tools"]}

    _, _, b_call_allow = await _call_asgi(
        app,
        method="POST",
        path="/mcp/runtime",
        body=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "custom_ping", "arguments": {"x": 1}},
            }
        ).encode(),
        tunnel_ctx=ctx_allow,
    )
    assert json.loads(json.loads(b_call_allow)["result"]["content"][0]["text"]) == {
        "custom": "custom_ping",
        "echo": {"x": 1},
    }


# ---------------------------------------------------------------------------
# ExternalMcpProxyApp Tests (/mcp/ext/{server_id})
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_mcp_proxy_dict_secrets_405_and_event_gated_sse() -> None:
    captured: list[dict[str, Any]] = []
    chunk1_seen = asyncio.Event()

    async def gated_mcp_sse() -> AsyncIterator[bytes]:
        yield b"event: message\ndata: {\"n\":1}\n\n"
        async with asyncio.timeout(3.0):
            await chunk1_seen.wait()
        yield b"event: message\ndata: {\"n\":2}\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content,
            }
        )
        if request.method == "GET":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=gated_mcp_sse(),
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    ctx = _sample_ctx(
        mcp_servers={
            "github": ExternalMcpServerConfig(
                server_id="github",
                url="https://mcp.github.example/mcp",
                headers={"X-Custom-Tenant": "acme"},
                credential_key="mcp.github.token",
            ),
            "dict_auth": ExternalMcpServerConfig(
                server_id="dict_auth",
                url="https://mcp.dict.example/mcp",
                credential_key="mcp.dict_cred",
            ),
            "broken": ExternalMcpServerConfig(
                server_id="broken",
                url="https://mcp.broken.example/mcp",
                credential_key="missing.key",
            ),
        },
        ephemeral_credentials={
            "mcp": {
                "github": {"token": "ghp_ephemeral_123"},
                "dict_cred": {"api_key": "dict-key-99", "x-tenant-secret": "sec-42"},
            }
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        app = ExternalMcpProxyApp(client=mock_http)

        # POST with string secret injection + auth stripping.
        st_post, _, body_post = await _call_asgi(
            app,
            method="POST",
            path="/mcp/ext/github",
            headers={
                "authorization": "Bearer sandbox-spoof",
                "x-tunnel-token": "sandbox-tunnel-token",
                "mcp-session-id": "s_ext_1",
            },
            body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            tunnel_ctx=ctx,
        )
        assert st_post == 200
        assert json.loads(body_post)["result"]["ok"] is True
        assert captured[-1]["headers"]["authorization"] == "Bearer ghp_ephemeral_123"
        assert captured[-1]["headers"]["x-custom-tenant"] == "acme"
        assert captured[-1]["headers"]["mcp-session-id"] == "s_ext_1"
        assert "x-tunnel-token" not in captured[-1]["headers"]

        # POST with dict secret injection (api_key -> Authorization + custom header).
        st_dict, _, _ = await _call_asgi(
            app, method="POST", path="/mcp/ext/dict_auth", body=b"{}", tunnel_ctx=ctx
        )
        assert st_dict == 200
        assert captured[-1]["headers"]["authorization"] == "Bearer dict-key-99"
        assert captured[-1]["headers"]["x-tenant-secret"] == "sec-42"

        # Event-gated unbuffered GET SSE stream.
        sse_chunks: list[bytes] = []

        async def _recv() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.body":
                c = msg.get("body") or b""
                if c:
                    sse_chunks.append(c)
                    if b'"n":1' in c:
                        chunk1_seen.set()

        await app(
            {
                "type": "http",
                "method": "GET",
                "path": "/mcp/ext/github/events",
                "query_string": b"",
                "headers": [],
                TUNNEL_SCOPE_KEY: ctx,
            },
            _recv,
            _send,
        )
        assert chunk1_seen.is_set()
        assert b'"n":2' in b"".join(sse_chunks)
        assert captured[-1]["url"] == "https://mcp.github.example/mcp/events"

        st_del, _, _ = await _call_asgi(
            app, method="DELETE", path="/mcp/ext/github", tunnel_ctx=ctx
        )
        assert st_del == 204

        # 405 on unsupported method; 404 on unknown server; 503 on missing credential.
        st_405, _, _ = await _call_asgi(app, method="PUT", path="/mcp/ext/github", tunnel_ctx=ctx)
        assert st_405 == 405
        st_404, _, _ = await _call_asgi(app, method="POST", path="/mcp/ext/nope", tunnel_ctx=ctx)
        assert st_404 == 404
        st_503, _, _ = await _call_asgi(app, method="POST", path="/mcp/ext/broken", tunnel_ctx=ctx)
        assert st_503 == 503


# ---------------------------------------------------------------------------
# ArtifactsProxyApp Tests (/artifacts/*)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifacts_proxy_isolation_custom_schemes_disconnect_validation_and_errors(
    tmp_path: Path,
) -> None:
    art_dir = tmp_path / "artifacts"
    store = LocalFsArtifactStore(data_dir=art_dir)
    app = ArtifactsProxyApp(store, chunk_size=1024)

    ctx_a = _sample_ctx(namespace="ns_a", resource_group_id="rg_a")
    ctx_b = _sample_ctx(namespace="ns_b", resource_group_id="rg_b")

    # Mid-upload client disconnect MUST NOT write a partial blob to ArtifactStore!
    recv_step = 0

    async def _disconnecting_receive() -> dict[str, Any]:
        nonlocal recv_step
        recv_step += 1
        if recv_step == 1:
            return {"type": "http.request", "body": b"partial-only", "more_body": True}
        return {"type": "http.disconnect"}

    sent_msgs: list[dict[str, Any]] = []

    async def _collect_send(msg: dict[str, Any]) -> None:
        sent_msgs.append(msg)

    await app(
        {
            "type": "http",
            "method": "POST",
            "path": "/artifacts/upload",
            "query_string": b"filename=dropped.bin",
            "headers": [],
            TUNNEL_SCOPE_KEY: ctx_a,
        },
        _disconnecting_receive,
        _collect_send,
    )
    assert sent_msgs == []
    assert _list_tree(art_dir) == []

    # Invalid filename / invalid URI / missing URI -> 400; wrong HTTP methods -> 405.
    st_bad_fn, _, _ = await _call_asgi(
        app,
        method="POST",
        path="/artifacts/upload",
        query_string=b"filename=../evil.txt",
        body=b"x",
        tunnel_ctx=ctx_a,
    )
    assert st_bad_fn == 400
    st_nouri, _, _ = await _call_asgi(
        app, method="GET", path="/artifacts/download", tunnel_ctx=ctx_a
    )
    assert st_nouri == 400
    # LocalFsArtifactStore strictly requires artifact:// scheme.
    st_bad_scheme, _, _ = await _call_asgi(
        app,
        method="GET",
        path="/artifacts/download",
        query_string=b"uri=s3://bucket/obj",
        tunnel_ctx=ctx_a,
    )
    assert st_bad_scheme == 400
    for bad_method, bad_path in (
        ("GET", "/artifacts/upload"),
        ("POST", "/artifacts/download"),
        ("DELETE", "/artifacts/art_123"),
    ):
        st_m, _, _ = await _call_asgi(app, method=bad_method, path=bad_path, tunnel_ctx=ctx_a)
        assert st_m == 405

    # Valid upload + download + convenience /artifacts/{id} + cross-namespace 404.
    payload = b"hello-artifact-bus-" * 200
    st_up, _, body_up = await _call_asgi(
        app,
        method="POST",
        path="/artifacts/upload",
        query_string=b"filename=report.txt&mime=text/plain&namespace=ns_b",
        body=payload,
        tunnel_ctx=ctx_a,
    )
    assert st_up == 201
    meta = json.loads(body_up)
    uri = meta["artifact_uri"]
    assert uri.startswith("artifact://")
    assert meta["size"] == len(payload)
    assert meta["sha256"] == hashlib.sha256(payload).hexdigest()

    st_dl, hdr_dl, body_dl = await _call_asgi(
        app,
        method="GET",
        path="/artifacts/download",
        query_string=f"uri={uri}".encode(),
        tunnel_ctx=ctx_a,
    )
    assert st_dl == 200
    assert hdr_dl["content-type"] == "text/plain"
    assert hdr_dl["content-length"] == str(len(payload))
    assert body_dl == payload

    artifact_id = uri.removeprefix("artifact://")
    st_id, _, body_id = await _call_asgi(
        app, method="GET", path=f"/artifacts/{artifact_id}", tunnel_ctx=ctx_a
    )
    assert st_id == 200 and body_id == payload

    st_cross, _, _ = await _call_asgi(
        app,
        method="GET",
        path="/artifacts/download",
        query_string=f"uri={uri}".encode(),
        tunnel_ctx=ctx_b,
    )
    assert st_cross == 404

    # Remote ArtifactStore SPI supporting custom host URI schemes + 502 + mid-stream ReadError.
    class _CustomSchemeRemoteStore(ArtifactStore):
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}

        async def issue_upload_url(
            self, *, namespace: str, resource_group_id: str, filename: str, mime: str
        ) -> Mapping[str, str]:
            return {
                "artifact_uri": "s3://tenant-bucket/items/rem_1",
                "upload_url": "https://s3.mock/rem_1",
                "method": "PUT",
            }

        async def issue_download_url(self, *, namespace: str, artifact_uri: str) -> str:
            if namespace != "ns_a":
                raise FileNotFoundError(artifact_uri)
            if artifact_uri == "kapy://err/502":
                return "https://s3.mock/fail-502"
            if artifact_uri == "kapy://err/mid":
                return "https://s3.mock/fail-mid"
            if artifact_uri == "kapy://compressed/1":
                return "https://s3.mock/gzipped"
            return "https://s3.mock/rem_1"

        async def purge_scope(self, *, scope_type: TombstoneScopeType, scope_id: str) -> None:
            self.data.clear()

    rem_store = _CustomSchemeRemoteStore()
    seen_dl_headers: list[dict[str, str]] = []
    decompressed_payload = b"compressed-artifact-data-" * 50

    async def _broken_dl() -> AsyncIterator[bytes]:
        yield b"chunk1"
        raise httpx.ReadError("s3 stream dropped")

    def s3_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            rem_store.data["rem_1"] = req.content
            return httpx.Response(200)
        seen_dl_headers.append(dict(req.headers))
        if req.url.path == "/fail-502":
            return httpx.Response(500)
        if req.url.path == "/fail-mid":
            return httpx.Response(200, content=_broken_dl())
        if req.url.path == "/gzipped":
            gz = gzip.compress(decompressed_payload)
            assert len(gz) < len(decompressed_payload)
            return httpx.Response(
                200,
                headers={
                    "content-type": "text/plain",
                    "content-encoding": "gzip",
                    "content-length": str(len(gz)),
                },
                content=gz,
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/octet-stream"},
            content=rem_store.data["rem_1"],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(s3_handler)) as mock_http:
        rem_app = ArtifactsProxyApp(rem_store, client=mock_http)
        st_ru, _, body_ru = await _call_asgi(
            rem_app, method="POST", path="/artifacts/upload", body=b"s3-bytes", tunnel_ctx=ctx_a
        )
        assert st_ru == 201
        custom_uri = json.loads(body_ru)["artifact_uri"]
        assert custom_uri == "s3://tenant-bucket/items/rem_1"

        st_rd, _, body_rd = await _call_asgi(
            rem_app,
            method="GET",
            path="/artifacts/download",
            query_string=f"uri={custom_uri}".encode(),
            tunnel_ctx=ctx_a,
        )
        assert st_rd == 200 and body_rd == b"s3-bytes"

        # Traversal inside custom URI scheme still fails closed with 400.
        st_trav, _, _ = await _call_asgi(
            rem_app,
            method="GET",
            path="/artifacts/download",
            query_string=b"uri=s3://bucket/../secret",
            tunnel_ctx=ctx_a,
        )
        assert st_trav == 400

        # Gzip-encoded remote download requests identity encoding, omits stale compressed
        # content-length / content-encoding headers, and streams full decompressed bytes.
        st_gz, hdr_gz, body_gz = await _call_asgi(
            rem_app,
            method="GET",
            path="/artifacts/download",
            query_string=b"uri=kapy://compressed/1",
            tunnel_ctx=ctx_a,
        )
        assert st_gz == 200
        assert body_gz == decompressed_payload
        assert hdr_gz["content-type"] == "text/plain"
        assert "content-length" not in hdr_gz
        assert "content-encoding" not in hdr_gz
        assert seen_dl_headers[-1]["accept-encoding"] == "identity"

        # Remote 500 upstream maps to 502 before headers; mid-stream ReadError re-raises.
        st_502, _, _ = await _call_asgi(
            rem_app,
            method="GET",
            path="/artifacts/download",
            query_string=b"uri=kapy://err/502",
            tunnel_ctx=ctx_a,
        )
        assert st_502 == 502

        with pytest.raises(httpx.ReadError, match="s3 stream dropped"):
            await _call_asgi(
                rem_app,
                method="GET",
                path="/artifacts/download",
                query_string=b"uri=kapy://err/mid",
                tunnel_ctx=ctx_a,
            )


# ---------------------------------------------------------------------------
# ReverseH2TunnelClient Handshake, Flow-Control, Reset & Sanitization Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reverse_h2_host_override_404_stop_503_recovery_and_grace_exhaustion() -> None:
    # 1. Duplicate-free Host override + immediate stop on permanent 404.
    seen_host_headers: list[list[str]] = []
    attempt_count = 0

    def reject_404(conn: Any, request: ws_http11.Request) -> ws_http11.Response | None:
        nonlocal attempt_count
        attempt_count += 1
        seen_host_headers.append(request.headers.get_all("Host"))
        return conn.respond(404, "tunnel_not_found")

    async def noop_ws(ws: Any) -> None:
        await ws.wait_closed()

    async with ws_server.serve(noop_ws, "127.0.0.1", 0, process_request=reject_404) as srv:
        port = srv.sockets[0].getsockname()[1]
        dial_cfg = TunnelDialConfig(
            ws_url=f"ws://127.0.0.1:{port}/v1/tunnels/missing/stream",
            control_token="ctrl-tok",
            host_override="custom-sandbox.internal",
            extra_headers={"Host": "ignored-duplicate.internal", "X-Test": "1"},
            reconnect_grace_seconds=5.0,
            reconnect_initial_backoff=0.02,
        )
        client = ReverseH2TunnelClient(
            dial_cfg, asgi_app=TransportRouter(), tunnel_context=_sample_ctx(tunnel_id="missing")
        )
        with pytest.raises(ws_exceptions.InvalidStatus):
            await client.start(connect_timeout=5.0)
        await client.aclose()

    assert attempt_count == 1
    assert seen_host_headers == [["custom-sandbox.internal"]]

    # 2. Transient 503 handshake recovers automatically on attempt 2.
    transient_attempts = 0

    def flakey_503(conn: Any, request: ws_http11.Request) -> ws_http11.Response | None:
        nonlocal transient_attempts
        transient_attempts += 1
        if transient_attempts == 1:
            return conn.respond(503, "temporarily_unavailable")
        return None

    async with ws_server.serve(noop_ws, "127.0.0.1", 0, process_request=flakey_503) as srv2:
        port2 = srv2.sockets[0].getsockname()[1]
        client2 = ReverseH2TunnelClient(
            TunnelDialConfig(
                ws_url=f"ws://127.0.0.1:{port2}/v1/tunnels/t503/stream",
                control_token="ctrl-tok",
                reconnect_grace_seconds=5.0,
                reconnect_initial_backoff=0.02,
                reconnect_max_backoff=0.05,
            ),
            asgi_app=TransportRouter(),
            tunnel_context=_sample_ctx(tunnel_id="t503"),
        )
        async with client2:
            assert client2.is_connected
            assert transient_attempts == 2

    # 3. Persistent 503 exhausts reconnect_grace_seconds and fails cleanly.
    always_503_attempts = 0

    def always_503(conn: Any, request: ws_http11.Request) -> ws_http11.Response | None:
        nonlocal always_503_attempts
        always_503_attempts += 1
        return conn.respond(503, "still_down")

    async with ws_server.serve(noop_ws, "127.0.0.1", 0, process_request=always_503) as srv3:
        port3 = srv3.sockets[0].getsockname()[1]
        client3 = ReverseH2TunnelClient(
            TunnelDialConfig(
                ws_url=f"ws://127.0.0.1:{port3}/v1/tunnels/tgrace/stream",
                control_token="ctrl-tok",
                reconnect_grace_seconds=0.10,
                reconnect_initial_backoff=0.02,
                reconnect_max_backoff=0.03,
            ),
            asgi_app=TransportRouter(),
            tunnel_context=_sample_ctx(tunnel_id="tgrace"),
        )
        with pytest.raises(TimeoutError, match="grace window"):
            await client3.start(connect_timeout=5.0)
        assert always_503_attempts >= 2
        await client3.aclose()


@pytest.mark.asyncio
async def test_reverse_h2_protocol_flow_control_reset_exceptions_and_header_sanitization() -> None:
    """In-process h2 client over loopback WS verifying core HTTP/2 server invariants."""
    seen_sanitized_headers: dict[str, str] = {}
    blocked_entered = asyncio.Event()
    blocked_cancelled = asyncio.Event()
    reset_data_entered = asyncio.Event()

    async def test_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope["path"]
        if path == "/big-outbound":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"A" * 4096, "more_body": False})
            return
        if path == "/big-conn-outbound":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"B" * 70_000, "more_body": False})
            return
        if path == "/hold-unread":
            reset_data_entered.set()
            await asyncio.Event().wait()
            return
        if path == "/reject-unread":
            # Respond 403 immediately WITHOUT calling receive() to test inbound window cleanup.
            await send({"type": "http.response.start", "status": 403, "headers": []})
            await send({"type": "http.response.body", "body": b"denied", "more_body": False})
            return
        if path == "/echo-body":
            chunks: list[bytes] = []
            while True:
                ev = await receive()
                if ev["type"] == "http.request":
                    chunks.append(ev.get("body") or b"")
                    if not ev.get("more_body", False):
                        break
                else:
                    break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"".join(chunks), "more_body": False})
            return
        if path == "/blocked-sse":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b": hi\n\n", "more_body": True})
            blocked_entered.set()
            try:
                while True:
                    ev = await receive()
                    if ev["type"] == "http.disconnect":
                        break
            except asyncio.CancelledError:
                blocked_cancelled.set()
                raise
            finally:
                blocked_cancelled.set()
            return
        if path == "/boom-before":
            raise RuntimeError("pre-header failure")
        if path == "/boom-after":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"partial", "more_body": True})
            raise RuntimeError("post-header failure")
        if path == "/headers-check":
            seen_sanitized_headers.clear()
            for k, v in scope["headers"]:
                seen_sanitized_headers[k.decode("latin-1")] = v.decode("latin-1")
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"connection", b"close"),
                        (b"transfer-encoding", b"chunked"),
                        (b"keep-alive", b"timeout=5"),
                        (b"x-valid-resp", b"yes"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})
            return

    server_done = asyncio.Event()
    server_errors: list[BaseException] = []

    async def h2_client_peer(ws: Any) -> None:
        try:
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            # Restrict initial stream window to 1024 bytes so 4096-byte response hits window <= 0!
            conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 1024})
            await ws.send(conn.data_to_send())

            async def _recv_events() -> list[h2.events.Event]:
                raw = await ws.recv()
                assert isinstance(raw, bytes)
                evs = conn.receive_data(raw)
                out = conn.data_to_send()
                if out:
                    await ws.send(out)
                return evs

            # 1. Outbound flow-control test: 4096 bytes with 1024-byte initial window.
            s_out = conn.get_next_available_stream_id()
            conn.send_headers(
                s_out,
                [
                    (":method", "GET"),
                    (":path", "/big-outbound"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=True,
            )
            await ws.send(conn.data_to_send())
            out_buf = bytearray()
            out_done = False
            window_grants = 0
            while not out_done:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.DataReceived) and ev.stream_id == s_out:
                        out_buf.extend(ev.data)
                        if ev.flow_controlled_length:
                            window_grants += 1
                            conn.increment_flow_control_window(ev.flow_controlled_length)
                            if ev.stream_ended is None:
                                conn.increment_flow_control_window(
                                    ev.flow_controlled_length, stream_id=s_out
                                )
                            await ws.send(conn.data_to_send())
                    elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_out:
                        out_done = True
            assert bytes(out_buf) == b"A" * 4096
            assert window_grants >= 4  # Proves stream-level flow-control pause & WindowUpdated.

            # 1b. Outbound connection-level (stream_id=0) flow-control pause & WindowUpdated:
            # open a large stream window (100 KiB) while leaving connection window at 65,535 B,
            # wait until the full 65,535 B connection window drains (server blocks at window==0),
            # then grant ONLY connection-level (stream_id=0) window to unblock the remainder!
            s_conn = conn.get_next_available_stream_id()
            conn.send_headers(
                s_conn,
                [
                    (":method", "GET"),
                    (":path", "/big-conn-outbound"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=True,
            )
            conn.increment_flow_control_window(100_000, stream_id=s_conn)
            await ws.send(conn.data_to_send())
            conn_buf = bytearray()
            conn_done = False
            conn_granted = False
            while not conn_done:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.DataReceived) and ev.stream_id == s_conn:
                        conn_buf.extend(ev.data)
                    elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_conn:
                        conn_done = True
                if not conn_granted and len(conn_buf) == 65_535:
                    conn_granted = True
                    conn.increment_flow_control_window(65_535)
                    await ws.send(conn.data_to_send())
            assert bytes(conn_buf) == b"B" * 70_000
            assert conn_granted is True

            # 2a. Inbound connection-window replenishment on StreamReset with >32 KiB unread DATA
            # (exceeding h2's 32,768-byte WindowManager coalescing threshold).
            s_rst_data = conn.get_next_available_stream_id()
            conn.send_headers(
                s_rst_data,
                [
                    (":method", "POST"),
                    (":path", "/hold-unread"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=False,
            )
            for _ in range(3):
                conn.send_data(s_rst_data, b"Q" * 12_000, end_stream=False)
            await ws.send(conn.data_to_send())
            async with asyncio.timeout(3.0):
                await reset_data_entered.wait()
            win_before_rst = conn.outbound_flow_control_window
            conn.reset_stream(s_rst_data, error_code=h2.errors.ErrorCodes.CANCEL)
            await ws.send(conn.data_to_send())
            while conn.outbound_flow_control_window < win_before_rst + 36_000:
                await _recv_events()

            # 2b. Inbound connection-window replenishment on 5 x 16 KiB (>65,535 B) unread POSTs.
            payload_16k = b"Z" * 16384
            for _ in range(5):
                s_rej = conn.get_next_available_stream_id()
                conn.send_headers(
                    s_rej,
                    [
                        (":method", "POST"),
                        (":path", "/reject-unread"),
                        (":scheme", "http"),
                        (":authority", "test"),
                    ],
                    end_stream=False,
                )
                conn.send_data(s_rej, payload_16k, end_stream=True)
                await ws.send(conn.data_to_send())
                rej_done = False
                while not rej_done:
                    for ev in await _recv_events():
                        if isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_rej:
                            rej_done = True
                # Wait briefly until connection window is replenished above 16 KiB if needed.
                while conn.outbound_flow_control_window < len(payload_16k):
                    await _recv_events()

            # Follow-up POST succeeds with replenished connection window.
            s_echo = conn.get_next_available_stream_id()
            conn.send_headers(
                s_echo,
                [
                    (":method", "POST"),
                    (":path", "/echo-body"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=False,
            )
            conn.send_data(s_echo, b"post-after-rejects", end_stream=True)
            await ws.send(conn.data_to_send())
            echo_buf = bytearray()
            echo_done = False
            while not echo_done:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.DataReceived) and ev.stream_id == s_echo:
                        echo_buf.extend(ev.data)
                    elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_echo:
                        echo_done = True
            assert bytes(echo_buf) == b"post-after-rejects"

            # 3. StreamReset cancels blocked SSE handler cleanly.
            s_sse = conn.get_next_available_stream_id()
            conn.send_headers(
                s_sse,
                [
                    (":method", "GET"),
                    (":path", "/blocked-sse"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=True,
            )
            await ws.send(conn.data_to_send())
            async with asyncio.timeout(3.0):
                await blocked_entered.wait()
            conn.reset_stream(s_sse, error_code=h2.errors.ErrorCodes.CANCEL)
            await ws.send(conn.data_to_send())
            async with asyncio.timeout(3.0):
                await blocked_cancelled.wait()

            # 4. ASGI exception before response.start -> HTTP 500 JSON.
            s_b1 = conn.get_next_available_stream_id()
            conn.send_headers(
                s_b1,
                [
                    (":method", "GET"),
                    (":path", "/boom-before"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=True,
            )
            await ws.send(conn.data_to_send())
            b1_status = ""
            b1_done = False
            while not b1_done:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == s_b1:
                        hdr_map = {str(k): str(v) for k, v in (ev.headers or [])}
                        b1_status = hdr_map[":status"]
                    elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_b1:
                        b1_done = True
            assert b1_status == "500"

            # 5. ASGI exception AFTER response.start -> RST_STREAM(INTERNAL_ERROR).
            s_b2 = conn.get_next_available_stream_id()
            conn.send_headers(
                s_b2,
                [
                    (":method", "GET"),
                    (":path", "/boom-after"),
                    (":scheme", "http"),
                    (":authority", "test"),
                ],
                end_stream=True,
            )
            await ws.send(conn.data_to_send())
            reset_code: int | None = None
            while reset_code is None:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.StreamReset) and ev.stream_id == s_b2:
                        reset_code = int(ev.error_code)
            assert reset_code == int(h2.errors.ErrorCodes.INTERNAL_ERROR)

            # 6. Python-side request header sanitization & forbidden H2 response header stripping.
            s_hdr = conn.get_next_available_stream_id()
            conn.send_headers(
                s_hdr,
                [
                    (":method", "GET"),
                    (":path", "/headers-check"),
                    (":scheme", "http"),
                    (":authority", "spoofed.evil"),
                    ("authorization", "Bearer secret-tunnel"),
                    ("x-tunnel-token", "secret-tok"),
                    ("x-forwarded-for", "1.2.3.4"),
                    ("proxy-authorization", "Basic xyz"),
                    ("x-keep", "allowed-val"),
                ],
                end_stream=True,
            )
            await ws.send(conn.data_to_send())
            resp_hdrs: dict[str, str] = {}
            hdr_done = False
            while not hdr_done:
                for ev in await _recv_events():
                    if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == s_hdr:
                        resp_hdrs = {str(k): str(v) for k, v in (ev.headers or [])}
                    elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == s_hdr:
                        hdr_done = True
            assert seen_sanitized_headers["host"] == "kaly-transport.internal"
            assert seen_sanitized_headers["x-keep"] == "allowed-val"
            for forbidden_in in (
                "authorization",
                "x-tunnel-token",
                "x-forwarded-for",
                "proxy-authorization",
            ):
                assert forbidden_in not in seen_sanitized_headers
            assert resp_hdrs["x-valid-resp"] == "yes"
            for forbidden_out in ("connection", "transfer-encoding", "keep-alive"):
                assert forbidden_out not in resp_hdrs
        except BaseException as exc:
            server_errors.append(exc)
        finally:
            server_done.set()

    async with ws_server.serve(h2_client_peer, "127.0.0.1", 0, compression=None) as srv:
        port = srv.sockets[0].getsockname()[1]
        client = ReverseH2TunnelClient(
            TunnelDialConfig(
                ws_url=f"ws://127.0.0.1:{port}/v1/tunnels/tproto/stream",
                control_token="ctrl-tok",
            ),
            asgi_app=test_app,
            tunnel_context=_sample_ctx(tunnel_id="tproto"),
        )
        async with client:
            async with asyncio.timeout(10.0):
                await server_done.wait()

    assert not server_errors, f"H2 peer failed: {server_errors[0]!r}"

    # Defense-in-depth unit check for Connection-nominated header stripping.
    from kaly.transport.reverse_h2 import _sanitize_h2_request_headers

    _, _, _, san = _sanitize_h2_request_headers(
        [
            (":method", "GET"),
            (":path", "/x"),
            (":scheme", "http"),
            ("connection", "x-hop-secret, keep-alive"),
            ("x-hop-secret", "drop-me"),
            ("x-keep", "keep-me"),
        ]
    )
    san_map = {k.decode("latin-1"): v.decode("latin-1") for k, v in san}
    assert san_map == {"host": "kaly-transport.internal", "x-keep": "keep-me"}


@pytest.mark.asyncio
async def test_reverse_h2_stream_reset_while_receive_waits_on_io_lock_leaks_zero_window() -> None:
    """StreamReset arriving after recv_queue.get() and before io_lock MUST leak zero window."""
    from kaly.transport.reverse_h2 import _H2Session

    class _DummyWs:
        def __init__(self) -> None:
            self.sent: list[bytes] = []

        async def send(self, data: bytes) -> None:
            self.sent.append(data)

    receive_called = asyncio.Event()

    async def reader_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        receive_called.set()
        await receive()

    ws = _DummyWs()
    session = _H2Session(
        ws,  # type: ignore[arg-type]
        asgi_app=reader_app,
        tunnel_context=_sample_ctx(tunnel_id="t_lock_race"),
        max_concurrent_streams=16,
    )
    await session.initialize()

    peer = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
    )
    peer.initiate_connection()
    for server_frame in ws.sent:
        peer.receive_data(server_frame)
    ws.sent.clear()

    # Feed client preface into server H2Connection.
    session.conn.receive_data(peer.data_to_send())
    session.conn.data_to_send()

    # Open stream + send 16,384 bytes DATA while io_lock is held so receive() pops the chunk
    # from recv_queue and suspends on `async with self.io_lock:`.
    sid = peer.get_next_available_stream_id()
    peer.send_headers(
        sid,
        [
            (":method", "POST"),
            (":path", "/upload"),
            (":scheme", "http"),
            (":authority", "test"),
        ],
        end_stream=False,
    )
    peer.send_data(sid, b"X" * 16384, end_stream=False)

    async with session.io_lock:
        events = session.conn.receive_data(peer.data_to_send())
        for ev in events:
            if isinstance(ev, h2.events.RequestReceived):
                session._on_request_received(ev)
            elif isinstance(ev, h2.events.DataReceived):
                session._on_data_received(ev)

        state = session.streams[sid]
        task = state.task
        assert task is not None
        assert state.unacked_flow_len == 16384

        # Let reader_app run up to `receive()` -> `recv_queue.get()` -> block on `session.io_lock`.
        async with asyncio.timeout(2.0):
            await receive_called.wait()
        for _ in range(5):
            if state.recv_queue.empty():
                break
            await asyncio.sleep(0)
        assert state.recv_queue.empty()
        assert state.unacked_flow_len == 16384

        # Deliver StreamReset while io_lock is STILL held and the 16,384-byte chunk is no longer
        # in recv_queue! _on_stream_reset MUST account for state.unacked_flow_len atomically.
        peer.reset_stream(sid, error_code=h2.errors.ErrorCodes.CANCEL)
        for ev in session.conn.receive_data(peer.data_to_send()):
            if isinstance(ev, h2.events.StreamReset):
                session._on_stream_reset(ev)

    # Release io_lock and await cancelled ASGI task cleanup.
    await asyncio.gather(task, return_exceptions=True)

    assert state.unacked_flow_len == 0
    conn_mgr = session.conn._inbound_flow_control_window_manager
    assert conn_mgr.current_window_size + conn_mgr._bytes_processed == conn_mgr.max_window_size
    await session.shutdown()


@pytest.mark.asyncio
async def test_ext_mcp_observer_errors_sse_unbuffered_and_policy_variants() -> None:
    """Verify ExternalMcpProxyApp observer error/SSE streaming and policy key variants."""

    class _RecordingExtObserver:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict[str, Any]]] = []

        async def on_tool_denied(
            self,
            ctx: TunnelContext,
            *,
            server_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            tool_call_id: str,
        ) -> None:
            del ctx
            self.events.append(
                (
                    "denied",
                    {
                        "server_id": server_id,
                        "tool_name": tool_name,
                        "args": dict(arguments),
                        "tool_call_id": tool_call_id,
                    },
                )
            )

        async def on_tool_start(
            self,
            ctx: TunnelContext,
            *,
            server_id: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            tool_call_id: str,
        ) -> None:
            del ctx
            self.events.append(
                (
                    "start",
                    {
                        "server_id": server_id,
                        "tool_name": tool_name,
                        "args": dict(arguments),
                        "tool_call_id": tool_call_id,
                    },
                )
            )

        async def on_tool_finish(
            self,
            ctx: TunnelContext,
            *,
            server_id: str,
            tool_name: str,
            tool_call_id: str,
            status: str,
            output: Any,
        ) -> None:
            del ctx
            self.events.append(
                (
                    "finish",
                    {
                        "server_id": server_id,
                        "tool_name": tool_name,
                        "tool_call_id": tool_call_id,
                        "status": status,
                        "output": output,
                    },
                )
            )

    sse_chunk1_forwarded = asyncio.Event()
    sse_release_chunk2 = asyncio.Event()

    class _ChunkedSseStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            await asyncio.wait_for(sse_release_chunk2.wait(), timeout=5.0)
            yield (
                b'event: message\ndata: {"jsonrpc":"2.0","id":4,"result":'
                b'{"content":[{"type":"text","text":"sse-final-ok"}],"isError":false}}\n\n'
            )

    class _MidStreamFailStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"partial":'
            raise httpx.ReadError("upstream reset mid-stream")

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        name = body["params"]["name"]
        if name == "http_500":
            return httpx.Response(500, json={"detail": "boom-500"})
        if name == "rpc_err":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": -32000, "message": "e"},
                },
            )
        if name == "tool_err":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": "bad"}], "isError": True},
                },
            )
        if name == "sse_ok":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkedSseStream(),
            )
        if name == "mid_fail":
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_MidStreamFailStream(),
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": f"ok:{name}"}], "isError": False},
            },
        )

    observer = _RecordingExtObserver()
    server_cfg = ExternalMcpServerConfig(server_id="srv", url="https://ext.test/mcp")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as client:
        app = ExternalMcpProxyApp(client=client, observer=observer)
        base_ctx = _sample_ctx(mcp_servers={"srv": server_cfg})

        # 1. HTTP 500 -> status="failed"
        st, _h, _b = await _call_asgi(
            app,
            method="POST",
            path="/mcp/ext/srv",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "http_500", "arguments": {}, "tool_call_id": "tc_500"},
                }
            ).encode("utf-8"),
            tunnel_ctx=base_ctx,
        )
        assert st == 500
        assert observer.events[-1][0] == "finish"
        assert observer.events[-1][1]["status"] == "failed"
        assert observer.events[-1][1]["output"] == {"detail": "boom-500"}

        # 2. JSON-RPC error -> status="failed"
        st, _h, _b = await _call_asgi(
            app,
            method="POST",
            path="/mcp/ext/srv",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "rpc_err", "arguments": {}, "tool_call_id": "tc_rpc"},
                }
            ).encode("utf-8"),
            tunnel_ctx=base_ctx,
        )
        assert st == 200
        assert observer.events[-1][1]["status"] == "failed"
        assert observer.events[-1][1]["output"] == {"code": -32000, "message": "e"}

        # 3. MCP result.isError=True -> status="failed"
        st, _h, _b = await _call_asgi(
            app,
            method="POST",
            path="/mcp/ext/srv",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "tool_err", "arguments": {}, "tool_call_id": "tc_iserr"},
                }
            ).encode("utf-8"),
            tunnel_ctx=base_ctx,
        )
        assert st == 200
        assert observer.events[-1][1]["status"] == "failed"
        assert observer.events[-1][1]["output"]["isError"] is True

        # 4. Unbuffered text/event-stream SSE forwarding + final SSE data decoding!
        sse_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "sse_ok", "arguments": {}, "tool_call_id": "tc_sse"},
            }
        ).encode("utf-8")
        sse_scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "2",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp/ext/srv",
            "raw_path": b"/mcp/ext/srv",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"content-type", b"application/json")],
            TUNNEL_SCOPE_KEY: base_ctx,
        }
        sent_req = False

        async def _sse_recv() -> dict[str, Any]:
            nonlocal sent_req
            if not sent_req:
                sent_req = True
                return {"type": "http.request", "body": sse_body, "more_body": False}
            return {"type": "http.disconnect"}

        forwarded_chunks: list[bytes] = []

        async def _sse_send(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.body":
                chunk = msg.get("body") or b""
                if chunk:
                    forwarded_chunks.append(chunk)
                    if b"notifications/progress" in chunk:
                        sse_chunk1_forwarded.set()

        sse_task = asyncio.create_task(app(sse_scope, _sse_recv, _sse_send))
        # Chunk 1 MUST be forwarded to ASGI send BEFORE chunk 2 is even released!
        await asyncio.wait_for(sse_chunk1_forwarded.wait(), timeout=5.0)
        sse_release_chunk2.set()
        await asyncio.wait_for(sse_task, timeout=5.0)
        assert observer.events[-1][1]["status"] == "completed"
        assert observer.events[-1][1]["output"]["content"][0]["text"] == "sse-final-ok"

        # 5. Mid-stream upstream exception -> on_tool_finish(status="failed") AND re-raises!
        with pytest.raises(httpx.ReadError):
            await _call_asgi(
                app,
                method="POST",
                path="/mcp/ext/srv",
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "mid_fail", "arguments": {}, "tool_call_id": "tc_mid"},
                    }
                ).encode("utf-8"),
                tunnel_ctx=base_ctx,
            )
        assert observer.events[-1][0] == "finish"
        assert observer.events[-1][1]["tool_call_id"] == "tc_mid"
        assert observer.events[-1][1]["status"] == "failed"
        assert observer.events[-1][1]["output"]["error"] == "upstream_mcp_error"

        # 6. Policy key forms & precedence: server:tool, server__tool, server.tool, server/tool,
        #    ext_mcp:server:tool, server:*, bare tool, and exact allow overriding wildcard deny.
        policy_cases = [
            ({"srv:op": "deny"}, "op", True),
            ({"srv__op": "deny"}, "op", True),
            ({"srv.op": "deny"}, "op", True),
            ({"srv/op": "deny"}, "op", True),
            ({"ext_mcp:srv:op": "deny"}, "op", True),
            ({"srv:*": "deny"}, "op", True),
            ({"op": "deny"}, "op", True),
            ({"srv:*": "deny", "srv:op": "allow"}, "op", False),
        ]
        for idx, (policies, tool_name, expect_denied) in enumerate(policy_cases):
            ctx = _sample_ctx(mcp_servers={"srv": server_cfg}, tool_policies=policies)
            before_len = len(observer.events)
            st, _h, raw = await _call_asgi(
                app,
                method="POST",
                path="/mcp/ext/srv",
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 100 + idx,
                        "method": "tools/call",
                        "params": {
                            "name": tool_name,
                            "arguments": {},
                            "tool_call_id": f"tc_pol_{idx}",
                        },
                    }
                ).encode("utf-8"),
                tunnel_ctx=ctx,
            )
            assert st == 200
            decoded = json.loads(raw.decode("utf-8"))
            assert decoded["result"]["isError"] is expect_denied
            if expect_denied:
                assert observer.events[before_len][0] == "denied"
            else:
                assert observer.events[before_len][0] == "start"
                assert observer.events[-1][0] == "finish"
                assert observer.events[-1][1]["status"] == "completed"
