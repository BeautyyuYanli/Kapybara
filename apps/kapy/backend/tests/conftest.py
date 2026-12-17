"""Shared fixtures and hermetic helpers for Kapy backend contract tests."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from pydantic import SecretStr

from kapy.app import create_app
from kapy.config import KapySettings
from kapy.kaly_client import KalyHTTPClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


@pytest.fixture(autouse=True)
def _isolate_kapy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip all ambient ``KAPY_*`` environment variables so every test is hermetic."""
    for key in list(os.environ):
        if key.startswith("KAPY_"):
            monkeypatch.delenv(key, raising=False)


def run_alembic_upgrade(sqlite_path: Path) -> str:
    """Run real Alembic ``upgrade head`` against ``sqlite_path`` and return its async URL."""
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{sqlite_path}")
    command.upgrade(cfg, "head")
    return f"sqlite+aiosqlite:///{sqlite_path}"


def make_settings(
    db_url: str,
    *,
    kaly_base_url: str = "http://kaly.test:8000",
    kaly_api_token: str | None = "va-secret-token",
    web_token: str | None = None,
    internal_token: str | None = "kapy-internal-secret",
    secret_encryption_key: str | None = "unit-test-master-key",
    cors_origins: list[str] | None = None,
) -> KapySettings:
    """Build an explicit ``KapySettings`` instance isolated from host environment."""
    return KapySettings(
        database_url=db_url,
        kaly_base_url=kaly_base_url,
        kaly_api_token=SecretStr(kaly_api_token) if kaly_api_token else None,
        web_token=SecretStr(web_token) if web_token else None,
        internal_token=SecretStr(internal_token) if internal_token else None,
        secret_encryption_key=(
            SecretStr(secret_encryption_key) if secret_encryption_key else None
        ),
        cors_origins=cors_origins or [],
    )


def build_test_app(
    sqlite_path: Path,
    *,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    kaly_base_url: str = "http://kaly.test:8000",
    kaly_api_token: str | None = "va-secret-token",
    web_token: str | None = None,
    internal_token: str | None = "kapy-internal-secret",
    secret_encryption_key: str | None = "unit-test-master-key",
    cors_origins: list[str] | None = None,
) -> FastAPI:
    """Run real Alembic migrations on a temp SQLite DB and return a wired FastAPI app."""
    db_url = run_alembic_upgrade(sqlite_path)
    settings = make_settings(
        db_url,
        kaly_base_url=kaly_base_url,
        kaly_api_token=kaly_api_token,
        web_token=web_token,
        internal_token=internal_token,
        secret_encryption_key=secret_encryption_key,
        cors_origins=cors_origins,
    )
    va_client: KalyHTTPClient | None = None
    if handler is not None:
        va_client = KalyHTTPClient(
            base_url=settings.kaly_base_url,
            api_token=kaly_api_token,
            timeout_seconds=settings.kaly_timeout_seconds,
            transport=httpx.MockTransport(handler),
        )
    return create_app(settings, kaly_client=va_client)
