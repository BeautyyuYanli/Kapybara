"""Tests for KapyModelGateway normalization, streaming, extra_headers concurrency, and lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx
import pytest
from anthropic import AsyncAnthropic
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel

from kapy_integration import KapyModelGateway

from .conftest import spy_owned_async_clients


async def test_invoke_normalizes_kapy_provider_shape_and_protects_auth_headers() -> None:
    """invoke() maps kind/provider_kind/base_url and merges extra_headers without clobbering."""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "hello from openai"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                },
            )
        if request.url.path.endswith("/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "hello from anthropic"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                },
            )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "hello from gemini"}]},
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

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway = KapyModelGateway(client=client)

        # 1) Kapy runtime_config["provider"] uses `kind`, base_url comes from credentials,
        #    and extra_headers tries to clobber Authorization & Content-Type (must be ignored).
        provider_cfg = {"id": "p1", "name": "oai", "kind": "openai_compatible", "model": "gpt-5"}
        original_snapshot = dict(provider_cfg)
        res_oai = await gateway.invoke(
            provider_config=provider_cfg,
            credentials={
                "provider_kind": "openai_compatible",
                "api_key": "sk-real-openai-key",
                "base_url": "https://proxy.kapy.local/v1",
                "extra_headers": {
                    "X-Org-Id": "org_alpha",
                    "authorization": "Bearer sk-evil-override",
                    "Content-Type": "text/plain",
                },
            },
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert provider_cfg == original_snapshot  # input dict must not be mutated

        # 2) Anthropic with nested runtime_config shape (`provider: {"kind": "anthropic", ...}`)
        res_anth = await gateway.invoke(
            provider_config={
                "model": "claude-sonnet-4",
                "provider": {"kind": "anthropic", "base_url": "https://anth.kapy.local"},
            },
            credentials={
                "api_key": "sk-real-anth-key",
                "extra_headers": {
                    "X-Custom-Anth": "yes",
                    "X-Api-Key": "sk-evil-anth",
                },
            },
            payload={"messages": [{"role": "user", "content": "hi"}]},
        )

        # 3) Gemini resolved solely from credentials["provider_kind"] and credentials["base_url"]
        res_gem = await gateway.invoke(
            provider_config={"model": "gemini-2.5-pro"},
            credentials={
                "provider_kind": "gemini",
                "api_key": "gk-real-gemini-key",
                "base_url": "https://gem.kapy.local",
                "extra_headers": {
                    "X-Custom-Gem": "ok",
                    "x-goog-api-key": "gk-evil",
                },
            },
            payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )

    assert res_oai["content"] == "hello from openai"
    assert res_oai["usage"] == {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}
    assert captured[0]["url"] == "https://proxy.kapy.local/v1/chat/completions"
    assert captured[0]["headers"]["authorization"] == "Bearer sk-real-openai-key"
    assert captured[0]["headers"]["content-type"] == "application/json"
    assert captured[0]["headers"]["x-org-id"] == "org_alpha"

    assert res_anth["content"] == "hello from anthropic"
    assert captured[1]["url"] == "https://anth.kapy.local/v1/messages"
    assert captured[1]["headers"]["x-api-key"] == "sk-real-anth-key"
    assert captured[1]["headers"]["x-custom-anth"] == "yes"

    assert res_gem["content"] == "hello from gemini"
    assert captured[2]["url"] == "https://gem.kapy.local/v1beta/models/gemini-2.5-pro:generateContent"
    assert captured[2]["headers"]["x-goog-api-key"] == "gk-real-gemini-key"
    assert captured[2]["headers"]["x-custom-gem"] == "ok"


async def test_stream_forwards_extra_headers_and_emits_normalized_chunks() -> None:
    """stream() supports Kapy admission normalization and extra_headers for SSE streams."""
    seen_headers: dict[str, str] = {}

    sse_body = (
        b'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"lo!"},"finish_reason":"stop"}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2,'
        b'"total_tokens":10}}\n\n'
        b"data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway = KapyModelGateway(client=client)
        chunks = [
            chunk
            async for chunk in gateway.stream(
                provider_config={"kind": "openai", "model": "gpt-5"},
                credentials={
                    "api_key": "sk-stream-key",
                    "base_url": "https://stream.kapy.local/v1",
                    "extra_headers": {
                        "X-Route": "tier-1",
                        "Authorization": "Bearer clobber-attempt",
                    },
                },
                payload={"messages": [{"role": "user", "content": "hi"}]},
            )
        ]

    assert seen_headers["authorization"] == "Bearer sk-stream-key"
    assert seen_headers["x-route"] == "tier-1"
    assert [c.kind for c in chunks] == ["text_delta", "text_delta", "usage", "done"]
    assert "".join(c.text or "" for c in chunks if c.kind == "text_delta") == "Hello!"
    assert chunks[2].usage == {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
    assert chunks[3].finish_reason == "stop"


async def test_extra_headers_are_concurrency_safe_on_shared_client() -> None:
    """Concurrent calls with different extra_headers must never bleed across requests."""
    seen_by_user: dict[str, dict[str, str]] = {}
    in_flight = 0
    all_arrived = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        body = json.loads(request.content.decode("utf-8"))
        tag = body["messages"][0]["content"]
        # Deterministic barrier guarantees all 3 requests overlap in flight simultaneously
        in_flight += 1
        if in_flight == 3:
            all_arrived.set()
        await asyncio.wait_for(all_arrived.wait(), timeout=2.0)
        seen_by_user[tag] = {k.lower(): v for k, v in request.headers.items()}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": f"reply-{tag}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        baseline_headers = dict(client.headers)
        gateway = KapyModelGateway(client=client)

        results = await asyncio.gather(
            gateway.invoke(
                provider_config={"kind": "openai", "model": "gpt-5"},
                credentials={
                    "api_key": "sk-a",
                    "extra_headers": {"X-Tenant": "tenant-a", "X-Only-A": "1"},
                },
                payload={"messages": [{"role": "user", "content": "req-a"}]},
            ),
            gateway.invoke(
                provider_config={"kind": "openai", "model": "gpt-5"},
                credentials={
                    "api_key": "sk-b",
                    "extra_headers": {"X-Tenant": "tenant-b", "X-Only-B": "2"},
                },
                payload={"messages": [{"role": "user", "content": "req-b"}]},
            ),
            gateway.invoke(
                provider_config={"kind": "openai", "model": "gpt-5"},
                credentials={"api_key": "sk-c"},
                payload={"messages": [{"role": "user", "content": "req-c"}]},
            ),
        )
        assert dict(client.headers) == baseline_headers

    assert [r["content"] for r in results] == ["reply-req-a", "reply-req-b", "reply-req-c"]
    assert seen_by_user["req-a"]["x-tenant"] == "tenant-a"
    assert seen_by_user["req-a"]["x-only-a"] == "1"
    assert "x-only-b" not in seen_by_user["req-a"]
    assert seen_by_user["req-a"]["authorization"] == "Bearer sk-a"

    assert seen_by_user["req-b"]["x-tenant"] == "tenant-b"
    assert seen_by_user["req-b"]["x-only-b"] == "2"
    assert "x-only-a" not in seen_by_user["req-b"]
    assert seen_by_user["req-b"]["authorization"] == "Bearer sk-b"

    assert "x-tenant" not in seen_by_user["req-c"]
    assert seen_by_user["req-c"]["authorization"] == "Bearer sk-c"


def test_build_pydantic_ai_model_supports_kapy_admission_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_pydantic_ai_model normalizes model_name, base_url, and api_key without os.environ."""
    for env_key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)
    before_env = dict(os.environ)

    oai_model = KapyModelGateway.build_pydantic_ai_model(
        {"kind": "openai_compatible", "model": "gpt-5"},
        {"api_key": "sk-oai-test", "base_url": "https://litellm.local/v1"},
    )
    assert isinstance(oai_model, OpenAIChatModel)
    assert oai_model.model_name == "gpt-5"
    assert str(oai_model.client.base_url).rstrip("/") == "https://litellm.local/v1"
    assert oai_model.client.api_key == "sk-oai-test"

    anth_model = KapyModelGateway().build_pydantic_ai_model(
        {"kind": "anthropic", "model": "claude-sonnet-4"},
        {"api_key": "sk-anth-test", "base_url": "https://anth.local"},
    )
    assert isinstance(anth_model, AnthropicModel)
    assert anth_model.model_name == "claude-sonnet-4"
    assert isinstance(anth_model.client, AsyncAnthropic)
    assert str(anth_model.client.base_url).rstrip("/") == "https://anth.local"
    assert anth_model.client.api_key == "sk-anth-test"

    gem_model = KapyModelGateway.build_pydantic_ai_model(
        {"model": "gemini-2.5-pro"},
        {"provider_kind": "gemini", "api_key": "gk-test", "base_url": "https://gem-proxy.local"},
    )
    assert isinstance(gem_model, GoogleModel)
    assert gem_model.model_name == "gemini-2.5-pro"
    assert gem_model.client._api_client.api_key == "gk-test"
    assert (
        gem_model.client._api_client.get_read_only_http_options()["base_url"]
        == "https://gem-proxy.local"
    )

    nested_model = KapyModelGateway.build_pydantic_ai_model(
        {
            "model": "gpt-5-mini",
            "provider": {
                "id": "prov_nested",
                "name": "nested-oai",
                "kind": "openai_compatible",
                "base_url": "https://nested-proxy.local/v1",
            },
        },
        {"api_key": "sk-nested-key"},
    )
    assert isinstance(nested_model, OpenAIChatModel)
    assert nested_model.model_name == "gpt-5-mini"
    assert str(nested_model.client.base_url).rstrip("/") == "https://nested-proxy.local/v1"
    assert nested_model.client.api_key == "sk-nested-key"

    assert dict(os.environ) == before_env


