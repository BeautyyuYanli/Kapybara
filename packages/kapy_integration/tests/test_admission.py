"""Contract tests for KapyAdmissionProvider against Kapy's wake-admission wire contract."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from kaly.spi import (
    AdmissionDeniedError,
    AdmissionGuard,
    AdmissionPurpose,
    AdmissionRequest,
    AdmissionTransientError,
)
from kapy_integration import KapyAdmissionProvider, KapyIntegrationSettings

from .conftest import spy_owned_async_clients


def _make_settings(
    *,
    internal_token: str | None = "kapy-internal-secret-token",
    retry_attempts: int = 3,
    base_url: str = "http://kapy.test:8001",
) -> KapyIntegrationSettings:
    return KapyIntegrationSettings(
        kapy_base_url=base_url,
        internal_token=SecretStr(internal_token) if internal_token is not None else None,
        admission_retry_attempts=retry_attempts,
    )


def _sample_request(
    *,
    profile_id: str | None = "agt_123",
    last_config_hash: str | None = None,
    purpose: AdmissionPurpose = "wake",
) -> AdmissionRequest:
    return AdmissionRequest(
        namespace="default",
        resource_group_id="rg_1",
        thread_id="th_1",
        profile_id=profile_id,
        last_config_hash=last_config_hash,
        purpose=purpose,
    )


async def test_admit_200_success_and_admission_guard_integration() -> None:
    """200 returns AdmissionResult matching Kapy wire payload and integrates with AdmissionGuard."""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "token": request.headers.get("X-Kapy-Internal-Token"),
                "content_type": request.headers.get("Content-Type"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "config_hash": "sha256:abc123",
                "runtime_config": {
                    "agent_id": "agt_123",
                    "model": "gpt-5",
                    "harness": "pydantic_ai",
                    "provider": {
                        "id": "prov_1",
                        "name": "openai",
                        "kind": "openai",
                        "base_url": "https://api.openai.com/v1",
                    },
                    "machine_profile": {
                        "id": "mp_1",
                        "name": "e2b-dev",
                        "backend": "e2b",
                        "ownership_mode": "managed",
                        "opensol_config": {"region": "us"},
                        "default_sandbox_spec": {"template": "base"},
                        "opensol_connection_config": None,
                        "opensol_process_manager_config": None,
                        "daemon_dial": {"mode": "opensol_expose", "port": 8780},
                    },
                },
                "ephemeral_credentials": {
                    "provider_kind": "openai",
                    "api_key": "sk-live-ephemeral-secret-99999",
                    "base_url": "https://api.openai.com/v1",
                    "extra_headers": {"X-Org": "org_1"},
                },
                "expires_at_epoch": 1800000000.0,
                "snapshot_ref": "snap_v1",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(_make_settings(), client=client)
        guard = AdmissionGuard(provider)

        outcome = await guard.check(
            _sample_request(last_config_hash="sha256:old", purpose="renew")
        )

    assert len(captured) == 1
    assert captured[0]["method"] == "POST"
    assert captured[0]["url"] == "http://kapy.test:8001/internal/kaly/wake-admission"
    assert captured[0]["token"] == "kapy-internal-secret-token"
    assert captured[0]["content_type"] == "application/json"
    assert captured[0]["body"] == {
        "namespace": "default",
        "resource_group_id": "rg_1",
        "thread_id": "th_1",
        "profile_id": "agt_123",
        "last_config_hash": "sha256:old",
        "purpose": "renew",
    }

    assert outcome.status == "admitted"
    assert outcome.config_changed is True
    assert outcome.result is not None
    assert outcome.result.config_hash == "sha256:abc123"
    assert outcome.result.snapshot_ref == "snap_v1"
    mp_out = outcome.result.runtime_config["machine_profile"]
    assert mp_out["profile_id"] == "mp_1"
    assert mp_out["ownership_mode"] == "managed"
    assert mp_out["daemon_dial"] == {"mode": "opensol_expose", "port": 8780}
    assert outcome.result.expires_at_epoch == 1800000000.0
    assert outcome.result.ephemeral_credentials["api_key"] == "sk-live-ephemeral-secret-99999"
    assert guard.get_ephemeral_credentials("th_1") == {
        "provider_kind": "openai",
        "api_key": "sk-live-ephemeral-secret-99999",
        "base_url": "https://api.openai.com/v1",
        "extra_headers": {"X-Org": "org_1"},
    }
    assert "sk-live-ephemeral-secret-99999" not in repr(outcome.result)


async def test_admit_preflight_missing_internal_token_and_missing_profile_id() -> None:
    """Missing internal_token or profile_id must fail closed before issuing any HTTP call."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Missing internal_token -> AdmissionTransientError(401, "missing_internal_token")
        no_token = KapyAdmissionProvider(_make_settings(internal_token=None), client=client)
        with pytest.raises(AdmissionTransientError) as exc_info:
            await no_token.admit(_sample_request())
        assert exc_info.value.status_code == 401
        assert exc_info.value.reason == "missing_internal_token"

        # Missing profile_id (None and whitespace) -> AdmissionDeniedError(404, "agent_not_found")
        with_token = KapyAdmissionProvider(_make_settings(), client=client)
        for bad_pid in (None, "", "   "):
            with pytest.raises(AdmissionDeniedError) as denied_info:
                await with_token.admit(_sample_request(profile_id=bad_pid))
            assert denied_info.value.status_code == 404
            assert denied_info.value.reason == "agent_not_found"

    assert calls == 0


