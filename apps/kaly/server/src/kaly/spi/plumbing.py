"""Shared host-agnostic SPI plumbing built into Kaly Core (Design 08 §1).

Every Kaly deployment — whether running the built-in ``StandaloneAdapter``
or an external host plugin selected via ``KALY_INTEGRATION`` — shares these
four runtime subsystems:
1. ``AdmissionGuard``: permanent denial vs transient backoff classification,
   proactive renewal window checks, and strictly in-memory credential retention.
2. ``sanitize_history_for_provider_switch``: strips vendor-private opaque fields
   and encrypted-only reasoning parts when switching LLM provider families (LD-9)
   without corrupting tool-call arguments or tool-return payloads.
3. ``CallbackDispatcher`` + HMAC-SHA256 webhook signing/verification: non-blocking
   async outbox with bounded exponential backoff retries so slow webhooks never
   stall Thread lease release.
4. ``KalyMetrics``, ``is_sensitive_key``, ``scrub_telemetry_attributes``,
   and ``render_prometheus_metrics``: shared credential-key classification,
   standard Prometheus gauges/counters, secret scrubbing, and
   ``machine_owner_rg_id`` billing attribution normalization.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import hashlib
import hmac
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import anyio
import httpx
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)

from kaly.storage.ids import new_artifact_uri, new_id

from .protocols import (
    AdmissionDeniedError,
    AdmissionProvider,
    AdmissionRequest,
    AdmissionResult,
    AdmissionTransientError,
    ArtifactStore,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared Lazy httpx.AsyncClient Lifecycle Helper
# ---------------------------------------------------------------------------


class ManagedAsyncClient:
    """Manages an injected external ``httpx.AsyncClient`` or a lazily owned one.

    Callers that receive an optional ``client`` for testing/DI delegate to this
    helper so owned clients are created on first use and closed cleanly without
    ever closing caller-owned clients.
    """

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: httpx.Timeout,
        verify: Any = True,
    ) -> None:
        self._external_client = client
        self._timeout = timeout
        self._verify = verify
        self._owned_client: httpx.AsyncClient | None = None

    def get(self) -> httpx.AsyncClient:
        """Return the external client if supplied, otherwise lazily create an owned one."""
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=self._timeout, verify=self._verify)
        return self._owned_client

    async def aclose(self) -> None:
        """Close the internal client if owned by this helper."""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None


_LOCAL_FS_MISSING = object()


def _get_local_blob_io(artifact_store: ArtifactStore, attr: str) -> Callable[..., Any] | None:
    """Return local direct blob I/O method only when the store is actually backed by local FS.

    Wrappers such as ``KapyArtifactStore`` expose ``write_blob``/``read_blob`` methods on the
    class even when configured for ``s3``, while exposing ``local_fs_store = None``. Skipping
    the local fast path when ``local_fs_store is None`` routes S3 wrappers cleanly through
    ``issue_upload_url`` / ``issue_download_url``.
    """
    if getattr(artifact_store, "local_fs_store", _LOCAL_FS_MISSING) is None:
        return None
    fn = getattr(artifact_store, attr, None)
    return fn if callable(fn) else None


async def write_artifact_blob(
    artifact_store: ArtifactStore,
    *,
    namespace: str,
    resource_group_id: str,
    data: bytes,
    filename: str,
    mime: str,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Persist ``data`` to ``artifact_store`` (local direct I/O or presigned URL upload)."""
    local_writer = _get_local_blob_io(artifact_store, "write_blob")
    if local_writer is not None:
        artifact_uri = new_artifact_uri()
        artifact_id = artifact_uri.removeprefix("artifact://")
        await anyio.to_thread.run_sync(
            functools.partial(
                local_writer,
                namespace=namespace,
                resource_group_id=resource_group_id,
                artifact_id=artifact_id,
                data=data,
                filename=filename,
                mime=mime,
            )
        )
        return artifact_uri

    descriptor = await artifact_store.issue_upload_url(
        namespace=namespace,
        resource_group_id=resource_group_id,
        filename=filename,
        mime=mime,
    )
    artifact_uri = descriptor["artifact_uri"]
    upload_url = descriptor["upload_url"]
    method = descriptor.get("method", "PUT").upper()
    async with contextlib.AsyncExitStack() as stack:
        client = (
            http_client
            if http_client is not None
            else await stack.enter_async_context(
                httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
            )
        )
        resp = await client.request(
            method,
            upload_url,
            content=data,
            headers={"Content-Type": mime},
        )
        resp.raise_for_status()
    return artifact_uri


