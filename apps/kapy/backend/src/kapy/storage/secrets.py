"""Provider secret protection, redaction, and wake-admission resolution.

Stored ``api_key_ref`` values follow four canonical schemes:
- ``env://VAR``: resolved from ``os.environ`` at wake-admission time.
- ``file:///path``: resolved from a local UTF-8 file at wake-admission time.
- ``enc:v1:<fernet>``: Fernet-encrypted raw API key when
  ``KAPY_SECRET_ENCRYPTION_KEY`` is configured.
- ``plain:<value>``: raw API key stored for local development when no
  encryption key is configured.

``enc:v1:`` and ``plain:`` are reserved internal storage prefixes and rejected
if supplied directly by API callers. Plaintext API keys are never returned by
redaction helpers or ``/api/providers`` responses.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

ENV_PREFIX = "env://"
FILE_PREFIX = "file://"
ENC_PREFIX = "enc:v1:"
PLAIN_PREFIX = "plain:"

# Use \A/\Z instead of ^/$ so trailing newlines (e.g. "OPENAI_API_KEY\n") are rejected.
_ENV_VAR_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


class SecretValidationError(ValueError):
    """Raised when a caller supplies a malformed or reserved secret reference."""


class SecretResolutionError(RuntimeError):
    """Raised when a stored secret reference cannot be resolved at admission time."""


class SecretManager:
    """Protects, redacts, and resolves Kapy provider API key references.

    When ``encryption_key`` is configured, a 32-byte Fernet key is derived
    uniformly via SHA-256 + URL-safe base64 so arbitrary passphrases or raw
    keys work without format fragility.
    """

    def __init__(self, encryption_key: SecretStr | str | None = None) -> None:
        raw_key: str | None
        if isinstance(encryption_key, SecretStr):
            raw_key = encryption_key.get_secret_value()
        else:
            raw_key = encryption_key

        if raw_key and raw_key.strip():
            digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
            fernet_key = base64.urlsafe_b64encode(digest)
            self._fernet: Fernet | None = Fernet(fernet_key)
        else:
            self._fernet = None

    @property
    def encryption_enabled(self) -> bool:
        """Return whether Fernet encryption is enabled for raw provider keys."""
        return self._fernet is not None

    def protect(self, raw_ref: str | None) -> str | None:
        """Validate and transform a caller-supplied ``api_key_ref`` for storage.

        Raises ``SecretValidationError`` (a ``ValueError`` subclass) when a
        caller passes an invalid ``env://``/``file://`` reference or attempts
        to inject reserved internal prefixes (``enc:v1:`` or ``plain:``).
        """
        if raw_ref is None or raw_ref == "":
            return None

        if raw_ref.startswith(ENC_PREFIX) or raw_ref.startswith(PLAIN_PREFIX):
            raise SecretValidationError(
                "Reserved internal secret prefixes ('enc:v1:', 'plain:') cannot be supplied"
            )

        if raw_ref.startswith(ENV_PREFIX):
            var_name = raw_ref[len(ENV_PREFIX) :]
            if not _ENV_VAR_RE.match(var_name):
                raise SecretValidationError(
                    "Invalid env:// reference; expected a non-empty environment variable name"
                )
            return raw_ref

        if raw_ref.startswith(FILE_PREFIX):
            file_path = raw_ref[len(FILE_PREFIX) :]
            if not file_path or not file_path.strip():
                raise SecretValidationError("Invalid file:// reference; path must not be empty")
            return raw_ref

        if self._fernet is not None:
            token = self._fernet.encrypt(raw_ref.encode("utf-8")).decode("ascii")
            return f"{ENC_PREFIX}{token}"
        return f"{PLAIN_PREFIX}{raw_ref}"

    def redact(self, stored_ref: str | None) -> tuple[str | None, bool]:
        """Return ``(masked_ref, has_api_key)`` safe for API responses.

        External references (``env://VAR``, ``file:///path``) are displayed as
        references only and never resolved. Stored secret values are always
        masked as ``enc:v1:****`` or ``****``.
        """
        if not stored_ref:
            return (None, False)
        if stored_ref.startswith(ENV_PREFIX) or stored_ref.startswith(FILE_PREFIX):
            return (stored_ref, True)
        if stored_ref.startswith(ENC_PREFIX):
            return (f"{ENC_PREFIX}****", True)
        return ("****", True)

    def resolve(self, stored_ref: str | None) -> str | None:
        """Resolve a stored ``api_key_ref`` into a plaintext API key for admission.

        Raises ``SecretResolutionError`` if an environment variable is unset,
        a file cannot be read or is empty, encryption keys are missing/wrong,
        or the stored reference format is unrecognized.
        """
        if not stored_ref:
            return None

        if stored_ref.startswith(ENV_PREFIX):
            var_name = stored_ref[len(ENV_PREFIX) :]
            value = os.environ.get(var_name)
            if not value:
                raise SecretResolutionError(
                    f"Environment variable '{var_name}' is not set or empty"
                )
            return value

        if stored_ref.startswith(FILE_PREFIX):
            file_path = stored_ref[len(FILE_PREFIX) :]
            if not file_path or not file_path.strip():
                raise SecretResolutionError("Stored file:// reference has an empty path")
            try:
                content = Path(file_path).read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, UnicodeDecodeError) as exc:
                raise SecretResolutionError(f"Failed to read secret file '{file_path}'") from exc
            if not content:
                raise SecretResolutionError(f"Secret file '{file_path}' is empty")
            return content

        if stored_ref.startswith(ENC_PREFIX):
            if self._fernet is None:
                raise SecretResolutionError(
                    "Cannot decrypt stored secret without KAPY_SECRET_ENCRYPTION_KEY"
                )
            token = stored_ref[len(ENC_PREFIX) :]
            try:
                return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
            except (InvalidToken, ValueError) as exc:
                raise SecretResolutionError("Failed to decrypt stored provider secret") from exc

        if stored_ref.startswith(PLAIN_PREFIX):
            return stored_ref[len(PLAIN_PREFIX) :]

        raise SecretResolutionError("Unsupported stored secret reference format")