async def test_admit_401_raises_transient_without_retry() -> None:
    """HTTP 401 raises AdmissionTransientError immediately without intra-call retries."""
    calls = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            401,
            json={"code": "unauthorized", "detail": "Invalid or missing internal token"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=4),
            client=client,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as exc_info:
            await provider.admit(_sample_request())

    assert calls == 1
    assert sleeps == []
    assert exc_info.value.status_code == 401
    assert exc_info.value.reason == "unauthorized"


@pytest.mark.parametrize(
    ("status_code", "body", "expected_reason"),
    [
        (403, {"code": "agent_archived", "detail": "Agent is archived"}, "agent_archived"),
        (404, {"code": "agent_not_found", "detail": "Agent missing"}, "agent_not_found"),
        (404, {"code": "provider_not_found", "detail": "Provider missing"}, "provider_not_found"),
        (422, {"detail": [{"loc": ["body", "thread_id"], "msg": "Field required"}]}, "http_422"),
    ],
)
async def test_admit_permanent_4xx_denials_never_retry(
    status_code: int,
    body: dict[str, Any],
    expected_reason: str,
) -> None:
    """403, 404, and 422 raise AdmissionDeniedError immediately with zero retries."""
    calls = 0
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=4),
            client=client,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionDeniedError) as exc_info:
            await provider.admit(_sample_request())

    assert calls == 1
    assert sleeps == []
    assert exc_info.value.status_code == status_code
    assert exc_info.value.reason == expected_reason


