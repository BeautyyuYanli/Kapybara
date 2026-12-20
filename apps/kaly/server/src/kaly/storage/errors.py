"""Domain error hierarchy for the Kaly PostgreSQL/Redis storage layer.

Provides a compact 7-class hierarchy that carries stable machine-readable wire
codes (e.g. ``invalid_recipient``, ``invalid_reply_target``,
``invalid_callback_url``, ``target_archived``, ``channel_retired``,
``immutable_field``, ``fencing_token_mismatch``) alongside structured details
for HTTP/WS error translation in gateway and worker layers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar


class StorageError(Exception):
    """Base domain error raised by Kaly storage repositories.

    ``code`` defaults to ``self.default_code`` when omitted, allowing callers to
    pass a human-readable ``message`` with an optional specialized wire code
    (for example ``ConflictError("Channel is archived", code="channel_retired")``).
    """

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
    """Raised when a request fails domain-level input validation (HTTP 400).

    Examples: ``invalid_recipient``, ``invalid_reply_target``, and
    ``invalid_callback_url``.
    """

    default_code: ClassVar[str] = "bad_request"


class ForbiddenError(StorageError):
    """Raised when an operation violates isolation or permission invariants.

    Examples: ``cross_namespace_forbidden`` (cross-namespace Machine mount,
    Channel membership, or derivation) and ``channel_write_forbidden``
    (non-writable sender attempting to post to a Channel).
    """

    default_code: ClassVar[str] = "forbidden"


class ConflictError(StorageError):
    """Raised on state-transition, immutability, or uniqueness violations.

    Common wire codes: ``target_archived``, ``channel_retired``,
    ``immutable_field``, ``invalid_state``, ``duplicate``.
    """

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
