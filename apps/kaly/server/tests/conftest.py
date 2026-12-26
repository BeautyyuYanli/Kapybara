"""Shared pytest fixtures for Kaly storage and SPI tests.

PostgreSQL-backed integration tests activate ONLY when
``KALY_TEST_DATABASE_URL`` is explicitly set (never falling back to
``KALY_DATABASE_URL`` so local developer databases cannot be truncated by
accident). Before each PG test, all 18 ``kaly_*`` tables derived from
``target_metadata.sorted_tables`` are truncated with ``CASCADE``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncSession

from kaly.channel_switchboard import (
    SwitchboardChannelStack,
    build_switchboard_channel_stack,
)
from kaly.loop.wake_hook import ThreadWakeHook
from kaly.storage.db import Database, normalize_database_url
from kaly.storage.models import (
    SwitchboardInboxItem,
    SwitchboardPriority,
    SwitchboardSource,
    target_metadata,
)
from kaly.storage.redis import RedisClient
from kaly.switchboard.models import SwitchboardEnqueueInput
from kaly.switchboard.service import SwitchboardService

SERVER_ROOT = Path(__file__).resolve().parents[1]

ALL_KALY_TABLES: tuple[str, ...] = tuple(
    table.name for table in reversed(target_metadata.sorted_tables)
)

SwitchboardTestStack = SwitchboardChannelStack


def make_switchboard_stack(
    redis: RedisClient | None = None,
    *,
    max_wake_hops: int = 16,
    auto_wake_idle_reset_seconds: int = 300,
    max_drafts_per_turn: int = 3,
    max_tracked_turns: int = 1024,
    max_draft_bytes: int = 256 * 1024,
    actor_callbacks: Any = None,
) -> SwitchboardChannelStack:
    """Construct a fully wired Switchboard v1 + Channel router/egress test stack."""
    return build_switchboard_channel_stack(
        redis=redis,
        wake_hook=ThreadWakeHook(),
        max_wake_hops=max_wake_hops,
        auto_wake_idle_reset_seconds=auto_wake_idle_reset_seconds,
        actor_callbacks=actor_callbacks,
        max_tracked_turns=max_tracked_turns,
        max_drafts_per_turn=max_drafts_per_turn,
        max_draft_bytes=max_draft_bytes,
    )


async def enqueue_test_thread_input(
    session: AsyncSession,
    *,
    thread_id: str,
    channel_id: str | None = None,
    channel_message_id: str | None = None,
    source_id: str | None = None,
    text: str = "seed",
    priority: SwitchboardPriority = "normal",
    now: datetime | None = None,
) -> SwitchboardInboxItem:
    """Enqueue a Switchboard v1 inbox item for a Thread inside the caller's session."""
    endpoint_id = f"thread:{thread_id}"
    resolved_source_id = source_id
    auto_bind = False
    if resolved_source_id is None:
        if channel_id is not None:
            candidate = f"channel:{channel_id}"
            existing = await session.get(SwitchboardSource, (endpoint_id, candidate))
            if existing is not None:
                resolved_source_id = candidate
        if resolved_source_id is None:
            resolved_source_id = "direct:test"
            auto_bind = True
    elif resolved_source_id.startswith("direct:"):
        auto_bind = True

    svc = SwitchboardService(wake_hook=ThreadWakeHook())
    res = await svc.enqueue(
        session,
        SwitchboardEnqueueInput(
            endpoint_id=endpoint_id,
            source_id=resolved_source_id,
            body_text=text,
            priority=priority,
            external_message_id=channel_message_id,
            sink_context={"channel_id": channel_id} if channel_id is not None else {},
            auto_bind_direct=auto_bind,
        ),
        now=now,
    )
    return res.item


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
    """Provide an initialized ``Database`` with all 18 tables freshly truncated."""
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