async def test_admit_503_retries_and_raises_or_recovers() -> None:
    """503 secret_resolution_failed retries with backoff and either raises or recovers."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    # Exhaustion case
    exhaust_calls = 0

    def always_503(request: httpx.Request) -> httpx.Response:
        nonlocal exhaust_calls
        exhaust_calls += 1
        return httpx.Response(
            503,
            json={"code": "secret_resolution_failed", "detail": "env var unset"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(always_503)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=3),
            client=client,
            base_backoff_seconds=0.25,
            max_backoff_seconds=5.0,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as exc_info:
            await provider.admit(_sample_request())

    assert exhaust_calls == 3
    assert sleeps == [0.25, 0.5]
    assert exc_info.value.status_code == 503
    assert exc_info.value.reason == "secret_resolution_failed"

    # Recovery on attempt 2
    sleeps.clear()
    recover_calls = 0

    def fail_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal recover_calls
        recover_calls += 1
        if recover_calls == 1:
            return httpx.Response(
                503,
                json={"code": "secret_resolution_failed", "detail": "temporary"},
            )
        return httpx.Response(
            200,
            json={
                "config_hash": "sha256:recovered",
                "runtime_config": {"model": "gpt-5"},
                "ephemeral_credentials": {"api_key": "sk-recovered-secret-123456"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_then_ok)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=3),
            client=client,
            base_backoff_seconds=0.25,
            sleep_fn=fake_sleep,
        )
        result = await provider.admit(_sample_request())

    assert recover_calls == 2
    assert sleeps == [0.25]
    assert result.config_hash == "sha256:recovered"


async def test_admit_429_honors_retry_after_header() -> None:
    """429 retries honoring numeric Retry-After and 408 ignores non-numeric Retry-After."""
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "1.5"},
            json={"code": "rate_limited", "detail": "slow down"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=3),
            client=client,
            base_backoff_seconds=0.25,
            max_backoff_seconds=5.0,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as exc_info:
            await provider.admit(_sample_request())

    assert calls == 3
    assert sleeps == [1.5, 1.5]
    assert exc_info.value.status_code == 429
    assert exc_info.value.reason == "rate_limited"
    assert exc_info.value.retry_after_seconds == 1.5

    # 408 with non-numeric Retry-After falls back to exponential backoff
    sleeps.clear()
    calls_408 = 0

    def handler_408(request: httpx.Request) -> httpx.Response:
        nonlocal calls_408
        calls_408 += 1
        return httpx.Response(408, headers={"Retry-After": "not-a-number"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_408)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=2),
            client=client,
            base_backoff_seconds=0.3,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as exc_408:
            await provider.admit(_sample_request())

    assert calls_408 == 2
    assert sleeps == [0.3]
    assert exc_408.value.status_code == 408
    assert exc_408.value.retry_after_seconds is None


async def test_admit_timeout_and_transport_errors_retry() -> None:
    """TimeoutException and TransportError retry and map to AdmissionTransientError."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def raise_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(raise_timeout)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=2),
            client=client,
            base_backoff_seconds=0.1,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as timeout_exc:
            await provider.admit(_sample_request())
    assert timeout_exc.value.status_code == 504
    assert timeout_exc.value.reason == "admission_timeout"
    assert sleeps == [0.1]

    sleeps.clear()

    def raise_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(raise_connect)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(retry_attempts=2),
            client=client,
            base_backoff_seconds=0.2,
            sleep_fn=fake_sleep,
        )
        with pytest.raises(AdmissionTransientError) as transport_exc:
            await provider.admit(_sample_request())
    assert transport_exc.value.status_code == 503
    assert transport_exc.value.reason == "admission_transport_error"
    assert sleeps == [0.2]


async def test_admit_malformed_json_and_schema_mismatch_return_502() -> None:
    """Malformed JSON or schema mismatch on 200 raises 502 without leaking credentials."""
    leaked_key = "sk-never-leak-malformed-123456789"

    def invalid_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not-valid-json", headers={"content-type": "text/raw"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(invalid_json)) as client:
        provider = KapyAdmissionProvider(_make_settings(), client=client)
        with pytest.raises(AdmissionTransientError) as exc1:
            await provider.admit(_sample_request())
    assert exc1.value.status_code == 502
    assert exc1.value.reason == "malformed_admission_response"

    def schema_mismatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "config_hash": 12345,  # invalid type
                "runtime_config": {},
                "ephemeral_credentials": {"api_key": leaked_key},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(schema_mismatch)) as client:
        provider = KapyAdmissionProvider(_make_settings(), client=client)
        with pytest.raises(AdmissionTransientError) as exc2:
            await provider.admit(_sample_request())
    assert exc2.value.status_code == 502
    assert exc2.value.reason == "malformed_admission_response"
    assert exc2.value.__cause__ is None
    assert leaked_key not in str(exc2.value)
    assert leaked_key not in repr(exc2.value.details)


