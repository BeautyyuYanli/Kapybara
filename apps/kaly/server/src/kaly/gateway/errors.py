"""HTTP exception types and FastAPI error translation for ``kaly.gateway``.

Maps domain storage errors and gateway errors onto uniform JSON error bodies
``{"code": str, "message": str, "details"?: dict}`` compatible with
``kapy.kaly_client.http._extract_error_detail``.

Registration order invariant:
- ``TombstonedError`` subclasses ``ConflictError`` and MUST be registered before
  ``ConflictError`` so tombstoned scopes return HTTP ``410 Gone`` instead of
  ``409 Conflict``.
- ``FencingError`` also subclasses ``ConflictError`` and maps to ``409 Conflict``
  via the shared ``ConflictError`` handler while preserving its wire code
  (``fencing_token_mismatch``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from kaly.storage.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    StorageError,
    TombstonedError,
)


class GatewayHTTPError(Exception):
    """Structured HTTP error raised directly by gateway auth, routes, or RPC dispatch."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code: int = status_code
        self.code: str = code
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        self.headers: dict[str, str] | None = dict(headers) if headers is not None else None

    def to_dict(self) -> dict[str, Any]:
        """Serialize into the canonical gateway JSON error envelope."""
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = dict(self.details)
        return payload


# Ordered most-specific first: TombstonedError must precede ConflictError.
_STORAGE_ERROR_STATUSES: tuple[tuple[type[StorageError], int], ...] = (
    (TombstonedError, 410),
    (ConflictError, 409),
    (NotFoundError, 404),
    (ForbiddenError, 403),
    (BadRequestError, 400),
    (StorageError, 500),
)


def _json_error(
    status_code: int,
    payload: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=dict(payload), headers=headers)


def _make_storage_handler(status_code: int) -> Any:
    async def _handler(_request: Request, exc: StorageError) -> JSONResponse:
        return _json_error(status_code, exc.to_dict())

    return _handler


def register_exception_handlers(app: FastAPI) -> None:
    """Register canonical Kaly storage and gateway exception handlers on ``app``."""

    @app.exception_handler(GatewayHTTPError)
    async def _handle_gateway_http_error(_request: Request, exc: GatewayHTTPError) -> JSONResponse:
        return _json_error(exc.status_code, exc.to_dict(), headers=exc.headers)

    for exc_cls, status_code in _STORAGE_ERROR_STATUSES:
        app.add_exception_handler(exc_cls, _make_storage_handler(status_code))

    @app.exception_handler(ValueError)
    async def _handle_value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return _json_error(422, {"code": "validation_error", "message": str(exc)})

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Use jsonable_encoder because custom Pydantic v2 validators embed raw
        # Exception instances (e.g. ValueError) inside ctx.error.
        encoded_errors = jsonable_encoder(exc.errors())
        summary = (
            encoded_errors[0].get("msg", "Request validation failed")
            if encoded_errors
            else "Request validation failed"
        )
        return _json_error(
            422,
            {
                "code": "validation_error",
                "message": str(summary),
                "details": {"errors": encoded_errors},
            },
        )


__all__ = ["GatewayHTTPError", "register_exception_handlers"]
