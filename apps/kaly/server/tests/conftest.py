"""Shared pytest fixtures for Kaly v3 unit and PostgreSQL/Redis integration tests.

- ``sqlite_db`` + ``fake_redis``: zero-dependency async SQLite + in-memory
  Redis Pub/Sub fixtures exercising all 13 tables, Switchboard, Agent Loop,
  OutboundCallbackWorker, and HTTP/SSE Gateway routes deterministically.
- ``pg_database`` / ``redis_client``: real PostgreSQL/Redis fixtures activating
  ONLY when ``KALY_TEST_DATABASE_URL`` / ``KALY_TEST_REDIS_URL`` are explicitly
  set.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from kaly.storage.db import Database, normalize_database_url
from kaly.storage.models import target_metadata
from kaly.storage.redis import RedisClient

SERVER_ROOT = Path(__file__).resolve().parents[1]

ALL_KALY_TABLES: tuple[str, ...] = tuple(
    table.name for table in reversed(target_metadata.sorted_tables)
)


class InMemoryRedis:
    """Async in-memory Redis Pub/Sub double implementing Kaly's ``RedisClient`` interface."""

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self._subscribers: dict[str, list[asyncio.Queue[tuple[str, dict[str, Any]]]]] = {}

    async def publish_json(self, channel: str, payload: Mapping[str, Any]) -> int:
        encoded = json.loads(json.dumps(dict(payload), sort_keys=True))
        self.published.append((channel, encoded))
        queues = list(self._subscribers.get(channel, ()))
        for q in queues:
            await q.put((channel, encoded))
        return len(queues)

    async def publish_wake(
        self, thread_id: str | None = None, *, payload: Mapping[str, Any] | None = None
    ) -> int:
        body: dict[str, Any] = dict(payload) if payload is not None else {}
        if thread_id is not None:
            body.setdefault("thread_id", thread_id)
        body.setdefault("type", "wake")
        return await self.publish_json("kaly:wake", body)

    async def publish_outbound_callback_wake(self) -> int:
        return await self.publish_json("kaly:outbound_callbacks:wake", {"type": "wake"})

    async def publish_thread_event(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        return await self.publish_json(f"kaly:thread:{thread_id}:events", payload)

    async def publish_thread_control(self, thread_id: str, payload: Mapping[str, Any]) -> int:
        return await self.publish_json(f"kaly:thread:{thread_id}:control", payload)

    async def publish_machine_revocation(self, payload: Mapping[str, Any]) -> int:
        return await self.publish_json("kaly:machine:revocations", payload)

    async def subscribe_json(self, *channels: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        for ch in channels:
            self._subscribers.setdefault(ch, []).append(q)
        try:
            while True:
                item = await q.get()
                yield item
        finally:
            for ch in channels:
                subs = self._subscribers.get(ch)
                if subs and q in subs:
                    subs.remove(q)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._subscribers.clear()


class SqliteTestDatabase:
    """Thin ``Database``-compatible wrapper backed by an in-memory ``aiosqlite`` engine."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._sessionmaker = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )

    @property
    def engine(self) -> Any:
        return self._engine

    def session(self) -> Any:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _ctx() -> AsyncGenerator[AsyncSession]:
            async with self._sessionmaker() as sess:
                try:
                    yield sess
                except BaseException:
                    await sess.rollback()
                    raise

        return _ctx()

    async def ping(self) -> bool:
        async with self._engine.connect() as conn:
            res = await conn.execute(sa.text("SELECT 1"))
            return res.scalar_one() == 1

    async def dispose(self) -> None:
        await self._engine.dispose()


@pytest_asyncio.fixture
async def sqlite_db() -> AsyncGenerator[Database]:
    """Create a fresh in-memory async SQLite database with all 13 Kaly v3 tables."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @sa.event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_conn: Any, _conn_record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys = ON")
        cur.close()

    @sa.event.listens_for(engine.sync_engine, "before_cursor_execute", retval=True)
    def _rewrite_pg_ddl_for_sqlite(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> tuple[str, Any]:
        del conn, cursor, context, executemany
        if statement.lstrip().upper().startswith("CREATE TABLE"):
            statement = statement.replace("::jsonb", "").replace(
                "DEFAULT (now())", "DEFAULT CURRENT_TIMESTAMP"
            )
        return statement, parameters

    async with engine.begin() as conn:
        await conn.run_sync(target_metadata.create_all)
    db = SqliteTestDatabase(engine)
    try:
        yield db  # type: ignore[misc]
    finally:
        await db.dispose()


@pytest.fixture
def fake_redis() -> InMemoryRedis:
    """Provide a fresh in-memory Pub/Sub Redis test double."""
    return InMemoryRedis()


def make_alembic_config(database_url: str) -> AlembicConfig:
    alembic_cfg = AlembicConfig(str(SERVER_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(SERVER_ROOT / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", normalize_database_url(database_url))
    return alembic_cfg


@pytest.fixture(scope="session")
def pg_url() -> str:
    url = os.environ.get("KALY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration tests require KALY_TEST_DATABASE_URL")
    alembic_command.upgrade(make_alembic_config(url), "head")
    return normalize_database_url(url)


@pytest_asyncio.fixture
async def pg_database(pg_url: str) -> AsyncGenerator[Database]:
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
    async with pg_database.session() as session:
        yield session


@pytest_asyncio.fixture
async def redis_client() -> AsyncGenerator[RedisClient]:
    url = os.environ.get("KALY_TEST_REDIS_URL")
    if not url:
        pytest.skip("Live Redis tests require KALY_TEST_REDIS_URL")
    client = RedisClient(url)
    try:
        assert await client.ping() is True
        yield client
    finally:
        await client.close()