async def read_artifact_blob(
    artifact_store: ArtifactStore,
    *,
    namespace: str,
    artifact_uri: str,
    http_client: httpx.AsyncClient,
) -> tuple[bytes, dict[str, Any]]:
    """Read ``artifact_uri`` from ``artifact_store`` scoped strictly to ``namespace``."""
    local_reader = _get_local_blob_io(artifact_store, "read_blob")
    if local_reader is not None:
        raw = await anyio.to_thread.run_sync(
            functools.partial(
                local_reader,
                namespace=namespace,
                artifact_uri=artifact_uri,
            )
        )
        data_bytes, meta = raw  # type: ignore[misc]
        return bytes(data_bytes), dict(meta) if isinstance(meta, Mapping) else {}

    download_url = await artifact_store.issue_download_url(
        namespace=namespace,
        artifact_uri=artifact_uri,
    )
    resp = await http_client.get(download_url)
    if resp.status_code == 404:
        raise FileNotFoundError(f"Artifact '{artifact_uri}' not found in namespace '{namespace}'")
    resp.raise_for_status()
    return resp.content, {"mime": resp.headers.get("content-type", "application/octet-stream")}


async def delete_artifact_blob(
    artifact_store: ArtifactStore,
    *,
    namespace: str,
    artifact_uri: str,
    resource_group_id: str | None = None,
) -> bool | None:
    """Delete a single artifact blob when supported by ``artifact_store``.

    Returns ``True`` if deleted, ``False`` if already absent, or ``None`` if the store
    does not implement single-artifact deletion (or raises ``NotImplementedError``).
    """
    deleter = getattr(artifact_store, "delete_blob", None)
    if not callable(deleter):
        return None
    try:
        res = deleter(
            namespace=namespace,
            artifact_uri=artifact_uri,
            resource_group_id=resource_group_id,
        )
        if inspect.isawaitable(res):
            return bool(await res)
        return bool(res)
    except NotImplementedError:
        return None


# ---------------------------------------------------------------------------
# 1. Admission Lifecycle Guard & Backoff
# ---------------------------------------------------------------------------

_PERMANENT_DENIAL_CODES: frozenset[int] = frozenset({401, 403, 404})


def compute_backoff_seconds(
    attempt: int,
    *,
    base_seconds: float = 1.0,
    max_seconds: float = 60.0,
    retry_after_seconds: float | None = None,
) -> float:
    """Compute bounded exponential backoff delay for transient failures."""
    if retry_after_seconds is not None and retry_after_seconds > 0:
        return min(max_seconds, float(retry_after_seconds))
    exponent = max(0, attempt - 1)
    delay = base_seconds * (2**exponent)
    return min(max_seconds, float(delay))


@dataclass(frozen=True)
class AdmissionOutcome:
    """Classified result of an ``AdmissionGuard.check`` call."""

    status: Literal["admitted", "denied", "transient_error"]
    result: AdmissionResult | None = None
    status_code: int | None = None
    reason: str | None = None
    retry_after_seconds: float | None = None
    backoff_seconds: float | None = None
    config_changed: bool = False


