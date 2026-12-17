"""Shared pytest fixtures for Kaly storage and SPI tests.

PostgreSQL-backed integration tests activate ONLY when
``KALY_TEST_DATABASE_URL`` is explicitly set (never falling back to
``KALY_DATABASE_URL`` so local developer databases cannot be truncated by
accident). Before each PG test, all 14 ``kaly_*`` tables derived from
``target_metadata.sorted_tables`` are truncated with ``CASCADE``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncSession

from kaly.storage.db import Database, normalize_database_url
from kaly.storage.models import target_metadata
from kaly.storage.redis import RedisClient

SERVER_ROOT = Path(__file__).resolve().parents[1]

ALL_KALY_TABLES: tuple[str, ...] = tuple(
    table.name for table in reversed(target_metadata.sorted_tables)
)


def make_alembic_config(database_url: str) -> AlembicConfig:
    """Build an Alembic ``Config`` bound to ``database_url`` for test migrations."""
    alembic_cfg = AlembicConfig(str(SERVER_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(SERVER_ROOT / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", normalize_database_url(database_url))
    return alembic_cfg


@pytest.fixture(scope="session")
def pg_url() -> str:
    """Return the explicit test PostgreSQL URL and ensure Alembic head is applied."""
    url = os.environ.get("KALY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration tests require KALY_TEST_DATABASE_URL")
    alembic_command.upgrade(make_alembic_config(url), "head")
    return normalize_database_url(url)


@pytest_asyncio.fixture
async def pg_database(pg_url: str) -> AsyncGenerator[Database]:
    """Provide an initialized ``Database`` with all 14 tables freshly truncated."""
    db = Database.from_url(pg_url, pool_size=5, max_overflow=5)
    try:
        table_list = ", ".join(ALL_KALY_TABLES)
        async with db.engine.begin() as conn:
            await conn.execute(sa.text(f"TRUNCATE TABLE {table_list} RESTART IDENTITY CASCADE"))
        yield db
    finally:
        await db.dispose()


@pytest_asyncio.fixture
async def db_session(pg_database: Database) -> AsyncGenerator[AsyncSession]:
    """Provide a single ``AsyncSession`` bound to ``pg_database``."""
    async with pg_database.session() as session:
        yield session


@pytest_asyncio.fixture
async def redis_client() -> AsyncGenerator[RedisClient]:
    """Provide a live ``RedisClient`` when ``KALY_TEST_REDIS_URL`` is configured."""
    url = os.environ.get("KALY_TEST_REDIS_URL")
    if not url:
        pytest.skip("Live Redis tests require KALY_TEST_REDIS_URL")
    client = RedisClient(url)
    try:
        assert await client.ping() is True
        yield client
    finally:
        await client.close()
