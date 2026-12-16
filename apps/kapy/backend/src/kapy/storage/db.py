"""Async SQLAlchemy/SQLModel engine and session factory for Kapy's database.

Supports both PostgreSQL (``psycopg`` async pool) and SQLite (``aiosqlite``)
from a single ``KAPY_DATABASE_URL`` configuration value. SQLite connections
enable ``PRAGMA foreign_keys=ON`` on connect so foreign-key invariants match
PostgreSQL, and in-memory SQLite URLs use ``StaticPool`` so all sessions share
the same schema.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool


def _rewrite_postgres_prefix(url: str) -> str:
    """Rewrite generic PostgreSQL URL schemes to ``postgresql+psycopg://``."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def normalize_async_database_url(database_url: str) -> str:
    """Normalize a PostgreSQL or SQLite URL for SQLAlchemy's async engine.

    - ``postgresql://`` and ``postgres://`` -> ``postgresql+psycopg://``
    - ``sqlite://`` (without an explicit driver) -> ``sqlite+aiosqlite://``
    - Already-qualified async driver URLs are preserved verbatim.
    """
    url = _rewrite_postgres_prefix(database_url.strip())
    if url.startswith("sqlite://"):
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    return url


def normalize_sync_database_url(database_url: str) -> str:
    """Normalize a PostgreSQL or SQLite URL for synchronous Alembic execution.

    Allows the same ``KAPY_DATABASE_URL`` environment variable to work for both
    runtime async access and ``alembic upgrade head`` / ``downgrade``.
    """
    url = _rewrite_postgres_prefix(database_url.strip())
    if url.startswith("sqlite+aiosqlite://"):
        return "sqlite://" + url[len("sqlite+aiosqlite://") :]
    return url


def _is_sqlite_memory_url(parsed: URL) -> bool:
    if parsed.get_backend_name() != "sqlite":
        return False
    if parsed.database in (None, "", ":memory:"):
        return True
    return parsed.query.get("mode") == "memory"


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
    """Enable SQLite foreign-key enforcement on every new DBAPI connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def create_async_db_engine(database_url: str, *, echo: bool = False) -> AsyncEngine:
    """Create a configured ``AsyncEngine`` for Kapy's independent database."""
    normalized = normalize_async_database_url(database_url)
    parsed = make_url(normalized)

    if parsed.get_backend_name() == "sqlite":
        kwargs: dict[str, Any] = {
            "echo": echo,
            "connect_args": {"check_same_thread": False},
        }
        if _is_sqlite_memory_url(parsed):
            kwargs["poolclass"] = StaticPool
        engine = create_async_engine(normalized, **kwargs)
        event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
        return engine

    return create_async_engine(normalized, echo=echo, pool_pre_ping=True)


def create_session_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to ``engine``.

    Sets ``expire_on_commit=False`` so ORM objects returned by short-lived
    ``KapyRepository`` sessions remain readable by route handlers after the
    session exits without triggering implicit lazy loads.
    """
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