async def test_model_gateway_aclose_closes_materialized_owned_client_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aclose() closes materialized owned HTTP pools (is_closed False -> True), not external."""
    ok_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )
    )

    external = httpx.AsyncClient(transport=ok_transport)
    gw_ext = KapyModelGateway(client=external)
    await gw_ext.invoke(
        provider_config={"kind": "openai", "model": "gpt-5"},
        credentials={"api_key": "sk-ext", "base_url": "https://llm.local/v1"},
        payload={"messages": [{"role": "user", "content": "hi"}]},
    )
    await gw_ext.aclose()
    assert external.is_closed is False
    await external.aclose()

    owned_clients = spy_owned_async_clients(monkeypatch, transport=ok_transport)
    gw_owned = KapyModelGateway()
    # Two calls (without and with extra_headers) must share one single owned client pool
    await gw_owned.invoke(
        provider_config={"kind": "openai", "model": "gpt-5"},
        credentials={"api_key": "sk-1", "base_url": "https://llm.local/v1"},
        payload={"messages": [{"role": "user", "content": "first"}]},
    )
    await gw_owned.invoke(
        provider_config={"kind": "openai", "model": "gpt-5"},
        credentials={
            "api_key": "sk-2",
            "base_url": "https://llm.local/v1",
            "extra_headers": {"X-Custom": "1"},
        },
        payload={"messages": [{"role": "user", "content": "second"}]},
    )
    assert len(owned_clients) == 1
    assert not owned_clients[0].is_closed

    await gw_owned.aclose()
    assert owned_clients[0].is_closed
    await gw_owned.aclose()
