"""Live HTTP contract compatibility tests against N3 Kapy internal wire schemas.

Validates exact round-trip JSON compatibility with Kapy's ``WakeAdmissionRequest``,
``WakeAdmissionResponse``, ``ActorCallbackRequest``, and ``ActorCallbackResponse``
wire formats over a real loopback TCP HTTP server without importing ``kapy.*``
anywhere in ``packages/kapy_integration/src/**``.
"""

from __future__ import annotations

import ast
import json
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from kaly.egress.router import (
    DeliveryResult,
    serialize_channel_message,
    serialize_send_message_response,
)
from kaly.member.service import (
    serialize_channel_member_summary,
    serialize_member_callback,
    serialize_member_channel,
)
from kaly.spi import (
    AdmissionDeniedError,
    AdmissionRequest,
    AdmissionTransientError,
    StreamingModelGateway,
)
from kaly.storage.models import (
    Channel,
    ChannelMember,
    ChannelMessage,
    MemberCallback,
    MemberCallbackDelivery,
)
from kaly.worker.member_callbacks import serialize_member_callback_event
from kapy_integration import (
    KapyIntegrationAdapter,
    KapyIntegrationSettings,
    build_adapter,
)

from .conftest import spy_owned_async_clients

INTERNAL_TOKEN = "live-contract-kapy-internal-token"
UPSTREAM_LLM_KEY = "sk-live-contract-upstream-key-123456"


class _N3WakeAdmissionRequest(BaseModel):
    """Exact mirror of N3's WakeAdmissionRequest (extra='forbid' catches wire drift)."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = "default"
    resource_group_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    profile_id: str | None = None
    last_config_hash: str | None = None
    purpose: Literal["wake", "renew"] = "wake"


class _N3WakeAdmissionResponse(BaseModel):
    """Exact mirror of N3's WakeAdmissionResponse."""

    model_config = ConfigDict(extra="forbid")

    config_hash: str
    runtime_config: dict[str, Any]
    ephemeral_credentials: dict[str, Any]
    expires_at_epoch: float
    snapshot_ref: str | None = None


class _N3ActorCallbackRequest(BaseModel):
    """Exact mirror of N3's ActorCallbackRequest (extra='forbid' catches wire drift)."""

    model_config = ConfigDict(extra="forbid")

    event_type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    event_id: str | None = None
    idempotency_key: str | None = None


