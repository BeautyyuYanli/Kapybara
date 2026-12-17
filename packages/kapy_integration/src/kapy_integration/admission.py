"""``AdmissionProvider`` SPI implementation calling Kapy's internal wake-admission endpoint.

Communicates strictly over HTTP with ``POST {kapy_base_url}/internal/kaly/wake-admission``
authenticated via ``X-Kapy-Internal-Token``. Never imports ``kapy.*`` or accesses
Kapy/Kaly databases directly.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from pydantic import BaseModel

from kaly.spi import (
    AdmissionDeniedError,
    AdmissionProvider,
    AdmissionRequest,
    AdmissionResult,
    AdmissionTransientError,
    ManagedAsyncClient,
    compute_backoff_seconds,
    scrub_telemetry_attributes,
)

from ._http import parse_retry_after
from .config import KapyIntegrationSettings

logger = logging.getLogger(__name__)

_WAKE_ADMISSION_PATH = "/internal/kaly/wake-admission"
_MAX_DETAIL_CHARS = 500


class _WakeAdmissionResponse(BaseModel):
    """Wire schema for Kapy's ``200`` ``/internal/kaly/wake-admission`` response."""

    config_hash: str
    runtime_config: dict[str, Any]
    ephemeral_credentials: dict[str, Any]
    expires_at_epoch: float | None = None
    snapshot_ref: str | None = None


def _redact_string(text: str, *, secret: str) -> str:
    """Redact occurrences of ``secret`` in ``text`` and cap length for error details."""
    # Exact-match short tokens (< 4 chars) to avoid corrupting short error codes
    # like "agent_archived", while still redacting substrings for normal secrets.
    if secret and (text == secret or (len(secret) >= 4 and secret in text)):
        text = text.replace(secret, "[REDACTED]")
    if len(text) > _MAX_DETAIL_CHARS:
        return f"{text[:_MAX_DETAIL_CHARS]}..."
    return text


