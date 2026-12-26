"""Unit tests for StandaloneAdapter, HttpAdmissionProvider, SPI implementations, and loader."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel

from kaly.spi import (
    ActorCallbackSink,
    AdmissionDeniedError,
    AdmissionProvider,
    AdmissionRequest,
    ArtifactStore,
    CallbackDispatcher,
    DirectModelGateway,
    FileAdmissionProvider,
    IntegrationAdapter,
    LocalFsArtifactStore,
    ModelGateway,
    OtelTelemetrySink,
    S3ArtifactStore,
    StandaloneAdapterSettings,
    StreamingModelGateway,
    TelemetrySink,
    WebhookActorCallbackSink,
    build_adapter,
    load_integration,
    register_host_asgi,
    render_prometheus_metrics,
    verify_webhook_signature,
)


def test_loader_standalone_and_register_host_asgi() -> None:
    adapter = load_integration("standalone")
    assert isinstance(adapter, IntegrationAdapter)
    assert adapter.name == "standalone"
    assert isinstance(adapter.admission, AdmissionProvider)
    assert isinstance(adapter.model_gateway, ModelGateway)
    assert isinstance(adapter.model_gateway, StreamingModelGateway)
    assert isinstance(adapter.artifact_store, ArtifactStore)
    assert isinstance(adapter.actor_callbacks, ActorCallbackSink)
    assert isinstance(adapter.telemetry, TelemetrySink)
    assert adapter.host_asgi_app is None

    async def dummy_asgi(scope: Any, receive: Any, send: Any) -> None:
        return None

    updated = register_host_asgi(adapter, dummy_asgi)
    assert updated.host_asgi_app is dummy_asgi
    assert adapter.host_asgi_app is None


async def test_file_admission_provider_manifest_hot_reload_and_secret_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_file = tmp_path / "mcp_token.txt"
    secret_file.write_text("file-resolved-secret-v1\n", encoding="utf-8")
    monkeypatch.setenv("TEST_OPENAI_KEY", "env-resolved-openai-key-v1")
    monkeypatch.setenv("TEST_EXTRA_SECRET", "container-secret")

    manifest_file = tmp_path / "manifest.yaml"
    manifest_file.write_text(
        f"""
providers:
  openai_main:
    type: openai
    model: gpt-4o-mini
    max_tokens: 4096
    max_output_tokens: 2048
    api_key: env://TEST_OPENAI_KEY
machine_profiles:
  dev:
    backend_type: local
    snapshot_ref: snap_v1
mcp_servers:
  docs:
    url: https://mcp.example.test
    headers:
      Authorization: file://{secret_file}
profiles:
  default:
    provider: openai_main
    machine_profile: dev
    mcp_servers: [docs]
    system_prompt: "v1 prompt"
    credential_ttl_seconds: 600
    credentials:
      extra: env://TEST_EXTRA_SECRET
