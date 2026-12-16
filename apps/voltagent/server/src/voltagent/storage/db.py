"""Async PostgreSQL engine and session lifecycle management for VoltAgent.

Uses SQLAlchemy's asyncio extension over ``psycopg`` v3 (``postgresql+psycopg://``).
``Database`` initializes its engine and ``async_sessionmaker`` eagerly in
``__init__`` so misconfigured URLs fail fast during process startup.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from voltagent.config import VoltAgentSettings


def normalize_database_url(database_url: str) -> str:
    """Normalize plain ``postgresql://`` / ``postgres://`` URLs to ``postgresql+psycopg://``."""
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url.removeprefix("postgres://")
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url.removeprefix("postgresql://")
    return database_url


class Database:
    """Owns the async SQLAlchemy engine and session factory for VoltAgent storage.

    Engine pooling parameters come from ``VoltAgentSettings`` (via ``__init__``)
    or explicit arguments (via ``Database.from_url``, which does not read
    ``VOLTAGENT_*`` environment variables). Call ``await db.dispose()`` during
    application shutdown to release pooled PostgreSQL connections cleanly.
    """

    def __init__(self, settings: VoltAgentSettings) -> None:
        self._init_engine(
            database_url=settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout,
            echo=settings.db_echo,
        )

    def _init_engine(
        self,
        *,
        database_url: str,
        pool_size: int,
        max_overflow: int,
        pool_timeout: float,
        echo: bool,
    ) -> None:
        url = normalize_database_url(database_url)
        self._url = url
        self._engine: AsyncEngine = create_async_engine(
            url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_pre_ping=True,
            echo=echo,
        )
        self._session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    @classmethod
    def from_url(
        cls,
        database_url: str,
        *,
        pool_size: int = 10,
        max_overflow: int = 20,
        pool_timeout: float = 30.0,
        echo: bool = False,
    ) -> Database:
        """Construct a ``Database`` directly without reading ``VoltAgentSettings`` from env."""
        instance = cls.__new__(cls)
        instance._init_engine(
            database_url=database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            echo=echo,
        )
        return instance

    @property
    def url(self) -> str:
        """Normalized SQLAlchemy database URL."""
        return self._url

    @property
    def engine(self) -> AsyncEngine:
        """Underlying SQLAlchemy ``AsyncEngine``."""
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Underlying ``async_sessionmaker[AsyncSession]``."""
        return self._session_factory

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """Yield a scoped ``AsyncSession`` and roll back on unhandled errors."""
        async with self._session_factory() as session:
            try:
                yield session
            except BaseException:
                await session.rollback()
                raise

    async def ping(self) -> bool:
        """Execute ``SELECT 1`` to verify PostgreSQL connectivity."""
        async with self._engine.connect() as conn:
            result = await conn.execute(sa.text("SELECT 1"))
            return result.scalar_one() == 1

    async def dispose(self) -> None:
        """Close all pooled connections held by this ``Database``."""
        await self._engine.dispose()


def init_db(settings: VoltAgentSettings) -> Database:
    """Create and return an initialized ``Database`` for process startup."""
    return Database(settings)


async def dispose_db(db: Database) -> None:
    """Dispose an initialized ``Database`` during process shutdown."""
    await db.dispose()


__all__ = ["Database", "dispose_db", "init_db", "normalize_database_url"]