class _N3ActorCallbackResponse(BaseModel):
    """Exact mirror of N3's ActorCallbackResponse."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["accepted"] = "accepted"
    event_type: str
    idempotency_key: str | None = None


def _extract_class_fields_via_ast(schema_path: Path, class_name: str) -> set[str]:
    tree = ast.parse(schema_path.read_text(encoding="utf-8"), filename=str(schema_path))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            fields: set[str] = set()
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    if item.target.id == "model_config":
                        continue
                    fields.add(item.target.id)
            return fields
    raise AssertionError(f"Class {class_name} not found in {schema_path}")


def test_wire_mirror_models_match_n3_kapy_schemas_file() -> None:
    """Cross-check test wire mirrors against apps/kapy/backend schemas.py via AST (no import)."""
    repo_root = Path(__file__).resolve().parents[3]
    kapy_schemas = repo_root / "apps" / "kapy" / "backend" / "src" / "kapy" / "api" / "schemas.py"
    assert kapy_schemas.is_file()

    assert _extract_class_fields_via_ast(kapy_schemas, "WakeAdmissionRequest") == set(
        _N3WakeAdmissionRequest.model_fields.keys()
    )
    assert _extract_class_fields_via_ast(kapy_schemas, "WakeAdmissionResponse") == set(
        _N3WakeAdmissionResponse.model_fields.keys()
    )
    assert _extract_class_fields_via_ast(kapy_schemas, "ActorCallbackRequest") == set(
        _N3ActorCallbackRequest.model_fields.keys()
    )
    assert _extract_class_fields_via_ast(kapy_schemas, "ActorCallbackResponse") == set(
        _N3ActorCallbackResponse.model_fields.keys()
    )


def test_member_plane_sdk_models_match_kaly_server_wire_serializers() -> None:
    """Invoke live Kaly runtime serializers and verify parity with kaly_member Pydantic models."""
    repo_root = Path(__file__).resolve().parents[3]
    sdk_models = repo_root / "packages" / "kaly_member" / "src" / "kaly_member" / "models.py"
    assert sdk_models.is_file()

    ts = datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC)
    ch = Channel(
        channel_id="ch_contract",
        resource_group_id="rg_contract",
        namespace="default",
        status="active",
        dispatch_policy="targeted",
        default_responder="bot:b1",
        last_seq=1,
        created_at=ts,
        updated_at=ts,
    )
    mem = ChannelMember(
        channel_id="ch_contract",
        actor_kind="bot",
        actor_id="b1",
        role="member",
        auto_wake=True,
        last_consumed_seq=0,
    )
    msg = ChannelMessage(
        message_id="msg_contract",
        channel_id="ch_contract",
        seq=1,
        from_kind="user",
        from_id="u1",
        from_display_name="Alice",
        to_members=["bot:b1"],
        reply_to=None,
        stream_id="str_1",
        hop_count=0,
        woken_members=["bot:b1"],
        body_text="hello",
        attachments_json=[],
        metadata_json={},
        created_at=ts,
    )
    cb = MemberCallback(
        namespace="default",
        actor_kind="bot",
        actor_id="b1",
        target_url="https://example.com/hook",
        mode="wake",
        channel_ids=["ch_contract"],
        created_at=ts,
        updated_at=ts,
    )
    cb_dlv = MemberCallbackDelivery(
        delivery_id="cbk_contract",
        namespace="default",
        actor_kind="bot",
        actor_id="b1",
        channel_id="ch_contract",
        channel_message_id="msg_contract",
        trigger="wake",
        status="delivering",
        attempts=1,
        next_attempt_at=ts,
        created_at=ts,
        updated_at=ts,
    )
    dlv_result = DeliveryResult(message=msg, created=True, woken_members=("bot:b1",))

    msg_fields = _extract_class_fields_via_ast(sdk_models, "MessageEnvelope")
    assert (msg_fields - {"from_actor"}) | {"from"} == set(serialize_channel_message(msg).keys())
    assert _extract_class_fields_via_ast(sdk_models, "JoinedChannel") == set(
        serialize_member_channel(ch, mem).keys()
    )
    assert _extract_class_fields_via_ast(sdk_models, "ChannelMemberSummary") == set(
        serialize_channel_member_summary(mem).keys()
    )
    assert _extract_class_fields_via_ast(sdk_models, "SendMessageResponse") == set(
        serialize_send_message_response(dlv_result).keys()
    )
    assert _extract_class_fields_via_ast(sdk_models, "MemberCallbackConfig") == set(
        serialize_member_callback(cb).keys()
    )
    assert _extract_class_fields_via_ast(sdk_models, "WebhookEventEnvelope") == set(
        serialize_member_callback_event(cb_dlv, msg).keys()
    )


async def test_live_loopback_http_server_end_to_end_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise build_adapter() over a real loopback TCP HTTP server with exact N3 wire schemas."""
    state: dict[str, Any] = {
        "admission_requests": [],
        "callback_requests": [],
        "llm_requests": [],
        "flaky_503_remaining": 1,
        "base_url": "",
    }

    class _KapyAndLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_length)

            if self.path == "/v1/chat/completions":
                parsed_llm = json.loads(raw_body.decode("utf-8"))
                state["llm_requests"].append(
                    {
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": parsed_llm,
                    }
                )
                if parsed_llm.get("stream"):
                    sse = (
                        b'data: {"choices":[{"delta":{"content":"Live "},'
                        b'"finish_reason":null}]}\n\n'
                        b'data: {"choices":[{"delta":{"content":"OK"},'
                        b'"finish_reason":"stop"}]}\n\n'
                        b'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2,'
                        b'"total_tokens":6}}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return

                self._send_json(
                    200,
                    {
                        "choices": [
                            {
                                "message": {"role": "assistant", "content": "Live loopback reply"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                    },
                )
                return

            # All /internal/kaly/* routes enforce fail-closed X-Kapy-Internal-Token
            if self.headers.get("X-Kapy-Internal-Token") != INTERNAL_TOKEN:
                self._send_json(
                    401,
                    {"code": "unauthorized", "detail": "Invalid or missing internal token"},
                )
                return

            if self.path == "/internal/kaly/wake-admission":
                try:
                    req_model = _N3WakeAdmissionRequest.model_validate_json(raw_body)
                except ValidationError as exc:
                    self._send_json(422, {"detail": exc.errors()})
                    return

                state["admission_requests"].append(req_model.model_dump())

                if req_model.profile_id == "agt_flaky" and state["flaky_503_remaining"] > 0:
                    state["flaky_503_remaining"] -= 1
                    self._send_json(
                        503,
                        {"code": "secret_resolution_failed", "detail": "transient vault hiccup"},
                    )
                    return

                if req_model.profile_id == "agt_archived":
                    self._send_json(
                        403,
                        {"code": "agent_archived", "detail": "Agent 'agt_archived' is archived"},
                    )
                    return

                if req_model.profile_id == "agt_missing":
                    self._send_json(
                        404,
                        {"code": "agent_not_found", "detail": "Agent 'agt_missing' not found"},
                    )
                    return

                llm_base_url = f"{state['base_url']}/v1"
                resp_model = _N3WakeAdmissionResponse(
                    config_hash="sha256:live-contract-v1",
                    runtime_config={
                        "agent_id": req_model.profile_id,
                        "agent_name": "live-assistant",
                        "model": "gpt-5",
                        "harness": "pydantic_ai",
                        "system_prompt": "Be concise.",
                        "tool_policies": {"exec": "allow"},
                        "mcp_servers": [],
                        "provider": {
                            "id": "prov_live",
                            "name": "live-openai",
                            "kind": "openai_compatible",
                            "base_url": llm_base_url,
                        },
                        "machine_profile": None,
                    },
                    ephemeral_credentials={
                        "provider_kind": "openai_compatible",
                        "api_key": UPSTREAM_LLM_KEY,
                        "base_url": llm_base_url,
                        "extra_headers": {"X-Kapy-Live": "roundtrip-ok"},
                    },
                    expires_at_epoch=time.time() + 1200.0,
                    snapshot_ref="snap_live_1",
                )
                self._send_json(200, resp_model.model_dump())
                return

            if self.path == "/internal/kaly/actor-callbacks":
                try:
                    cb_model = _N3ActorCallbackRequest.model_validate_json(raw_body)
                except ValidationError as exc:
                    self._send_json(422, {"detail": exc.errors()})
                    return

                state["callback_requests"].append(cb_model.model_dump())
                cb_resp = _N3ActorCallbackResponse(
                    status="accepted",
                    event_type=cb_model.event_type,
                    idempotency_key=cb_model.idempotency_key,
                )
                self._send_json(200, cb_resp.model_dump())
                return

            self._send_json(404, {"code": "not_found", "detail": "Unknown route"})

    owned_clients = spy_owned_async_clients(monkeypatch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KapyAndLLMHandler)
    base_url = f"http://127.0.0.1:{server.server_port}"
    state["base_url"] = base_url
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    adapter: KapyIntegrationAdapter | None = None
    try:
        settings = KapyIntegrationSettings(
            kapy_base_url=base_url,
            internal_token=SecretStr(INTERNAL_TOKEN),
            http_timeout_seconds=5.0,
            admission_retry_attempts=3,
            callback_retry_attempts=3,
        )
        adapter = build_adapter(settings)

        # 1) Wake admission with transient 503 recovery over real TCP sockets
        admitted = await adapter.admission.admit(
            AdmissionRequest(
                namespace="default",
                resource_group_id="rg_live",
                thread_id="th_live",
                profile_id="agt_flaky",
                last_config_hash="sha256:prev",
                purpose="wake",
            )
        )
        assert admitted.config_hash == "sha256:live-contract-v1"
        assert admitted.snapshot_ref == "snap_live_1"
        assert admitted.ephemeral_credentials["api_key"] == UPSTREAM_LLM_KEY
        assert len(state["admission_requests"]) == 2

        # 2) Permanent denials (403 archived, 404 missing) over real TCP sockets
        with pytest.raises(AdmissionDeniedError) as archived_err:
            await adapter.admission.admit(
                AdmissionRequest(
                    resource_group_id="rg_live",
                    thread_id="th_live",
                    profile_id="agt_archived",
                    purpose="renew",
                )
            )
        assert archived_err.value.status_code == 403
        assert archived_err.value.reason == "agent_archived"

        with pytest.raises(AdmissionDeniedError) as missing_err:
            await adapter.admission.admit(
                AdmissionRequest(
                    resource_group_id="rg_live",
                    thread_id="th_live",
                    profile_id="agt_missing",
                )
            )
        assert missing_err.value.status_code == 404
        assert missing_err.value.reason == "agent_not_found"

        # 3) Feed admission result directly into KapyModelGateway (invoke + stream) over real TCP
        provider_cfg = dict(admitted.runtime_config["provider"])
        provider_cfg["model"] = admitted.runtime_config["model"]

        llm_res = await adapter.model_gateway.invoke(
            provider_config=provider_cfg,
            credentials=admitted.ephemeral_credentials,
            payload={"messages": [{"role": "user", "content": "ping"}]},
        )
        assert llm_res["content"] == "Live loopback reply"
        assert llm_res["usage"] == {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}
        assert state["llm_requests"][0]["headers"]["authorization"] == f"Bearer {UPSTREAM_LLM_KEY}"
        assert state["llm_requests"][0]["headers"]["x-kapy-live"] == "roundtrip-ok"

        assert isinstance(adapter.model_gateway, StreamingModelGateway)
        stream_chunks = [
            chunk
            async for chunk in adapter.model_gateway.stream(
                provider_config=provider_cfg,
                credentials=admitted.ephemeral_credentials,
                payload={"messages": [{"role": "user", "content": "ping-stream"}]},
            )
        ]
        assert "".join(c.text or "" for c in stream_chunks if c.kind == "text_delta") == "Live OK"
        assert stream_chunks[-1].kind == "done"

        # 4) Emit explicit-ID AND auto-generated-ID callbacks over real TCP against N3 wire schema
        await adapter.actor_callbacks.emit(
            event_type="thread.turn_ended",
            payload={
                "thread_id": "th_live",
                "resource_group_id": "rg_live",
                "event_id": "evt_live_1",
                "idempotency_key": "idem_live_1",
            },
        )
        await adapter.actor_callbacks.emit(
            event_type="actor.handoff",
            payload={"thread_id": "th_live", "resource_group_id": "rg_live"},
        )
        assert len(state["callback_requests"]) == 2
        assert state["callback_requests"][0] == {
            "event_type": "thread.turn_ended",
            "payload": {
                "thread_id": "th_live",
                "resource_group_id": "rg_live",
                "event_id": "evt_live_1",
                "idempotency_key": "idem_live_1",
            },
            "event_id": "evt_live_1",
            "idempotency_key": "idem_live_1",
        }
        auto_cb = state["callback_requests"][1]
        assert auto_cb["event_type"] == "actor.handoff"
        assert isinstance(auto_cb["event_id"], str)
        assert auto_cb["event_id"].startswith("cbk_")
        assert auto_cb["idempotency_key"] == auto_cb["event_id"]

        # Verify real owned HTTP clients were materialized (admission, model_gateway, callbacks)
        primary_clients = list(owned_clients)
        assert len(primary_clients) == 3
        assert all(not c.is_closed for c in primary_clients)

        # 5) Wrong internal token -> 401 AdmissionTransientError over real TCP
        bad_adapter = build_adapter(
            KapyIntegrationSettings(
                kapy_base_url=base_url,
                internal_token=SecretStr("wrong-token"),
            )
        )
        try:
            with pytest.raises(AdmissionTransientError) as unauth_err:
                await bad_adapter.admission.admit(
                    AdmissionRequest(
                        resource_group_id="rg_live",
                        thread_id="th_live",
                        profile_id="agt_ok",
                    )
                )
            assert unauth_err.value.status_code == 401
            assert unauth_err.value.reason == "unauthorized"
        finally:
            await bad_adapter.aclose()
    finally:
        if adapter is not None:
            await adapter.aclose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert len(owned_clients) == 4
    assert all(c.is_closed for c in owned_clients)
