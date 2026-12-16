"""Storage engine, Alembic migration, deterministic hash, and SecretManager tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from kapy.storage import (
    ConflictError,
    KapyRepository,
    SecretManager,
    SecretResolutionError,
    SecretValidationError,
    compute_agent_snapshot_hash,
    create_async_db_engine,
    create_session_maker,
    normalize_async_database_url,
    normalize_sync_database_url,
    target_metadata,
)

from .conftest import ALEMBIC_INI, run_alembic_upgrade

EXPECTED_TABLES = {
    "kapy_providers",
    "kapy_machine_profiles",
    "kapy_agents",
    "kapy_channel_bookmarks",
}


def test_database_url_normalization() -> None:
    """Verify PostgreSQL and SQLite URL normalization for async runtime and sync Alembic."""
    assert (
        normalize_async_database_url("postgresql://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_async_database_url("postgres://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_async_database_url("postgresql+psycopg://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert normalize_async_database_url("sqlite:///./kapy.sqlite3") == (
        "sqlite+aiosqlite:///./kapy.sqlite3"
    )
    assert normalize_async_database_url("sqlite+aiosqlite:///:memory:") == (
        "sqlite+aiosqlite:///:memory:"
    )

    assert normalize_sync_database_url("sqlite+aiosqlite:///./kapy.sqlite3") == (
        "sqlite:///./kapy.sqlite3"
    )
    assert (
        normalize_sync_database_url("postgresql://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )
    assert (
        normalize_sync_database_url("postgres://user:pw@db:5432/kapy")
        == "postgresql+psycopg://user:pw@db:5432/kapy"
    )


def test_alembic_upgrade_downgrade_upgrade_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real Alembic upgrade -> downgrade -> upgrade when CLI reads KAPY_DATABASE_URL."""
    db_file = tmp_path / "kapy_mig.sqlite3"
    monkeypatch.setenv("KAPY_DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")

    cfg = Config(str(ALEMBIC_INI))
    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        inspector = inspect(sync_engine)
        tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert tables == EXPECTED_TABLES
        assert set(target_metadata.tables.keys()) == EXPECTED_TABLES

        for table_name in EXPECTED_TABLES:
            db_cols = {col["name"] for col in inspector.get_columns(table_name)}
            model_cols = {col.name for col in target_metadata.tables[table_name].columns}
            assert db_cols == model_cols, f"Column mismatch on {table_name}"

        fks = inspector.get_foreign_keys("kapy_agents")
        fk_by_col = {tuple(fk["constrained_columns"]): fk for fk in fks}
        assert fk_by_col[("provider_id",)]["referred_table"] == "kapy_providers"
        assert fk_by_col[("provider_id",)]["options"].get("ondelete") == "RESTRICT"
        assert fk_by_col[("machine_profile_id",)]["referred_table"] == "kapy_machine_profiles"
        assert fk_by_col[("machine_profile_id",)]["options"].get("ondelete") == "SET NULL"
    finally:
        sync_engine.dispose()

    command.downgrade(cfg, "base")
    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        remaining = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert remaining == set()
    finally:
        sync_engine.dispose()

    command.upgrade(cfg, "head")
    sync_engine = create_engine(f"sqlite:///{db_file}")
    try:
        recreated = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert recreated == EXPECTED_TABLES
    finally:
        sync_engine.dispose()


