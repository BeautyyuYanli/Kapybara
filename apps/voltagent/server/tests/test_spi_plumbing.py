"""Unit tests for shared host-agnostic SPI plumbing (voltagent.spi.plumbing)."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import httpx

from voltagent.spi.plumbing import (
    AdmissionGuard,
    CallbackDispatcher,
    VoltAgentMetrics,
    compute_backoff_seconds,
    is_sensitive_key,
    render_prometheus_metrics,
    sanitize_history_for_provider_switch,
    scrub_telemetry_attributes,
    sign_webhook_payload,
    verify_webhook_signature,
)
from voltagent.spi.protocols import (
    AdmissionDeniedError,
    AdmissionProvider,
    AdmissionRequest,
    AdmissionResult,
    AdmissionTransientError,
)


class _StubAdmissionProvider(AdmissionProvider):
    def __init__(self, behavior: Any) -> None:
        self._behavior = behavior

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        res = self._behavior(request)
        if isinstance(res, Exception):
            raise res
        return res


def test_compute_backoff_seconds_independent_numeric_expectations() -> None:
    assert compute_backoff_seconds(1, base_seconds=1.0, max_seconds=60.0) == 1.0
    assert compute_backoff_seconds(2, base_seconds=1.0, max_seconds=60.0) == 2.0
    assert compute_backoff_seconds(3, base_seconds=1.0, max_seconds=60.0) == 4.0
    assert compute_backoff_seconds(4, base_seconds=1.0, max_seconds=60.0) == 8.0
    assert compute_backoff_seconds(10, base_seconds=1.0, max_seconds=30.0) == 30.0
    assert (
        compute_backoff_seconds(1, base_seconds=1.0, max_seconds=30.0, retry_after_seconds=12.5)
        == 12.5
    )
    assert (
        compute_backoff_seconds(1, base_seconds=1.0, max_seconds=30.0, retry_after_seconds=120.0)
        == 30.0
    )


async def test_admission_guard_classification_renewal_and_memory_creds() -> None:
    now = 1_700_000_000.0
    call_count = 0

    def two_phase_behavior(req: AdmissionRequest) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return AdmissionResult(
                config_hash="sha256:new",
                runtime_config={"model": "gpt-4o"},
                ephemeral_credentials={"api_key": "ephemeral-secret"},
                expires_at_epoch=now + 300.0,
            )
        if call_count == 2:
            return AdmissionResult(
                config_hash="sha256:new",
                runtime_config={"model": "gpt-4o"},
                ephemeral_credentials={"api_key": "ephemeral-secret"},
                expires_at_epoch=now + 300.0,
            )
        return AdmissionDeniedError(403, "revoked")

    guard = AdmissionGuard(
        _StubAdmissionProvider(two_phase_behavior), renewal_margin_seconds=120.0
    )
    req_changed = AdmissionRequest(
        resource_group_id="rg_1",
        thread_id="th_1",
        last_config_hash="sha256:old",
    )

    outcome = await guard.check(req_changed)
    assert outcome.status == "admitted"
    assert outcome.config_changed is True
    assert outcome.result is not None
    assert guard.get_ephemeral_credentials("th_1") == {"api_key": "ephemeral-secret"}
    assert guard.is_renewal_due(outcome.result, now_epoch=now + 100.0) is False
    assert guard.is_renewal_due(outcome.result, now_epoch=now + 200.0) is True

    # Unchanged config_hash sets config_changed=False
    req_same = AdmissionRequest(
        resource_group_id="rg_1",
        thread_id="th_1",
        last_config_hash="sha256:new",
    )
    same_outcome = await guard.check(req_same)
    assert same_outcome.status == "admitted"
    assert same_outcome.config_changed is False

    # 3rd call raises permanent 403 -> evicts cached in-memory credentials via public API only
    denied = await guard.check(req_same)
    assert denied.status == "denied"
    assert denied.status_code == 403
    assert denied.reason == "revoked"
    assert guard.get_ephemeral_credentials("th_1") is None

    # Transient AdmissionTransientError respects retry_after_seconds
    transient_guard = AdmissionGuard(
        _StubAdmissionProvider(
            lambda _: AdmissionTransientError(503, "upstream_down", retry_after_seconds=7.0)
        ),
        base_backoff_seconds=2.0,
        max_backoff_seconds=30.0,
    )
    tr = await transient_guard.check(req_changed, attempt=3)
    assert tr.status == "transient_error"
    assert tr.status_code == 503
    assert tr.backoff_seconds == 7.0

    # HTTPStatusError 401 -> denied; 429 with Retry-After & 502 -> transient; timeout/transport
    http_req = httpx.Request("POST", "https://host/admit")
    err_401 = httpx.HTTPStatusError(
        "unauth", request=http_req, response=httpx.Response(401, request=http_req)
    )
    res_401 = await AdmissionGuard(_StubAdmissionProvider(lambda _: err_401)).check(req_changed)
    assert res_401.status == "denied"
    assert res_401.status_code == 401

    err_429 = httpx.HTTPStatusError(
        "rate limit",
        request=http_req,
        response=httpx.Response(429, headers={"Retry-After": "11"}, request=http_req),
    )
    res_429 = await AdmissionGuard(_StubAdmissionProvider(lambda _: err_429)).check(req_changed)
    assert res_429.status == "transient_error"
    assert res_429.status_code == 429
    assert res_429.retry_after_seconds == 11.0
    assert res_429.backoff_seconds == 11.0

    err_502 = httpx.HTTPStatusError(
        "bad gw", request=http_req, response=httpx.Response(502, request=http_req)
    )
    res_502 = await AdmissionGuard(_StubAdmissionProvider(lambda _: err_502)).check(
        req_changed, attempt=4
    )
    assert res_502.status == "transient_error"
    assert res_502.backoff_seconds == 8.0

    err_timeout = httpx.ReadTimeout("timed out", request=http_req)
    res_timeout = await AdmissionGuard(_StubAdmissionProvider(lambda _: err_timeout)).check(
        req_changed, attempt=2
    )
    assert res_timeout.status == "transient_error"
    assert res_timeout.status_code == 503
    assert res_timeout.reason == "ReadTimeout"
    assert res_timeout.backoff_seconds == 2.0

    err_conn = httpx.ConnectError("refused", request=http_req)
    res_conn = await AdmissionGuard(_StubAdmissionProvider(lambda _: err_conn)).check(
        req_changed, attempt=3
    )
    assert res_conn.status == "transient_error"
    assert res_conn.reason == "ConnectError"
    assert res_conn.backoff_seconds == 4.0


def test_sanitize_history_preserves_tool_payload_signature_and_strips_vendor_metadata() -> None:
    history: list[dict[str, Any]] = [
        {
            "kind": "request",
            "parts": [
                {
                    "part_kind": "user-prompt",
                    "content": "Verify webhook signature",
                    "cache_control": {"type": "ephemeral"},
                },
            ],
        },
        {
            "kind": "response",
            "provider_details": {"raw_id": "msg_1"},
            "parts": [
                {
                    "part_kind": "redacted_thinking",
                    "encrypted_content": "opaque-blob",
                    "signature": "sig-1",
                },
                {
                    "part_kind": "reasoning",
                    "encrypted_reasoning": "enc-only",
                    "reasoning_opaque": "xyz",
                },
                {
                    "part_kind": "thinking",
                    "content": "Let me verify the webhook signature.",
                    "thinking_signature": "sig-2",
                    "thought_signature": "sig-3",
                },
                {
                    "part_kind": "tool-call",
                    "tool_call_id": "tc_1",
                    "tool_name": "verify_webhook",
                    "args": {
                        "signature": "v1=deadbeef",
                        "nested": {"signature": "keep-me", "cache_control": "no-store"},
                    },
                    "provider_details": {"thought_signature": "g-sig"},
                    "signature": "vendor-part-sig-must-strip",
                },
                {"part_kind": "text", "content": "Checking now.", "signature": "sig-4"},
            ],
        },
        {
            "kind": "request",
            "parts": [
                {
                    "part_kind": "tool-return",
                    "tool_call_id": "tc_1",
                    "content": {"valid": True, "signature": "v1=deadbeef"},
                    "provider_details": {"vendor_tag": "drop-me"},
                }
            ],
        },
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "tc_untyped",
                    "function": {"name": "sign_doc", "arguments": '{"signature": "abc"}'},
                    "provider_details": {"x": 1},
                }
            ],
        },
    ]
    original_snapshot = copy.deepcopy(history)

    # Same provider family returns unmodified deep copy
    same = sanitize_history_for_provider_switch(
        history, previous_provider="google", next_provider="gemini"
    )
    assert same == original_snapshot
    assert same is not history

    # Switching provider strips vendor metadata while preserving tool args & return payloads
    switched = sanitize_history_for_provider_switch(
        history, previous_provider="anthropic", next_provider="openai"
    )
    assert history == original_snapshot
    assert len(switched) == 4
    assert "cache_control" not in switched[0]["parts"][0]
    assert "provider_details" not in switched[1]

    resp_parts = switched[1]["parts"]
    assert [p["part_kind"] for p in resp_parts] == ["thinking", "tool-call", "text"]
    assert resp_parts[0] == {
        "part_kind": "thinking",
        "content": "Let me verify the webhook signature.",
    }
    assert "provider_details" not in resp_parts[1]
    assert "signature" not in resp_parts[1]
    assert resp_parts[1]["args"] == {
        "signature": "v1=deadbeef",
        "nested": {"signature": "keep-me", "cache_control": "no-store"},
    }
    assert resp_parts[2] == {"part_kind": "text", "content": "Checking now."}

    tool_return = switched[2]["parts"][0]
    assert "provider_details" not in tool_return
    assert tool_return["content"] == {"valid": True, "signature": "v1=deadbeef"}

    untyped_tc = switched[3]["tool_calls"][0]
    assert untyped_tc == {
        "id": "tc_untyped",
        "function": {"name": "sign_doc", "arguments": '{"signature": "abc"}'},
    }
    assert "type" not in untyped_tc
    assert "provider_details" not in untyped_tc


def test_webhook_signing_against_independent_hmac_reference_vector() -> None:
    secret = "whsec_test_123"
    ts = 1_700_000_000
    body = b'{"event_type":"thread.turn_ended"}'
    # Independently derived HMAC-SHA256(b"whsec_test_123", b"1700000000." + body)
    expected_sig = "v1=0b46e87700169cd24df9672c2e20b3046ba3af21274e2e9cae3c0ad43db734d2"

    sig = sign_webhook_payload(secret, ts, body)
    assert sig == expected_sig
    assert verify_webhook_signature(secret, ts, body, expected_sig, now_epoch=float(ts + 5)) is True
    assert (
        verify_webhook_signature(secret, ts, b"tampered", expected_sig, now_epoch=float(ts + 5))
        is False
    )
    assert (
        verify_webhook_signature("wrong", ts, body, expected_sig, now_epoch=float(ts + 5))
        is False
    )
    assert (
        verify_webhook_signature(
            secret, ts, body, expected_sig, max_age_seconds=60.0, now_epoch=float(ts + 120)
        )
        is False
    )


async def test_callback_dispatcher_retries_retry_after_exhaustion_and_queue_drops() -> None:
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    # Attempt 1: ConnectError, Attempt 2: 429 w/ Retry-After: 3, Attempt 3: 500, Attempt 4: 200
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        idx = len(calls)
        if idx == 1:
            raise httpx.ConnectError("network flap", request=request)
        if idx == 2:
            return httpx.Response(429, headers={"Retry-After": "3"}, request=request)
        if idx == 3:
            return httpx.Response(500, request=request)
        return httpx.Response(200, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dispatcher = CallbackDispatcher(
            webhook_url="https://hooks.example.test/voltagent",
            secret="whsec_unit",
            max_attempts=6,
            base_backoff_seconds=0.5,
            client=client,
            sleep_fn=fake_sleep,
        )
        event_id = dispatcher.enqueue(
            event_type="thread.turn_ended",
            payload={"thread_id": "th_1", "resource_group_id": "rg_1"},
        )
        async with asyncio.timeout(3.0):
            await dispatcher.drain()
        await dispatcher.close()

    assert len(calls) == 4
    # Backoffs: attempt 1 ConnectError -> 0.5; attempt 2 429 Retry-After -> 3.0;
    # attempt 3 500 -> 2.0
    assert sleeps == [0.5, 3.0, 2.0]
    # Idempotency header remains identical across all retry attempts
    assert all(req.headers["X-VoltAgent-Event-Id"] == event_id for req in calls)
    assert verify_webhook_signature(
        "whsec_unit",
        calls[-1].headers["X-VoltAgent-Timestamp"],
        calls[-1].content,
        calls[-1].headers["X-VoltAgent-Signature"],
    )

    # Permanent 400 stops immediately after 1 attempt
    calls_400 = 0

    def handler_400(request: httpx.Request) -> httpx.Response:
        nonlocal calls_400
        calls_400 += 1
        return httpx.Response(400, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_400)) as client:
        dispatcher = CallbackDispatcher(
            webhook_url="https://hooks.example.test/voltagent",
            max_attempts=6,
            client=client,
            sleep_fn=fake_sleep,
        )
        assert (
            await dispatcher.deliver_once(
                event_id="cbk_400", event_type="thread.archived", payload={}
            )
            is False
        )
        assert calls_400 == 1
        await dispatcher.close()

    # Retry exhaustion returns False after exact max_attempts
    exhaust_calls = 0
    exhaust_sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        exhaust_sleeps.append(delay)

    def handler_503(request: httpx.Request) -> httpx.Response:
        nonlocal exhaust_calls
        exhaust_calls += 1
        return httpx.Response(503, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_503)) as client:
        dispatcher = CallbackDispatcher(
            webhook_url="https://hooks.example.test/voltagent",
            max_attempts=3,
            base_backoff_seconds=1.0,
            client=client,
            sleep_fn=record_sleep,
        )
        assert (
            await dispatcher.deliver_once(
                event_id="cbk_exhaust", event_type="thread.turn_ended", payload={}
            )
            is False
        )
        assert exhaust_calls == 3
        assert exhaust_sleeps == [1.0, 2.0]
        await dispatcher.close()

    # Full-queue and closed-dispatcher enqueue drop non-blockingly
    delivered_ids: list[str] = []

    async def recording_handler(request: httpx.Request) -> httpx.Response:
        delivered_ids.append(request.headers["X-VoltAgent-Event-Id"])
        return httpx.Response(200, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(recording_handler)) as client:
        dispatcher = CallbackDispatcher(
            webhook_url="https://hooks.example.test/voltagent",
            max_queue_size=1,
            client=client,
            sleep_fn=fake_sleep,
        )
        # id_1 fills the 1-slot queue before the worker runs; id_2 overflows and is dropped.
        id1 = dispatcher.enqueue(event_type="e1", payload={}, event_id="id_1")
        id2 = dispatcher.enqueue(event_type="e2", payload={}, event_id="id_2")
        assert (id1, id2) == ("id_1", "id_2")
        async with asyncio.timeout(3.0):
            await dispatcher.drain()
        assert delivered_ids == ["id_1"]
        await dispatcher.close()

        # Closed dispatcher drops without raising or enqueuing
        id3 = dispatcher.enqueue(event_type="e3", payload={}, event_id="id_3")
        assert id3 == "id_3"
        async with asyncio.timeout(0.5):
            await dispatcher.drain()
        assert delivered_ids == ["id_1"]


def test_secret_key_classifier_preserves_llm_tokens_and_redacts_credentials() -> None:
    # Must NOT match LLM token counters, limits, or protocol tokens
    for safe_key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "compaction_threshold_tokens",
        "budget_tokens",
        "fencing_token",
        "credential_ttl_seconds",
    ):
        assert is_sensitive_key(safe_key) is False, f"{safe_key} should NOT be redacted"

    # MUST match credential-shaped keys
    for secret_key in (
        "token",
        "auth_token",
        "access_token",
        "api_token",
        "bearer_token",
        "refresh_token",
        "session_token",
        "id_token",
        "csrf_token",
        "tunnel_token",
        "api_key",
        "x-api-key",
        "x-goog-api-key",
        "secret",
        "password",
        "passwd",
        "private_key",
        "authorization",
        "cookie",
        "credential",
        "credentials",
    ):
        assert is_sensitive_key(secret_key) is True, f"{secret_key} MUST be redacted"


def test_prometheus_metrics_and_telemetry_scrubbing() -> None:
    scrubbed = scrub_telemetry_attributes(
        {
            "resource_group_id": "rg_borrower",
            "machine_owner_rg_id": "rg_owner",
            "input_tokens": 120,
            "output_tokens": 45,
            "total_tokens": 165,
            "cached_tokens": 30,
            "max_tokens": 4096,
            "fencing_token": 7,
            "api_key": "sk-secret-key",
            "x-api-key": "ant-secret",
            "x-goog-api-key": "gem-secret",
            "auth_token": "tok-secret",
            "headers": {"Authorization": "Bearer abcdefgh12345678"},
            "note": "Bearer supersecrettoken12345",
            "model": "gpt-4o",
        }
    )
    assert scrubbed["input_tokens"] == 120
    assert scrubbed["output_tokens"] == 45
    assert scrubbed["total_tokens"] == 165
    assert scrubbed["cached_tokens"] == 30
    assert scrubbed["max_tokens"] == 4096
    assert scrubbed["fencing_token"] == 7
    assert scrubbed["api_key"] == "[REDACTED]"
    assert scrubbed["x-api-key"] == "[REDACTED]"
    assert scrubbed["x-goog-api-key"] == "[REDACTED]"
    assert scrubbed["auth_token"] == "[REDACTED]"
    assert scrubbed["headers"]["Authorization"] == "[REDACTED]"
    assert scrubbed["note"] == "[REDACTED]"
    assert scrubbed["model"] == "gpt-4o"
    assert scrubbed["machine_owner_rg_id"] == "rg_owner"
    assert scrubbed["billing_resource_group_id"] == "rg_owner"

    metrics = VoltAgentMetrics()
    metrics.set_pending_work_queue_depth(5)
    metrics.set_worker_active_leases(2)
    metrics.set_ws_active_subscriptions(12)
    metrics.inc_machine_idle_stop(backend_type="docker", machine_owner_rg_id="rg_owner")
    metrics.inc_machine_lost(backend_type="e2b", machine_owner_rg_id="rg_owner")

    payload, content_type = render_prometheus_metrics(metrics)
    text = payload.decode("utf-8")
    assert "text/plain" in content_type
    assert "voltagent_pending_work_queue_depth 5.0" in text
    assert "voltagent_worker_active_leases 2.0" in text
    assert "voltagent_ws_active_subscriptions 12.0" in text
    expected_stop = (
        'voltagent_machine_idle_stops_total{'
        'backend_type="docker",machine_owner_rg_id="rg_owner"} 1.0'
    )
    assert expected_stop in text
    assert (
        'voltagent_machine_lost_total{backend_type="e2b",machine_owner_rg_id="rg_owner"} 1.0'
        in text
    )
