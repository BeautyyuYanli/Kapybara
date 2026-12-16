"""Shared pytest fixtures and helpers for ``packages/kapy_integration/tests``."""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest


@pytest.fixture(autouse=True)
def _isolate_host_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear host ``KAPY_INTEGRATION_*`` and OTel env vars before every test.

    Ensures deterministic test execution regardless of ambient developer or CI
    environment variables (including subprocess tests inheriting ``os.environ``).
    """
    for key in list(os.environ):
        if key.startswith("KAPY_INTEGRATION_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)


def spy_owned_async_clients(
    monkeypatch: pytest.MonkeyPatch,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[httpx.AsyncClient]:
    """Intercept ``httpx.AsyncClient(...)`` creation to observe internally owned clients.

    When ``transport`` is provided, attaches it to each newly created client so
    unit tests can exercise a component's real ``ManagedAsyncClient`` ownership
    and ``aclose()`` lifecycle without injecting an external ``client=``.
    """
    real_cls = httpx.AsyncClient
    created: list[httpx.AsyncClient] = []

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        if transport is not None and "transport" not in kwargs:
            kwargs["transport"] = transport
        client = real_cls(*args, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", _factory)
    return created