def _redact_secret_and_truncate(value: Any, *, secret: str) -> Any:
    """Apply ``secret`` string redaction and truncation over an already-scrubbed JSON tree."""
    if isinstance(value, Mapping):
        return {str(k): _redact_secret_and_truncate(v, secret=secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_secret_and_truncate(item, secret=secret) for item in value]
    if isinstance(value, str):
        return _redact_string(value, secret=secret)
    return value


def _extract_error_info(
    response: httpx.Response, *, secret: str
) -> tuple[str | None, dict[str, Any]]:
    """Extract sanitized ``(code, details)`` from a Kapy JSON error response when present."""
    try:
        raw = response.json()
    except ValueError:
        return None, {}
    if not isinstance(raw, Mapping):
        return None, {}

    scrubbed = scrub_telemetry_attributes({"_root": raw})["_root"]

    code: str | None = None
    raw_code = scrubbed.get("code")
    if isinstance(raw_code, str) and raw_code.strip():
        sanitized_code = _redact_string(raw_code.strip(), secret=secret)
        if sanitized_code and sanitized_code != "[REDACTED]":
            code = sanitized_code

    details: dict[str, Any] = {}
    if code is not None:
        details["code"] = code
    if "detail" in scrubbed and scrubbed["detail"] is not None:
        details["detail"] = _redact_secret_and_truncate(scrubbed["detail"], secret=secret)
    return code, details


def _non_empty_str(value: Any) -> str | None:
    """Return stripped non-empty string if ``value`` is a non-blank ``str``, else ``None``."""
    return stripped if isinstance(value, str) and (stripped := value.strip()) else None


def _normalize_runtime_config(runtime_config: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize Kapy wire keys onto Kaly's expected runtime_config shape.

    Kapy's ``/internal/kaly/wake-admission`` emits ``provider.kind`` and a
    top-level string ``harness``, whereas Kaly core reads ``provider.type``
    and ``harness_type``. Original keys are preserved verbatim without mutating
    the caller's mapping.
    """
    normalized = dict(runtime_config)

    provider = normalized.get("provider")
    if isinstance(provider, Mapping):
        kind = _non_empty_str(provider.get("kind"))
        if kind is not None and _non_empty_str(provider.get("type")) is None:
            normalized["provider"] = {**provider, "type": kind}

    harness = _non_empty_str(normalized.get("harness"))
    if harness is not None and _non_empty_str(normalized.get("harness_type")) is None:
        normalized["harness_type"] = harness

    mp = normalized.get("machine_profile")
    if isinstance(mp, Mapping):
        mp_norm = dict(mp)
        mp_id = _non_empty_str(mp_norm.get("id"))
        if mp_id is not None and _non_empty_str(mp_norm.get("profile_id")) is None:
            mp_norm["profile_id"] = mp_id
        normalized["machine_profile"] = mp_norm

    return normalized


class KapyAdmissionProvider(AdmissionProvider):
    """Resolves active agent config snapshots and ephemeral credentials from Kapy over HTTP.

    Behavior and error classification:
    - Pre-flight fail-closed checks run before any network call:
      - Missing/blank ``internal_token`` ->
        ``AdmissionTransientError(401, "missing_internal_token")``.
      - Missing/blank ``request.profile_id`` -> ``AdmissionDeniedError(404, "agent_not_found")``.
    - HTTP ``200``: validated in one pass against ``_WakeAdmissionResponse``; malformed JSON
      or schema mismatches raise ``AdmissionTransientError(502, "malformed_admission_response")``.
      Normalizes Kapy's ``provider.kind`` -> ``provider.type`` and top-level string
      ``harness`` -> ``harness_type`` at the SPI boundary while preserving original keys
      and Kapy's ``config_hash`` verbatim.
    - HTTP ``401``: raises ``AdmissionTransientError(401, ...)`` immediately without
      intra-call retry so ``AdmissionGuard`` schedules backoff during token rotation.
    - HTTP ``403`` / ``404`` / ``422`` and other permanent ``4xx``: raise
      ``AdmissionDeniedError`` immediately without retry.
    - HTTP ``408`` / ``429`` / ``5xx`` and ``httpx`` timeout/transport errors: retried
      up to ``settings.admission_retry_attempts`` with exponential backoff honoring
      numeric ``Retry-After``, then raise ``AdmissionTransientError``.
    - Unexpected non-200 ``1xx``/``2xx``/``3xx`` responses: raise
      ``AdmissionTransientError(502, "malformed_admission_response")``.
    - Never logs or includes ``internal_token``, ``ephemeral_credentials``, or API keys
      in ``repr()``, logs, or exception details. Call ``await aclose()`` on shutdown to
      release owned HTTP connection pools (externally injected clients are not closed).
    """

    def __init__(
        self,
        settings: KapyIntegrationSettings,
        *,
        client: httpx.AsyncClient | None = None,
        base_backoff_seconds: float = 0.25,
        max_backoff_seconds: float = 5.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._sleep_fn = sleep_fn
        self._http = ManagedAsyncClient(
            client=client,
            timeout=settings.build_http_timeout(),
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}("
            f"kapy_base_url={self._settings.kapy_base_url!r}, "
            f"admission_retry_attempts={self._settings.admission_retry_attempts})"
        )

    async def aclose(self) -> None:
        """Close the owned ``httpx.AsyncClient`` pool if created internally."""
        await self._http.aclose()

    async def admit(self, request: AdmissionRequest) -> AdmissionResult:
        """Authorize a wake/action/renewal against Kapy and return Turn config and credentials."""
        token = self._settings.resolve_internal_token()
        if token is None:
            raise AdmissionTransientError(
                status_code=401,
                reason="missing_internal_token",
            )

        profile_id = request.profile_id.strip() if request.profile_id is not None else ""
        if not profile_id:
            raise AdmissionDeniedError(
                status_code=404,
                reason="agent_not_found",
            )

        url = f"{self._settings.kapy_base_url}{_WAKE_ADMISSION_PATH}"
        headers = {
            "X-Kapy-Internal-Token": token,
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "namespace": request.namespace,
            "resource_group_id": request.resource_group_id,
            "thread_id": request.thread_id,
            "profile_id": profile_id,
            "last_config_hash": request.last_config_hash,
            "purpose": request.purpose,
        }

        max_attempts = self._settings.admission_retry_attempts
        client = self._http.get()

        for attempt in range(1, max_attempts + 1):
            retry_after: float | None = None
            transient_error: AdmissionTransientError

            try:
                response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                is_timeout = isinstance(exc, httpx.TimeoutException)
                reason = "admission_timeout" if is_timeout else "admission_transport_error"
                status_code = 504 if is_timeout else 503
                logger.warning(
                    "Kapy wake-admission transport failure (attempt %d/%d, thread_id=%s, "
                    "profile_id=%s, purpose=%s, error_type=%s)",
                    attempt,
                    max_attempts,
                    request.thread_id,
                    profile_id,
                    request.purpose,
                    type(exc).__name__,
                )
                transient_error = AdmissionTransientError(
                    status_code=status_code,
                    reason=reason,
                    details={"error_type": type(exc).__name__},
                )
            else:
                status_code = response.status_code
                if status_code == 200:
                    try:
                        parsed = _WakeAdmissionResponse.model_validate_json(response.content)
                    except ValueError:
                        logger.warning(
                            "Kapy wake-admission returned malformed 200 payload "
                            "(thread_id=%s, profile_id=%s, purpose=%s)",
                            request.thread_id,
                            profile_id,
                            request.purpose,
                        )
                        # Suppress __cause__ so ValidationError inputs cannot leak credentials.
                        raise AdmissionTransientError(
                            status_code=502,
                            reason="malformed_admission_response",
                        ) from None

                    return AdmissionResult(
                        config_hash=parsed.config_hash,
                        runtime_config=_normalize_runtime_config(parsed.runtime_config),
                        ephemeral_credentials=parsed.ephemeral_credentials,
                        expires_at_epoch=parsed.expires_at_epoch,
                        snapshot_ref=parsed.snapshot_ref,
                    )

                code, details = _extract_error_info(response, secret=token)

                if status_code == 401:
                    reason = code or "unauthorized"
                    logger.warning(
                        "Kapy wake-admission unauthorized (status=401, reason=%s, "
                        "thread_id=%s, profile_id=%s)",
                        reason,
                        request.thread_id,
                        profile_id,
                    )
                    raise AdmissionTransientError(
                        status_code=401,
                        reason=reason,
                        details=details,
                    )

                if status_code in (408, 429) or status_code >= 500:
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    reason = code or f"http_{status_code}"
                    logger.warning(
                        "Kapy wake-admission transient HTTP %d (attempt %d/%d, reason=%s, "
                        "thread_id=%s, profile_id=%s, retry_after=%s)",
                        status_code,
                        attempt,
                        max_attempts,
                        reason,
                        request.thread_id,
                        profile_id,
                        retry_after,
                    )
                    transient_error = AdmissionTransientError(
                        status_code=status_code,
                        reason=reason,
                        retry_after_seconds=retry_after,
                        details=details,
                    )
                elif 400 <= status_code < 500:
                    reason = code or f"http_{status_code}"
                    logger.warning(
                        "Kapy wake-admission denied (status=%d, reason=%s, "
                        "thread_id=%s, profile_id=%s)",
                        status_code,
                        reason,
                        request.thread_id,
                        profile_id,
                    )
                    raise AdmissionDeniedError(
                        status_code=status_code,
                        reason=reason,
                        details=details,
                    )
                else:
                    # Unexpected non-200 1xx/2xx/3xx response from upstream or proxy.
                    logger.warning(
                        "Kapy wake-admission returned unexpected HTTP %d "
                        "(thread_id=%s, profile_id=%s)",
                        status_code,
                        request.thread_id,
                        profile_id,
                    )
                    raise AdmissionTransientError(
                        status_code=502,
                        reason="malformed_admission_response",
                        details={"upstream_status": status_code},
                    )

            if attempt < max_attempts:
                delay = compute_backoff_seconds(
                    attempt,
                    base_seconds=self._base_backoff_seconds,
                    max_seconds=self._max_backoff_seconds,
                    retry_after_seconds=retry_after,
                )
                await self._sleep_fn(delay)
                continue
            raise transient_error from None

        # Unreachable because max_attempts >= 1 and every branch returns or raises.
        raise AdmissionTransientError(status_code=503, reason="admission_unavailable")


__all__ = ["KapyAdmissionProvider"]