async def test_admit_secret_non_leakage_across_logs_repr_and_error_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify internal_token redaction and pattern/key scrubbing independently across outputs."""
    internal_secret = "kapy-top-secret-token-xyz"
    api_key_secret = "sk-upstream-secret-value-987654321"

    # Case 1: dict detail separating internal_secret (no sk-/Bearer pattern) from api_key_secret
    def dict_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "code": "agent_archived",
                "detail": {
                    "internal_msg": f"rejected {internal_secret} for thread",
                    "upstream_msg": f"provider key {api_key_secret} invalid",
                    "api_key": api_key_secret,
                    "authorization": f"Bearer {internal_secret}",
                },
            },
        )

    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(transport=httpx.MockTransport(dict_error_handler)) as client:
        provider = KapyAdmissionProvider(
            _make_settings(internal_token=internal_secret),
            client=client,
        )
        assert internal_secret not in repr(provider)
        with pytest.raises(AdmissionDeniedError) as exc_dict:
            await provider.admit(_sample_request())

    assert exc_dict.value.details["detail"]["internal_msg"] == "rejected [REDACTED] for thread"
    assert exc_dict.value.details["detail"]["upstream_msg"] == "[REDACTED]"
    assert exc_dict.value.details["detail"]["api_key"] == "[REDACTED]"
    assert exc_dict.value.details["detail"]["authorization"] == "[REDACTED]"

    # Case 2: plain string detail + secret-bearing code containing ONLY internal_secret
    def string_and_code_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "code": f"err_{internal_secret}_denied",
                "detail": f"bad header {internal_secret} on wake",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(string_and_code_handler)) as client:
        provider_str = KapyAdmissionProvider(
            _make_settings(internal_token=internal_secret),
            client=client,
        )
        with pytest.raises(AdmissionDeniedError) as exc_str:
            await provider_str.admit(_sample_request())

    assert exc_str.value.reason == "err_[REDACTED]_denied"
    assert exc_str.value.details["code"] == "err_[REDACTED]_denied"
    assert exc_str.value.details["detail"] == "bad header [REDACTED] on wake"

    # Case 3: code equal verbatim to internal_secret falls back to http_403
    def verbatim_code_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"code": internal_secret, "detail": f"token {internal_secret} rejected"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(verbatim_code_handler)) as client:
        provider_verbatim = KapyAdmissionProvider(
            _make_settings(internal_token=internal_secret),
            client=client,
        )
        with pytest.raises(AdmissionDeniedError) as exc_verbatim:
            await provider_verbatim.admit(_sample_request())

    assert exc_verbatim.value.reason == "http_403"
    assert "code" not in exc_verbatim.value.details
    assert exc_verbatim.value.details["detail"] == "token [REDACTED] rejected"

    combined = "\n".join(
        [
            repr(provider),
            str(exc_dict.value),
            repr(exc_dict.value.details),
            str(exc_str.value),
            repr(exc_str.value.details),
            str(exc_verbatim.value),
            repr(exc_verbatim.value.details),
            caplog.text,
        ]
    )
    assert internal_secret not in combined
    assert api_key_secret not in combined


async def test_admit_aclose_closes_materialized_owned_client_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aclose() closes materialized owned clients (is_closed False -> True) but not external."""
    ok_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "config_hash": "sha256:ok",
                "runtime_config": {"model": "gpt-5"},
                "ephemeral_credentials": {"api_key": "sk-1"},
            },
        )
    )

    external = httpx.AsyncClient(transport=ok_transport)
    provider_external = KapyAdmissionProvider(_make_settings(), client=external)
    await provider_external.admit(_sample_request())
    await provider_external.aclose()
    assert external.is_closed is False
    await external.aclose()

    owned_clients = spy_owned_async_clients(monkeypatch, transport=ok_transport)
    provider_owned = KapyAdmissionProvider(_make_settings())
    await provider_owned.admit(_sample_request())
    assert len(owned_clients) == 1
    assert not owned_clients[0].is_closed

    await provider_owned.aclose()
    assert owned_clients[0].is_closed


