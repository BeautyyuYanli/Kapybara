"""Async SSE client connecting to Kaly ``GET /v3/threads/{thread_id}/stream``."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote

import httpx2

from .http import KalyUnavailableError, KalyUpstreamError


@dataclass(frozen=True)
class SseEvent:
    """One parsed Server-Sent Event frame emitted by Kaly."""

    event: str
    data: dict[str, Any]
    event_id: str | None = None


class KalySseClient:
    """Streams live Thread observation events and Scheme-2 deltas from Kaly via HTTP SSE."""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str | None = None,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_token = api_token.strip() if api_token and api_token.strip() else None
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx2.AsyncClient(
                base_url=self._base_url,
                timeout=httpx2.Timeout(None, connect=5.0),
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned ``httpx2.AsyncClient`` (no-op when caller injected one)."""
        if self._owns_client:
            await self._client.aclose()

    async def stream_thread(
        self,
        thread_id: str,
        *,
        after_seq: int = 0,
        include_deltas: bool = True,
        last_event_id: str | None = None,
    ) -> AsyncIterator[SseEvent]:
        """Yield parsed ``SseEvent`` items from Kaly ``GET /v3/threads/{id}/stream``."""
        headers: dict[str, str] = {"Accept": "text/event-stream"}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        params = {
            "after_seq": str(max(0, after_seq)),
            "include_deltas": "true" if include_deltas else "false",
        }
        encoded_id = quote(thread_id, safe="")
        try:
            async with self._client.stream(
                "GET",
                f"/v3/threads/{encoded_id}/stream",
                params=params,
                headers=headers,
            ) as resp:
                if resp.status_code >= 400:
                    raw_err = await resp.aread()
                    detail = raw_err.decode("utf-8", errors="replace").strip()
                    raise KalyUpstreamError(
                        resp.status_code,
                        detail or f"Kaly SSE HTTP {resp.status_code}",
                    )
                cur_event: str | None = None
                cur_id: str | None = None
                data_lines: list[str] = []
                async for line in resp.aiter_lines():
                    if not line:
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            try:
                                parsed = json.loads(raw_data)
                                payload = (
                                    parsed if isinstance(parsed, dict) else {"value": parsed}
                                )
                            except json.JSONDecodeError:
                                payload = {"raw": raw_data}
                            yield SseEvent(
                                event=cur_event or "message",
                                data=payload,
                                event_id=cur_id,
                            )
                        cur_event = None
                        cur_id = None
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        cur_event = line.removeprefix("event:").strip()
                    elif line.startswith("id:"):
                        cur_id = line.removeprefix("id:").strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.removeprefix("data:").lstrip())
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            raise KalyUnavailableError(f"Kaly SSE stream failed: {exc}") from exc
