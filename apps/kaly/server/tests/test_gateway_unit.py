"""Local unit tests for ``kaly.gateway`` (zero external services required).

Covers:
- Constant-time Bearer auth (``verify_bearer_token``, ``require_gateway_auth``,
  ``authenticate_ws_upgrade`` rejecting query params and closing with ``4001``).
- Canonical exception-to-HTTP translation (``TombstonedError -> 410`` before
  ``ConflictError -> 409``, ``FencingError -> 409``, ``NotFoundError -> 404``,
  ``ForbiddenError -> 403``, ``ValueError -> 422``, ``StorageError -> 500``,
  ``GatewayHTTPError``, and custom Pydantic v2 ``ValueError`` validators inside
  ``RequestValidationError`` returning HTTP ``422`` instead of ``500``).
- Independent JSON wire fixtures for ``MachineRpcRequest`` /
  ``MachineRpcResponse`` / ``MachineRpcError``, ``UnconfiguredMachineCommandDispatcher``
  (``503``), and ``RedisMachineCommandDispatcher`` (success, ``504`` timeout,
  worker error propagation, base64 upload/download & ``413`` size guard).
- ``WS /v3/stream`` subscribe frame parser, deterministic pubsub pump error/EOF/overflow
  sentinel handling, deterministic ``4008 slow_consumer`` outbound-queue overflow,
  and ``GatewayStreamRegistry`` Prometheus gauge rendering.
- ``/healthz``, ``/readyz`` (200 vs 503 degraded), ``/metrics``, and
  HMAC-signed ``PUT|GET /v3/artifacts/blob/{token}`` (exempt from Bearer auth).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator
from starlette.websockets import WebSocketDisconnect, WebSocketState

from kaly.gateway import (
    MACHINE_RPC_REQUEST_QUEUE,
    WS_CLOSE_GOING_AWAY,
    WS_CLOSE_SLOW_CONSUMER,
    WS_CLOSE_UNAUTHORIZED,
    GatewayDependencies,
    GatewayHTTPError,
    GatewayStreamRegistry,
    MachineRpcError,
    MachineRpcRequest,
    MachineRpcResponse,
    RedisMachineCommandDispatcher,
    UnconfiguredMachineCommandDispatcher,
    create_gateway_router,
    machine_rpc_reply_key,
    register_exception_handlers,
    register_gateway,
)
from kaly.gateway.auth import authenticate_ws_upgrade, verify_bearer_token
from kaly.gateway.schemas import ChannelMemberInput
from kaly.gateway.stream import (
    _PUMP_CLOSED,
    _PUMP_ERROR,
    _PUMP_OVERFLOW,
    ParsedSubscribe,
    _PubSubStream,
    _pump_pubsub_to_stream,
    _StreamConnection,
    parse_subscribe_frame,
    parse_subscribe_target,
)
from kaly.spi.plumbing import KalyMetrics, render_prometheus_metrics
from kaly.spi.standalone import LocalFsArtifactStore
from kaly.storage.errors import (
    ConflictError,
    FencingError,
    ForbiddenError,
    NotFoundError,
    StorageError,
    TombstonedError,
)


class _StubPingDB:
    def __init__(self, *, healthy: bool = True, fail_exc: Exception | None = None) -> None:
        self._healthy = healthy
        self._fail_exc = fail_exc

    async def ping(self) -> bool:
        if self._fail_exc is not None:
            raise self._fail_exc
        return self._healthy


class _StubRawRedis:
    """In-memory async Redis list stub for ``RedisMachineCommandDispatcher`` unit tests."""

    def __init__(self) -> None:
        self.lists: dict[str, deque[str]] = {}
        self.on_rpush: Any = None

    async def rpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, deque()).append(value)
        if self.on_rpush is not None:
            await self.on_rpush(key, value)
        return len(self.lists[key])

    async def blpop(
        self,
        keys: list[str],
        timeout: float = 0,  # noqa: ASYNC109
    ) -> tuple[str, str] | None:
        for key in keys:
            bucket = self.lists.get(key)
            if bucket:
                return key, bucket.popleft()
        await asyncio.sleep(min(timeout, 0.01))
        for key in keys:
            bucket = self.lists.get(key)
            if bucket:
                return key, bucket.popleft()
        return None

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.lists:
                del self.lists[key]
                removed += 1
        return removed


class _StubRedisClient:
    def __init__(self, *, healthy: bool = True, fail_exc: Exception | None = None) -> None:
        self.raw = _StubRawRedis()
        self._healthy = healthy
        self._fail_exc = fail_exc

    async def ping(self) -> bool:
        if self._fail_exc is not None:
            raise self._fail_exc
        return self._healthy


class _StubPubSub:
    """Deterministic async pubsub stub yielding scripted messages or raising an error."""

    def __init__(
        self,
        messages: list[dict[str, Any]],
        *,
        raise_after: Exception | None = None,
    ) -> None:
        self._messages = list(messages)
        self._raise_after = raise_after

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        for msg in self._messages:
            yield msg
        if self._raise_after is not None:
            raise self._raise_after


class _BlockingStubWebSocket:
    """Deterministic stub WebSocket for testing ``_StreamConnection`` backpressure."""

    def __init__(self, *, send_gate: asyncio.Event) -> None:
        self.application_state = WebSocketState.CONNECTED
        self.sent_frames: list[dict[str, Any]] = []
        self.closed_with: list[tuple[int, str]] = []
        self.first_send_started = asyncio.Event()
        self._send_gate = send_gate
        self._disconnect_event = asyncio.Event()

    async def send_json(self, data: dict[str, Any]) -> None:
        self.first_send_started.set()
        await self._send_gate.wait()
        self.sent_frames.append(data)

    async def receive(self) -> dict[str, Any]:
        await self._disconnect_event.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with.append((code, reason))
        self.application_state = WebSocketState.DISCONNECTED
        self._disconnect_event.set()


# ---------------------------------------------------------------------------
# 1. Auth & Error Translation
# ---------------------------------------------------------------------------


def test_verify_bearer_token_open_and_strict_modes() -> None:
    assert verify_bearer_token(None, None) is True
    assert verify_bearer_token(None, "") is True
    assert verify_bearer_token("Bearer secret-123", "secret-123") is True
    assert verify_bearer_token("bearer secret-123", "secret-123") is True
    assert verify_bearer_token("Bearer wrong", "secret-123") is False
    assert verify_bearer_token("Basic secret-123", "secret-123") is False
    assert verify_bearer_token(None, "secret-123") is False
    assert verify_bearer_token("Bearer", "secret-123") is False


def test_authenticate_ws_upgrade_checks_header_only_and_closes_4001() -> None:
    app = FastAPI()

    @app.websocket("/ws-auth")
    async def _ws(websocket: WebSocket) -> None:
        ok = await authenticate_ws_upgrade(websocket, "top-secret")
        if not ok:
            return
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close()

    with TestClient(app) as client:
        # Query-string token MUST NOT authenticate (LD-1).
        with client.websocket_connect("/ws-auth?token=top-secret") as ws:
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "unauthorized"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED

        # Valid Authorization header succeeds.
        with client.websocket_connect(
            "/ws-auth", headers={"Authorization": "Bearer top-secret"}
        ) as ws:
            assert ws.receive_json() == {"ok": True}


class _CustomValidatorModel(BaseModel):
    value: str

    @field_validator("value")
    @classmethod
    def _reject_bad(cls, v: str) -> str:
        if v == "boom":
            raise ValueError("custom validator boom")
        return v


def test_register_exception_handlers_maps_domain_and_custom_pydantic_errors() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/not-found")
    async def _nf() -> None:
        raise NotFoundError("missing", details={"id": "x"})

    @app.get("/forbidden")
    async def _fb() -> None:
        raise ForbiddenError("denied", code="cross_namespace_forbidden")

    @app.get("/tombstoned")
    async def _tb() -> None:
        raise TombstonedError("gone", details={"scope_id": "rg_1"})

    @app.get("/fencing")
    async def _fe() -> None:
        raise FencingError("stale token")

    @app.get("/conflict")
    async def _cf() -> None:
        raise ConflictError("archived", code="channel_retired")

    @app.get("/value")
    async def _ve() -> None:
        raise ValueError("bad input")

    @app.get("/storage")
    async def _se() -> None:
        raise StorageError("db boom")

    @app.get("/custom")
    async def _gw() -> None:
        raise GatewayHTTPError(
            413, "payload_too_large", "too big", details={"max": 10}, headers={"X-Test": "1"}
        )

    @app.post("/members-validate")
    async def _validate_member(body: ChannelMemberInput) -> dict[str, Any]:
        return body.model_dump()

    @app.post("/custom-validator")
    async def _validate_custom(body: _CustomValidatorModel) -> dict[str, Any]:
        return body.model_dump()

    with TestClient(app) as client:
        r_nf = client.get("/not-found")
        assert r_nf.status_code == 404
        assert r_nf.json() == {"code": "not_found", "message": "missing", "details": {"id": "x"}}

        r_fb = client.get("/forbidden")
        assert r_fb.status_code == 403
        assert r_fb.json()["code"] == "cross_namespace_forbidden"

        # TombstonedError subclasses ConflictError -> MUST return 410, never 409!
        r_tb = client.get("/tombstoned")
        assert r_tb.status_code == 410
        assert r_tb.json()["code"] == "tombstoned"

        r_fe = client.get("/fencing")
        assert r_fe.status_code == 409
        assert r_fe.json()["code"] == "fencing_token_mismatch"

        r_cf = client.get("/conflict")
        assert r_cf.status_code == 409
        assert r_cf.json()["code"] == "channel_retired"

        r_ve = client.get("/value")
        assert r_ve.status_code == 422
        assert r_ve.json() == {"code": "validation_error", "message": "bad input"}

        r_se = client.get("/storage")
        assert r_se.status_code == 500
        assert r_se.json()["code"] == "storage_error"

        r_gw = client.get("/custom")
        assert r_gw.status_code == 413
        assert r_gw.headers["x-test"] == "1"
        assert r_gw.json()["details"] == {"max": 10}

        # Missing required fields -> JSON-encoded 422 validation_error, NEVER HTTP 500!
        r_pyd = client.post("/members-validate", json={"role": "member"})
        assert r_pyd.status_code == 422
        pyd_body = r_pyd.json()
        assert pyd_body["code"] == "validation_error"
        assert isinstance(pyd_body["details"]["errors"], list)
        assert len(pyd_body["details"]["errors"]) >= 1
        assert "actor_id" in json.dumps(pyd_body["details"]["errors"])

        # Custom Pydantic v2 @field_validator ValueError puts a raw ValueError in ctx.error;
        # jsonable_encoder MUST serialize it cleanly as HTTP 422, NEVER HTTP 500!
        r_val = client.post("/custom-validator", json={"value": "boom"})
        assert r_val.status_code == 422
        val_body = r_val.json()
        assert val_body["code"] == "validation_error"
        assert "custom validator boom" in json.dumps(val_body["details"]["errors"])


@pytest.mark.parametrize("role", ["member", "moderator", "observer"])
def test_channel_member_input_requires_explicit_actor_kind_and_id(role: str) -> None:
    """``ChannelMemberInput`` requires explicit ``actor_kind`` & ``actor_id`` (no shims)."""
    parsed = ChannelMemberInput.model_validate(
        {"actor_kind": "thread", "actor_id": "th_1", "role": role, "auto_wake": None}
    )
    assert parsed.actor_kind == "thread"
    assert parsed.actor_id == "th_1"
    assert parsed.role == role

    with pytest.raises(ValueError):
        ChannelMemberInput.model_validate({"member_id": "actor_1", "role": role})


def test_standalone_create_gateway_router_fallback_binds_http_and_ws_deps() -> None:
    """Direct ``app.include_router(create_gateway_router(deps))`` works without ``app.state``."""
    deps = GatewayDependencies(
        database=_StubPingDB(healthy=True),  # type: ignore[arg-type]
        redis=_StubRedisClient(healthy=True),  # type: ignore[arg-type]
        api_token="standalone-secret",
    )

    # 1. Cold HTTP app (no app.state.gateway_deps): exercises HTTP fallback binding.
    http_app = FastAPI()
    http_app.include_router(create_gateway_router(deps))
    register_exception_handlers(http_app)
    assert getattr(http_app.state, "gateway_deps", None) is None

    with TestClient(http_app) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json()["status"] == "ok"

        unauth = client.get("/v3/resource-groups/rg_x")
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "unauthorized"

    # 2. Separate cold WS app (no app.state.gateway_deps): exercises WS HTTPConnection fallback.
    ws_app = FastAPI()
    ws_app.include_router(create_gateway_router(deps))
    register_exception_handlers(ws_app)
    assert getattr(ws_app.state, "gateway_deps", None) is None

    with TestClient(ws_app) as ws_client, ws_client.websocket_connect("/v3/stream") as ws:
        err = ws.receive_json()
        assert err["type"] == "error"
        assert err["code"] == "unauthorized"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED


# ---------------------------------------------------------------------------
# 2. MachineCommandDispatcher (Independent Wire Fixtures, Redis RPC, 503)
# ---------------------------------------------------------------------------


def test_machine_rpc_wire_json_fixtures_and_validation() -> None:
    """Assert serialized wire JSON and independent Worker payloads against explicit fixtures."""
    req = MachineRpcRequest(
        request_id="mrpc_1",
        method="exec_machine",
        payload={"machine_id": "m_1", "cmd": "echo hi"},
        timeout_seconds=15.0,
        created_at_epoch=1700000000.5,
    )
    assert json.loads(req.to_json()) == {
        "request_id": "mrpc_1",
        "method": "exec_machine",
        "payload": {"machine_id": "m_1", "cmd": "echo hi"},
        "timeout_seconds": 15.0,
        "created_at_epoch": 1700000000.5,
    }
    assert machine_rpc_reply_key("mrpc_1") == "kaly:machine_rpc:reply:mrpc_1"

    # Independent Worker-produced JSON fixture -> MachineRpcRequest.from_json
    raw_req_fixture = json.dumps(
        {
            "request_id": "mrpc_ext_9",
            "method": "keep_awake",
            "payload": {"machine_id": "m_9", "duration_seconds": 120},
            "timeout_seconds": 30.0,
            "created_at_epoch": 1700001234.0,
        }
    )
    parsed_req = MachineRpcRequest.from_json(raw_req_fixture)
    assert parsed_req.request_id == "mrpc_ext_9"
    assert parsed_req.method == "keep_awake"
    assert parsed_req.payload == {"machine_id": "m_9", "duration_seconds": 120}

    # Error response serialization matches independent wire schema.
    err = MachineRpcError(
        status_code=404,
        code="machine_lost",
        message="Container vanished",
        details={"machine_id": "m_1"},
    )
    resp_err = MachineRpcResponse(request_id="mrpc_1", ok=False, result=None, error=err)
    assert json.loads(resp_err.to_json()) == {
        "request_id": "mrpc_1",
        "ok": False,
        "result": None,
        "error": {
            "status_code": 404,
            "code": "machine_lost",
            "message": "Container vanished",
            "details": {"machine_id": "m_1"},
        },
    }
    assert resp_err.to_dict()["error"] == {
        "status_code": 404,
        "code": "machine_lost",
        "message": "Container vanished",
        "details": {"machine_id": "m_1"},
    }

    # Independent Worker success & error JSON replies -> MachineRpcResponse.from_json
    ok_fixture = '{"request_id":"mrpc_2","ok":true,"result":{"exit_code":0,"stdout":"ok"}}'
    parsed_ok = MachineRpcResponse.from_json(ok_fixture)
    assert parsed_ok.ok is True
    assert parsed_ok.result == {"exit_code": 0, "stdout": "ok"}
    assert parsed_ok.error is None

    err_fixture = (
        '{"request_id":"mrpc_3","ok":false,"error":'
        '{"status_code":410,"code":"machine_lost","message":"gone"}}'
    )
    parsed_err = MachineRpcResponse.from_json(err_fixture)
    assert parsed_err.ok is False
    assert parsed_err.error == MachineRpcError(
        status_code=410, code="machine_lost", message="gone", details={}
    )
    assert parsed_err.error is not None
    assert "details" not in parsed_err.error.to_dict()

    # Invalid method or malformed JSON raises ValueError (ValidationError).
    with pytest.raises(ValueError, match="method"):
        MachineRpcRequest.from_json('{"request_id":"x","method":"invalid_op"}')
    with pytest.raises(ValueError):
        MachineRpcResponse.from_json("not-json")


async def test_unconfigured_machine_dispatcher_raises_503_for_all_methods() -> None:
    dispatcher = UnconfiguredMachineCommandDispatcher()
    call_factories: list[Callable[[], Any]] = [
        lambda: dispatcher.create_machine(
            resource_group_id="rg_1", namespace="default", backend_type="docker"
        ),
        lambda: dispatcher.exec_machine(
            machine_id="m_1", machine_ref="ref", backend_type="docker", cmd="ls"
        ),
        lambda: dispatcher.list_files(machine_id="m_1", machine_ref="ref", backend_type="docker"),
        lambda: dispatcher.read_file(
            machine_id="m_1", machine_ref="ref", backend_type="docker", path="/a"
        ),
        lambda: dispatcher.write_file(
            machine_id="m_1", machine_ref="ref", backend_type="docker", path="/a", content="x"
        ),
        lambda: dispatcher.upload_file(
            machine_id="m_1", machine_ref="ref", backend_type="docker", path="/a", content=b"x"
        ),
        lambda: dispatcher.download_file(
            machine_id="m_1", machine_ref="ref", backend_type="docker", path="/a"
        ),
        lambda: dispatcher.keep_awake(
            machine_id="m_1", machine_ref="ref", backend_type="docker", duration_seconds=60
        ),
        lambda: dispatcher.create_snapshot(
            machine_id="m_1", machine_ref="ref", backend_type="docker"
        ),
        lambda: dispatcher.delete_snapshot(snapshot_id="snap_1"),
        lambda: dispatcher.retire_machine(
            machine_id="m_1", machine_ref="ref", backend_type="docker"
        ),
        lambda: dispatcher.fork_machine(
            source_machine_id="m_1",
            source_machine_ref="ref",
            source_backend_type="docker",
            target_resource_group_id="rg_1",
            target_namespace="default",
            target_machine_id="m_2",
        ),
        lambda: dispatcher.detach_machine(
            machine_id="m_1", machine_ref="ref", backend_type="ssh"
        ),
        lambda: dispatcher.process_operation(
            machine_id="m_1", machine_ref="ref", backend_type="docker", action="list"
        ),
        lambda: dispatcher.list_backends(),
    ]
    for factory in call_factories:
        with pytest.raises(GatewayHTTPError) as exc_info:
            await factory()
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "machine_worker_unavailable"


async def test_redis_machine_dispatcher_success_error_timeout_and_binary_limits() -> None:
    stub_redis = _StubRedisClient()
    dispatcher = RedisMachineCommandDispatcher(
        stub_redis,  # type: ignore[arg-type]
        default_timeout_seconds=0.05,
        max_binary_bytes=16,
    )

    # 1. Timeout -> 504 machine_rpc_timeout
    with pytest.raises(GatewayHTTPError) as exc_timeout:
        await dispatcher.list_files(machine_id="m_1", machine_ref="ref", backend_type="docker")
    assert exc_timeout.value.status_code == 504
    assert exc_timeout.value.code == "machine_rpc_timeout"

    # 2. Structured worker error propagation & upload/download binary roundtrip.
    seen_requests: list[MachineRpcRequest] = []

    async def _worker_responder(queue: str, raw: str) -> None:
        assert queue == MACHINE_RPC_REQUEST_QUEUE
        req = MachineRpcRequest.from_json(raw)
        seen_requests.append(req)
        reply_key = machine_rpc_reply_key(req.request_id)
        if req.method == "exec_machine":
            reply = MachineRpcResponse(
                request_id=req.request_id,
                ok=False,
                error=MachineRpcError(
                    status_code=410,
                    code="machine_lost",
                    message="VM gone",
                    details={"ref": req.payload["machine_ref"]},
                ),
            )
        elif req.method == "upload_file":
            decoded = base64.b64decode(req.payload["content_b64"])
            reply = MachineRpcResponse(
                request_id=req.request_id,
                ok=True,
                result={"uploaded_bytes": len(decoded), "path": req.payload["path"]},
            )
        elif req.method == "download_file":
            raw_bytes = b"\x00\xffBIG" * 5 if req.payload["path"] == "/too_big" else b"\x00\x01ok"
            reply = MachineRpcResponse(
                request_id=req.request_id,
                ok=True,
                result={
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                    "content_type": "application/octet-stream",
                    "content_disposition": 'attachment; filename="ok.bin"',
                },
            )
        else:
            reply = MachineRpcResponse(request_id=req.request_id, ok=True, result={"ok": True})
        stub_redis.raw.lists.setdefault(reply_key, deque()).append(reply.to_json())

    stub_redis.raw.on_rpush = _worker_responder

    with pytest.raises(GatewayHTTPError) as exc_err:
        await dispatcher.exec_machine(
            machine_id="m_1", machine_ref="ref_1", backend_type="e2b", cmd="pwd"
        )
    assert exc_err.value.status_code == 410
    assert exc_err.value.code == "machine_lost"
    assert exc_err.value.details == {"ref": "ref_1"}

    # Upload within limit succeeds; exceeding 16 bytes fails with 413 without hitting Redis.
    up_ok = await dispatcher.upload_file(
        machine_id="m_1", machine_ref="ref_1", backend_type="docker", path="/f.bin", content=b"1234"
    )
    assert up_ok == {"uploaded_bytes": 4, "path": "/f.bin"}

    before_count = len(seen_requests)
    with pytest.raises(GatewayHTTPError) as exc_up_big:
        await dispatcher.upload_file(
            machine_id="m_1",
            machine_ref="ref_1",
            backend_type="docker",
            path="/big.bin",
            content=b"0" * 17,
        )
    assert exc_up_big.value.status_code == 413
    assert exc_up_big.value.code == "payload_too_large"
    assert len(seen_requests) == before_count

    # Download within limit succeeds; oversized download fails with 413.
    dl_ok = await dispatcher.download_file(
        machine_id="m_1", machine_ref="ref_1", backend_type="docker", path="/ok.bin"
    )
    assert dl_ok["content"] == b"\x00\x01ok"
    assert dl_ok["content_disposition"] == 'attachment; filename="ok.bin"'

    with pytest.raises(GatewayHTTPError) as exc_dl_big:
        await dispatcher.download_file(
            machine_id="m_1", machine_ref="ref_1", backend_type="docker", path="/too_big"
        )
    assert exc_dl_big.value.status_code == 413
    assert exc_dl_big.value.code == "payload_too_large"


# ---------------------------------------------------------------------------
# 3. Subscribe Frame Parsing, Stream Pump Resilience, Backpressure & Metrics
# ---------------------------------------------------------------------------


def test_parse_subscribe_frame_accepts_object_and_compact_targets() -> None:
    assert parse_subscribe_target({"kind": "channel", "id": "ch_1"}) == ("channel", "ch_1")
    assert parse_subscribe_target("thread:th_2") == ("thread", "th_2")
    assert parse_subscribe_target("resource_group:rg_3") == ("resource_group", "rg_3")

    parsed = parse_subscribe_frame(
        {
            "type": "subscribe",
            "sub_id": "s1",
            "target": "channel:ch_1",
            "after_seq": 5,
            "include_ephemeral": False,
            "include_execution_steps": True,
        }
    )
    assert parsed.sub_id == "s1"
    assert parsed.target_kind == "channel"
    assert parsed.target_id == "ch_1"
    assert parsed.after_seq == 5
    assert parsed.include_ephemeral is False
    assert parsed.include_execution_steps is True

    bad_cases: list[tuple[dict[str, Any], str]] = [
        ({"type": "subscribe", "target": "channel:ch_1"}, "sub_id"),
        ({"type": "subscribe", "sub_id": "s1", "target": "invalid:x"}, "target.kind"),
        (
            {"type": "subscribe", "sub_id": "s1", "target": "channel:ch_1", "after_seq": -1},
            "after_seq",
        ),
        (
            {"type": "subscribe", "sub_id": "s1", "target": "channel:ch_1", "after_seq": True},
            "after_seq",
        ),
    ]
    for bad_frame, expected_substr in bad_cases:
        with pytest.raises(ValueError, match=expected_substr):
            parse_subscribe_frame(bad_frame)


async def test_pubsub_pump_error_eof_and_overflow_terminate_cleanly_without_hanging() -> None:
    """Verify pubsub pump sentinel notifications for disconnect, EOF, and overflow."""
    deps = GatewayDependencies(
        database=_StubPingDB(),  # type: ignore[arg-type]
        redis=_StubRedisClient(),  # type: ignore[arg-type]
        ws_conn_queue_size=16,
    )
    sub = ParsedSubscribe(
        sub_id="s_unit",
        target_kind="channel",
        target_id="ch_1",
        after_seq=0,
        include_ephemeral=True,
        include_execution_steps=False,
    )

    # 1. Redis ConnectionError -> pushes _PUMP_ERROR and emits stream_interrupted (no hang).
    err_stream = _PubSubStream(max_items=2)
    err_pubsub = _StubPubSub(
        [{"type": "message", "channel": "ch:1", "data": '{"type":"live_event","seq":1}'}],
        raise_after=ConnectionError("redis reset"),
    )
    await _pump_pubsub_to_stream(err_pubsub, err_stream)
    assert err_stream.overflowed is False
    assert err_stream.error_reason is not None and "redis reset" in err_stream.error_reason

    conn_err = _StreamConnection(_BlockingStubWebSocket(send_gate=asyncio.Event()), deps)  # type: ignore[arg-type]
    seen_payloads: list[dict[str, Any]] = []
    async with asyncio.timeout(1.0):
        await conn_err._consume_live_stream(
            sub,
            err_stream,
            lambda _t, payload: seen_payloads.append(payload) or True,
        )
    assert seen_payloads == [{"type": "live_event", "seq": 1}]
    err_frame = conn_err._outbound.get_nowait()
    assert err_frame is not None
    assert err_frame["type"] == "error"
    assert err_frame["sub_id"] == "s_unit"
    assert err_frame["code"] == "stream_interrupted"

    # 2. Unexpected clean EOF -> pushes _PUMP_CLOSED and emits stream_interrupted.
    eof_stream = _PubSubStream(max_items=2)
    await _pump_pubsub_to_stream(_StubPubSub([]), eof_stream)
    sentinel = eof_stream.queue.get_nowait()
    assert sentinel is _PUMP_CLOSED
    eof_stream.queue.put_nowait(sentinel)

    conn_eof = _StreamConnection(_BlockingStubWebSocket(send_gate=asyncio.Event()), deps)  # type: ignore[arg-type]
    async with asyncio.timeout(1.0):
        await conn_eof._consume_live_stream(sub, eof_stream, lambda _t, _p: True)
    eof_frame = conn_eof._outbound.get_nowait()
    assert eof_frame is not None
    assert eof_frame["code"] == "stream_interrupted"

    # 3. Overflow when max_items=2 -> 3rd item sets overflowed=True and pushes _PUMP_OVERFLOW
    # into the reserved 3rd slot without blocking; consumer emits slow_subscription.
    ov_stream = _PubSubStream(max_items=2)
    ov_msgs = [
        {"type": "message", "channel": "ch:1", "data": json.dumps({"seq": i})} for i in range(4)
    ]
    await _pump_pubsub_to_stream(_StubPubSub(ov_msgs), ov_stream)
    assert ov_stream.overflowed is True
    items = [ov_stream.queue.get_nowait() for _ in range(3)]
    assert items[2] is _PUMP_OVERFLOW
    assert _PUMP_ERROR is not _PUMP_OVERFLOW

    conn_ov = _StreamConnection(_BlockingStubWebSocket(send_gate=asyncio.Event()), deps)  # type: ignore[arg-type]
    async with asyncio.timeout(1.0):
        await conn_ov._consume_live_stream(sub, ov_stream, lambda _t, _p: True)
    ov_frame = conn_ov._outbound.get_nowait()
    assert ov_frame is not None
    assert ov_frame["sub_id"] == "s_unit"
    assert ov_frame["code"] == "slow_subscription"


async def test_stream_connection_outbound_overflow_deterministically_closes_4008() -> None:
    """Deterministically fill ``_StreamConnection`` outbound queue -> ``4008 slow_consumer``."""
    send_gate = asyncio.Event()
    ws = _BlockingStubWebSocket(send_gate=send_gate)
    deps = GatewayDependencies(
        database=_StubPingDB(),  # type: ignore[arg-type]
        redis=_StubRedisClient(),  # type: ignore[arg-type]
        ws_conn_queue_size=1,
    )
    conn = _StreamConnection(ws, deps)  # type: ignore[arg-type]
    run_task = asyncio.create_task(conn.run())
    try:
        # Frame 1 is picked up by _writer_loop and blocks inside ws.send_json(send_gate).
        assert conn.enqueue_frame({"type": "pong", "ts": 1}) is True
        async with asyncio.timeout(1.0):
            await ws.first_send_started.wait()
        # Frame 2 fills the single remaining slot in _outbound (maxsize=1).
        assert conn.enqueue_frame({"type": "pong", "ts": 2}) is True
        # Frame 3 overflows _outbound -> deterministically triggers 4008 slow_consumer!
        assert conn.enqueue_frame({"type": "pong", "ts": 3}) is False

        async with asyncio.timeout(1.0):
            await run_task
        assert ws.closed_with == [(WS_CLOSE_SLOW_CONSUMER, "slow_consumer")]
        assert deps.stream_registry.active_connections == 0
    finally:
        send_gate.set()
        if not run_task.done():
            run_task.cancel()


async def test_gateway_stream_registry_tracks_metrics_and_closes_going_away() -> None:
    metrics = KalyMetrics()
    registry = GatewayStreamRegistry(metrics=metrics)
    closed: list[tuple[int, str]] = []

    class _FakeConn:
        async def close_with_code(self, code: int, reason: str) -> None:
            closed.append((code, reason))

    conn = _FakeConn()
    registry.register_connection(conn)  # type: ignore[arg-type]
    registry.on_subscription_added()
    registry.on_subscription_added()
    assert registry.active_connections == 1
    assert registry.active_subscriptions == 2
    active_body, _ = render_prometheus_metrics(metrics)
    assert "kaly_ws_active_subscriptions 2.0" in active_body.decode("utf-8")

    count = await registry.close_all_going_away()
    assert count == 1
    assert closed == [(WS_CLOSE_GOING_AWAY, "going_away")]

    registry.on_subscription_removed()
    registry.on_subscription_removed()
    registry.unregister_connection(conn)  # type: ignore[arg-type]
    assert registry.active_connections == 0
    assert registry.active_subscriptions == 0
    zero_body, _ = render_prometheus_metrics(metrics)
    assert "kaly_ws_active_subscriptions 0.0" in zero_body.decode("utf-8")


# ---------------------------------------------------------------------------
# 4. Ops Endpoints (/healthz, /readyz, /metrics) & Artifact Blobs
# ---------------------------------------------------------------------------


def test_ops_endpoints_and_hmac_artifact_blob_routes(tmp_path: Path) -> None:
    store = LocalFsArtifactStore(
        data_dir=tmp_path,
        base_url="http://testserver",
        signing_secret="artifact-hmac-secret",
    )
    db = _StubPingDB(healthy=True)
    redis = _StubRedisClient(healthy=True)
    deps = GatewayDependencies(
        database=db,  # type: ignore[arg-type]
        redis=redis,  # type: ignore[arg-type]
        artifact_store=store,
        api_token="gateway-secret-token",
        max_artifact_bytes=32,
    )
    app = FastAPI()
    register_gateway(app, deps)

    with TestClient(app) as client:
        # Ops endpoints are unauthenticated.
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json()["status"] == "ok"
        assert hz.json()["api_version"] == "v3"

        rz = client.get("/readyz")
        assert rz.status_code == 200
        assert rz.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}

        # Degraded PG or Redis flips /readyz -> 503.
        db._healthy = False
        rz_bad_db = client.get("/readyz")
        assert rz_bad_db.status_code == 503
        assert rz_bad_db.json()["status"] == "not_ready"
        db._healthy = True
        redis._fail_exc = RuntimeError("redis down")
        rz_bad_redis = client.get("/readyz")
        assert rz_bad_redis.status_code == 503
        redis._fail_exc = None

        # /metrics exposes Prometheus text format.
        m_resp = client.get("/metrics")
        assert m_resp.status_code == 200
        assert "kaly_ws_active_subscriptions" in m_resp.text

        # Protected /v3/* route fails 401 without Bearer token.
        unauth = client.get("/v3/resource-groups/rg_1")
        assert unauth.status_code == 401
        assert unauth.headers["www-authenticate"] == "Bearer"
        assert unauth.json()["code"] == "unauthorized"

        # /v3/artifacts/blob/{token} is EXEMPT from Bearer auth and uses HMAC token verification.
        issued = asyncio.run(
            store.issue_upload_url(
                namespace="ns_art",
                resource_group_id="rg_art",
                filename="notes.txt",
                mime="text/plain",
            )
        )
        up_token = issued["token"]
        artifact_uri = issued["artifact_uri"]

        # Oversized upload rejected with 413.
        too_big = client.put(f"/v3/artifacts/blob/{up_token}", content=b"x" * 64)
        assert too_big.status_code == 413

        # Tampered token rejected with 403.
        bad_sig = client.put(f"/v3/artifacts/blob/{up_token}tamper", content=b"hello")
        assert bad_sig.status_code == 403

        # Valid upload persists immutable blob (201), duplicate upload fails with 409.
        up_ok = client.put(f"/v3/artifacts/blob/{up_token}", content=b"hello artifact!")
        assert up_ok.status_code == 201
        meta = up_ok.json()
        assert meta["artifact_uri"] == artifact_uri
        assert meta["size"] == len(b"hello artifact!")

        dup = client.put(f"/v3/artifacts/blob/{up_token}", content=b"overwrite")
        assert dup.status_code == 409
        assert dup.json()["code"] == "duplicate_artifact"

        # Upload token cannot be used for GET download (403 action mismatch).
        wrong_act = client.get(f"/v3/artifacts/blob/{up_token}")
        assert wrong_act.status_code == 403

        # Valid download token streams exact bytes + headers without Bearer auth.
        dl_url = asyncio.run(
            store.issue_download_url(namespace="ns_art", artifact_uri=artifact_uri)
        )
        dl_path = dl_url.removeprefix("http://testserver")
        dl_resp = client.get(dl_path)
        assert dl_resp.status_code == 200
        assert dl_resp.content == b"hello artifact!"
        assert dl_resp.headers["content-type"].startswith("text/plain")
        assert 'filename="notes.txt"' in dl_resp.headers["content-disposition"]
        assert dl_resp.headers["etag"] == f'"{meta["sha256"]}"'

        # Non-local / unconfigured artifact_store returns 404.
        deps.artifact_store = None
        assert client.get(dl_path).status_code == 404
        assert (
            json.loads(client.put(f"/v3/artifacts/blob/{up_token}", content=b"a").text)["code"]
            == "not_found"
        )
