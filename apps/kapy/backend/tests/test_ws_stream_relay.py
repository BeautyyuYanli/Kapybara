"""End-to-end WebSocket relay tests for WS /api/stream -> real WS /v3/stream server."""

from __future__ import annotations

import asyncio
import http
import json
import socket
import threading
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request as WSRequest
from websockets.http11 import Response as WSResponse

from kapy.api.auth import authenticate_websocket
from kapy.config import KapySettings
from kapy.voltagent_client import build_voltagent_ws_url

from .conftest import build_test_app


class _LocalWSServer:
    """Runs a real local ``websockets`` server in a background thread for TestClient tests."""

    def __init__(
        self,
        handler: Callable[[ServerConnection], Awaitable[None]],
        *,
        process_request: Callable[[ServerConnection, WSRequest], WSResponse | None] | None = None,
    ) -> None:
        self._handler = handler
        self._process_request = process_request
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self.port: int = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)

        async def _serve() -> None:
            self._stop_event = asyncio.Event()
            async with serve(
                self._handler,
                "127.0.0.1",
                0,
                process_request=self._process_request,
            ) as server:
                sockets = list(server.sockets)
                self.port = sockets[0].getsockname()[1]
                self._ready.set()
                await self._stop_event.wait()

        self._loop.run_until_complete(_serve())
        self._loop.close()

    def __enter__(self) -> _LocalWSServer:
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "Mock WS server failed to start"
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._stop_event is not None:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        self._thread.join(timeout=5.0)


def test_build_voltagent_ws_url_never_includes_query_params() -> None:
    """Verify HTTP/HTTPS -> WS/WSS conversion and strict stripping of query strings (LD-1)."""
    assert build_voltagent_ws_url("http://127.0.0.1:8000") == "ws://127.0.0.1:8000/v3/stream"
    assert (
        build_voltagent_ws_url("https://va.example.com/prefix/?token=leak")
        == "wss://va.example.com/prefix/v3/stream"
    )
    with pytest.raises(ValueError):
        build_voltagent_ws_url("ftp://example.com")


def test_ws_stream_with_web_token_auth_and_header_only_upstream_token(tmp_path: Path) -> None:
    """Verify WS first-frame auth rejections (4001), auth_ok, and Bearer header relay."""
    observed: list[dict[str, Any]] = []

    async def upstream_handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        observed.append(
            {
                "path": ws.request.path,
                "auth": ws.request.headers.get("Authorization"),
                "frames": [],
            }
        )
        record = observed[-1]
        async for raw in ws:
            record["frames"].append(raw)
            msg = json.loads(raw)
            if msg.get("type") == "subscribe":
                await ws.send(
                    json.dumps(
                        {
                            "type": "replay_event",
                            "sub_id": msg["sub_id"],
                            "seq": 1,
                            "event": {"content": "hello"},
                        }
                    )
                )
                await ws.send(
                    json.dumps({"type": "replay_end", "sub_id": msg["sub_id"], "last_seq": 1})
                )
            elif msg.get("type") == "ping":
                await ws.send(json.dumps({"type": "pong", "ts": msg["ts"]}))

    with _LocalWSServer(upstream_handler) as srv:
        app = build_test_app(
            tmp_path / "ws_auth.sqlite3",
            voltagent_base_url=f"http://127.0.0.1:{srv.port}",
            voltagent_api_token="va-upstream-secret",
            web_token="frontend-secret",
        )
        with TestClient(app) as client:
            # 1. Wrong token, non-auth frame, malformed JSON, non-string token, and binary frame
            #    must all return unauthorized error + close 4001 before connecting upstream.
            bad_cases: list[tuple[str, Any, str]] = [
                ("json", {"type": "auth", "token": "wrong"}, "Invalid WebSocket"),
                ("json", {"type": "subscribe", "sub_id": "s1"}, "Invalid WebSocket"),
                ("json", {"type": "auth", "token": 12345}, "Invalid WebSocket"),
                ("text", "{not-json", "valid JSON"),
                ("bytes", b"\x00\x01\x02", "JSON text"),
            ]
            for kind, payload, expected_msg in bad_cases:
                with client.websocket_connect("/api/stream") as ws:
                    if kind == "json":
                        ws.send_json(payload)
                    elif kind == "text":
                        ws.send_text(payload)
                    else:
                        ws.send_bytes(payload)
                    err = ws.receive_json()
                    assert err["type"] == "error"
                    assert err["code"] == "unauthorized"
                    assert expected_msg in err["message"]
                    with pytest.raises(WebSocketDisconnect) as exc_info:
                        ws.receive_text()
                    assert exc_info.value.code == 4001
            assert observed == []

            # 2. Valid auth frame -> auth_ok -> bidirectional opaque relay.
            with client.websocket_connect("/api/stream") as ws:
                ws.send_json({"type": "auth", "token": "frontend-secret"})
                assert ws.receive_json() == {"type": "auth_ok"}

                ws.send_json(
                    {
                        "type": "subscribe",
                        "sub_id": "s1",
                        "target": {"kind": "channel", "id": "ch_1"},
                        "after_seq": 0,
                    }
                )
                replay_evt = ws.receive_json()
                replay_end = ws.receive_json()
                assert replay_evt["type"] == "replay_event"
                assert replay_end == {"type": "replay_end", "sub_id": "s1", "last_seq": 1}

                ws.send_json({"type": "ping", "ts": 12345})
                assert ws.receive_json() == {"type": "pong", "ts": 12345}

            assert len(observed) == 1
            assert observed[0]["path"] == "/v3/stream"
            assert "?" not in observed[0]["path"]
            assert observed[0]["auth"] == "Bearer va-upstream-secret"
            assert all(json.loads(f).get("type") != "auth" for f in observed[0]["frames"])


