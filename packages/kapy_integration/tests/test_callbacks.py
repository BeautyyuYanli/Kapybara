"""Contract tests for KapyActorCallbackSink against Kapy's actor-callbacks wire contract."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from kapy_integration import KapyActorCallbackSink, KapyIntegrationSettings

from .conftest import spy_owned_async_clients


def _make_settings(
    *,
    internal_token: str | None = "kapy-cbk-internal-secret",
    retry_attempts: int = 3,
    base_url: str = "http://kapy.test:8001",
) -> KapyIntegrationSettings:
    return KapyIntegrationSettings(
        kapy_base_url=base_url,
        internal_token=SecretStr(internal_token) if internal_token is not None else None,
        callback_retry_attempts=retry_attempts,
    )


async def test_emit_200_forwards_explicit_and_generated_ids() -> None:
    """emit() sends ActorCallbackRequest JSON with X-Kapy-Internal-Token and stable IDs."""
    received: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        received.append(
            {
                "method": request.method,
                "url": str(request.url),
                "token": request.headers.get("X-Kapy-Internal-Token"),
                "body": body,
            }
        )
        return httpx.Response(
            200,
            json={
                "status": "accepted",
                "event_type": body["event_type"],
                "idempotency_key": body["idempotency_key"],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sink = KapyActorCallbackSink(_make_settings(), client=client)

        # Case 1: explicit event_id and idempotency_key
        await sink.emit(
            event_type="thread.turn_ended",
            payload={
                "thread_id": "th_1",
                "event_id": "evt_explicit_1",
                "idempotency_key": "idem_explicit_1",
            },
        )
        # Case 2: explicit event_id only -> idempotency_key defaults to event_id
        await sink.emit(
            event_type="actor.handoff",
            payload={"thread_id": "th_2", "event_id": "evt_only_2"},
        )
        # Case 3: neither provided (or blank) -> generated cbk_* event_id == idempotency_key
        await sink.emit(
            event_type="thread.archived",
            payload={"thread_id": "th_3", "event_id": "   ", "idempotency_key": ""},
        )

    assert len(received) == 3
    for entry in received:
        assert entry["method"] == "POST"
        assert entry["url"] == "http://kapy.test:8001/internal/voltagent/actor-callbacks"
        assert entry["token"] == "kapy-cbk-internal-secret"

    assert received[0]["body"]["event_id"] == "evt_explicit_1"
    assert received[0]["body"]["idempotency_key"] == "idem_explicit_1"
    assert received[0]["body"]["event_type"] == "thread.turn_ended"
    assert received[0]["body"]["payload"]["thread_id"] == "th_1"

    assert received[1]["body"]["event_id"] == "evt_only_2"
    assert received[1]["body"]["idempotency_key"] == "evt_only_2"

    gen_event_id = received[2]["body"]["event_id"]
    assert isinstance(gen_event_id, str)
    assert gen_event_id.startswith("cbk_")
    assert received[2]["body"]["idempotency_key"] == gen_event_id


async def test_emit_retries_503_429_and_transport_errors_with_stable_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """503, 429 (with Retry-After), and transport errors retry with identical event/idempotency."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    # 1) 503 -> 429(Retry-After) -> 200 recovery; verify identical generated IDs across retries
    bodies: list[dict[str, Any]] = []

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(503, json={"detail": "upstream busy"})
        if len(bodies) == 2:
            return httpx.Response(429, headers={"Retry-After": "1.25"})
        return httpx.Response(
            200,
            json={
                "status": "accepted",
                "event_type": body["event_type"],
                "idempotency_key": body["idempotency_key"],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler)) as client:
        sink = KapyActorCallbackSink(
            _make_settings(retry_attempts=3),
            client=client,
            base_backoff_seconds=0.2,
            max_backoff_seconds=5.0,
            sleep_fn=fake_sleep,
        )
        await sink.emit(event_type="thread.turn_ended", payload={"thread_id": "th_retry"})

    assert len(bodies) == 3
    assert sleeps == [0.2, 1.25]
    # Generated event_id and idempotency_key MUST remain stable across all 3 attempts
    assert len({b["event_id"] for b in bodies}) == 1
    assert len({b["idempotency_key"] for b in bodies}) == 1
    assert bodies[0]["event_id"] == bodies[0]["idempotency_key"]

    # 2) Transport error exhaustion logs an error and returns None
    sleeps.clear()
    attempts = 0

    def transport_fail(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection reset", request=request)

    caplog.clear()
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fail)) as client:
        sink = KapyActorCallbackSink(
            _make_settings(retry_attempts=3),
            client=client,
            base_backoff_seconds=0.1,
            sleep_fn=fake_sleep,
        )
        await sink.emit(event_type="thread.cancelled", payload={"thread_id": "th_err"})

    assert attempts == 3
    assert sleeps == [0.1, 0.2]
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)

    # 3) TimeoutException retries and recovers on second attempt
    sleeps.clear()
    timeout_calls = 0

    def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        if timeout_calls == 1:
            raise httpx.ReadTimeout("slow kapy", request=request)
        return httpx.Response(200, json={"status": "accepted", "event_type": "actor.handoff"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_then_ok)) as client:
        sink = KapyActorCallbackSink(
            _make_settings(retry_attempts=2),
            client=client,
            base_backoff_seconds=0.15,
            sleep_fn=fake_sleep,
        )
        await sink.emit(event_type="actor.handoff", payload={"thread_id": "th_timeout"})

    assert timeout_calls == 2
    assert sleeps == [0.15]


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
async def test_emit_no_retry_on_permanent_4xx(
    status_code: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-retryable 4xx responses stop immediately after 1 attempt and log a warning."""
    calls = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json={"code": "rejected", "detail": "bad request"})

    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sink = KapyActorCallbackSink(
            _make_settings(retry_attempts=4),
            client=client,
            sleep_fn=fake_sleep,
        )
        await sink.emit(event_type="thread.turn_ended", payload={"thread_id": "th_4xx"})

    assert calls == 1
    assert sleeps == []
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)


async def test_emit_missing_internal_token_fails_closed() -> None:
    """Missing or blank internal_token raises ValueError before issuing any HTTP request."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"status": "accepted"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sink = KapyActorCallbackSink(_make_settings(internal_token=None), client=client)
        with pytest.raises(ValueError, match="KAPY_INTEGRATION_INTERNAL_TOKEN"):
            await sink.emit(event_type="thread.turn_ended", payload={"thread_id": "th_1"})

    assert calls == 0


async def test_emit_secret_non_leakage_and_aclose(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secrets never leak in repr/logs, and aclose() closes materialized owned clients only."""
    internal_secret = "kapy-callback-secret-token-777"
    payload_secret = "sk-sensitive-payload-secret-999"

    def fail_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    caplog.set_level(logging.DEBUG)
    external = httpx.AsyncClient(transport=httpx.MockTransport(fail_503))
    sink = KapyActorCallbackSink(
        _make_settings(internal_token=internal_secret, retry_attempts=1),
        client=external,
    )
    await sink.emit(
        event_type="thread.turn_ended",
        payload={"thread_id": "th_1", "api_key": payload_secret, "token": internal_secret},
    )

    combined = repr(sink) + "\n" + caplog.text
    assert internal_secret not in combined
    assert payload_secret not in combined

    # aclose() preserves external injected client
    await sink.aclose()
    assert external.is_closed is False
    await external.aclose()

    # Materialized owned client transitions is_closed False -> True on aclose()
    ok_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"status": "accepted", "event_type": "t"})
    )
    owned_clients = spy_owned_async_clients(monkeypatch, transport=ok_transport)
    owned_sink = KapyActorCallbackSink(_make_settings())
    await owned_sink.emit(event_type="thread.turn_ended", payload={"thread_id": "th_owned"})
    assert len(owned_clients) == 1
    assert not owned_clients[0].is_closed

    await owned_sink.aclose()
    assert owned_clients[0].is_closed