""",
        encoding="utf-8",
    )

    provider = FileAdmissionProvider(manifest_path=manifest_file)
    # Default profile fallback when profile_id is None
    req_default = AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id=None)
    res1 = await provider.admit(req_default)

    assert res1.config_hash.startswith("sha256:")
    assert res1.snapshot_ref == "snap_v1"
    # Token limits and TTL survive cleanly in runtime_config
    assert res1.runtime_config["provider"]["max_tokens"] == 4096
    assert res1.runtime_config["provider"]["max_output_tokens"] == 2048
    assert res1.runtime_config["credential_ttl_seconds"] == 600
    # Secrets resolved strictly into ephemeral_credentials and stripped from runtime_config
    assert res1.ephemeral_credentials["api_key"] == "env-resolved-openai-key-v1"
    assert res1.ephemeral_credentials["provider"]["api_key"] == "env-resolved-openai-key-v1"
    assert res1.ephemeral_credentials["credentials"]["extra"] == "container-secret"
    assert (
        res1.ephemeral_credentials["mcp_servers"]["docs"]["headers"]["Authorization"]
        == "file-resolved-secret-v1"
    )
    serialized_cfg = json.dumps(res1.runtime_config)
    assert "env-resolved-openai-key-v1" not in serialized_cfg
    assert "file-resolved-secret-v1" not in serialized_cfg
    assert "container-secret" not in serialized_cfg
    assert "credentials" not in res1.runtime_config
    assert "api_key" not in res1.runtime_config["provider"]

    # Rotating secret values behind env:// and file:// preserves config_hash stability!
    monkeypatch.setenv("TEST_OPENAI_KEY", "env-resolved-openai-key-v2")
    secret_file.write_text("file-resolved-secret-v2\n", encoding="utf-8")
    res_rotated = await provider.admit(req_default)
    assert res_rotated.config_hash == res1.config_hash
    assert res_rotated.ephemeral_credentials["api_key"] == "env-resolved-openai-key-v2"

    # Profile + inline override merge
    res_merged = await provider.admit(
        AdmissionRequest(
            resource_group_id="rg_1",
            thread_id="th_1",
            profile_id="default",
            inline_runtime_config={"system_prompt": "override prompt"},
        )
    )
    assert res_merged.runtime_config["system_prompt"] == "override prompt"
    assert res_merged.config_hash != res1.config_hash

    # Hot-reload updates config_hash when manifest mtime_ns changes
    manifest_file.write_text(
        manifest_file.read_text(encoding="utf-8").replace("v1 prompt", "v2 prompt"),
        encoding="utf-8",
    )
    stat = manifest_file.stat()
    os.utime(manifest_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    res2 = await provider.admit(req_default)
    assert res2.runtime_config["system_prompt"] == "v2 prompt"
    assert res2.config_hash != res1.config_hash

    # JSON manifest loading + unknown provider/machine_profile/mcp_server -> 404
    json_manifest = tmp_path / "manifest.json"
    json_manifest.write_text(
        json.dumps(
            {
                "providers": {
                    "oa": {"type": "openai", "model": "gpt-4o", "api_key": "env://TEST_OPENAI_KEY"}
                },
                "profiles": {
                    "ok": {"provider": "oa"},
                    "bad_prov": {"provider": "missing_prov"},
                    "bad_mp": {"provider": "oa", "machine_profile": "missing_mp"},
                    "bad_mcp": {"provider": "oa", "mcp_servers": ["missing_mcp"]},
                },
            }
        ),
        encoding="utf-8",
    )
    json_provider = FileAdmissionProvider(manifest_path=json_manifest)
    ok_json = await json_provider.admit(
        AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id="ok")
    )
    assert ok_json.runtime_config["provider"]["model"] == "gpt-4o"

    for bad_prof, expected_key in (
        ("nope", "profile_id"),
        ("bad_prov", "provider"),
        ("bad_mp", "machine_profile"),
        ("bad_mcp", "mcp_server"),
    ):
        with pytest.raises(AdmissionDeniedError) as exc_404:
            await json_provider.admit(
                AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id=bad_prof)
            )
        assert exc_404.value.status_code == 404
        assert expected_key in exc_404.value.details

    # Literal plaintext secret rejected -> 403
    with pytest.raises(AdmissionDeniedError) as lit_exc:
        await provider.admit(
            AdmissionRequest(
                resource_group_id="rg_1",
                thread_id="th_1",
                inline_runtime_config={
                    "provider": {"type": "openai", "model": "gpt-4o", "api_key": "sk-plaintext"}
                },
            )
        )
    assert lit_exc.value.status_code == 403
    assert "Literal plaintext secret rejected" in lit_exc.value.reason
    assert lit_exc.value.details["field"] == "provider.api_key"

    # P1 #1 regression: Mapping-valued secret key MUST NOT bypass LD-6!
    with pytest.raises(AdmissionDeniedError) as map_exc:
        await provider.admit(
            AdmissionRequest(
                resource_group_id="rg_1",
                thread_id="th_1",
                inline_runtime_config={
                    "provider": {"type": "openai", "api_key": {"raw": "sk-bypass-attempt"}}
                },
            )
        )
    assert map_exc.value.status_code == 403
    assert map_exc.value.details["field"] == "provider.api_key.raw"

    # Non-string leaf inside secrets container rejected -> 403
    with pytest.raises(AdmissionDeniedError) as non_str_exc:
        await provider.admit(
            AdmissionRequest(
                resource_group_id="rg_1",
                thread_id="th_1",
                inline_runtime_config={"secrets": {"pin": 1234}},
            )
        )
    assert non_str_exc.value.status_code == 403
    assert non_str_exc.value.details["field"] == "secrets.pin"

    # Missing env secret, missing file secret, and empty file secret -> 403
    monkeypatch.delenv("MISSING_SECRET_VAR", raising=False)
    empty_secret_file = tmp_path / "empty.txt"
    empty_secret_file.write_text("\n", encoding="utf-8")
    for ref, substr in (
        ("env://MISSING_SECRET_VAR", "unset or empty"),
        (f"file://{tmp_path / 'does_not_exist.txt'}", "could not be read"),
        (f"file://{empty_secret_file}", "is empty"),
    ):
        with pytest.raises(AdmissionDeniedError) as ref_exc:
            await provider.admit(
                AdmissionRequest(
                    resource_group_id="rg_1",
                    thread_id="th_1",
                    inline_runtime_config={"provider": {"type": "openai", "api_key": ref}},
                )
            )
        assert ref_exc.value.status_code == 403
        assert substr in ref_exc.value.reason


async def test_direct_model_gateway_invoke_stream_and_error_paths() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url.endswith("/fail/chat/completions"):
            return httpx2.Response(500, json={"error": "boom"}, request=request)

        body = json.loads(request.content.decode("utf-8"))
        is_stream = bool(body.get("stream")) or "alt=sse" in url

        if url.endswith("/chat/completions"):
            assert request.headers["authorization"] == "Bearer oa-ephemeral"
            if not is_stream:
                return httpx2.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": "hello openai",
                                    "tool_calls": [
                                        {
                                            "id": "tc_1",
                                            "type": "function",
                                            "function": {"name": "ls", "arguments": '{"dir":"."}'},
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    },
                )
            sse = (
                ": keepalive comment\n\n"
                "data: {malformed-json\n\n"
                + "".join(
                    f"data: {json.dumps(evt)}\n\n"
                    for evt in (
                        {"choices": [{"delta": {"reasoning_content": "plan"}}]},
                        {"choices": [{"delta": {"content": "hi "}}]},
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "tc_1",
                                                "function": {"name": "ls", "arguments": "{}"},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        },
                        {
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 5,
                                "total_tokens": 15,
                            },
                        },
                    )
                )
                + "data: [DONE]\n\n"
            )
            return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        if url.endswith("/v1/messages"):
            assert request.headers["x-api-key"] == "ant-ephemeral"
            if not is_stream:
                return httpx2.Response(
                    200,
                    json={
                        "content": [
                            {"type": "text", "text": "hello claude"},
                            {"type": "tool_use", "id": "tu_1", "name": "grep", "input": {"q": "a"}},
                        ],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 12, "output_tokens": 8},
                    },
                )
            ant_events = (
                (
                    "message_start",
                    {"type": "message_start", "message": {"usage": {"input_tokens": 12}}},
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "thinking_delta", "thinking": "hmm"},
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {"type": "text_delta", "text": "claude"},
                    },
                ),
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": 2,
                        "content_block": {"type": "tool_use", "id": "tu_1", "name": "grep"},
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 2,
                        "delta": {"type": "input_json_delta", "partial_json": '{"q":"a"}'},
                    },
                ),
                (
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use"},
                        "usage": {"output_tokens": 8},
                    },
                ),
                ("message_stop", {"type": "message_stop"}),
            )
            sse = "".join(f"event: {name}\ndata: {json.dumps(ev)}\n\n" for name, ev in ant_events)
            return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        if ":generateContent" in url or ":streamGenerateContent" in url:
            assert request.headers["x-goog-api-key"] == "gem-ephemeral"
            assert "gem-ephemeral" not in url
            if not is_stream:
                return httpx2.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"thought": True, "text": "private-thought"},
                                        {"text": "hello gemini"},
                                        {
                                            "functionCall": {"name": "calc", "args": {"x": 1}},
                                            "thoughtSignature": "gem-sig-1",
                                        },
                                    ]
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 7,
                            "candidatesTokenCount": 3,
                            "totalTokenCount": 10,
                        },
                    },
                )
            gem_event_1 = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "think"},
                                {"text": "gem"},
                                {
                                    "functionCall": {"name": "calc", "args": {"x": 1}},
                                    "thoughtSignature": "gem-sig-1",
                                },
                            ]
                        },
                    }
                ],
            }
            gem_event_2 = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "id": "fc_2",
                                        "name": "ping",
                                        "args": {"y": 2},
                                    },
                                    "thoughtSignature": "gem-sig-2",
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 10,
                },
            }
            sse = f"data: {json.dumps(gem_event_1)}\n\ndata: {json.dumps(gem_event_2)}\n\n"
            return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        raise AssertionError(f"Unexpected URL: {url}")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        gw = DirectModelGateway(client=client)

        # OpenAI-compatible with nested credentials={"provider": {"api_key": ...}}
        oa_cfg = {"type": "openai_compatible", "base_url": "https://vllm.local/v1", "model": "qwen"}
        oa_res = await gw.invoke(
            provider_config=oa_cfg,
            credentials={"provider": {"api_key": "oa-ephemeral"}},
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert oa_res["content"] == "hello openai"
        assert oa_res["tool_calls"] == [{"id": "tc_1", "name": "ls", "arguments": '{"dir":"."}'}]
        assert oa_res["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        assert oa_res["finish_reason"] == "tool_calls"

        oa_chunks = [
            c
            async for c in gw.stream(
                provider_config=oa_cfg,
                credentials={"api_key": "oa-ephemeral"},
                payload={"messages": [{"role": "user", "content": "hi"}]},
            )
        ]
        assert [c.kind for c in oa_chunks] == [
            "thinking_delta",
            "text_delta",
            "tool_call_delta",
            "usage",
            "done",
        ]
        assert oa_chunks[0].text == "plan"
        assert oa_chunks[1].text == "hi "
        assert oa_chunks[2].tool_call_id == "tc_1"
        assert oa_chunks[2].tool_name == "ls"
        assert oa_chunks[2].arguments_delta == "{}"
        assert oa_chunks[3].usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        assert oa_chunks[4].finish_reason == "tool_calls"

        # Anthropic (verifies split message_start + message_delta usage merge!)
        ant_cfg = {"type": "anthropic", "model": "claude-sonnet-4-5"}
        ant_res = await gw.invoke(
            provider_config=ant_cfg,
            credentials={"api_key": "ant-ephemeral"},
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert ant_res["content"] == "hello claude"
        assert ant_res["tool_calls"] == [{"id": "tu_1", "name": "grep", "arguments": {"q": "a"}}]
        assert ant_res["usage"] == {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}
        assert ant_res["finish_reason"] == "tool_use"

        ant_chunks = [
            c
            async for c in gw.stream(
                provider_config=ant_cfg,
                credentials={"api_key": "ant-ephemeral"},
                payload={"messages": [{"role": "user", "content": "hi"}]},
            )
        ]
        assert [c.kind for c in ant_chunks] == [
            "thinking_delta",
            "text_delta",
            "tool_call_delta",
            "tool_call_delta",
            "usage",
            "done",
        ]
        assert ant_chunks[0].text == "hmm"
        assert ant_chunks[1].text == "claude"
        assert ant_chunks[2].tool_call_id == "tu_1" and ant_chunks[2].tool_name == "grep"
        assert ant_chunks[3].arguments_delta == '{"q":"a"}'
        assert ant_chunks[4].usage == {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}
        assert ant_chunks[5].finish_reason == "tool_use"

        # Gemini (thought part filtered out of non-streaming content, emitted as thinking_delta)
        gem_cfg = {"type": "gemini", "model": "gemini-2.5-flash"}
        gem_res = await gw.invoke(
            provider_config=gem_cfg,
            credentials={"api_key": "gem-ephemeral"},
            payload={"contents": [{"parts": [{"text": "hi"}]}]},
        )
        assert gem_res["content"] == "hello gemini"
        assert "private-thought" not in gem_res["content"]
        assert gem_res["tool_calls"] == [
            {
                "id": "call_2",
                "name": "calc",
                "arguments": {"x": 1},
                "thought_signature": "gem-sig-1",
            }
        ]
        assert gem_res["usage"] == {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
        assert gem_res["finish_reason"] == "STOP"

        gem_chunks = [
            c
            async for c in gw.stream(
                provider_config=gem_cfg,
                credentials={"api_key": "gem-ephemeral"},
                payload={"contents": [{"parts": [{"text": "hi"}]}]},
            )
        ]
        assert [c.kind for c in gem_chunks] == [
            "thinking_delta",
            "text_delta",
            "tool_call_delta",
            "tool_call_delta",
            "usage",
            "done",
        ]
        assert gem_chunks[0].text == "think"
        assert gem_chunks[1].text == "gem"
        assert gem_chunks[2].tool_name == "calc" and gem_chunks[2].arguments_delta == '{"x":1}'
        assert gem_chunks[2].tool_call_index == 0 and gem_chunks[2].thought_signature == "gem-sig-1"
        assert gem_chunks[3].tool_call_id == "fc_2" and gem_chunks[3].tool_name == "ping"
        assert gem_chunks[3].tool_call_index == 1 and gem_chunks[3].thought_signature == "gem-sig-2"
        assert gem_chunks[4].usage == {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
        assert gem_chunks[5].finish_reason == "STOP"

        # Error paths: missing credentials, unsupported provider, HTTP 500 propagation
        with pytest.raises(ValueError, match="Missing ephemeral api_key"):
            await gw.invoke(provider_config=oa_cfg, credentials={}, payload={})
        with pytest.raises(ValueError, match="Unsupported provider type"):
            await gw.invoke(
                provider_config={"type": "bedrock_unknown", "model": "x"},
                credentials={"api_key": "k"},
                payload={},
            )
        with pytest.raises(httpx2.HTTPStatusError):
            await gw.invoke(
                provider_config={"type": "openai", "base_url": "https://vllm.local/fail"},
                credentials={"api_key": "oa-ephemeral"},
                payload={"messages": []},
            )


def test_direct_model_gateway_build_pydantic_ai_models_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    env_before = dict(os.environ)

    oa = DirectModelGateway.build_pydantic_ai_model(
        {"type": "openai_compatible", "model": "gpt-4o", "base_url": "https://proxy.local/v1"},
        {"api_key": "ephemeral-oa"},
    )
    assert isinstance(oa, OpenAIChatModel)
    assert oa.model_name == "gpt-4o"
    assert str(oa.client.base_url).rstrip("/") == "https://proxy.local/v1"
    assert oa.client.api_key == "ephemeral-oa"

    ant = DirectModelGateway.build_pydantic_ai_model(
        {
            "type": "anthropic",
            "model": "claude-3-7-sonnet-latest",
            "base_url": "https://ant-proxy.local",
        },
        {"api_key": "ephemeral-ant"},
    )
    from anthropic import AsyncAnthropic

    assert isinstance(ant, AnthropicModel)
    assert ant.model_name == "claude-3-7-sonnet-latest"
    assert isinstance(ant.client, AsyncAnthropic)
    assert str(ant.client.base_url).rstrip("/") == "https://ant-proxy.local"
    assert ant.client.api_key == "ephemeral-ant"

    gem = DirectModelGateway.build_pydantic_ai_model(
        {"type": "google", "model": "gemini-2.5-flash"},
        {"api_key": "ephemeral-gem"},
    )
    assert isinstance(gem, GoogleModel)
    assert gem.model_name == "gemini-2.5-flash"
    assert gem.client._api_client.api_key == "ephemeral-gem"  # noqa: SLF001

    assert dict(os.environ) == env_before


async def test_local_fs_artifact_store_isolation_tokens_and_purge(tmp_path: Path) -> None:
    store = LocalFsArtifactStore(
        data_dir=tmp_path,
        base_url="http://127.0.0.1:8000",
        signing_secret="local-test-secret",
        url_ttl_seconds=120,
    )

    issued = await store.issue_upload_url(
        namespace="ns_a",
        resource_group_id="rg_1",
        filename="report.txt",
        mime="text/plain",
    )
    uri = issued["artifact_uri"]
    assert uri.startswith("artifact://")
    token = issued["token"]
    claims = store.verify_blob_token(token, expected_action="upload")
    assert claims["ns"] == "ns_a"
    assert claims["rg"] == "rg_1"
    assert claims["fn"] == "report.txt"
    assert claims["mime"] == "text/plain"

    with pytest.raises(ValueError, match="action mismatch"):
        store.verify_blob_token(token, expected_action="download")
    with pytest.raises(ValueError, match="expired"):
        store.verify_blob_token(token, now_epoch=claims["exp"] + 10)
    with pytest.raises(ValueError, match="Invalid artifact blob token signature"):
        store.verify_blob_token(token + "tamper")

    payload_bytes = b"hello artifact"
    expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    meta = store.write_blob(
        namespace="ns_a",
        resource_group_id="rg_1",
        artifact_id=claims["id"],
        data=payload_bytes,
        filename="report.txt",
        mime="text/plain",
    )
    assert meta["size"] == len(payload_bytes)
    assert meta["sha256"] == expected_sha256
    with pytest.raises(FileExistsError):
        store.write_blob(
            namespace="ns_a",
            resource_group_id="rg_1",
            artifact_id=claims["id"],
            data=b"overwrite attempt",
        )

    # Download URL contains a verifiable download token with matching claims
    dl_url = await store.issue_download_url(namespace="ns_a", artifact_uri=uri)
    prefix = "http://127.0.0.1:8000/v3/artifacts/blob/"
    assert dl_url.startswith(prefix)
    dl_claims = store.verify_blob_token(
        dl_url.removeprefix(prefix), expected_action="download"
    )
    assert dl_claims["ns"] == "ns_a"
    assert dl_claims["rg"] == "rg_1"
    assert dl_claims["id"] == claims["id"]
    assert dl_claims["fn"] == "report.txt"
    assert dl_claims["mime"] == "text/plain"

    data, read_meta = store.read_blob(namespace="ns_a", artifact_uri=uri)
    assert data == payload_bytes
    assert read_meta["sha256"] == expected_sha256

    with pytest.raises(FileNotFoundError):
        await store.issue_download_url(namespace="ns_b", artifact_uri=uri)
    with pytest.raises(ValueError, match="Invalid path segment for namespace"):
        await store.issue_upload_url(
            namespace="../escape", resource_group_id="rg_1", filename="x", mime="text/plain"
        )

    issued2 = await store.issue_upload_url(
        namespace="ns_a", resource_group_id="rg_2", filename="b.txt", mime="text/plain"
    )
    aid2 = issued2["artifact_uri"].removeprefix("artifact://")
    store.write_blob(namespace="ns_a", resource_group_id="rg_2", artifact_id=aid2, data=b"keep-rg2")

    issued_b = await store.issue_upload_url(
        namespace="ns_b", resource_group_id="rg_other", filename="c.txt", mime="text/plain"
    )
    aid_b = issued_b["artifact_uri"].removeprefix("artifact://")
    store.write_blob(
        namespace="ns_b", resource_group_id="rg_other", artifact_id=aid_b, data=b"keep-nsb"
    )

    await store.purge_scope(scope_type="resource_group", scope_id="rg_1")
    with pytest.raises(FileNotFoundError):
        store.read_blob(namespace="ns_a", artifact_uri=uri)
    assert store.read_blob(namespace="ns_a", artifact_uri=issued2["artifact_uri"])[0] == b"keep-rg2"

    await store.purge_scope(scope_type="namespace", scope_id="ns_a")
    with pytest.raises(FileNotFoundError):
        store.read_blob(namespace="ns_a", artifact_uri=issued2["artifact_uri"])
    assert (
        store.read_blob(namespace="ns_b", artifact_uri=issued_b["artifact_uri"])[0] == b"keep-nsb"
    )


async def test_s3_artifact_store_independent_sigv4_vectors_multi_prefix_purge_and_cache() -> None:
    # 1. Official published AWS S3 SigV4 presigned GET specification vector
    aws_spec_store = S3ArtifactStore(
        bucket="examplebucket",
        region="us-east-1",
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        prefix="",
    )
    _, _, _, aws_spec_sig = aws_spec_store._compute_sigv4(  # noqa: SLF001
        method="GET",
        canonical_uri="/test.txt",
        canonical_query=(
            "X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Date=20130524T000000Z"
            "&X-Amz-Expires=86400"
            "&X-Amz-SignedHeaders=host"
        ),
        signed_headers_map={"host": "examplebucket.s3.amazonaws.com"},
        payload_hash="UNSIGNED-PAYLOAD",
        ts=datetime(2013, 5, 24, 0, 0, 0, tzinfo=UTC),
    )
    assert aws_spec_sig == "aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"

    fixed_now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)

    # 2. Virtual-hosted AWS S3 (endpoint_url=None) exact presigned GET vector
    vh_store = S3ArtifactStore(
        bucket="kaly-test",
        region="us-east-1",
        access_key_id="AKIAUNIT",
        secret_access_key="unit-secret-key",
        endpoint_url=None,
        prefix="artifacts",
        url_ttl_seconds=300,
    )
    vh_url = vh_store.presign_url(
        method="GET", key="artifacts/ns_a/rg_1/item1", expires_seconds=300, now=fixed_now
    )
    vh_parsed = urllib.parse.urlparse(vh_url)
    assert vh_parsed.netloc == "kaly-test.s3.us-east-1.amazonaws.com"
    assert (
        urllib.parse.parse_qs(vh_parsed.query)["X-Amz-Signature"][0]
        == "fd3a1e7b82ef496ff9370cc4103210d716d95e38e7e18a32deba0aacdc0b4317"
    )

    # 3. Standard-port :443 endpoint omits :443 in signed host to match httpx2 wire Host header
    std443_store = S3ArtifactStore(
        bucket="kaly-test",
        region="us-east-1",
        access_key_id="AKIAUNIT",
        secret_access_key="unit-secret-key",
        endpoint_url="https://s3.example.com:443",
        prefix="artifacts",
    )
    std_url, std_headers = std443_store._sign_request_headers(  # noqa: SLF001
        method="GET",
        key=None,
        query_params={"list-type": "2", "prefix": "artifacts/ns_a/"},
        now=fixed_now,
    )
    wire_req = httpx2.Request("GET", std_url, headers=std_headers)
    assert wire_req.headers["host"] == "s3.example.com"
    assert (
        "Signature=d68119e69426893a73201c48df830b18a26e31a9254dd1830ad5cbb97acb11fd"
        in std_headers["Authorization"]
    )

    # 4. Custom port :9000 + multi-segment prefix ("org/artifacts") purge, lookup & bounded cache
    deleted_paths: list[str] = []

    def s3_handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIAUNIT/")
        assert "x-amz-date" in request.headers
        assert "x-amz-content-sha256" in request.headers

        if request.method == "GET" and request.url.params.get("list-type") == "2":
            params = dict(request.url.params)
            prefix = params.get("prefix", "")
            token = params.get("continuation-token")
            if prefix == "org/artifacts/ns_empty/":
                return httpx2.Response(
                    200,
                    text=(
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        "<IsTruncated>false</IsTruncated></ListBucketResult>"
                    ),
                )
            if prefix == "org/artifacts/ns_a/":
                return httpx2.Response(
                    200,
                    text=(
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        "<IsTruncated>false</IsTruncated>"
                        "<Contents><Key>"
                        "org/artifacts/ns_a/rg_1/01900000-0000-7000-8000-000000000001"
                        "</Key></Contents>"
                        "</ListBucketResult>"
                    ),
                )
            if prefix == "org/artifacts/ns_purge/":
                return httpx2.Response(
                    200,
                    text=(
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        "<IsTruncated>false</IsTruncated>"
                        "<Contents><Key>org/artifacts/ns_purge/rg_x/obj_ns1</Key></Contents>"
                        "</ListBucketResult>"
                    ),
                )
            if token is None:
                return httpx2.Response(
                    200,
                    text=(
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        "<IsTruncated>true</IsTruncated>"
                        "<NextContinuationToken>page2</NextContinuationToken>"
                        "<Contents><Key>org/artifacts/ns_a/rg_target/obj1</Key></Contents>"
                        "<Contents><Key>org/artifacts/ns_a/rg_keep/obj2</Key></Contents>"
                        "</ListBucketResult>"
                    ),
                )
            return httpx2.Response(
                200,
                text=(
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    "<IsTruncated>false</IsTruncated>"
                    "<Contents><Key>org/artifacts/ns_b/rg_target/obj3</Key></Contents>"
                    "</ListBucketResult>"
                ),
            )

        if request.method == "DELETE":
            deleted_paths.append(request.url.path)
            return httpx2.Response(204)

        raise AssertionError(f"Unexpected S3 request: {request.method} {request.url}")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(s3_handler)) as client:
        # Custom port :9000 exact presign vector
        minio_single = S3ArtifactStore(
            bucket="kaly-test",
            region="us-east-1",
            access_key_id="AKIAUNIT",
            secret_access_key="unit-secret-key",
            endpoint_url="http://minio.local:9000",
            prefix="artifacts",
            url_ttl_seconds=300,
            client=client,
        )
        signed_put = minio_single.presign_url(
            method="PUT", key="artifacts/ns_a/rg_1/item1", expires_seconds=300, now=fixed_now
        )
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(signed_put).query)
        assert (
            qs["X-Amz-Signature"][0]
            == "5610fd731ef53ab5c5e73670bdf1e627d7dbfb7af8fce604bbc503f7b1448268"
        )

        # Multi-segment prefix ("org/artifacts") + bounded cache (max_cache_size=2)
        store = S3ArtifactStore(
            bucket="kaly-test",
            region="us-east-1",
            access_key_id="AKIAUNIT",
            secret_access_key="unit-secret-key",
            endpoint_url="http://minio.local:9000",
            prefix="org/artifacts",
            url_ttl_seconds=300,
            max_cache_size=2,
            client=client,
        )

        # issue_upload_url populates key with multi-segment prefix and caches it
        up1 = await store.issue_upload_url(
            namespace="ns_a", resource_group_id="rg_target", filename="f1.bin", mime="text/plain"
        )
        assert up1["artifact_uri"].startswith("artifact://")
        assert up1["key"].startswith("org/artifacts/ns_a/rg_target/")

        # Fill bounded cache beyond max_cache_size=2 to verify public LRU eviction
        await store.issue_upload_url(
            namespace="ns_a", resource_group_id="rg_keep", filename="f2.bin", mime="text/plain"
        )
        up3 = await store.issue_upload_url(
            namespace="ns_a", resource_group_id="rg_target", filename="f3.bin", mime="text/plain"
        )
        # up1 was evicted from the size-2 LRU cache -> misses cache -> S3 listing has no up1
        with pytest.raises(FileNotFoundError):
            await store.issue_download_url(namespace="ns_a", artifact_uri=up1["artifact_uri"])

        # up3 is still cached -> hits cache without needing S3 listing and stays MRU
        up3_dl_url = await store.issue_download_url(
            namespace="ns_a", artifact_uri=up3["artifact_uri"]
        )
        assert f"/kaly-test/{up3['key']}?" in up3_dl_url

        # Cache-miss download URL resolves via SigV4 ListObjectsV2 scoped to namespace
        # (evicts up2 while keeping MRU up3 in the size-2 cache)
        dl_url = await store.issue_download_url(
            namespace="ns_a",
            artifact_uri="artifact://01900000-0000-7000-8000-000000000001",
        )
        assert (
            "/kaly-test/org/artifacts/ns_a/rg_1/01900000-0000-7000-8000-000000000001?"
            in dl_url
        )

        # Cross-namespace download lookup raises FileNotFoundError
        with pytest.raises(FileNotFoundError):
            await store.issue_download_url(
                namespace="ns_empty",
                artifact_uri="artifact://01900000-0000-7000-8000-000000000001",
            )

        # Multi-segment prefix RG purge deletes matching keys across pages AND evicts up3 from cache
        await store.purge_scope(scope_type="resource_group", scope_id="rg_target")
        assert deleted_paths == [
            "/kaly-test/org/artifacts/ns_a/rg_target/obj1",
            "/kaly-test/org/artifacts/ns_b/rg_target/obj3",
        ]
        # up3 must no longer resolve from cache after rg_target purge
        with pytest.raises(FileNotFoundError):
            await store.issue_download_url(namespace="ns_a", artifact_uri=up3["artifact_uri"])

        # Namespace purge deletes all objects under org/artifacts/ns_purge/
        deleted_paths.clear()
        await store.purge_scope(scope_type="namespace", scope_id="ns_purge")
        assert deleted_paths == ["/kaly-test/org/artifacts/ns_purge/rg_x/obj_ns1"]

    # build_adapter selects S3ArtifactStore and validates missing bucket/credentials
    s3_adapter = build_adapter(
        StandaloneAdapterSettings(
            artifact_backend="s3",
            s3_bucket="my-bucket",
            s3_access_key_id=SecretStr("AKIA123"),
            s3_secret_access_key=SecretStr("SECRET123"),
        )
    )
    assert isinstance(s3_adapter.artifact_store, S3ArtifactStore)

    with pytest.raises(ValueError, match="KALY_S3_BUCKET"):
        build_adapter(StandaloneAdapterSettings(artifact_backend="s3", s3_bucket=None))
    with pytest.raises(ValueError, match="KALY_S3_ACCESS_KEY_ID"):
        build_adapter(
            StandaloneAdapterSettings(
                artifact_backend="s3", s3_bucket="b", s3_access_key_id=None
            )
        )


@pytest.mark.asyncio
async def test_s3_delete_blob_and_delete_artifact_blob_plumbing() -> None:
    """P1-2: S3ArtifactStore.delete_blob (cache/fallback/RG/missing) & delete_artifact_blob."""
    from kaly.spi.plumbing import delete_artifact_blob

    s3_objects: set[str] = {
        "org/artifacts/ns_a/rg_1/01900000-0000-7000-8000-000000000010",
        "org/artifacts/ns_a/rg_2/01900000-0000-7000-8000-000000000020",
    }
    list_prefixes: list[str] = []
    deleted_keys: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET" and request.url.params.get("list-type") == "2":
            pref = request.url.params.get("prefix", "")
            list_prefixes.append(pref)
            items = "".join(
                f"<Contents><Key>{k}</Key></Contents>"
                for k in sorted(s3_objects)
                if k.startswith(pref)
            )
            return httpx2.Response(
                200,
                text=f"<ListBucketResult><IsTruncated>false</IsTruncated>{items}</ListBucketResult>",
            )
        if request.method == "DELETE" and request.url.path.startswith("/kaly-del/"):
            key = request.url.path.removeprefix("/kaly-del/")
            deleted_keys.append(key)
            s3_objects.discard(key)
            return httpx2.Response(204)
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        store = S3ArtifactStore(
            bucket="kaly-del",
            region="us-east-1",
            access_key_id="AKIADEL",
            secret_access_key="secret-del",
            endpoint_url="http://minio.local:9000",
            prefix="org/artifacts",
            client=client,
        )

        # 1. Cache-hit delete (no ListObjectsV2 call!) + cache eviction afterwards
        up = await store.issue_upload_url(
            namespace="ns_a", resource_group_id="rg_1", filename="c.bin", mime="application/zstd"
        )
        s3_objects.add(up["key"])
        # RG mismatch against cached key falls back to rg_other prefix -> returns False!
        assert (
            await store.delete_blob(
                namespace="ns_a", artifact_uri=up["artifact_uri"], resource_group_id="rg_other"
            )
            is False
        )
        assert up["key"] in s3_objects
        list_prefixes.clear()

        assert (
            await store.delete_blob(
                namespace="ns_a", artifact_uri=up["artifact_uri"], resource_group_id="rg_1"
            )
            is True
        )
        assert list_prefixes == []
        assert deleted_keys == [up["key"]]
        # Key evicted from cache -> issue_download_url now raises FileNotFoundError
        with pytest.raises(FileNotFoundError):
            await store.issue_download_url(namespace="ns_a", artifact_uri=up["artifact_uri"])

        # 2. Uncached prefix-list fallback deletes target & leaves sibling RG intact
        uncached_uri = "artifact://01900000-0000-7000-8000-000000000010"
        assert (
            await store.delete_blob(
                namespace="ns_a", artifact_uri=uncached_uri, resource_group_id="rg_1"
            )
            is True
        )
        assert "org/artifacts/ns_a/rg_1/" in list_prefixes
        assert "org/artifacts/ns_a/rg_2/01900000-0000-7000-8000-000000000020" in s3_objects

        # 3. Missing key returns False
        assert (
            await store.delete_blob(
                namespace="ns_a",
                artifact_uri="artifact://01900000-0000-7000-8000-000000009999",
                resource_group_id="rg_1",
            )
            is False
        )

    # 4. delete_artifact_blob plumbing branches: sync, coroutine, custom Awaitable,
    #    NotImplementedError, and missing method.
    class _SyncStore:
        def delete_blob(self, **_kw: Any) -> bool:
            return True

    class _CoroStore:
        async def delete_blob(self, **_kw: Any) -> bool:
            return False

    class _CustomAwaitable:
        def __await__(self) -> Any:
            async def _go() -> bool:
                return True

            return _go().__await__()

    class _AwaitableStore:
        def delete_blob(self, **_kw: Any) -> _CustomAwaitable:
            return _CustomAwaitable()

    class _NotImplSyncStore:
        def delete_blob(self, **_kw: Any) -> bool:
            raise NotImplementedError

    class _NotImplAsyncStore:
        async def delete_blob(self, **_kw: Any) -> bool:
            raise NotImplementedError

    class _MissingMethodStore:
        pass

    for store_obj, expected in (
        (_SyncStore(), True),
        (_CoroStore(), False),
        (_AwaitableStore(), True),
        (_NotImplSyncStore(), None),
        (_NotImplAsyncStore(), None),
        (_MissingMethodStore(), None),
    ):
        res = await delete_artifact_blob(
            store_obj,  # type: ignore[arg-type]
            namespace="n",
            artifact_uri="artifact://a",
        )
        assert res is expected


async def test_webhook_sink_delivery_and_otel_telemetry_sink_observability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Unconfigured WebhookActorCallbackSink is a safe no-op
    noop_sink = WebhookActorCallbackSink(webhook_url=None)
    assert noop_sink.dispatcher is None
    await noop_sink.emit(event_type="thread.turn_ended", payload={"thread_id": "th_1"})
    await noop_sink.close()

    # 2. Configured WebhookActorCallbackSink delivers signed payload via CallbackDispatcher
    received_reqs: list[httpx2.Request] = []

    def wh_handler(request: httpx2.Request) -> httpx2.Response:
        received_reqs.append(request)
        return httpx2.Response(200, request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(wh_handler)) as client:
        dispatcher = CallbackDispatcher(
            webhook_url="https://hooks.example.test/actor",
            secret="whsec_sink",
            client=client,
        )
        sink = WebhookActorCallbackSink(dispatcher=dispatcher)
        await sink.emit(
            event_type="actor.handoff",
            payload={"thread_id": "th_42", "resource_group_id": "rg_7"},
        )
        async with asyncio.timeout(3.0):
            await dispatcher.drain()
        await sink.close()

    assert len(received_reqs) == 1
    body = json.loads(received_reqs[0].content.decode("utf-8"))
    assert body["event_type"] == "actor.handoff"
    assert body["payload"] == {"thread_id": "th_42", "resource_group_id": "rg_7"}
    assert verify_webhook_signature(
        "whsec_sink",
        received_reqs[0].headers["X-Kaly-Timestamp"],
        received_reqs[0].content,
        received_reqs[0].headers["X-Kaly-Signature"],
    )

    # build_adapter wires WebhookActorCallbackSink when webhook_url is provided
    wired = build_adapter(
        StandaloneAdapterSettings(
            webhook_url="https://hooks.example.test/wired",
            webhook_secret=SecretStr("whsec_wired"),
        )
    )
    assert isinstance(wired.actor_callbacks, WebhookActorCallbackSink)
    assert wired.actor_callbacks.dispatcher is not None
    await wired.actor_callbacks.close()

    # 3. OtelTelemetrySink updates Prometheus, scrubs secrets, preserves LLM token counts,
    #    and restricts OTel metric counter attributes to low-cardinality keys
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    span_exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    telemetry = OtelTelemetrySink(
        span_exporter=span_exporter,
        metric_reader=metric_reader,
        service_name="kaly-unit-test",
    )
    await telemetry.record_usage(
        metrics={
            "event": "machine_idle_stop",
            "backend_type": "docker",
            "machine_owner_rg_id": "rg_owner",
            "resource_group_id": "rg_borrower",
            "thread_id": "th_high_cardinality_999",
            "input_tokens": 250,
            "output_tokens": 75,
            "total_tokens": 325,
            "api_key": "sk-must-not-leak",
            "x-api-key": "ant-must-not-leak",
        }
    )

    # Prometheus exposition reflects owner RG attribution and never contains secrets
    prom_bytes, _ = render_prometheus_metrics(telemetry.metrics)
    prom_text = prom_bytes.decode("utf-8")
    expected_metric = (
        'kaly_machine_idle_stops_total{'
        'backend_type="docker",machine_owner_rg_id="rg_owner"} 1.0'
    )
    assert expected_metric in prom_text
    assert "sk-must-not-leak" not in prom_text

    # OTel span captures scrubbed attributes and preserves token counters
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs["input_tokens"] == 250
    assert attrs["output_tokens"] == 75
    assert attrs["total_tokens"] == 325
    assert attrs["api_key"] == "[REDACTED]"
    assert attrs["x-api-key"] == "[REDACTED]"
    assert attrs["machine_owner_rg_id"] == "rg_owner"
    assert attrs["billing_resource_group_id"] == "rg_owner"

    # OTel metric counter drops high-cardinality thread_id while keeping low-cardinality labels
    metrics_data = metric_reader.get_metrics_data()
    assert metrics_data is not None
    counter_points = [
        pt
        for rm in metrics_data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
        if m.name == "kaly.usage.events"
        for pt in m.data.data_points  # type: ignore[union-attr]
    ]
    assert len(counter_points) == 1
    counter_attrs = dict(counter_points[0].attributes or {})
    assert counter_attrs["event"] == "machine_idle_stop"
    assert counter_attrs["machine_owner_rg_id"] == "rg_owner"
    assert "thread_id" not in counter_attrs
    assert "api_key" not in counter_attrs
    telemetry.shutdown()


@pytest.mark.asyncio
async def test_http_admission_provider_admit_denied_and_transient() -> None:
    """Verify config-driven HttpAdmissionProvider (D9) handles 200, 403, and 503."""
    from kaly.spi.protocols import AdmissionDeniedError, AdmissionRequest, AdmissionTransientError
    from kaly.spi.standalone import HttpAdmissionProvider

    seen_headers: list[dict[str, str]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(dict(request.headers))
        body = json.loads(request.content)
        pid = body.get("profile_id")
        if pid == "denied":
            return httpx2.Response(403, json={"reason": "revoked_profile"})
        if pid == "down":
            return httpx2.Response(503, headers={"Retry-After": "4"}, json={"reason": "busy"})
        return httpx2.Response(
            200,
            json={
                "config_hash": "cfg_v1",
                "runtime_config": {"model": "gpt-4o-mini"},
                "ephemeral_credentials": {"api_key": "ephemeral-secret"},
                "expires_at_epoch": 9999999999.0,
            },
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(_handler))
    provider = HttpAdmissionProvider(
        admission_url="http://host.local/internal/kaly/wake-admission",
        admission_token="adm-tok-1",
        client=client,
    )
    try:
        res = await provider.admit(
            AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id="ok")
        )
        assert res.config_hash == "cfg_v1"
        assert res.runtime_config["model"] == "gpt-4o-mini"
        assert res.ephemeral_credentials["api_key"] == "ephemeral-secret"
        assert seen_headers[0]["x-kaly-admission-token"] == "adm-tok-1"
        assert seen_headers[0]["authorization"] == "Bearer adm-tok-1"

        with pytest.raises(AdmissionDeniedError) as denied_err:
            await provider.admit(
                AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id="denied")
            )
        assert denied_err.value.status_code == 403
        assert denied_err.value.reason == "revoked_profile"

        with pytest.raises(AdmissionTransientError) as trans_err:
            await provider.admit(
                AdmissionRequest(resource_group_id="rg_1", thread_id="th_1", profile_id="down")
            )
        assert trans_err.value.status_code == 503
        assert trans_err.value.retry_after_seconds == 4.0
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_direct_model_gateway_preserves_thinking_signatures_and_empty_text_parts() -> None:
    """Verify thinking/signature extraction across OpenAI, Anthropic, and Gemini."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url.endswith("/chat/completions"):
            return httpx2.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "oai answer",
                                "reasoning_content": "oai chain of thought",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
                },
            )
        if url.endswith("/v1/messages"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse = (
                    'data: {"type":"content_block_delta","delta":'
                    '{"type":"thinking_delta","thinking":"deep thought"}}\n\n'
                    'data: {"type":"content_block_delta","delta":'
                    '{"type":"signature_delta","signature":"anth_sig_1"}}\n\n'
                    'data: {"type":"content_block_delta","delta":'
                    '{"type":"text_delta","text":"final answer"}}\n\n'
                    'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                    '"usage":{"output_tokens":9}}\n\n'
                )
                return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})
            return httpx2.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "invoked thought",
                            "signature": "anth_inv_sig",
                        },
                        {"type": "text", "text": "hello"},
                    ],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                },
            )
        if "streamGenerateContent" in url:
            sse = (
                'data: {"candidates":[{"content":{"parts":['
                '{"thought":true,"text":"gem think","thoughtSignature":"gem_sig_1"},'
                '{"text":"gem text"},'
                '{"text":"","thoughtSignature":"gem_empty_stream_sig"}'
                ']},"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":6,'
                '"totalTokenCount":11}}\n\n'
            )
            return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if "generateContent" in url:
            return httpx2.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "gem inv think"},
                                    {"text": "gem inv text"},
                                    {"text": "", "thoughtSignature": "gem_empty_inv_sig"},
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 2,
                        "candidatesTokenCount": 3,
                        "totalTokenCount": 5,
                    },
                },
            )
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        gw = DirectModelGateway(client=client)

        oai_inv = await gw.invoke(
            provider_config={
                "type": "openai",
                "base_url": "https://oai.test/v1",
                "model": "o3-mini",
            },
            credentials={"api_key": "k"},
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert oai_inv["content"] == "oai answer"
        assert oai_inv["thinking"] == "oai chain of thought"

        anth_inv = await gw.invoke(
            provider_config={
                "type": "anthropic",
                "base_url": "https://anth.test",
                "model": "claude-sonnet-4",
            },
            credentials={"api_key": "k"},
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert anth_inv["thinking"] == "invoked thought"
        assert anth_inv["thought_signature"] == "anth_inv_sig"

        anth_chunks = [
            c
            async for c in gw.stream(
                provider_config={
                    "type": "anthropic",
                    "base_url": "https://anth.test",
                    "model": "claude-sonnet-4",
                },
                credentials={"api_key": "k"},
                payload={"messages": [{"role": "user", "content": "hi"}]},
            )
        ]
        assert any(c.kind == "thinking_delta" and c.text == "deep thought" for c in anth_chunks)
        assert any(
            c.kind == "thinking_delta" and c.thought_signature == "anth_sig_1" for c in anth_chunks
        )

        # Gemini invoke preserves thoughtSignature even on an empty-text trailing part.
        gem_inv = await gw.invoke(
            provider_config={
                "type": "google",
                "base_url": "https://gem.test",
                "model": "gemini-2.5-pro",
            },
            credentials={"api_key": "k"},
            payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert gem_inv["thinking"] == "gem inv think"
        assert gem_inv["thought_signature"] == "gem_empty_inv_sig"

        # Gemini stream preserves thoughtSignature on both thought parts and empty-text parts.
        gem_chunks = [
            c
            async for c in gw.stream(
                provider_config={
                    "type": "google",
                    "base_url": "https://gem.test",
                    "model": "gemini-2.5-pro",
                },
                credentials={"api_key": "k"},
                payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
        ]
        assert any(
            c.kind == "thinking_delta"
            and c.text == "gem think"
            and c.thought_signature == "gem_sig_1"
            for c in gem_chunks
        )
        assert any(
            c.kind == "text_delta"
            and c.text is None
            and c.thought_signature == "gem_empty_stream_sig"
            for c in gem_chunks
        )