def test_ws_stream_without_web_token_and_binary_frame_handling(tmp_path: Path) -> None:
    """Verify unset web_token supports immediate frames, optional auth, and clean 1003 on binary."""
    received_types: list[str] = []

    async def upstream_handler(ws: ServerConnection) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            received_types.append(msg["type"])
            if msg["type"] == "ping":
                await ws.send(json.dumps({"type": "pong", "ts": msg["ts"]}))

    with _LocalWSServer(upstream_handler) as srv:
        app = build_test_app(
            tmp_path / "ws_noauth.sqlite3",
            voltagent_base_url=f"http://127.0.0.1:{srv.port}",
            web_token=None,
        )
        with TestClient(app) as client:
            # Immediate ping without sending auth first -> preserved and relayed.
            with client.websocket_connect("/api/stream") as ws:
                ws.send_json({"type": "ping", "ts": 99})
                assert ws.receive_json() == {"type": "pong", "ts": 99}

            # Optional auth frame -> replies auth_ok and still relays subsequent frames.
            with client.websocket_connect("/api/stream") as ws:
                ws.send_json({"type": "auth", "token": ""})
                assert ws.receive_json() == {"type": "auth_ok"}
                ws.send_json({"type": "ping", "ts": 100})
                assert ws.receive_json() == {"type": "pong", "ts": 100}

            # Binary first frame -> rejected cleanly with unsupported_frame + 1003.
            with client.websocket_connect("/api/stream") as ws:
                ws.send_bytes(b"\x89PNG")
                err = ws.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "unsupported_frame"
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == 1003

            # Binary frame mid-stream -> rejected cleanly with unsupported_frame + 1003.
            with client.websocket_connect("/api/stream") as ws:
                ws.send_json({"type": "ping", "ts": 101})
                assert ws.receive_json() == {"type": "pong", "ts": 101}
                ws.send_bytes(b"\xde\xad\xbe\xef")
                err = ws.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "unsupported_frame"
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_text()
                assert exc_info.value.code == 1003

    assert received_types == ["ping", "ping", "ping"]


@pytest.mark.parametrize(
    ("upstream_code", "expected_client_code"),
    [
        (1000, 1000),
        (1001, 1001),
        (4001, 4001),
        (4003, 4003),
        (4008, 4008),
        (4010, 4010),
        (4099, 1011),
    ],
)
def test_ws_stream_forwards_standard_voltagent_close_codes(
    tmp_path: Path, upstream_code: int, expected_client_code: int
) -> None:
    """Forward standard VoltAgent close codes verbatim and map non-standard codes to 1011."""

    async def closing_handler(ws: ServerConnection) -> None:
        with suppress(Exception):
            await ws.recv()
        await ws.close(code=upstream_code, reason=f"code_{upstream_code}")

    with _LocalWSServer(closing_handler) as srv:
        app = build_test_app(
            tmp_path / f"ws_close_{upstream_code}.sqlite3",
            voltagent_base_url=f"http://127.0.0.1:{srv.port}",
            web_token=None,
        )
        with TestClient(app) as client, client.websocket_connect("/api/stream") as ws:
            ws.send_json({"type": "ping", "ts": 1})
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == expected_client_code


def test_ws_stream_upstream_http_401_handshake_rejection_closes_1011(tmp_path: Path) -> None:
    """Upstream HTTP 401 upgrade rejection sends upstream_unavailable and closes with 1011."""

    def reject_upgrade(_conn: ServerConnection, _req: WSRequest) -> WSResponse:
        return WSResponse(
            status_code=http.HTTPStatus.UNAUTHORIZED,
            reason_phrase="Unauthorized",
            headers=Headers(),
            body=b"unauthorized",
        )

    async def unused_handler(_ws: ServerConnection) -> None:
        return None

    with _LocalWSServer(unused_handler, process_request=reject_upgrade) as srv:
        app = build_test_app(
            tmp_path / "ws_401_handshake.sqlite3",
            voltagent_base_url=f"http://127.0.0.1:{srv.port}",
            voltagent_api_token="bad-upstream-token",
            web_token=None,
        )
        with TestClient(app) as client, client.websocket_connect("/api/stream") as ws:
            ws.send_json({"type": "ping", "ts": 1})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "upstream_unavailable"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == 1011


def test_ws_stream_reports_upstream_unavailable_and_closes_1011(tmp_path: Path) -> None:
    """When VoltAgent WS is unreachable, client receives upstream_unavailable error and 1011."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    app = build_test_app(
        tmp_path / "ws_unavail.sqlite3",
        voltagent_base_url=f"http://127.0.0.1:{unused_port}",
        web_token=None,
    )
    with TestClient(app) as client, client.websocket_connect("/api/stream") as ws:
        ws.send_json({"type": "ping", "ts": 1})
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["code"] == "upstream_unavailable"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == 1011


def test_ws_authenticate_timeout_closes_with_4001() -> None:
    """Verify authenticate_websocket enforces timeout, sends diagnostic error, and closes 4001."""
    mini = FastAPI()
    settings = KapySettings(web_token=SecretStr("expected-token"))

    @mini.websocket("/ws-timeout")
    async def _ws_timeout(websocket: WebSocket) -> None:
        ok, _frames = await authenticate_websocket(
            websocket,
            settings,
            auth_timeout_seconds=0.05,
        )
        assert ok is False

    with TestClient(mini) as client, client.websocket_connect("/ws-timeout") as ws:
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["code"] == "unauthorized"
        assert "timed out" in err["message"].lower()
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == 4001
