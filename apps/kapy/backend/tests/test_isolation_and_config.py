"""Architectural import-isolation and configuration contract tests."""

from __future__ import annotations

import ast
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from kapy.config import ADMISSION_CREDENTIAL_TTL_SECONDS, KapySettings

BACKEND_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = BACKEND_DIR / "src" / "kapy"
MIGRATIONS_DIR = BACKEND_DIR / "migrations"

FORBIDDEN_ROOT_MODULES = frozenset({"kaly", "kapy_integration", "opensol", "redis", "valkey"})


def _iter_python_files(*roots: Path) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        files.extend(sorted(root.rglob("*.py")))
    return files


def _extract_imported_roots(source_path: Path) -> set[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_static_ast_forbids_kaly_and_kapy_integration_imports() -> None:
    """Assert no module in apps/kapy/backend imports kaly, kapy_integration, or redis."""
    checked = _iter_python_files(SRC_DIR, MIGRATIONS_DIR)
    assert len(checked) >= 10

    violations: list[str] = []
    for file_path in checked:
        imported = _extract_imported_roots(file_path)
        forbidden = imported & FORBIDDEN_ROOT_MODULES
        if forbidden:
            violations.append(f"{file_path}: {sorted(forbidden)}")

    assert not violations, f"Architectural boundary violated: {violations}"


def test_runtime_import_isolation_in_clean_subprocess() -> None:
    """Assert importing every kapy package never loads kaly, kapy_integration, or opensol."""
    code = (
        "import sys, kapy, kapy.app, kapy.config, kapy.storage, "
        "kapy.kaly_client, kapy.api; "
        "bad = [m for m in sys.modules if m == 'kaly' or m.startswith('kaly.') "
        "or m == 'kapy_integration' or m.startswith('kapy_integration.') "
        "or m == 'opensol' or m.startswith('opensol.')]; "
        "assert not bad, f'Forbidden modules loaded: {bad}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_pyproject_has_no_kaly_or_redis_dependencies() -> None:
    """Assert apps/kapy/backend/pyproject.toml stays decoupled from Kaly kernel internals."""
    import re

    data = tomllib.loads((BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    dep_names = {
        re.split(r"[<>=!~;\[\s]", dep.strip(), maxsplit=1)[0].lower().replace("_", "-")
        for dep in data["project"]["dependencies"]
    }
    assert "kaly-member" in dep_names
    for forbidden in ("kaly", "kaly-server", "kapy-integration", "opensol", "redis", "valkey"):
        assert forbidden not in dep_names, f"Unexpected dep: {forbidden}"


def test_kapy_backend_dockerfile_forbids_kaly_integration_and_opensol() -> None:
    """Assert deploy/docker/kapy-backend.Dockerfile never installs Kaly kernel or opensol."""
    dockerfile = BACKEND_DIR.parents[2] / "deploy" / "docker" / "kapy-backend.Dockerfile"
    active_lines = [
        line
        for line in dockerfile.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    active_text = "\n".join(active_lines)
    for forbidden in ("apps/kaly", "kapy_integration", "kapy-integration", "opensol"):
        assert forbidden not in active_text, (
            f"Forbidden install reference '{forbidden}' in {dockerfile}"
        )


def test_settings_env_parsing_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify KAPY_* env parsing, defaults, URL normalization, and CORS formats."""
    for key in (
        "KAPY_HOST",
        "KAPY_PORT",
        "KAPY_KALY_BASE_URL",
        "KAPY_KALY_API_TOKEN",
        "KAPY_KALY_TIMEOUT_SECONDS",
        "KAPY_DATABASE_URL",
        "KAPY_WEB_TOKEN",
        "KAPY_INTERNAL_TOKEN",
        "KAPY_SECRET_ENCRYPTION_KEY",
        "KAPY_CORS_ORIGINS",
    ):
        monkeypatch.delenv(key, raising=False)

    defaults = KapySettings()
    assert defaults.host == "127.0.0.1"
    assert defaults.port == 8001
    assert defaults.kaly_base_url == "http://127.0.0.1:8000"
    assert defaults.kaly_timeout_seconds == 30.0
    assert defaults.database_url == "sqlite+aiosqlite:///./kapy.sqlite3"
    assert defaults.web_token is None
    assert defaults.internal_token is None
    assert defaults.secret_encryption_key is None
    assert defaults.cors_origins == []
    assert 900 <= ADMISSION_CREDENTIAL_TTL_SECONDS <= 1800

    monkeypatch.setenv("KAPY_KALY_BASE_URL", "https://va.internal:8443/")
    monkeypatch.setenv("KAPY_WEB_TOKEN", "   ")
    monkeypatch.setenv("KAPY_INTERNAL_TOKEN", "int-tok")
    monkeypatch.setenv("KAPY_CORS_ORIGINS", "http://localhost:5173, http://127.0.0.1:5173")

    parsed_csv = KapySettings()
    assert parsed_csv.kaly_base_url == "https://va.internal:8443"
    assert parsed_csv.web_token is None
    assert parsed_csv.internal_token is not None
    assert parsed_csv.internal_token.get_secret_value() == "int-tok"
    assert parsed_csv.cors_origins == ["http://localhost:5173", "http://127.0.0.1:5173"]

    monkeypatch.setenv("KAPY_CORS_ORIGINS", '["https://app.example.com"]')
    parsed_json = KapySettings()
    assert parsed_json.cors_origins == ["https://app.example.com"]
