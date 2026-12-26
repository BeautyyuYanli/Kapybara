"""Unit tests for the standalone ``kaly_client`` HTTP, SSE, and Webhook SDK."""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest

from kaly_client import (
    BinaryDownload,
    KalyHTTPClient,
    KalySseClient,
    KalyUnavailableError,
    KalyUpstreamError,
    WebhookVerificationError,
    parse_and_verify_webhook,
    sign_webhook_payload,
    verify_webhook_signature,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def test_kaly_client_has_zero_kaly_or_opensol_imports() -> None:
    forbidden = ("kaly", "opensol", "kapy", "mcp_gateway")
    for py_file in (PACKAGE_ROOT / "src").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden


@pytest.mark.asyncio
async def test_http_client_routes_auth_encoding_errors_and_binary_files() -> None:
    recorded: list[tuple[str, str, str | None, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        auth = req.headers.get("authorization")
        raw_path = req.url.raw_path.decode("ascii")
        if req.url.path == "/v3/machines/mc_1/files/download":
            recorded.append((req.method, raw_path, auth, json.loads(req.content)))
            return httpx2.Response(
                200,
                content=b"\x00\x01\xff",
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": 'attachment; filename="out.bin"',
                },
            )
        if req.url.path == "/v3/threads/missing":
            return httpx2.Response(
                404, json={"code": "not_found", "message": "Thread 'missing' not found"}
            )
        body = (
            json.loads(req.content)
            if req.content and req.headers.get("content-type", "").startswith("application/json")
            else req.content
        )
        recorded.append((req.method, raw_path, auth, body))
        return httpx2.Response(200, json={"ok": True})

    async_client = httpx2.AsyncClient(
        base_url="http://kaly.local", transport=httpx2.MockTransport(handler)
    )
    async with KalyHTTPClient(
        base_url="http://kaly.local", api_token="secret-tok", client=async_client
    ) as client:
        await client.create_resource_group(namespace="ns_a")
        await client.get_resource_group("rg/1")
        await client.create_thread(resource_group_id="rg_1", profile_id="prof_1")
        await client.list_thread_sources("th/1")
        await client.bind_thread_source("th_1", source_id="room:1", writable=True)
        await client.enqueue_thread_inbox(
            "th_1", source_id="room:1", text="hi", priority="high", idempotency_key="k1"
        )
        await client.poll_thread("th_1")
        await client.withdraw_thread_input("th_1", external_message_id="msg_1")
        await client.reset_thread_context("th_1", reason="fresh")
        await client.upload_machine_file("mc_1", path="a/b.bin", content=b"xyz")
        dl = await client.download_machine_file("mc_1", path="a/b.bin")
        await client.list_backends()
        await client.readyz()

        with pytest.raises(KalyUpstreamError) as exc_info:
            await client.get_thread("missing")
        assert exc_info.value.status_code == 404
        assert exc_info.value.code == "not_found"

    await async_client.aclose()

    assert isinstance(dl, BinaryDownload)
    assert dl.content == b"\x00\x01\xff"
    assert dl.content_disposition == 'attachment; filename="out.bin"'
    assert all(auth == "Bearer secret-tok" for _, _, auth, _ in recorded)
    assert recorded[1][1] == "/v3/resource-groups/rg%2F1"
    assert recorded[3][1] == "/v3/threads/th%2F1/sources"
    assert recorded[9][1] == "/v3/machines/mc_1/files/upload?path=a%2Fb.bin"
    assert recorded[9][3] == b"xyz"


@pytest.mark.asyncio
async def test_http_client_maps_transport_error_to_unavailable() -> None:
    def failing_handler(_req: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused")

    async_client = httpx2.AsyncClient(
        base_url="http://kaly.local", transport=httpx2.MockTransport(failing_handler)
    )
    client = KalyHTTPClient(base_url="http://kaly.local", client=async_client)
    try:
        with pytest.raises(KalyUnavailableError):
            await client.healthz()
    finally:
        await async_client.aclose()


@pytest.mark.asyncio
async def test_sse_client_parses_stream_headers_and_errors() -> None:
    seen_headers: dict[str, str] = {}
    sse_payload = (
        b": keepalive\n"
        b"id: 4\n"
        b"event: replay_event\n"
        b'data: {"seq":4,"event_type":"input_ingested"}\n\n'
        b"event: delta\n"
        b'data: {"thread_id":"th_1","turn_id":"trn_1","step":1,"kind":"text","text":"ok"}\n\n'
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen_headers.update({k.lower(): v for k, v in req.headers.items()})
        if req.url.path == "/v3/threads/bad/stream":
            return httpx2.Response(410, text="cursor_expired")
        return httpx2.Response(
            200,
            content=sse_payload,
            headers={"Content-Type": "text/event-stream"},
        )

    async_client = httpx2.AsyncClient(
        base_url="http://kaly.local", transport=httpx2.MockTransport(handler)
    )
    async with KalySseClient(
        base_url="http://kaly.local", api_token="sse-tok", client=async_client
    ) as sse:
        events = [
            ev
            async for ev in sse.stream_thread(
                "th_1", after_seq=3, include_deltas=True, last_event_id="3"
            )
        ]
        assert len(events) == 2
        assert events[0].event == "replay_event"
        assert events[0].event_id == "4"
        assert events[1].event == "delta"
        assert events[1].data["text"] == "ok"
        assert seen_headers["authorization"] == "Bearer sse-tok"
        assert seen_headers["last-event-id"] == "3"

        with pytest.raises(KalyUpstreamError) as exc_info:
            async for _ in sse.stream_thread("bad"):
                pass
        assert exc_info.value.status_code == 410
    await async_client.aclose()


def test_webhook_signing_verification_and_envelope_parsing() -> None:
    secret = "wh-secret-xyz"
    now = 1_750_000_000.0
    ts = str(int(now))
    body = json.dumps(
        {
            "delivery_id": "dlv_1",
            "event_id": "evt_1",
            "event_type": "reply_committed",
            "namespace": "default",
            "resource_group_id": "rg_1",
            "thread_id": "th_1",
            "seq": 9,
            "turn_id": "trn_2",
            "payload": {"source_id": "room:r1", "text": "hello"},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    sig = sign_webhook_payload(secret, ts, body)

    assert verify_webhook_signature(
        secret=secret, timestamp=ts, raw_body=body, signature=sig, now_epoch=now
    )
    # Expired timestamp fails closed
    assert not verify_webhook_signature(
        secret=secret, timestamp=ts, raw_body=body, signature=sig, now_epoch=now + 301.0
    )
    # Tampered body fails closed
    assert not verify_webhook_signature(
        secret=secret, timestamp=ts, raw_body=body + b" ", signature=sig, now_epoch=now
    )

    ev = parse_and_verify_webhook(
        headers={
            "x-kaly-event-id": "evt_1",
            "x-kaly-delivery-id": "dlv_1",
            "x-kaly-timestamp": ts,
            "x-kaly-signature": sig,
        },
        raw_body=body,
        secret=secret,
        now_epoch=now,
    )
    assert ev.event_id == "evt_1"
    assert ev.delivery_id == "dlv_1"
    assert ev.event_type == "reply_committed"
    assert ev.thread_id == "th_1"
    assert ev.seq == 9
    assert ev.payload == {"source_id": "room:r1", "text": "hello"}

    with pytest.raises(WebhookVerificationError):
        parse_and_verify_webhook(
            headers={"X-Kaly-Timestamp": ts, "X-Kaly-Signature": "v1=deadbeef"},
            raw_body=body,
            secret=secret,
            now_epoch=now,
        )
    with pytest.raises(WebhookVerificationError):
        parse_and_verify_webhook(
            headers={},
            raw_body=body,
            secret=secret,
            now_epoch=now,
        )
    assert int(time.time()) > 0
