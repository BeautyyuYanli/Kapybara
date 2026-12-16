"""``ActorCallbackSink`` SPI implementation forwarding actor callbacks to Kapy over HTTP.

Posts lifecycle events to ``POST {kapy_base_url}/internal/voltagent/actor-callbacks``
authenticated via ``X-Kapy-Internal-Token``. Never imports ``kapy.*`` or accesses
Kapy databases directly.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from voltagent.spi import (
    ActorCallbackSink,
    ManagedAsyncClient,
    compute_backoff_seconds,
)

from ._http import parse_retry_after
from .config import KapyIntegrationSettings

logger = logging.getLogger(__name__)

_ACTOR_CALLBACKS_PATH = "/internal/voltagent/actor-callbacks"


def _resolve_callback_ids(payload: Mapping[str, Any]) -> tuple[str, str]:
    raw_event_id = payload.get("event_id")
    if isinstance(raw_event_id, str) and raw_event_id.strip():
        event_id = raw_event_id.strip()
    else:
        event_id = f"cbk_{uuid.uuid4().hex}"

    raw_idempotency_key = payload.get("idempotency_key")
    if isinstance(raw_idempotency_key, str) and raw_idempotency_key.strip():
        idempotency_key = raw_idempotency_key.strip()
    else:
        idempotency_key = event_id

    return event_id, idempotency_key


class KapyActorCallbackSink(ActorCallbackSink):
    """Delivers VoltAgent ExecutionActor callbacks to Kapy's internal HTTP endpoint.

    Behavior and invariants:
    - Fail-closed pre-flight check: raises ``ValueError`` before issuing any HTTP
      request when ``KAPY_INTEGRATION_INTERNAL_TOKEN`` is unset or blank.
    - Preserves caller-supplied non-empty ``payload["event_id"]`` and
      ``payload["idempotency_key"]`` verbatim; generates ``cbk_<hex>`` when
      ``event_id`` is omitted/blank and defaults ``idempotency_key`` to
      ``event_id``. Both values are resolved once per ``emit()`` call so every
      retry attempt carries identical idempotency identifiers.
    - Non-raising delivery after pre-flight validation: HTTP errors and transport
      failures never raise back to callers (preserving Thread lease release).
      HTTP ``429``, ``5xx``, and ``httpx`` timeout/transport errors retry up to
      ``settings.callback_retry_attempts`` with exponential backoff honoring
      numeric ``Retry-After``, logging an error and returning ``None`` when
      exhausted; other non-2xx responses stop immediately with a warning.
    - Never logs ``internal_token`` or payload values, and omits secrets from
      ``repr()``. Call ``await aclose()`` on shutdown to close owned HTTP pools
      (externally injected clients are not closed).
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
            f"callback_retry_attempts={self._settings.callback_retry_attempts})"
        )

    async def aclose(self) -> None:
        """Close the owned ``httpx.AsyncClient`` pool if created internally."""
        await self._http.aclose()

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        """POST an actor callback event to Kapy with bounded retries and stable idempotency.

        Raises ``ValueError`` before any network I/O when ``internal_token`` is unset.
        All subsequent HTTP and transport errors are logged and suppressed so caller
        leases are never stalled or aborted by callback delivery failures.
        """
        token = self._settings.resolve_internal_token()
        if token is None:
            raise ValueError(
                "KAPY_INTEGRATION_INTERNAL_TOKEN is required to emit Kapy actor callbacks"
            )

        event_id, idempotency_key = _resolve_callback_ids(payload)
        url = f"{self._settings.kapy_base_url}{_ACTOR_CALLBACKS_PATH}"
        headers = {
            "X-Kapy-Internal-Token": token,
            "Content-Type": "application/json",
        }
        body: dict[str, Any] = {
            "event_type": event_type,
            "payload": dict(payload),
            "event_id": event_id,
            "idempotency_key": idempotency_key,
        }

        max_attempts = self._settings.callback_retry_attempts
        client = self._http.get()

        for attempt in range(1, max_attempts + 1):
            retry_after: float | None = None
            failure_desc: str

            try:
                response = await client.post(url, headers=headers, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.warning(
                    "Kapy actor callback transport failure (attempt %d/%d, event_type=%s, "
                    "event_id=%s, idempotency_key=%s, error_type=%s)",
                    attempt,
                    max_attempts,
                    event_type,
                    event_id,
                    idempotency_key,
                    type(exc).__name__,
                )
                failure_desc = f"transport error ({type(exc).__name__})"
            else:
                status_code = response.status_code
                if 200 <= status_code < 300:
                    return None
                if status_code == 429 or status_code >= 500:
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    logger.warning(
                        "Kapy actor callback retryable HTTP %d (attempt %d/%d, event_type=%s, "
                        "event_id=%s, idempotency_key=%s, retry_after=%s)",
                        status_code,
                        attempt,
                        max_attempts,
                        event_type,
                        event_id,
                        idempotency_key,
                        retry_after,
                    )
                    failure_desc = f"HTTP {status_code}"
                else:
                    logger.warning(
                        "Kapy actor callback rejected with non-retryable HTTP %d; stopping retries "
                        "(event_type=%s, event_id=%s, idempotency_key=%s)",
                        status_code,
                        event_type,
                        event_id,
                        idempotency_key,
                    )
                    return None

            if attempt < max_attempts:
                delay = compute_backoff_seconds(
                    attempt,
                    base_seconds=self._base_backoff_seconds,
                    max_seconds=self._max_backoff_seconds,
                    retry_after_seconds=retry_after,
                )
                await self._sleep_fn(delay)
            else:
                logger.error(
                    "Kapy actor callback exhausted all %d attempts after %s "
                    "(event_type=%s, event_id=%s, idempotency_key=%s)",
                    max_attempts,
                    failure_desc,
                    event_type,
                    event_id,
                    idempotency_key,
                )
                return None


__all__ = ["KapyActorCallbackSink"]
