"""Alembic migration environment for Kapy's independent lightweight database.

Completely isolated from apps/kaly/server/migrations/. Stores only
Kapy-owned product configuration and lightweight UI bookmarks, never
duplicating Kaly messages, thread events, checkpoints, or machine runtime
records.

Database URL resolution precedence (highest to lowest):
1. Explicit ``sqlalchemy.url`` configured on Alembic ``Config`` (e.g. from
   programmatic callers or tests). ``alembic.ini`` leaves this blank by default.
2. ``KAPY_DATABASE_URL`` environment variable (standard CLI / production usage).
3. ``KapySettings().database_url`` default (local SQLite fallback).
"""

from __future__ import annotations

import os
from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import create_engine, event, pool

from kapy.config import KapySettings
from kapy.storage import normalize_sync_database_url, target_metadata

config = context.config
if (
    config.config_file_name is not None
    and config.file_config is not None
    and config.file_config.has_section("loggers")
):
    fileConfig(config.config_file_name)


def _resolve_sync_url() -> str:
    """Resolve and normalize the synchronous migration database URL.

    Honors explicit Alembic ``sqlalchemy.url`` first so programmatic runs
    cannot be hijacked by an ambient ``KAPY_DATABASE_URL``, falling back to
    ``KAPY_DATABASE_URL`` (when ``alembic.ini`` leaves ``sqlalchemy.url`` blank)
    and finally ``KapySettings().database_url``.
    """
    raw_url = (
        (config.get_main_option("sqlalchemy.url") or "").strip()
        or (os.environ.get("KAPY_DATABASE_URL") or "").strip()
        or KapySettings().database_url
    )
    return normalize_sync_database_url(raw_url)


def run_migrations_offline() -> None:
    """Run migrations in offline SQL-emitting mode."""
    url = _resolve_sync_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live synchronous database connection."""
    url = _resolve_sync_url()
    is_sqlite_url = url.startswith("sqlite")
    connect_args = {"isolation_level": None} if is_sqlite_url else {}
    connectable = create_engine(url, poolclass=pool.NullPool, connect_args=connect_args)

    if is_sqlite_url:
        # Disable Python sqlite3's implicit transaction handling (isolation_level=None)
        # and emit an explicit BEGIN when SQLAlchemy begins a transaction so DDL
        # statements (including batch_alter_table rebuilds) roll back atomically on error.
        @event.listens_for(connectable, "connect")
        def _set_sqlite_manual_isolation(dbapi_connection: Any, _record: Any) -> None:
            dbapi_connection.isolation_level = None

        @event.listens_for(connectable, "begin")
        def _emit_sqlite_begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN")

    with connectable.connect() as connection:
        is_sqlite = connection.dialect.name == "sqlite"
        sqlite_fk_was_on = False
        if is_sqlite:
            # SQLite ignores PRAGMA foreign_keys inside an active transaction, while
            # batch_alter_table table rebuilds (DROP TABLE) fire ON DELETE SET NULL /
            # CASCADE if foreign keys remain enabled. Query and toggle via the raw
            # DBAPI connection outside Alembic's explicit BEGIN..COMMIT/ROLLBACK
            # transaction so DDL and alembic_version remain strictly atomic.
            raw_conn = connection.connection.dbapi_connection
            if raw_conn is not None:
                cur = raw_conn.execute("PRAGMA foreign_keys")
                row = cur.fetchone()
                cur.close()
                sqlite_fk_was_on = bool(row and row[0])
                if sqlite_fk_was_on:
                    raw_conn.execute("PRAGMA foreign_keys = OFF")
        try:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                transactional_ddl=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if is_sqlite and sqlite_fk_was_on:
                if connection.in_transaction():
                    connection.rollback()
                raw_conn = connection.connection.dbapi_connection
                if raw_conn is not None:
                    raw_conn.execute("PRAGMA foreign_keys = ON")
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