async def test_admit_normalizes_provider_kind_and_string_harness_preserving_originals() -> None:
    """Kapy wire keys (provider.kind, string harness) normalize to Kaly keys verbatim."""
    responses = [
        # Case 1: Kapy canonical shape adds provider.type & harness_type, keeping originals.
        {
            "config_hash": "sha256:kapy-hash-1",
            "runtime_config": {
                "agent_id": "agt_oar",
                "model": "claude-sonnet-4-5",
                "harness": "oar",
                "provider": {
                    "id": "prov_anth",
                    "name": "anthropic-prod",
                    "kind": "anthropic",
                    "base_url": "https://api.anthropic.com",
                },
            },
            "ephemeral_credentials": {"provider_kind": "anthropic", "api_key": "sk-ant-1"},
        },
        # Case 2: Conflicting string harness does not overwrite explicit harness_type;
        # explicit provider.type is preserved alongside provider.kind.
        {
            "config_hash": "sha256:kapy-hash-2",
            "runtime_config": {
                "agent_id": "agt_explicit_str",
                "model": "gpt-5",
                "harness": "pydantic_ai",
                "harness_type": "oar",
                "provider": {
                    "kind": "openai_compatible",
                    "type": "openai",
                    "base_url": "https://example.invalid/v1",
                },
            },
            "ephemeral_credentials": {"provider_kind": "openai_compatible", "api_key": "sk-2"},
        },
        # Case 3: Dict harness does not inject string harness_type; blank provider.type is filled.
        {
            "config_hash": "sha256:kapy-hash-3",
            "runtime_config": {
                "agent_id": "agt_dict_harness",
                "harness": {"type": "oar", "oar_runtime": "codex"},
                "provider": {
                    "kind": "  google  ",
                    "type": "   ",
                },
            },
            "ephemeral_credentials": {"api_key": "sk-3"},
        },
        # Case 4: Blank/non-string provider.kind and blank harness do not inject invalid keys.
        {
            "config_hash": "sha256:kapy-hash-4",
            "runtime_config": {
                "agent_id": "agt_invalid_values",
                "harness": "   ",
                "provider": {"kind": False},
            },
            "ephemeral_credentials": {"api_key": "sk-4"},
        },
        # Case 5: Blank string provider.kind remains untouched.
        {
            "config_hash": "sha256:kapy-hash-5",
            "runtime_config": {
                "agent_id": "agt_blank_kind",
                "provider": {"kind": "   "},
            },
            "ephemeral_credentials": {"api_key": "sk-5"},
        },
    ]
    idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal idx
        payload = responses[idx]
        idx += 1
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(_make_settings(), client=client)

        res1 = await provider.admit(_sample_request(profile_id="agt_oar"))
        assert res1.config_hash == "sha256:kapy-hash-1"
        assert res1.runtime_config["provider"]["kind"] == "anthropic"
        assert res1.runtime_config["provider"]["type"] == "anthropic"
        assert res1.runtime_config["harness"] == "oar"
        assert res1.runtime_config["harness_type"] == "oar"

        res2 = await provider.admit(_sample_request(profile_id="agt_explicit_str"))
        assert res2.config_hash == "sha256:kapy-hash-2"
        assert res2.runtime_config["provider"]["kind"] == "openai_compatible"
        assert res2.runtime_config["provider"]["type"] == "openai"
        assert res2.runtime_config["harness"] == "pydantic_ai"
        assert res2.runtime_config["harness_type"] == "oar"

        res3 = await provider.admit(_sample_request(profile_id="agt_dict_harness"))
        assert res3.config_hash == "sha256:kapy-hash-3"
        assert res3.runtime_config["harness"] == {"type": "oar", "oar_runtime": "codex"}
        assert "harness_type" not in res3.runtime_config
        assert res3.runtime_config["provider"]["kind"] == "  google  "
        assert res3.runtime_config["provider"]["type"] == "google"

        res4 = await provider.admit(_sample_request(profile_id="agt_invalid_values"))
        assert res4.config_hash == "sha256:kapy-hash-4"
        assert "harness_type" not in res4.runtime_config
        assert "type" not in res4.runtime_config["provider"]

        res5 = await provider.admit(_sample_request(profile_id="agt_blank_kind"))
        assert res5.config_hash == "sha256:kapy-hash-5"
        assert "type" not in res5.runtime_config["provider"]


