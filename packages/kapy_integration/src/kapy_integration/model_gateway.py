"""``ModelGateway`` / ``StreamingModelGateway`` SPI implementation for Kapy.

Normalizes Kapy's ``WakeAdmissionResponse`` provider/credential shape (``kind`` /
``provider_kind``, ``base_url``, ``extra_headers``) into VoltAgent's
``DirectModelGateway`` contract. LLM inference calls go directly from
``voltagent-worker`` to the upstream provider without routing through Kapy's
backend.

Pool & header scope:
- ``invoke()`` and ``stream()`` share a single ``ManagedAsyncClient`` pool
  (default read/write timeout ``120.0s``) and inject per-call ``extra_headers``
  without mutating the shared client or clobbering provider auth/content-type
  headers.
- ``build_pydantic_ai_model()`` normalizes ``type`` and ``base_url`` and
  delegates directly to ``DirectModelGateway.build_pydantic_ai_model()``; it
  constructs provider SDK models directly and does not share this gateway's
  ``ManagedAsyncClient`` pool or inject ``extra_headers``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any, cast

import httpx

from voltagent.spi import (
    DirectModelGateway,
    ManagedAsyncClient,
    ModelStreamChunk,
    StreamingModelGateway,
)


def _normalize_provider_config(
    provider_config: Mapping[str, Any],
    credentials: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a shallow copy of ``provider_config`` normalized for ``DirectModelGateway``.

    Maps Kapy's ``provider.kind`` and ``ephemeral_credentials.provider_kind`` onto
    ``type``, and falls back to ``ephemeral_credentials.base_url`` when
    ``provider_config`` does not specify ``base_url``.
    """
    normalized: dict[str, Any] = dict(provider_config)
    provider_field = normalized.get("provider")
    if isinstance(provider_field, Mapping):
        nested_type = provider_field.get("type") or provider_field.get("kind")
        nested_base_url = provider_field.get("base_url")
    else:
        nested_type = provider_field if isinstance(provider_field, str) else None
        nested_base_url = None

    provider_type = (
        normalized.get("type")
        or normalized.get("kind")
        or nested_type
        or credentials.get("provider_kind")
    )
    if provider_type:
        normalized["type"] = str(provider_type)

    base_url = normalized.get("base_url") or nested_base_url or credentials.get("base_url")
    if base_url:
        normalized["base_url"] = str(base_url)

    return normalized


def _extract_extra_headers(credentials: Mapping[str, Any]) -> dict[str, str]:
    raw = credentials.get("extra_headers")
    if not isinstance(raw, Mapping):
        provider_block = credentials.get("provider")
        if isinstance(provider_block, Mapping):
            raw = provider_block.get("extra_headers")
    if not isinstance(raw, Mapping):
        return {}
    headers: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, str) and key.strip() and value is not None:
            headers[key.strip()] = str(value)
    return headers


class _ExtraHeadersClientProxy:
    """Concurrency-safe per-call header wrapper around a shared ``httpx.AsyncClient``.

    Injects ``extra_headers`` into outgoing ``post()`` and ``stream()`` calls
    without mutating the underlying shared client and without overwriting
    explicit provider authentication or content-type headers.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        extra_headers: Mapping[str, str],
    ) -> None:
        self._client = client
        self._extra_headers = dict(extra_headers)

    def _merge_headers(self, headers: Mapping[str, str] | None) -> httpx.Headers:
        merged = httpx.Headers(self._extra_headers)
        if headers:
            merged.update(headers)
        return merged

    async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return await self._client.post(url, *args, **kwargs)

    def stream(self, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return self._client.stream(method, url, *args, **kwargs)


class KapyModelGateway(StreamingModelGateway):
    """Direct LLM ``ModelGateway`` / ``StreamingModelGateway`` for Kapy admissions.

    Maintains a single shared ``ManagedAsyncClient`` pool across ``invoke()``
    and ``stream()`` (default timeout ``120.0s``; externally injected clients
    are not closed by ``aclose()``). Per-provider ``extra_headers`` in
    ``credentials`` are merged per call without mutating shared client headers
    or overwriting explicit provider auth/content-type headers.
    """

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds)),
        )
        self._default_delegate: DirectModelGateway | None = None

    def _build_delegate(self, credentials: Mapping[str, Any]) -> DirectModelGateway:
        base_client = self._http.get()
        extra_headers = _extract_extra_headers(credentials)
        if extra_headers:
            proxy = _ExtraHeadersClientProxy(base_client, extra_headers)
            return DirectModelGateway(client=cast(httpx.AsyncClient, proxy))
        if self._default_delegate is None:
            self._default_delegate = DirectModelGateway(client=base_client)
        return self._default_delegate

    @staticmethod
    def build_pydantic_ai_model(
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
    ) -> Any:
        """Build a ``pydantic_ai`` model from Kapy-normalized config and ephemeral credentials.

        Normalizes ``type`` and ``base_url`` and delegates directly to
        ``DirectModelGateway.build_pydantic_ai_model()``; does not use this
        gateway's ``ManagedAsyncClient`` pool or merge ``extra_headers``.
        """
        normalized = _normalize_provider_config(provider_config, credentials)
        return DirectModelGateway.build_pydantic_ai_model(normalized, credentials)

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Execute a non-streaming LLM call via ``DirectModelGateway``."""
        normalized = _normalize_provider_config(provider_config, credentials)
        delegate = self._build_delegate(credentials)
        return await delegate.invoke(
            provider_config=normalized,
            credentials=credentials,
            payload=payload,
        )

    async def stream(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> AsyncIterator[ModelStreamChunk]:
        """Execute a streaming SSE LLM call via ``DirectModelGateway``."""
        normalized = _normalize_provider_config(provider_config, credentials)
        delegate = self._build_delegate(credentials)
        async for chunk in delegate.stream(
            provider_config=normalized,
            credentials=credentials,
            payload=payload,
        ):
            yield chunk

    async def aclose(self) -> None:
        """Close the owned ``httpx.AsyncClient`` pool if created internally."""
        self._default_delegate = None
        await self._http.aclose()


__all__ = ["KapyModelGateway"]
