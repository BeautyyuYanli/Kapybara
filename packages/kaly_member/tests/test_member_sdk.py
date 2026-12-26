"""Unit and isolation tests for the standalone ``kaly_member`` Python SDK."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import time
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets.exceptions as ws_exceptions
from websockets.frames import Close

from kaly_member import (
    KalyMemberHTTPError,
    MemberClient,
    MemberCredentials,
    MessageContext,
    WebhookVerificationError,
    build_member_stream_ws_url,
    sign_webhook_payload,
)

SDK_ROOT = Path(__file__).resolve().parents[1]
SDK_SRC = SDK_ROOT / "src" / "kaly_member"


def _make_fake_kmt_token(*, ns: str = "default", ak: str = "bot", ai: str = "bot_1") -> str:
    claims = json.dumps({"ns": ns, "ak": ak, "ai": ai, "exp": int(time.time()) + 3600}).encode(
        "utf-8"
    )
    claims_b64 = base64.urlsafe_b64encode(claims).rstrip(b"=").decode("ascii")
    return f"kmt_v1.{claims_b64}.fakesig"


def _sample_message_dict(
    *,
    message_id: str = "msg_1",
    channel_id: str = "ch_1",
    seq: int = 1,
    from_kind: str = "user",
    from_id: str = "alice",
    text: str = "hello",
    woken_members: list[str] | None = None,
    to: list[str] | None = None,
    reply_to: str | None = None,
    stream_id: str | None = None,
) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "channel_id": channel_id,
        "seq": seq,
        "idempotency_key": None,
        "from": {"kind": from_kind, "id": from_id},
        "to": to or [],
        "reply_to": reply_to,
        "stream_id": stream_id,
        "hop_count": 0,
        "woken_members": woken_members or [],
        "content": {"text": text, "attachments": []},
        "metadata": {},
        "created_at": "2026-12-18T00:00:00+00:00",
    }


def test_package_zero_kernel_dependencies_and_imports() -> None:
    """``packages/kaly_member`` must never depend on or import kernel packages."""
    pyproject = tomllib.loads((SDK_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    dep_names = {d.split(">=")[0].split("==")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"httpx", "pydantic", "websockets"}

    forbidden_roots = {"kaly", "kapy", "kapy_integration", "opensol"}
    for py_file in SDK_SRC.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_roots, (
                        f"Forbidden import '{alias.name}' in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_roots, (
                    f"Forbidden from-import '{node.module}' in {py_file}"
                )


def test_credentials_and_ws_url_builder() -> None:
    """Token and OBO credentials build strictly header-based auth without query tokens."""
    tok = _make_fake_kmt_token(ns="acme", ak="bot", ai="reviewer")
    creds = MemberCredentials.from_token(tok)
    assert creds.actor_compact == "bot:reviewer"
    assert creds.build_headers() == {"Authorization": f"Bearer {tok}"}

    obo = MemberCredentials.on_behalf_of(
        api_token="ctrl-secret",
        actor_kind="user",
        actor_id="alice",
        namespace="prod",
        display_name="Alice",
    )
    assert obo.actor_compact == "user:alice"
    assert obo.build_headers() == {
        "Authorization": "Bearer ctrl-secret",
        "X-Kaly-Member": "user:alice",
        "X-Kaly-Namespace": "prod",
        "X-Kaly-Display-Name": "Alice",
    }

    assert (
        build_member_stream_ws_url("https://api.example.com/prefix/")
        == "wss://api.example.com/prefix/v3/member/stream"
    )
    assert build_member_stream_ws_url("http://127.0.0.1:8000") == "ws://127.0.0.1:8000/v3/member/stream"


@pytest.mark.asyncio
async def test_member_client_http_methods_and_pooled_client_ownership() -> None:
    """HTTP methods use per-request headers and never close caller-injected httpx pools."""
    seen_requests: list[tuple[str, str, Mapping[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = (
            json.loads(request.content.decode("utf-8")) if request.content else {}
        )
        seen_requests.append((request.method, str(request.url), dict(request.headers), body))
        path = request.url.path
        if request.method == "GET" and path == "/v3/member/channels":
            return httpx.Response(
                200,
                json={
                    "channels": [
                        {
                            "channel_id": "ch_1",
                            "status": "active",
                            "dispatch_policy": "targeted",
                            "default_responder": None,
                            "role": "member",
                            "auto_wake": True,
                            "last_consumed_seq": 3,
                            "last_seq": 5,
                            "created_at": "2026-12-18T00:00:00+00:00",
                            "updated_at": "2026-12-18T00:00:00+00:00",
                            "archived_at": None,
                        }
                    ]
                },
            )
        if request.method == "GET" and path == "/v3/member/channels/ch_1":
            return httpx.Response(
                200,
                json={
                    "channel_id": "ch_1",
                    "status": "active",
                    "dispatch_policy": "targeted",
                    "default_responder": "thread:th_1",
                    "role": "member",
                    "auto_wake": True,
                    "last_consumed_seq": 3,
                    "last_seq": 5,
                    "created_at": "2026-12-18T00:00:00+00:00",
                    "updated_at": "2026-12-18T00:00:00+00:00",
                    "archived_at": None,
                    "members": [
                        {
                            "actor_kind": "bot",
                            "actor_id": "bot_1",
                            "role": "member",
                            "auto_wake": True,
                            "last_consumed_seq": 3,
                        }
                    ],
                },
            )
        if request.method == "GET" and path == "/v3/member/channels/ch_1/messages":
            return httpx.Response(
                200,
                json={
                    "channel_id": "ch_1",
                    "messages": [_sample_message_dict(seq=4, woken_members=["bot:bot_1"])],
                    "last_seq": 4,
                },
            )
        if request.method == "POST" and path == "/v3/member/messages/search":
            return httpx.Response(
                200,
                json={"messages": [_sample_message_dict(seq=4)], "count": 1},
            )
        if request.method == "POST" and path == "/v3/member/channels/ch_1/ack":
            return httpx.Response(200, json={"channel_id": "ch_1", "last_consumed_seq": 4})
        if request.method == "POST" and path == "/v3/member/channels/ch_1/messages":
            msg = _sample_message_dict(
                message_id="msg_new",
                seq=6,
                from_kind="bot",
                from_id="bot_1",
                text=body["content"],
                to=body["to"],
                reply_to=body.get("reply_to"),
                stream_id=body.get("stream_id"),
            )
            return httpx.Response(
                200,
                json={
                    "message": msg,
                    "message_id": "msg_new",
                    "channel_id": "ch_1",
                    "seq": 6,
                    "created": True,
                    "woken_members": [],
                },
            )
        if request.method == "GET" and path == "/v3/member/callback":
            return httpx.Response(404, json={"code": "not_found", "message": "none"})
        if request.method == "PUT" and path == "/v3/member/callback":
            return httpx.Response(
                200,
                json={
                    "actor_kind": "bot",
                    "actor_id": "bot_1",
                    "target_url": body["target_url"],
                    "mode": body["mode"],
                    "channel_ids": body["channel_ids"],
                    "created_at": "2026-12-18T00:00:00+00:00",
                    "updated_at": "2026-12-18T00:00:00+00:00",
                },
            )
        if request.method == "DELETE" and path == "/v3/member/callback":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(400, json={"code": "bad_request", "message": "unexpected"})

    pooled = httpx.AsyncClient(
        base_url="http://kaly.test",
        transport=httpx.MockTransport(handler),
    )
    creds = MemberCredentials.on_behalf_of(
        api_token="ctrl-tok",
        actor_kind="bot",
        actor_id="bot_1",
    )
    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:
        channels = await client.list_channels()
        assert len(channels) == 1 and channels[0].channel_id == "ch_1"

        detail = await client.get_channel("ch_1")
        assert len(detail.members) == 1 and detail.members[0].compact() == "bot:bot_1"

        msgs = await client.read_messages("ch_1", unread_only=True, woken_only=True)
        assert len(msgs) == 1 and msgs[0].seq == 4

        hits = await client.search_messages("hello", channel_id="ch_1", woken_only=True)
        assert len(hits) == 1

        assert await client.ack("ch_1", 4) == 4

        sent = await client.send_message(
            "ch_1",
            "done!",
            to=["user:alice"],
            reply_to="msg_1",
            stream_id="str_abc",
        )
        assert sent.message_id == "msg_new"
        assert sent.message.reply_to == "msg_1"
        assert sent.message.stream_id == "str_abc"

        assert await client.get_callback() is None
        cb = await client.set_callback(
            "https://bot.example/hook",
            mode="wake",
            channel_ids=["ch_1"],
        )
        assert cb.target_url == "https://bot.example/hook"
        assert await client.delete_callback() is True

    # Caller-injected pool must remain open and unmutated.
    assert not pooled.is_closed
    assert "x-kaly-member" not in {k.lower() for k in pooled.headers}

    # Verify every outbound request carried exact OBO headers, query params, and JSON bodies.
    assert len(seen_requests) == 9
    for _method, _url, hdrs, _body in seen_requests:
        lower = {k.lower(): v for k, v in hdrs.items()}
        assert lower["authorization"] == "Bearer ctrl-tok"
        assert lower["x-kaly-member"] == "bot:bot_1"
        assert lower["x-kaly-namespace"] == "default"
    assert seen_requests[2][0] == "GET"
    assert "unread_only=true" in seen_requests[2][1]
    assert "woken_only=true" in seen_requests[2][1]
    assert seen_requests[3][3] == {
        "query": "hello",
        "channel_id": "ch_1",
        "woken_only": True,
        "limit": 20,
        "offset": 0,
    }
    assert seen_requests[4][3] == {"last_consumed_seq": 4}
    assert seen_requests[5][3]["to"] == ["user:alice"]
    assert seen_requests[5][3]["reply_to"] == "msg_1"
    assert seen_requests[5][3]["stream_id"] == "str_abc"
    assert seen_requests[7][3] == {
        "target_url": "https://bot.example/hook",
        "mode": "wake",
        "channel_ids": ["ch_1"],
    }
    await pooled.aclose()


@pytest.mark.asyncio
async def test_outbound_reply_stream_http_fallback_reset_and_abort() -> None:
    """OutboundReplyStream coalesces deltas, handles reset/commit, and aborts on exception."""
    events: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/deltas"):
            events.append(("delta", body))
            return httpx.Response(200, json={"published": True})
        if request.url.path.endswith("/messages"):
            events.append(("commit", body))
            msg = _sample_message_dict(
                message_id="msg_streamed",
                seq=10,
                from_kind="bot",
                from_id="bot_1",
                text=body["content"],
                stream_id=body.get("stream_id"),
                reply_to=body.get("reply_to"),
            )
            return httpx.Response(
                200,
                json={
                    "message": msg,
                    "message_id": "msg_streamed",
                    "channel_id": "ch_1",
                    "seq": 10,
                    "created": True,
                    "woken_members": [],
                },
            )
        return httpx.Response(404, json={"code": "not_found", "message": "not found"})

    creds = MemberCredentials.from_token(_make_fake_kmt_token())
    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:
        # 1. Reset + multi-write coalescing + flush_max_chars threshold -> merged deltas + commit.
        async with client.stream_reply(
            "ch_1",
            reply_to="msg_1",
            flush_interval=10.0,
            flush_max_chars=10,
        ) as stream:
            await stream.write("bad start")
            await stream.reset(reason="tool_call")
            # First write after reset flushes immediately; next writes coalesce until >= 10 chars.
            await stream.write("Hi ")
            await stream.write("1234")
            await stream.write("567890")
            await stream.write("!")

        assert stream.result is not None
        assert stream.result.message.stream_id == stream.stream_id
        assert [e[0] for e in events] == ["delta", "delta", "delta", "delta", "delta", "commit"]
        assert events[0][1]["kind"] == "text_delta"
        assert events[1][1]["kind"] == "reset"
        assert events[2][1]["text"] == "Hi "
        assert events[3][1]["text"] == "1234567890"
        assert events[4][1]["text"] == "!"
        assert events[5][1]["content"] == "Hi 1234567890!"
        assert events[5][1]["stream_id"] == stream.stream_id

        # 2. Exception after emitting deltas emits `abort` and skips commit.
        events.clear()
        with pytest.raises(RuntimeError, match="boom"):
            async with client.stream_reply("ch_1") as failing_stream:
                await failing_stream.write("partial")
                raise RuntimeError("boom")

        assert failing_stream.aborted is True
        assert [e[0] for e in events] == ["delta", "delta"]
        assert events[1][1]["kind"] == "abort"
        assert "boom" in events[1][1]["reason"]

        # 3. Exception BEFORE emitting any delta emits ZERO abort frames.
        events.clear()
        with pytest.raises(RuntimeError, match="early"):
            async with client.stream_reply("ch_1") as empty_fail:
                raise RuntimeError("early")
        assert empty_fail.emitted_any is False
        assert events == []

        # 4. Mid-stream WS publish_delta failure falls back transparently to HTTP /deltas.
        events.clear()

        async def _broken_ws_sender(*_args: Any) -> None:
            raise ConnectionError("ws dropped mid-stream")

        client._attach_ws_delta_sender(_broken_ws_sender)
        try:
            async with client.stream_reply("ch_1", flush_interval=10.0) as fb_stream:
                await fb_stream.write("fallback chunk")
        finally:
            client._detach_ws_delta_sender(_broken_ws_sender)
        assert [e[0] for e in events] == ["delta", "commit"]
        assert events[0][1]["text"] == "fallback chunk"
    await pooled.aclose()


@pytest.mark.asyncio
async def test_webhook_verification_shared_dedup_and_error_unmark() -> None:
    """Signed webhook dispatch verifies HMAC, deduplicates by message_id, and retries on failure."""
    secret = "whsec_test_123"
    acked: list[tuple[str, int]] = []
    sent_replies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/ack"):
            acked.append((request.url.path.split("/")[-2], body["last_consumed_seq"]))
            return httpx.Response(200, json={"channel_id": "ch_1", "last_consumed_seq": 7})
        if request.url.path.endswith("/messages"):
            sent_replies.append(body)
            msg = _sample_message_dict(
                message_id="msg_reply",
                seq=8,
                from_kind="bot",
                from_id="bot_1",
                text=body["content"],
                reply_to=body.get("reply_to"),
            )
            return httpx.Response(
                200,
                json={
                    "message": msg,
                    "message_id": "msg_reply",
                    "channel_id": "ch_1",
                    "seq": 8,
                    "created": True,
                    "woken_members": [],
                },
            )
        return httpx.Response(404)

    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    creds = MemberCredentials.from_token(_make_fake_kmt_token(ak="bot", ai="bot_1"))
    calls: list[tuple[str, str]] = []
    should_fail = True

    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:

        @client.on_wake
        async def handle_wake(ctx: MessageContext) -> None:
            nonlocal should_fail
            if should_fail:
                should_fail = False
                raise RuntimeError("transient handler failure")
            calls.append((ctx.trigger, ctx.message.message_id))
            await ctx.reply("ack from bot")

        envelope = {
            "delivery_id": "cbk_1",
            "message_id": "msg_7",
            "channel_id": "ch_1",
            "seq": 7,
            "event_type": "channel.message",
            "trigger": "wake",
            "member": {"kind": "bot", "id": "bot_1"},
            "message": _sample_message_dict(
                message_id="msg_7",
                seq=7,
                woken_members=["bot:bot_1"],
            ),
        }
        raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ts = str(int(time.time()))
        headers = {
            "X-Kaly-Message-Id": "msg_7",
            "X-Kaly-Delivery-Id": "cbk_1",
            "X-Kaly-Timestamp": ts,
            "X-Kaly-Signature": sign_webhook_payload(secret, ts, raw),
        }

        # Bad signature fails closed.
        with pytest.raises(WebhookVerificationError):
            await client.dispatch_webhook(
                headers={**headers, "X-Kaly-Signature": "v1=deadbeef"},
                raw_body=raw,
                webhook_secret=secret,
            )

        # First attempt raises -> message_id is unmarked so retry succeeds.
        with pytest.raises(RuntimeError, match="transient handler failure"):
            await client.dispatch_webhook(headers=headers, raw_body=raw, webhook_secret=secret)

        res1 = await client.dispatch_webhook(
            headers=headers,
            raw_body=raw,
            webhook_secret=secret,
            auto_ack=True,
        )
        assert res1.duplicate is False
        assert res1.handled is True
        assert calls == [("wake", "msg_7")]
        assert sent_replies[0]["reply_to"] == "msg_7"
        assert acked == [("ch_1", 7)]

        # Second identical webhook is short-circuited via shared LRU.
        res2 = await client.dispatch_webhook(headers=headers, raw_body=raw, webhook_secret=secret)
        assert res2.duplicate is True
        assert res2.handled is False
        assert len(calls) == 1
    await pooled.aclose()


class _FakeWebSocket:
    """In-memory async WebSocket stub for testing ``run_stream`` full-duplex behavior."""

    def __init__(self, incoming: list[dict[str, Any]], *, close_code: int | None = None) -> None:
        self._incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for item in incoming:
            self._incoming.put_nowait(item)
        self._incoming.put_nowait(None)
        self._close_code = close_code
        self.sent: list[dict[str, Any]] = []

    async def __aenter__(self) -> _FakeWebSocket:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        item = await self._incoming.get()
        if item is None:
            code = self._close_code if self._close_code is not None else 1000
            raise ws_exceptions.ConnectionClosed(Close(code, "closed"), None)
        return json.dumps(item)


@pytest.mark.asyncio
async def test_run_stream_full_duplex_ws_publish_delta_membership_and_shared_dedup() -> None:
    """run_stream uses WS publish_delta, handles membership_event, and dedups against webhooks."""
    sent_http_messages: list[dict[str, Any]] = []
    sent_http_deltas: list[dict[str, Any]] = []
    acked: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = (
            json.loads(request.content.decode("utf-8")) if request.content else {}
        )
        if request.method == "GET" and request.url.path == "/v3/member/channels":
            return httpx.Response(200, json={"channels": []})
        if request.url.path.endswith("/deltas"):
            sent_http_deltas.append(body)
            return httpx.Response(200, json={"published": True})
        if request.url.path.endswith("/messages"):
            sent_http_messages.append(body)
            msg = _sample_message_dict(
                message_id="msg_bot_reply",
                channel_id="ch_dyn",
                seq=2,
                from_kind="bot",
                from_id="bot_1",
                text=body["content"],
                stream_id=body.get("stream_id"),
                reply_to=body.get("reply_to"),
            )
            return httpx.Response(
                200,
                json={
                    "message": msg,
                    "message_id": "msg_bot_reply",
                    "channel_id": "ch_dyn",
                    "seq": 2,
                    "created": True,
                    "woken_members": [],
                },
            )
        if request.url.path.endswith("/ack"):
            acked.append((request.url.path.split("/")[-2], body["last_consumed_seq"]))
            return httpx.Response(200, json={"channel_id": "ch_dyn", "last_consumed_seq": 1})
        return httpx.Response(404)

    stop_event = asyncio.Event()
    incoming_frames = [
        {"type": "replay_end", "sub_id": "sub_membership", "last_seq": 0},
        {
            "type": "membership_event",
            "sub_id": "sub_membership",
            "action": "joined",
            "channel_id": "ch_dyn",
        },
        {
            "type": "live_event",
            "sub_id": "sub_ch_1",
            "seq": 1,
            "event": _sample_message_dict(
                message_id="msg_live_1",
                channel_id="ch_dyn",
                seq=1,
                woken_members=["bot:bot_1"],
            ),
        },
    ]
    fake_ws = _FakeWebSocket(incoming_frames)
    connect_calls: list[tuple[str, dict[str, str]]] = []

    def fake_connect(url: str, *, additional_headers: Mapping[str, str]) -> _FakeWebSocket:
        connect_calls.append((url, dict(additional_headers)))
        return fake_ws

    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    tok = _make_fake_kmt_token(ak="bot", ai="bot_1")
    creds = MemberCredentials.from_token(tok)
    handled_ids: list[str] = []

    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:

        @client.on_wake
        async def handle(ctx: MessageContext) -> None:
            handled_ids.append(ctx.message.message_id)
            async with ctx.stream_reply() as stream:
                await stream.write("Streaming over WS!")
            stop_event.set()

        await client.run_stream(stop_event=stop_event, ws_connect=fake_connect)

        # Verify WS upgrade URL, header-only auth, and outbound subscribe frames.
        assert connect_calls == [
            ("ws://kaly.test/v3/member/stream", {"Authorization": f"Bearer {tok}"})
        ]
        sub_frames = [f for f in fake_ws.sent if f.get("type") == "subscribe"]
        assert sub_frames[0] == {
            "type": "subscribe",
            "sub_id": "sub_membership",
            "target": {"kind": "membership"},
        }
        assert sub_frames[1] == {
            "type": "subscribe",
            "sub_id": "sub_ch_1",
            "target": {"kind": "channel", "id": "ch_dyn"},
            "after_seq": "unread",
            "include_ephemeral": False,
            "woken_only": False,
        }

        # Verify upstream delta went directly over WS publish_delta (zero HTTP /deltas calls!).
        assert sent_http_deltas == []
        publish_frames = [f for f in fake_ws.sent if f.get("type") == "publish_delta"]
        assert len(publish_frames) == 1
        assert publish_frames[0]["channel_id"] == "ch_dyn"
        assert publish_frames[0]["text"] == "Streaming over WS!"
        assert len(sent_http_messages) == 1
        assert sent_http_messages[0]["stream_id"] == publish_frames[0]["stream_id"]
        assert sent_http_messages[0]["reply_to"] == "msg_live_1"
        assert acked == [("ch_dyn", 1)]

        # Webhook arriving for the same message_id is deduplicated immediately!
        wh_body = json.dumps(
            {
                "delivery_id": "cbk_dup",
                "message_id": "msg_live_1",
                "channel_id": "ch_dyn",
                "seq": 1,
                "event_type": "channel.message",
                "trigger": "wake",
                "member": {"kind": "bot", "id": "bot_1"},
                "message": _sample_message_dict(
                    message_id="msg_live_1",
                    channel_id="ch_dyn",
                    seq=1,
                    woken_members=["bot:bot_1"],
                ),
            }
        )
        dup_res = await client.dispatch_webhook(headers={}, raw_body=wh_body)
        assert dup_res.duplicate is True
        assert dup_res.handled is False
        assert handled_ids == ["msg_live_1"]

        # Auth close code 4001 fails immediately without retrying.
        auth_fail_ws = _FakeWebSocket([], close_code=4001)
        with pytest.raises(KalyMemberHTTPError) as exc_info:
            await client.run_stream(
                channel_ids=["ch_dyn"],
                ws_connect=lambda _u, **_kw: auth_fail_ws,
            )
        assert exc_info.value.status_code == 401
    await pooled.aclose()


@pytest.mark.asyncio
async def test_webhook_edge_cases_and_dual_handler_dispatch_order() -> None:
    """Verify webhook verification failures, dual on_wake+on_message order, and self-skip."""
    secret = "whsec_edge"
    acked: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/ack"):
            acked.append((request.url.path.split("/")[-2], body["last_consumed_seq"]))
            return httpx.Response(
                200, json={"channel_id": "ch_1", "last_consumed_seq": body["last_consumed_seq"]}
            )
        return httpx.Response(404)

    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    creds = MemberCredentials.from_token(_make_fake_kmt_token(ak="bot", ai="bot_1"))
    order: list[tuple[str, str]] = []

    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:

        @client.on_wake
        async def _wake(ctx: MessageContext) -> None:
            order.append(("wake", ctx.message.message_id))

        @client.on_message
        async def _msg(ctx: MessageContext) -> None:
            order.append(("message", ctx.message.message_id))

        base_now = 1_800_000_000.0
        env = {
            "delivery_id": "cbk_edge",
            "message_id": "msg_edge_1",
            "channel_id": "ch_1",
            "seq": 10,
            "event_type": "channel.message",
            "trigger": "wake",
            "member": {"kind": "bot", "id": "bot_1"},
            "message": _sample_message_dict(
                message_id="msg_edge_1",
                seq=10,
                woken_members=["bot:bot_1"],
            ),
        }
        raw = json.dumps(env, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ts = str(int(base_now))
        sig = sign_webhook_payload(secret, ts, raw)
        good_headers = {
            "X-Kaly-Message-Id": "msg_edge_1",
            "X-Kaly-Timestamp": ts,
            "X-Kaly-Signature": sig,
        }

        # Missing signature header fails closed.
        with pytest.raises(WebhookVerificationError, match="Signature"):
            await client.dispatch_webhook(
                headers={"X-Kaly-Message-Id": "msg_edge_1", "X-Kaly-Timestamp": ts},
                raw_body=raw,
                webhook_secret=secret,
                now_epoch=base_now,
            )

        # Missing timestamp header fails closed.
        with pytest.raises(WebhookVerificationError, match="Timestamp"):
            await client.dispatch_webhook(
                headers={"X-Kaly-Message-Id": "msg_edge_1", "X-Kaly-Signature": sig},
                raw_body=raw,
                webhook_secret=secret,
                now_epoch=base_now,
            )

        # Expired timestamp (> max_age_seconds) fails closed.
        with pytest.raises(WebhookVerificationError, match="expired"):
            await client.dispatch_webhook(
                headers=good_headers,
                raw_body=raw,
                webhook_secret=secret,
                max_age_seconds=60.0,
                now_epoch=base_now + 120.0,
            )

        # X-Kaly-Message-Id mismatch against payload.message_id fails closed.
        with pytest.raises(WebhookVerificationError, match="X-Kaly-Message-Id"):
            await client.dispatch_webhook(
                headers={**good_headers, "X-Kaly-Message-Id": "msg_wrong"},
                raw_body=raw,
                webhook_secret=secret,
                now_epoch=base_now,
            )

        # Valid wake triggers @on_wake BEFORE @on_message.
        res = await client.dispatch_webhook(
            headers=good_headers,
            raw_body=raw,
            webhook_secret=secret,
            now_epoch=base_now,
        )
        assert res.duplicate is False and res.handled is True
        assert order == [("wake", "msg_edge_1"), ("message", "msg_edge_1")]

        # Non-woken message invokes ONLY @on_message.
        non_wake_raw = json.dumps(
            {
                **env,
                "message_id": "msg_edge_2",
                "seq": 11,
                "trigger": "message",
                "message": _sample_message_dict(
                    message_id="msg_edge_2", seq=11, woken_members=[]
                ),
            }
        )
        res_nw = await client.dispatch_webhook(headers={}, raw_body=non_wake_raw)
        assert res_nw.handled is True
        assert order[-1] == ("message", "msg_edge_2")
        assert len(order) == 3

        # Self-authored message skips all handlers but still advances auto_ack.
        self_raw = json.dumps(
            {
                **env,
                "message_id": "msg_self",
                "seq": 12,
                "trigger": "message",
                "message": _sample_message_dict(
                    message_id="msg_self",
                    seq=12,
                    from_kind="bot",
                    from_id="bot_1",
                    woken_members=[],
                ),
            }
        )
        res_self = await client.dispatch_webhook(headers={}, raw_body=self_raw, auto_ack=True)
        assert res_self.duplicate is False and res_self.handled is False
        assert len(order) == 3
        assert acked == [("ch_1", 12)]
    await pooled.aclose()


@pytest.mark.asyncio
async def test_run_stream_reconnect_cursor_expired_revoked_left_and_auth_fail_fast() -> None:
    """Verify reconnect cursor continuity, cursor_expired->0, left/revoked reset, and 401/403."""
    list_status = {"code": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/member/channels":
            if list_status["code"] != 200:
                return httpx.Response(
                    list_status["code"],
                    json={"code": "unauthorized", "message": "denied"},
                )
            return httpx.Response(
                200,
                json={
                    "channels": [
                        {
                            "channel_id": "ch_1",
                            "status": "active",
                            "dispatch_policy": "targeted",
                            "default_responder": None,
                            "role": "member",
                            "auto_wake": True,
                            "last_consumed_seq": 0,
                            "last_seq": 5,
                            "created_at": "2026-12-18T00:00:00+00:00",
                            "updated_at": "2026-12-18T00:00:00+00:00",
                            "archived_at": None,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"channel_id": "ch_1", "last_consumed_seq": 5})

    stop_event = asyncio.Event()

    # Session 1: cursor_expired on ch_1 -> re-subscribes with after_seq=0 (NOT "unread"!),
    # receives seq=5, then drops transiently (close 1006).
    ws1 = _FakeWebSocket(
        [
            {"type": "error", "sub_id": "sub_ch_1", "code": "cursor_expired", "message": "pruned"},
            {
                "type": "replay_event",
                "sub_id": "sub_ch_2",
                "seq": 5,
                "event": _sample_message_dict(
                    message_id="msg_5", channel_id="ch_1", seq=5, woken_members=["bot:bot_1"]
                ),
            },
            {"type": "replay_end", "sub_id": "sub_ch_2", "last_seq": 5},
        ],
        close_code=1006,
    )
    # Session 2: reconnects with after_seq=5, observes membership left + re-join (cursor cleared ->
    # re-subscribes with "unread"), populates cursor=5 on sub_ch_2, hits slow_subscription (must
    # preserve after_seq=5 on sub_ch_3), then hits revoked while cursor=5 (must clear cursor so
    # subsequent re-join subscribes with "unread" on sub_ch_4).
    ws2 = _FakeWebSocket(
        [
            {"type": "replay_end", "sub_id": "sub_ch_1", "last_seq": 5},
            {
                "type": "membership_event",
                "sub_id": "sub_membership",
                "action": "left",
                "channel_id": "ch_1",
            },
            {
                "type": "membership_event",
                "sub_id": "sub_membership",
                "action": "joined",
                "channel_id": "ch_1",
            },
            {"type": "replay_end", "sub_id": "sub_ch_2", "last_seq": 5},
            {
                "type": "error",
                "sub_id": "sub_ch_2",
                "code": "slow_subscription",
                "message": "lagging",
            },
            {"type": "error", "sub_id": "sub_ch_3", "code": "revoked", "message": "removed"},
            {
                "type": "membership_event",
                "sub_id": "sub_membership",
                "action": "joined",
                "channel_id": "ch_1",
            },
            {
                "type": "live_event",
                "sub_id": "sub_ch_4",
                "seq": 6,
                "event": _sample_message_dict(
                    message_id="msg_6", channel_id="ch_1", seq=6, woken_members=["bot:bot_1"]
                ),
            },
        ]
    )
    sessions = [ws1, ws2]
    connect_idx = 0

    def fake_connect(_url: str, *, additional_headers: Mapping[str, str]) -> _FakeWebSocket:
        nonlocal connect_idx
        ws = sessions[connect_idx]
        connect_idx += 1
        return ws

    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    creds = MemberCredentials.from_token(_make_fake_kmt_token(ak="bot", ai="bot_1"))
    seen: list[str] = []

    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:

        @client.on_wake
        async def _on_wake(ctx: MessageContext) -> None:
            seen.append(ctx.message.message_id)
            if ctx.message.message_id == "msg_6":
                stop_event.set()

        await client.run_stream(
            auto_ack=False,
            stop_event=stop_event,
            reconnect_base_seconds=0.001,
            reconnect_max_seconds=0.005,
            ws_connect=fake_connect,
        )

        assert seen == ["msg_5", "msg_6"]
        ws1_subs = [
            f
            for f in ws1.sent
            if f["type"] == "subscribe" and f["sub_id"] != "sub_membership"
        ]
        assert ws1_subs[0]["after_seq"] == "unread"
        assert ws1_subs[1]["after_seq"] == 0

        ws2_subs = [
            f
            for f in ws2.sent
            if f["type"] == "subscribe" and f["sub_id"] != "sub_membership"
        ]
        # Reconnect after transient close resumed from seq=5; left resets to "unread";
        # slow_subscription preserves populated cursor=5; revoked clears populated cursor=5.
        assert ws2_subs[0]["after_seq"] == 5
        assert ws2_subs[1]["after_seq"] == "unread"
        assert ws2_subs[2]["after_seq"] == 5
        assert ws2_subs[3]["after_seq"] == "unread"
        unsubs = [f for f in ws2.sent if f["type"] == "unsubscribe"]
        assert len(unsubs) == 1 and unsubs[0]["sub_id"] == "sub_ch_1"

        # WS close 4003 fails immediately without retrying.
        ws_4003 = _FakeWebSocket([], close_code=4003)
        with pytest.raises(KalyMemberHTTPError) as exc_4003:
            await client.run_stream(channel_ids=["ch_1"], ws_connect=lambda _u, **_kw: ws_4003)
        assert exc_4003.value.status_code == 403

        # HTTP 401 and 403 from list_channels() fail immediately without retrying.
        for fail_code in (401, 403):
            list_status["code"] = fail_code
            with pytest.raises(KalyMemberHTTPError) as exc_list:
                await client.run_stream(
                    reconnect_base_seconds=0.001,
                    ws_connect=lambda _u, **_kw: ws_4003,
                )
            assert exc_list.value.status_code == fail_code
    await pooled.aclose()


@pytest.mark.asyncio
async def test_member_client_priority_hint_forwarding_send_reply_and_stream() -> None:
    """Switchboard v1: priority_hint forwards on send_message, MessageContext.reply, and stream."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/deltas"):
            return httpx.Response(200, json={"published": True})
        if request.url.path.endswith("/messages"):
            bodies.append(body)
            raw_content = body["content"]
            text_val = raw_content if isinstance(raw_content, str) else raw_content["text"]
            msg = _sample_message_dict(
                message_id=f"msg_{len(bodies)}",
                seq=len(bodies),
                from_kind="user",
                from_id="alice",
                text=text_val,
                reply_to=body.get("reply_to"),
                stream_id=body.get("stream_id"),
            )
            return httpx.Response(
                200,
                json={
                    "message": msg,
                    "message_id": msg["message_id"],
                    "channel_id": "ch_1",
                    "seq": msg["seq"],
                    "created": True,
                    "woken_members": [],
                },
            )
        return httpx.Response(404)

    pooled = httpx.AsyncClient(base_url="http://kaly.test", transport=httpx.MockTransport(handler))
    creds = MemberCredentials.from_token(_make_fake_kmt_token(ak="user", ai="alice"))
    async with MemberClient("http://kaly.test", credentials=creds, http_client=pooled) as client:
        # 1. Explicit priority_hint="high" serialized; omitted when None.
        await client.send_message("ch_1", "urgent", priority_hint="high")
        await client.send_message("ch_1", "default")
        assert bodies[0]["priority_hint"] == "high"
        assert "priority_hint" not in bodies[1]

        # 2. stream_reply forwards priority_hint="low" on commit.
        async with client.stream_reply("ch_1", priority_hint="low") as stream:
            await stream.write("deferred update")
        assert bodies[2]["priority_hint"] == "low"

        # 3. MessageContext.reply forwards priority_hint="high" and ctx.stream_reply forwards "low".
        @client.on_wake
        async def _on_wake(ctx: MessageContext) -> None:
            await ctx.reply("ack urgent", priority_hint="high")
            async with ctx.stream_reply(priority_hint="low") as s:
                await s.write("background follow-up")

        env = {
            "delivery_id": "cbk_prio",
            "message_id": "msg_in_1",
            "channel_id": "ch_1",
            "seq": 10,
            "event_type": "channel.message",
            "trigger": "wake",
            "member": {"kind": "user", "id": "alice"},
            "message": _sample_message_dict(
                message_id="msg_in_1",
                seq=10,
                from_kind="user",
                from_id="bob",
                woken_members=["user:alice"],
            ),
        }
        await client.dispatch_webhook(headers={}, raw_body=json.dumps(env))
        assert bodies[3]["priority_hint"] == "high"
        assert bodies[3]["reply_to"] == "msg_in_1"
        assert bodies[4]["priority_hint"] == "low"
        assert bodies[4]["reply_to"] == "msg_in_1"
    await pooled.aclose()