async def test_admit_machine_profile_normalization_and_kaly_backend_profile_parity() -> None:
    """Verify machine_profile normalization edge cases and 1:1 parity with MachineBackendProfile."""
    from kaly.machine.backend import MachineBackendProfile

    cases: list[dict[str, Any]] = [
        # Case 1: explicit profile_id is preserved even if id differs; None compositions preserved.
        {
            "config_hash": "sha256:mp-case-1",
            "runtime_config": {
                "agent_id": "agt_1",
                "machine_profile": {
                    "id": "mp_wire_id",
                    "profile_id": "mp_explicit_id",
                    "name": "Explicit Profile",
                    "backend": "local",
                    "ownership_mode": "managed",
                    "opensol_config": {},
                    "default_sandbox_spec": {},
                    "opensol_connection_config": None,
                    "opensol_process_manager_config": None,
                    "daemon_dial": {"mode": "local_uds"},
                    "idle_stop_ttl_seconds": 600,
                    "max_keep_awake_seconds": 1800,
                },
            },
            "ephemeral_credentials": {"api_key": "sk-mp-1"},
        },
        # Case 2: attached ownership + non-null connection/process-manager + ssh_forward dial.
        {
            "config_hash": "sha256:mp-case-2",
            "runtime_config": {
                "agent_id": "agt_2",
                "machine_profile": {
                    "id": "mp_attached",
                    "name": "Attached SSH Host",
                    "backend": "ssh",
                    "ownership_mode": "attached",
                    "opensol_config": {"destination": "dev@host.internal"},
                    "default_sandbox_spec": {},
                    "opensol_connection_config": {"backend": "ssh"},
                    "opensol_process_manager_config": {"backend": "tmux"},
                    "daemon_dial": {
                        "mode": "ssh_forward",
                        "ssh_host": "host.internal",
                        "ssh_user": "dev",
                        "ssh_port": 2222,
                        "port": 8780,
                    },
                    "idle_stop_ttl_seconds": 0,
                    "max_keep_awake_seconds": 0,
                },
            },
            "ephemeral_credentials": {"api_key": "sk-mp-2"},
        },
        # Case 3: machine_profile is None (agent with no bound machine profile).
        {
            "config_hash": "sha256:mp-case-3",
            "runtime_config": {
                "agent_id": "agt_3",
                "machine_profile": None,
            },
            "ephemeral_credentials": {"api_key": "sk-mp-3"},
        },
    ]
    idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal idx
        payload = cases[idx]
        idx += 1
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = KapyAdmissionProvider(_make_settings(), client=client)

        res1 = await provider.admit(_sample_request(profile_id="agt_1"))
        mp1_raw = res1.runtime_config["machine_profile"]
        assert mp1_raw["profile_id"] == "mp_explicit_id"
        parsed1 = MachineBackendProfile.from_dict(mp1_raw)
        assert parsed1.profile_id == "mp_explicit_id"
        assert parsed1.backend == "local"
        assert parsed1.ownership_mode == "managed"
        assert parsed1.daemon_dial.mode == "local_uds"
        assert parsed1.daemon_dial.port is None
        assert parsed1.daemon_dial.daemon_binary is None

        res2 = await provider.admit(_sample_request(profile_id="agt_2"))
        mp2_raw = res2.runtime_config["machine_profile"]
        assert mp2_raw["profile_id"] == "mp_attached"
        parsed2 = MachineBackendProfile.from_dict(mp2_raw)
        assert parsed2.profile_id == "mp_attached"
        assert parsed2.ownership_mode == "attached"
        assert parsed2.opensol_connection_config == {"backend": "ssh"}
        assert parsed2.opensol_process_manager_config == {"backend": "tmux"}
        assert parsed2.daemon_dial.mode == "ssh_forward"
        assert parsed2.daemon_dial.ssh_host == "host.internal"
        assert parsed2.daemon_dial.ssh_user == "dev"
        assert parsed2.daemon_dial.ssh_port == 2222
        assert parsed2.daemon_dial.port == 8780

        res3 = await provider.admit(_sample_request(profile_id="agt_3"))
        assert res3.runtime_config["machine_profile"] is None