def test_alembic_programmatic_sqlalchemy_url_overrides_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit Alembic sqlalchemy.url must take precedence over ambient KAPY_DATABASE_URL."""
    monkeypatch.setenv(
        "KAPY_DATABASE_URL",
        "sqlite+aiosqlite:////nonexistent_probe/should_not_be_used.sqlite3",
    )
    target_db = tmp_path / "programmatic.sqlite3"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{target_db}")

    command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{target_db}")
    try:
        tables = set(inspect(sync_engine).get_table_names()) - {"alembic_version"}
        assert tables == EXPECTED_TABLES
    finally:
        sync_engine.dispose()


async def test_sqlite_enforces_foreign_keys_and_repository_recomputes_hash(tmp_path: Path) -> None:
    """Verify PRAGMA foreign_keys=ON, RESTRICT on provider, and hash refresh on profile delete."""
    db_url = run_alembic_upgrade(tmp_path / "fk_test.sqlite3")
    engine = create_async_db_engine(db_url)
    session_maker = create_session_maker(engine)
    repo = KapyRepository(session_maker, SecretManager("enc-key"))

    try:
        async with session_maker() as session:
            fk_enabled = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            assert fk_enabled == 1

        provider = await repo.create_provider(name="openai-main", kind="openai", api_key_ref="sk-1")
        profile = await repo.create_machine_profile(name="docker-dev", backend="docker")
        agent = await repo.create_agent(
            name="coder",
            provider_id=provider.id,
            model="gpt-5",
            machine_profile_id=profile.id,
            system_prompt="Be precise.",
            tool_policies_json={"b": 2, "a": 1},
            mcp_servers_json=[{"id": "srv1", "url": "http://mcp.local"}],
        )

        # Direct SQL delete of referenced provider must fail at DB FK level (RESTRICT).
        async with session_maker() as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text("DELETE FROM kapy_providers WHERE id = :pid"),
                    {"pid": provider.id},
                )
                await session.commit()
            await session.rollback()

        # Repository delete relies on DB RESTRICT and maps IntegrityError to ConflictError.
        with pytest.raises(ConflictError):
            await repo.delete_provider(provider.id)

        old_hash = agent.active_snapshot_hash
        assert old_hash.startswith("sha256:")
        assert len(old_hash) == len("sha256:") + 64

        # Deleting machine profile clears agent.machine_profile_id and refreshes hash.
        await repo.delete_machine_profile(profile.id)
        updated_agent = await repo.get_agent(agent.id)
        assert updated_agent is not None
        assert updated_agent.machine_profile_id is None
        assert updated_agent.active_snapshot_hash != old_hash
        assert updated_agent.active_snapshot_hash == compute_agent_snapshot_hash(
            provider_id=provider.id,
            model="gpt-5",
            harness="pydantic_ai",
            machine_profile_id=None,
            system_prompt="Be precise.",
            tool_policies_json={"a": 1, "b": 2},
            mcp_servers_json=[{"url": "http://mcp.local", "id": "srv1"}],
        )
        assert updated_agent.updated_at.tzinfo is not None
    finally:
        await engine.dispose()


async def test_concurrent_upsert_bookmark_handles_integrity_race(tmp_path: Path) -> None:
    """Verify 10 concurrent upsert_bookmark calls on the same channel_id never fail."""
    db_url = run_alembic_upgrade(tmp_path / "upsert_race.sqlite3")
    engine = create_async_db_engine(db_url)
    session_maker = create_session_maker(engine)
    repo = KapyRepository(session_maker, SecretManager(None))

    try:
        results = await asyncio.gather(
            *[
                repo.upsert_bookmark(
                    channel_id="ch_concurrent",
                    resource_group_id="rg_1",
                    title="Initial Title",
                    preserve_existing_title=True,
                )
                for _ in range(10)
            ]
        )
        assert len(results) == 10
        assert all(row.channel_id == "ch_concurrent" for row in results)

        stored = await repo.get_bookmark("ch_concurrent")
        assert stored is not None
        assert stored.title == "Initial Title"

        # preserve_existing_title=True leaves title untouched; False overwrites it.
        await repo.upsert_bookmark(
            channel_id="ch_concurrent",
            resource_group_id="rg_1",
            title="Should Not Overwrite",
            preserve_existing_title=True,
        )
        kept = await repo.get_bookmark("ch_concurrent")
        assert kept is not None and kept.title == "Initial Title"

        await repo.upsert_bookmark(
            channel_id="ch_concurrent",
            resource_group_id="rg_1",
            title="Explicit New Title",
            preserve_existing_title=False,
        )
        replaced = await repo.get_bookmark("ch_concurrent")
        assert replaced is not None and replaced.title == "Explicit New Title"
    finally:
        await engine.dispose()


_BASE_SNAPSHOT_KWARGS: dict[str, Any] = {
    "provider_id": "prov_1",
    "model": "claude-sonnet",
    "harness": "pydantic_ai",
    "machine_profile_id": "mp_1",
    "system_prompt": "Hello 世界",
    "tool_policies_json": {"a": {"x": 2, "y": 1}, "z": True},
    "mcp_servers_json": [{"id": "m1", "url": "http://s"}],
}


def test_deterministic_snapshot_hash_golden_digest_and_key_order() -> None:
    """Verify canonical UTF-8 golden digest and independence from dict key order."""
    canonical_bytes = (
        '{"harness":"pydantic_ai","machine_profile_id":"mp_1",'
        '"mcp_servers":[{"id":"m1","url":"http://s"}],'
        '"model":"claude-sonnet","provider_id":"prov_1",'
        '"system_prompt":"Hello 世界","tool_policies":{"a":{"x":2,"y":1},"z":true}}'
    ).encode()
    expected_golden = f"sha256:{hashlib.sha256(canonical_bytes).hexdigest()}"

    hash_a = compute_agent_snapshot_hash(**_BASE_SNAPSHOT_KWARGS)
    hash_b = compute_agent_snapshot_hash(
        provider_id="prov_1",
        model="claude-sonnet",
        harness="pydantic_ai",
        machine_profile_id="mp_1",
        system_prompt="Hello 世界",
        tool_policies_json={"z": True, "a": {"y": 1, "x": 2}},
        mcp_servers_json=[{"url": "http://s", "id": "m1"}],
    )
    assert hash_a == expected_golden
    assert hash_b == expected_golden


@pytest.mark.parametrize(
    ("field_name", "mutated_value"),
    [
        ("provider_id", "prov_2"),
        ("model", "gpt-5"),
        ("harness", "oar"),
        ("machine_profile_id", None),
        ("system_prompt", "Different prompt"),
        ("tool_policies_json", {"a": {"x": 9, "y": 1}, "z": True}),
        ("mcp_servers_json", [{"id": "m2", "url": "http://other"}]),
    ],
)
def test_snapshot_hash_sensitive_to_every_execution_field(
    field_name: str, mutated_value: Any
) -> None:
    """Mutating any one of the 7 execution fields must produce a distinct snapshot hash."""
    baseline = compute_agent_snapshot_hash(**_BASE_SNAPSHOT_KWARGS)
    mutated = dict(_BASE_SNAPSHOT_KWARGS)
    mutated[field_name] = mutated_value
    assert compute_agent_snapshot_hash(**mutated) != baseline


def test_secret_manager_protect_redact_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify env://, file://, Fernet enc:v1:, plain:, redaction, and failure modes."""
    passphrase = "my-strong-passphrase"
    enc_mgr = SecretManager(passphrase)
    fresh_enc_mgr = SecretManager(passphrase)
    plain_mgr = SecretManager(None)
    wrong_key_mgr = SecretManager("different-passphrase")

    # Empty / None
    assert enc_mgr.protect(None) is None
    assert enc_mgr.protect("") is None
    assert enc_mgr.redact(None) == (None, False)
    assert enc_mgr.resolve(None) is None

    # Reserved prefixes and malformed references rejected from callers (including trailing newline)
    for invalid_ref in (
        "enc:v1:forged",
        "plain:forged",
        "env://",
        "env://BAD NAME",
        "env://OPENAI_API_KEY\n",
        "file://",
        "file://   ",
    ):
        with pytest.raises(SecretValidationError):
            enc_mgr.protect(invalid_ref)

    # env:// reference
    stored_env = enc_mgr.protect("env://KAPY_TEST_API_KEY")
    assert stored_env == "env://KAPY_TEST_API_KEY"
    assert enc_mgr.redact(stored_env) == ("env://KAPY_TEST_API_KEY", True)
    monkeypatch.delenv("KAPY_TEST_API_KEY", raising=False)
    with pytest.raises(SecretResolutionError, match="not set or empty"):
        enc_mgr.resolve(stored_env)
    monkeypatch.setenv("KAPY_TEST_API_KEY", "sk-from-env")
    assert enc_mgr.resolve(stored_env) == "sk-from-env"

    # file:// reference (trims trailing \r\n)
    key_file = tmp_path / "provider.key"
    key_file.write_text("sk-from-file\r\n", encoding="utf-8")
    stored_file = enc_mgr.protect(f"file://{key_file}")
    assert stored_file == f"file://{key_file}"
    assert enc_mgr.redact(stored_file) == (f"file://{key_file}", True)
    assert enc_mgr.resolve(stored_file) == "sk-from-file"

    missing_file_ref = enc_mgr.protect(f"file://{tmp_path / 'missing.key'}")
    with pytest.raises(SecretResolutionError, match="Failed to read secret file"):
        enc_mgr.resolve(missing_file_ref)

    empty_file = tmp_path / "empty.key"
    empty_file.write_text("\r\n", encoding="utf-8")
    with pytest.raises(SecretResolutionError, match="is empty"):
        enc_mgr.resolve(f"file://{empty_file}")

    # Fernet encrypted raw API key verified with fresh SecretManager AND independent Fernet
    stored_enc = enc_mgr.protect("sk-live-super-secret")
    assert stored_enc is not None
    assert stored_enc.startswith("enc:v1:")
    assert "sk-live-super-secret" not in stored_enc
    assert enc_mgr.redact(stored_enc) == ("enc:v1:****", True)
    assert fresh_enc_mgr.resolve(stored_enc) == "sk-live-super-secret"

    independent_key = base64.urlsafe_b64encode(hashlib.sha256(passphrase.encode("utf-8")).digest())
    decrypted = Fernet(independent_key).decrypt(stored_enc[len("enc:v1:") :].encode("ascii"))
    assert decrypted.decode("utf-8") == "sk-live-super-secret"

    with pytest.raises(SecretResolutionError, match="Failed to decrypt"):
        wrong_key_mgr.resolve(stored_enc)
    with pytest.raises(SecretResolutionError, match="KAPY_SECRET_ENCRYPTION_KEY"):
        plain_mgr.resolve(stored_enc)

    # Plain fallback when encryption key unset + unknown stored scheme rejected
    stored_plain = plain_mgr.protect("sk-dev-plain")
    assert stored_plain == "plain:sk-dev-plain"
    assert plain_mgr.redact(stored_plain) == ("****", True)
    assert plain_mgr.resolve(stored_plain) == "sk-dev-plain"

    with pytest.raises(SecretResolutionError, match="Unsupported stored secret"):
        plain_mgr.resolve("unknown:abc")


async def test_in_memory_sqlite_engine_uses_static_pool_and_foreign_keys() -> None:
    """Verify sqlite+aiosqlite:///:memory: shares schema across sessions with FK enforcement."""
    engine = create_async_db_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(target_metadata.create_all)

        session_maker = create_session_maker(engine)
        repo = KapyRepository(session_maker, SecretManager(None))
        provider = await repo.create_provider(name="mem-openai", kind="openai")
        fetched = await repo.get_provider(provider.id)
        assert fetched is not None
        assert fetched.name == "mem-openai"

        async with session_maker() as session:
            fk = (await session.execute(text("PRAGMA foreign_keys"))).scalar_one()
            assert fk == 1
    finally:
        await engine.dispose()


async def test_postgres_engine_driver_and_pool_pre_ping_without_connecting() -> None:
    """Constructing a PostgreSQL engine resolves psycopg driver and enables pool_pre_ping."""
    engine = create_async_db_engine("postgresql://user:pw@localhost:5432/kapy")
    try:
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.sync_engine.pool._pre_ping is True
    finally:
        await engine.dispose()