class AdmissionGuard:
    """Wraps any ``AdmissionProvider`` with fail-closed classification and memory-only creds.

    Ephemeral credentials returned by ``AdmissionProvider.admit`` are retained
    exclusively in this guard's process-local dictionary keyed by ``thread_id``
    and cleared immediately on permanent denial or explicit lease release.
    """

    def __init__(
        self,
        provider: AdmissionProvider,
        *,
        renewal_margin_seconds: float = 120.0,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        self._provider = provider
        self._renewal_margin_seconds = renewal_margin_seconds
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._ephemeral_credentials: dict[str, dict[str, Any]] = {}

    async def check(
        self,
        request: AdmissionRequest,
        *,
        attempt: int = 1,
    ) -> AdmissionOutcome:
        """Invoke ``AdmissionProvider.admit`` and classify admitted/denied/transient."""
        try:
            result = await self._provider.admit(request)
        except AdmissionDeniedError as exc:
            self._ephemeral_credentials.pop(request.thread_id, None)
            return AdmissionOutcome(
                status="denied",
                status_code=exc.status_code,
                reason=exc.reason,
            )
        except AdmissionTransientError as exc:
            delay = compute_backoff_seconds(
                attempt,
                base_seconds=self._base_backoff_seconds,
                max_seconds=self._max_backoff_seconds,
                retry_after_seconds=exc.retry_after_seconds,
            )
            return AdmissionOutcome(
                status="transient_error",
                status_code=exc.status_code,
                reason=exc.reason,
                retry_after_seconds=exc.retry_after_seconds,
                backoff_seconds=delay,
            )
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in _PERMANENT_DENIAL_CODES:
                self._ephemeral_credentials.pop(request.thread_id, None)
                return AdmissionOutcome(
                    status="denied",
                    status_code=status_code,
                    reason=f"http_{status_code}",
                )
            retry_after = parse_retry_after(exc.response.headers.get("retry-after"))
            delay = compute_backoff_seconds(
                attempt,
                base_seconds=self._base_backoff_seconds,
                max_seconds=self._max_backoff_seconds,
                retry_after_seconds=retry_after,
            )
            return AdmissionOutcome(
                status="transient_error",
                status_code=status_code,
                reason=f"http_{status_code}",
                retry_after_seconds=retry_after,
                backoff_seconds=delay,
            )
        except (httpx.TimeoutException, httpx.TransportError, TimeoutError, OSError) as exc:
            delay = compute_backoff_seconds(
                attempt,
                base_seconds=self._base_backoff_seconds,
                max_seconds=self._max_backoff_seconds,
            )
            return AdmissionOutcome(
                status="transient_error",
                status_code=503,
                reason=type(exc).__name__,
                backoff_seconds=delay,
            )

        self._ephemeral_credentials[request.thread_id] = copy.deepcopy(
            dict(result.ephemeral_credentials)
        )
        config_changed = (
            request.last_config_hash is not None and request.last_config_hash != result.config_hash
        )
        return AdmissionOutcome(
            status="admitted",
            result=result,
            status_code=200,
            config_changed=config_changed,
        )

    def is_renewal_due(
        self,
        result: AdmissionResult,
        *,
        now_epoch: float | None = None,
    ) -> bool:
        """Return ``True`` when an admission result is inside its proactive renewal window."""
        if result.expires_at_epoch is None:
            return False
        now = time.time() if now_epoch is None else now_epoch
        return now >= (result.expires_at_epoch - self._renewal_margin_seconds)

    def get_ephemeral_credentials(self, thread_id: str) -> Mapping[str, Any] | None:
        """Return in-memory ephemeral credentials for ``thread_id``, or ``None``."""
        creds = self._ephemeral_credentials.get(thread_id)
        return dict(creds) if creds is not None else None

    def clear_credentials(self, thread_id: str) -> None:
        """Evict cached in-memory credentials for ``thread_id`` on lease release or revoke."""
        self._ephemeral_credentials.pop(thread_id, None)


def parse_retry_after(raw: str | None) -> float | None:
    """Parse a positive numeric ``Retry-After`` header value in seconds, or ``None``."""
    if not raw:
        return None
    try:
        parsed = float(raw.strip())
    except ValueError:
        return None
    return parsed if parsed > 0 else None


# ---------------------------------------------------------------------------
# 2. Cross-Provider History Sanitizer (LD-9)
# ---------------------------------------------------------------------------

VENDOR_OPAQUE_FIELDS: frozenset[str] = frozenset(
    {
        "provider_details",
        "thought_signature",
        "thinking_signature",
        "signature",
        "encrypted_content",
        "encrypted_reasoning",
        "reasoning_opaque",
        "cache_control",
    }
)

_ENCRYPTED_REASONING_PART_TYPES: frozenset[str] = frozenset(
    {"redacted_thinking", "encrypted_reasoning"}
)
_REASONING_PART_TYPES: frozenset[str] = frozenset(
    {"thinking", "reasoning", "thought", "redacted_thinking", "encrypted_reasoning"}
)
_ENCRYPTED_FIELDS: frozenset[str] = frozenset(
    {"encrypted_content", "encrypted_reasoning", "reasoning_opaque"}
)
_TOOL_CALL_PART_TYPES: frozenset[str] = frozenset(
    {"tool-call", "tool_call", "tool_use", "function_call", "function"}
)
_TOOL_RETURN_PART_TYPES: frozenset[str] = frozenset(
    {"tool-return", "tool_return", "tool_result", "function_response"}
)
_TOOL_CALL_PAYLOAD_KEYS: frozenset[str] = frozenset({"args", "input", "arguments", "function"})
_TOOL_RETURN_PAYLOAD_KEYS: frozenset[str] = frozenset({"content", "output", "result", "response"})


def _normalize_provider_family(provider: str | None) -> str | None:
    if provider is None:
        return None
    cleaned = provider.strip().lower()
    if cleaned == "gemini":
        return "google"
    return cleaned


def _strip_opaque_fields(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {
            key: _strip_opaque_fields(value)
            for key, value in obj.items()
            if key not in VENDOR_OPAQUE_FIELDS
        }
    if isinstance(obj, list):
        return [_strip_opaque_fields(item) for item in obj]
    return copy.deepcopy(obj)


def _is_encrypted_only_reasoning_part(original_part: Mapping[str, Any]) -> bool:
    part_type = str(original_part.get("part_kind") or original_part.get("type") or "").lower()
    if part_type in _ENCRYPTED_REASONING_PART_TYPES:
        return True
    has_encrypted_field = any(k in original_part for k in _ENCRYPTED_FIELDS)
    if part_type not in _REASONING_PART_TYPES and not has_encrypted_field:
        return False

    for text_key in ("content", "text", "thinking", "summary"):
        val = original_part.get(text_key)
        if isinstance(val, str) and val.strip():
            return False
        if isinstance(val, list) and any(
            isinstance(item, Mapping)
            and isinstance(item.get("text"), str)
            and item["text"].strip()
            for item in val
        ):
            return False
    return True


def _sanitize_part_dict(
    part: Mapping[str, Any], *, default_part_type: str | None = None
) -> dict[str, Any]:
    part_type = str(
        part.get("part_kind") or part.get("type") or default_part_type or ""
    ).lower()
    preserved_keys: frozenset[str] = frozenset()
    if part_type in _TOOL_CALL_PART_TYPES:
        preserved_keys = _TOOL_CALL_PAYLOAD_KEYS
    elif part_type in _TOOL_RETURN_PART_TYPES:
        preserved_keys = _TOOL_RETURN_PAYLOAD_KEYS

    cleaned: dict[str, Any] = {}
    for key, value in part.items():
        if key in VENDOR_OPAQUE_FIELDS:
            continue
        if key in preserved_keys:
            # Preserve tool-call arguments and tool-return payloads verbatim so
            # domain keys such as "signature" inside user/tool data survive.
            cleaned[key] = copy.deepcopy(value)
        else:
            cleaned[key] = _strip_opaque_fields(value)
    return cleaned


def _sanitize_part_list(parts: Sequence[Any]) -> list[Any]:
    sanitized: list[Any] = []
    for item in parts:
        if isinstance(item, Mapping):
            if _is_encrypted_only_reasoning_part(item):
                continue
            sanitized.append(_sanitize_part_dict(item))
        else:
            sanitized.append(copy.deepcopy(item))
    return sanitized


def sanitize_history_for_provider_switch(
    messages: Sequence[Mapping[str, Any]],
    *,
    previous_provider: str | None,
    next_provider: str | None,
) -> list[dict[str, Any]]:
    """Return a deep copy of ``messages`` safe for ``next_provider``.

    When ``previous_provider`` and ``next_provider`` resolve to the same
    provider family, returns an unmodified deep copy to preserve Prompt Cache
    prefixes. When switching provider families, strips vendor-private opaque
    fields at message and part metadata levels and drops encrypted-only
    reasoning parts while preserving tool-call arguments, tool-return payloads,
    text, and turn ordering verbatim.
    """
    prev_family = _normalize_provider_family(previous_provider)
    next_family = _normalize_provider_family(next_provider)
    if prev_family == next_family:
        return [copy.deepcopy(dict(msg)) for msg in messages]

    result: list[dict[str, Any]] = []
    for raw_msg in messages:
        is_tool_role = str(raw_msg.get("role") or "").lower() == "tool"
        msg: dict[str, Any] = {}
        for key, value in raw_msg.items():
            if key in VENDOR_OPAQUE_FIELDS:
                continue
            if is_tool_role and key in _TOOL_RETURN_PAYLOAD_KEYS:
                msg[key] = copy.deepcopy(value)
            elif key in ("parts", "content") and isinstance(value, list):
                msg[key] = _sanitize_part_list(value)
            elif key == "tool_calls" and isinstance(value, list):
                msg[key] = [
                    _sanitize_part_dict(tc, default_part_type="tool_call")
                    if isinstance(tc, Mapping)
                    else copy.deepcopy(tc)
                    for tc in value
                ]
            else:
                msg[key] = _strip_opaque_fields(value)
        result.append(msg)
    return result


# ---------------------------------------------------------------------------
# 3. Signed Webhook Callback Dispatcher
# ---------------------------------------------------------------------------


def sign_webhook_payload(
    secret: str,
    timestamp: str | int,
    raw_body: bytes | str,
) -> str:
    """Compute ``v1=<HMAC-SHA256(secret, f'{ts}.{raw_body}')>`` webhook signature."""
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    signing_input = f"{timestamp}.".encode() + body_bytes
    digest = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_webhook_signature(
    secret: str,
    timestamp: str | int,
    raw_body: bytes | str,
    signature: str,
    *,
    max_age_seconds: float | None = 300.0,
    now_epoch: float | None = None,
) -> bool:
    """Constant-time verify a Kaly webhook signature and optional timestamp window."""
    if not signature.startswith("v1="):
        return False
    if max_age_seconds is not None:
        try:
            ts_val = float(timestamp)
        except (TypeError, ValueError):
            return False
        now = time.time() if now_epoch is None else now_epoch
        if abs(now - ts_val) > max_age_seconds:
            return False
    expected = sign_webhook_payload(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True)
class _QueuedCallback:
    event_id: str
    event_type: str
    payload: dict[str, Any]


class CallbackDispatcher:
    """Non-blocking async outbox delivering signed Kaly webhook callbacks.

    Outbound wire format:
    - Body (compact sorted JSON): ``{"event_id": ..., "event_type": ..., "payload": {...}}``.
    - Headers: ``Content-Type: application/json``, ``X-Kaly-Event-Id`` (stable
      across retries for idempotency), ``X-Kaly-Timestamp`` (Unix epoch seconds),
      and ``X-Kaly-Signature: v1=<hmac-sha256>`` when ``secret`` is configured.

    Queue & retry behavior:
    - ``enqueue()`` uses ``put_nowait`` so slow external endpoints never block
      Thread lease release; if the outbox is full or already closed, the event
      is dropped with a warning log and its ``event_id`` is still returned.
    - Delivers with ``connect=5s, read=15s`` timeouts, retrying up to
      ``max_attempts`` (default 6) with bounded exponential backoff (honoring
      numeric ``Retry-After``) on network errors, HTTP 429, or 5xx responses,
      and stopping immediately on all other non-2xx responses.
    """

    def __init__(
        self,
        *,
        webhook_url: str,
        secret: str | None = None,
        max_attempts: int = 6,
        base_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 30.0,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        max_queue_size: int = 1000,
        client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._webhook_url = webhook_url
        self._secret = secret
        self._max_attempts = max(1, max_attempts)
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=read_timeout,
            write=read_timeout,
            pool=connect_timeout,
        )
        self._queue: asyncio.Queue[_QueuedCallback] = asyncio.Queue(maxsize=max_queue_size)
        self._http = ManagedAsyncClient(client=client, timeout=self._timeout)
        self._sleep_fn = sleep_fn
        self._worker_task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        """Ensure the background delivery worker task is running."""
        if self._closed:
            return
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._run_loop(), name="kaly-callbacks")

    def enqueue(
        self,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        event_id: str | None = None,
    ) -> str:
        """Non-blockingly enqueue a callback event and return its idempotency ``event_id``.

        Drops the event with a warning log if the dispatcher is closed or the
        bounded queue is full so callers never block waiting on webhook I/O.
        """
        eid = event_id or new_id("cbk")
        if self._closed:
            logger.warning("CallbackDispatcher is closed; dropping event %s (%s)", eid, event_type)
            return eid
        item = _QueuedCallback(event_id=eid, event_type=event_type, payload=dict(payload))
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.warning(
                "CallbackDispatcher outbox full; dropping event %s (%s)", eid, event_type
            )
            return eid
        try:
            asyncio.get_running_loop()
            self.start()
        except RuntimeError:
            pass
        return eid

    async def deliver_once(
        self,
        *,
        event_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> bool:
        """Deliver a single event with bounded retries; returns ``True`` on 2xx success."""
        body_obj = {
            "event_id": event_id,
            "event_type": event_type,
            "payload": dict(payload),
        }
        raw_body = json.dumps(body_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
        client = self._http.get()

        for attempt in range(1, self._max_attempts + 1):
            ts = str(int(time.time()))
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "X-Kaly-Event-Id": event_id,
                "X-Kaly-Timestamp": ts,
            }
            if self._secret is not None:
                headers["X-Kaly-Signature"] = sign_webhook_payload(
                    self._secret, ts, raw_body
                )

            retryable = False
            retry_after: float | None = None
            try:
                response = await client.post(
                    self._webhook_url,
                    content=raw_body,
                    headers=headers,
                    timeout=self._timeout,
                )
                status = response.status_code
                if 200 <= status < 300:
                    return True
                if status == 429 or status >= 500:
                    retryable = True
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    logger.warning(
                        "Webhook delivery %s attempt %d/%d failed with retryable HTTP %d",
                        event_id,
                        attempt,
                        self._max_attempts,
                        status,
                    )
                else:
                    # Non-2xx, non-retryable status (e.g. 4xx other than 429, or 3xx).
                    logger.warning(
                        "Webhook delivery %s permanently rejected with HTTP %d; stopping retries",
                        event_id,
                        status,
                    )
                    return False
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                retryable = True
                logger.warning(
                    "Webhook delivery %s attempt %d/%d hit transport error: %s",
                    event_id,
                    attempt,
                    self._max_attempts,
                    exc,
                )

            if retryable and attempt < self._max_attempts:
                delay = compute_backoff_seconds(
                    attempt,
                    base_seconds=self._base_backoff_seconds,
                    max_seconds=self._max_backoff_seconds,
                    retry_after_seconds=retry_after,
                )
                await self._sleep_fn(delay)

        logger.error(
            "Webhook delivery %s exhausted all %d attempts", event_id, self._max_attempts
        )
        return False

    async def drain(self) -> None:
        """Wait until all currently queued callback items have finished delivery.

        Wrap calls in ``asyncio.timeout(...)`` when a bounded wait is required.
        """
        self.start()
        await self._queue.join()

    async def close(self, *, drain_timeout: float | None = 5.0) -> None:
        """Optionally drain pending deliveries, stop the worker task, and close owned HTTP pool."""
        self._closed = True
        if self._worker_task is not None and not self._worker_task.done():
            if drain_timeout is not None and drain_timeout > 0:
                try:
                    await asyncio.wait_for(self._queue.join(), timeout=drain_timeout)
                except TimeoutError:
                    logger.warning("CallbackDispatcher drain timed out after %.1fs", drain_timeout)
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        await self._http.aclose()

    async def _run_loop(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self.deliver_once(
                    event_id=item.event_id,
                    event_type=item.event_type,
                    payload=item.payload,
                )
            except Exception:
                logger.exception("Unexpected error delivering callback event %s", item.event_id)
            finally:
                self._queue.task_done()


# ---------------------------------------------------------------------------
# 4. Shared Secret-Key Classifier, Prometheus Metrics & Telemetry Scrubbing
# ---------------------------------------------------------------------------

# Unambiguous credential-key roots matched after normalizing '-' -> '_'.
_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "private_key",
    "authorization",
    "cookie",
    "signing_key",
    "access_key",
)

# Credential-shaped token key names (avoids matching LLM token counters such as
# input_tokens / output_tokens / max_tokens or protocol tokens like fencing_token).
_CREDENTIAL_TOKEN_KEYS: frozenset[str] = frozenset(
    {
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
        "oauth_token",
        "pat_token",
        "service_token",
        "client_token",
        "webhook_token",
        "signing_token",
        "jwt_token",
    }
)
_CREDENTIAL_TOKEN_SUFFIXES: tuple[str, ...] = tuple(
    f"_{name}" for name in _CREDENTIAL_TOKEN_KEYS if name != "token"
)

_SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+[a-z0-9._\-+/=]{8,}"),
    re.compile(r"\bsk-[a-zA-Z0-9_\-]{12,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def is_sensitive_key(key: str) -> bool:
    """Return ``True`` when ``key`` names a credential or secret field.

    Shared across telemetry scrubbing and ``FileAdmissionProvider`` secret
    hygiene (LD-6). Matches credential-shaped keys (e.g. ``api_key``,
    ``x-api-key``, ``x-goog-api-key``, ``secret``, ``password``, ``authorization``,
    ``cookie``, ``credentials``, ``auth_token``, ``access_token``, ``token``)
    while intentionally NOT matching LLM token-count/limit keys
    (``input_tokens``, ``output_tokens``, ``total_tokens``, ``max_tokens``, etc.),
    ``fencing_token``, or ``credential_ttl_seconds``.
    """
    norm = key.strip().lower().replace("-", "_")
    if any(sub in norm for sub in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    if norm in _CREDENTIAL_TOKEN_KEYS or norm.endswith(_CREDENTIAL_TOKEN_SUFFIXES):
        return True
    if norm in ("credential", "credentials") or norm.endswith(("_credential", "_credentials")):
        return True
    return False


def _scrub_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): "[REDACTED]" if is_sensitive_key(str(k)) else _scrub_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    if isinstance(value, str):
        for pattern in _SENSITIVE_VALUE_PATTERNS:
            if pattern.search(value):
                return "[REDACTED]"
    return value


def scrub_telemetry_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub secret keys/values and normalize cross-group ``machine_owner_rg_id`` attribution.

    Ensures Machine usage during cross-group borrowing is attributed to the
    Machine's owner ResourceGroup (``machine_owner_rg_id``) rather than the
    borrowing Thread's ResourceGroup (Design 04 §3.2 / Design 08 §1), while
    preserving LLM token counters (``input_tokens``, ``output_tokens``,
    ``total_tokens``, etc.).
    """
    scrubbed: dict[str, Any] = _scrub_value(attributes)
    owner_rg = scrubbed.get("machine_owner_rg_id") or scrubbed.get("owner_resource_group_id")
    if owner_rg is not None:
        scrubbed["machine_owner_rg_id"] = str(owner_rg)
        scrubbed["billing_resource_group_id"] = str(owner_rg)
    elif "machine_id" in scrubbed and "resource_group_id" in scrubbed:
        scrubbed["machine_owner_rg_id"] = str(scrubbed["resource_group_id"])
        scrubbed["billing_resource_group_id"] = str(scrubbed["resource_group_id"])
    return scrubbed


class KalyMetrics:
    """Standard Prometheus metrics registry for Kaly Gateway and Worker processes.

    Registers the 5 standard runtime metrics from Design 08 §1 onto a dedicated
    or caller-supplied ``CollectorRegistry`` so tests and multi-app instances
    remain cleanly isolated.
    """

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry: CollectorRegistry = (
            registry if registry is not None else CollectorRegistry()
        )
        self.pending_work_queue_depth = Gauge(
            "kaly_pending_work_queue_depth",
            "Number of Kaly threads currently queued with has_pending_work=true.",
            registry=self.registry,
        )
        self.worker_active_leases = Gauge(
            "kaly_worker_active_leases",
            "Number of active Thread leases currently held by kaly-worker.",
            registry=self.registry,
        )
        self.ws_active_subscriptions = Gauge(
            "kaly_ws_active_subscriptions",
            "Number of active multiplexed WS /v3/stream subscriptions.",
            registry=self.registry,
        )
        self.machine_idle_stops_total = Counter(
            "kaly_machine_idle_stops_total",
            "Total logical Machines stopped by the Generalized Worker Idle Stopper.",
            labelnames=("backend_type", "machine_owner_rg_id"),
            registry=self.registry,
        )
        self.machine_lost_total = Counter(
            "kaly_machine_lost_total",
            "Total Machines reported lost by underlying cloud backends (MachineLostError).",
            labelnames=("backend_type", "machine_owner_rg_id"),
            registry=self.registry,
        )

    def set_pending_work_queue_depth(self, depth: int) -> None:
        """Set ``kaly_pending_work_queue_depth``."""
        self.pending_work_queue_depth.set(depth)

    def set_worker_active_leases(self, count: int) -> None:
        """Set ``kaly_worker_active_leases``."""
        self.worker_active_leases.set(count)

    def set_ws_active_subscriptions(self, count: int) -> None:
        """Set ``kaly_ws_active_subscriptions``."""
        self.ws_active_subscriptions.set(count)

    def inc_machine_idle_stop(
        self,
        *,
        backend_type: str = "unknown",
        machine_owner_rg_id: str = "default",
        amount: float = 1.0,
    ) -> None:
        """Increment ``kaly_machine_idle_stops_total`` attributed to the owner RG."""
        self.machine_idle_stops_total.labels(
            backend_type=backend_type,
            machine_owner_rg_id=machine_owner_rg_id,
        ).inc(amount)

    def inc_machine_lost(
        self,
        *,
        backend_type: str = "unknown",
        machine_owner_rg_id: str = "default",
        amount: float = 1.0,
    ) -> None:
        """Increment ``kaly_machine_lost_total`` attributed to the owner RG."""
        self.machine_lost_total.labels(
            backend_type=backend_type,
            machine_owner_rg_id=machine_owner_rg_id,
        ).inc(amount)

    def record_usage_metrics(self, metrics: Mapping[str, Any]) -> dict[str, Any]:
        """Scrub ``metrics``, update matching standard Prometheus gauges/counters, and return it.

        Recognized keys:
        - ``pending_work_queue_depth: int`` -> sets ``kaly_pending_work_queue_depth``
        - ``worker_active_leases: int`` -> sets ``kaly_worker_active_leases``
        - ``ws_active_subscriptions: int`` -> sets ``kaly_ws_active_subscriptions``
        - ``event == "machine_idle_stop"`` -> increments ``kaly_machine_idle_stops_total``
          labeled with ``backend_type`` and ``machine_owner_rg_id`` (falling back to
          ``resource_group_id`` / ``"default"``)
        - ``event == "machine_lost"`` -> increments ``kaly_machine_lost_total``
          labeled with ``backend_type`` and ``machine_owner_rg_id``
        """
        clean = scrub_telemetry_attributes(metrics)
        if "pending_work_queue_depth" in clean:
            self.set_pending_work_queue_depth(int(clean["pending_work_queue_depth"]))
        if "worker_active_leases" in clean:
            self.set_worker_active_leases(int(clean["worker_active_leases"]))
        if "ws_active_subscriptions" in clean:
            self.set_ws_active_subscriptions(int(clean["ws_active_subscriptions"]))
        event = clean.get("event")
        backend_type = str(clean.get("backend_type") or "unknown")
        owner_rg = str(
            clean.get("machine_owner_rg_id") or clean.get("resource_group_id") or "default"
        )
        if event == "machine_idle_stop":
            self.inc_machine_idle_stop(backend_type=backend_type, machine_owner_rg_id=owner_rg)
        elif event == "machine_lost":
            self.inc_machine_lost(backend_type=backend_type, machine_owner_rg_id=owner_rg)
        return clean


def render_prometheus_metrics(
    target: KalyMetrics | CollectorRegistry,
) -> tuple[bytes, str]:
    """Render Prometheus text exposition bytes and ``Content-Type`` header value."""
    registry = target.registry if isinstance(target, KalyMetrics) else target
    return generate_latest(registry), CONTENT_TYPE_LATEST


__all__ = [
    "VENDOR_OPAQUE_FIELDS",
    "AdmissionGuard",
    "AdmissionOutcome",
    "CallbackDispatcher",
    "ManagedAsyncClient",
    "KalyMetrics",
    "compute_backoff_seconds",
    "delete_artifact_blob",
    "is_sensitive_key",
    "parse_retry_after",
    "read_artifact_blob",
    "render_prometheus_metrics",
    "sanitize_history_for_provider_switch",
    "scrub_telemetry_attributes",
    "sign_webhook_payload",
    "verify_webhook_signature",
    "write_artifact_blob",
]
