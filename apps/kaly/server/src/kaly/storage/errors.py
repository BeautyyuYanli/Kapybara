"""Domain error hierarchy for the Kaly PostgreSQL/Redis storage layer.

Provides a compact 7-class hierarchy carrying stable machine-readable wire
codes (``not_found``, ``bad_request``, ``cross_namespace_forbidden``,
``source_not_bound``, ``source_write_forbidden``, ``target_archived``,
``immutable_field``, ``fencing_token_mismatch``, ``tombstoned``) for clean
HTTP/SSE error translation in gateway and worker layers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar


class StorageError(Exception):
    """Base domain error raised by Kaly storage repositories."""

    default_code: ClassVar[str] = "storage_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code if code is not None else self.default_code
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}

    def to_dict(self) -> dict[str, Any]:
        """Serialize error fields into a wire-safe dictionary."""
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class NotFoundError(StorageError):
    """Raised when a referenced Kaly entity does not exist."""

    default_code: ClassVar[str] = "not_found"


class BadRequestError(StorageError):
    """Raised when a request fails domain-level input validation (HTTP 400)."""

    default_code: ClassVar[str] = "bad_request"


class ForbiddenError(StorageError):
    """Raised when an operation violates isolation or permission invariants."""

    default_code: ClassVar[str] = "forbidden"


class ConflictError(StorageError):
    """Raised on state-transition, immutability, or uniqueness violations."""

    default_code: ClassVar[str] = "conflict"


class TombstonedError(ConflictError):
    """Raised when a write targets a tombstoned ``namespace`` or ``resource_group``."""

    default_code: ClassVar[str] = "tombstoned"


class FencingError(ConflictError):
    """Raised when a worker's ``fencing_token`` no longer matches the Thread lease."""

    default_code: ClassVar[str] = "fencing_token_mismatch"


__all__ = [
    "BadRequestError",
    "ConflictError",
    "FencingError",
    "ForbiddenError",
    "NotFoundError",
    "StorageError",
    "TombstonedError",
]
