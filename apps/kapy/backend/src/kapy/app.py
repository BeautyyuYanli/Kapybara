"""FastAPI application factory, lifecycle management, logging, and health probes.

Wires Kapy's independent async SQLModel database, provider secret manager,
external Kaly API v3 HTTP/WS clients, optional CORS middleware, centralized
exception handlers, ``/api/*`` + ``WS /api/stream`` frontend routes, and
``/internal/kaly/*`` SPI callback routes.

Lifespan populates ``app.state`` with:
- ``settings`` (set immediately in ``create_app``)
- ``secret_manager`` (``SecretManager``)
- ``repository`` (``KapyRepository``)
- ``kaly_client`` (``KalyHTTPClient``)
- ``member_http_client`` (pooled ``httpx.AsyncClient`` backing ``kaly_member.MemberClient``)
- ``stream_relay`` (``KalyStreamRelay``)

Centralized exception-to-HTTP mapping:
- ``UnauthorizedError`` -> ``401`` (``code: "unauthorized"``)
- ``NotFoundError`` -> ``404`` (``code: "not_found"``)
- ``ConflictError`` -> ``409`` (``code: "conflict"``)
- ``SecretValidationError`` -> ``422`` (``code: "validation_error"``)
- ``KalyHTTPStatusError`` -> upstream status code + upstream JSON body
  (or ``code: "kaly_error"`` when upstream returned non-JSON)
- ``KalyTransportError`` -> ``504`` (``code: "kaly_timeout"``) on
  timeout, or ``502`` (``code: "kaly_unavailable"``) otherwise
- ``KalyMemberHTTPError`` -> upstream Member Plane status code + structured
  ``{code, message, detail, details?}`` payload
- ``KalyMemberTransportError`` -> ``504`` (``code: "kaly_timeout"``) on
  ``httpx.TimeoutException`` cause, or ``502`` (``code: "kaly_unavailable"``)
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
import uvicorn
from fastapi import FastAPI, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from kaly_member import KalyMemberHTTPError, KalyMemberTransportError

from .api import (
    UnauthorizedError,
    config_router,
    internal_router,
    proxy_http_router,
    proxy_ws_router,
)
from .config import KapySettings
from .kaly_client import (
    KalyError,
    KalyHTTPClient,
    KalyHTTPStatusError,
    KalyStreamRelay,
    KalyTransportError,
)
from .storage import (
    ConflictError,
    KapyRepository,
    NotFoundError,
    SecretManager,
    SecretValidationError,
    create_async_db_engine,
    create_session_maker,
)

logger = logging.getLogger("kapy.app")

_STANDARD_LOG_ATTRS: frozenset[str] = frozenset(logging.makeLogRecord({}).__dict__.keys()) | {
    "asctime",
    "message",
    "taskName",
}


class StructuredJSONFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_LOG_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: int = logging.INFO) -> None:
    """Attach structured JSON logging to the ``kapy`` logger hierarchy."""
    kapy_logger = logging.getLogger("kapy")
    kapy_logger.setLevel(level)
    if not kapy_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJSONFormatter())
        kapy_logger.addHandler(handler)
    kapy_logger.propagate = False


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(UnauthorizedError)
    async def _handle_unauthorized(
        _request: Request, exc: UnauthorizedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"code": "unauthorized", "detail": exc.detail},
            headers=exc.headers,
        )

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"code": "not_found", "detail": str(exc)},
        )

    @app.exception_handler(ConflictError)
    async def _handle_conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"code": "conflict", "detail": str(exc)},
        )

    @app.exception_handler(SecretValidationError)
    async def _handle_secret_validation(
        _request: Request, exc: SecretValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"code": "validation_error", "detail": str(exc)},
        )

    @app.exception_handler(KalyHTTPStatusError)
    async def _handle_kaly_http_error(
        _request: Request, exc: KalyHTTPStatusError
    ) -> JSONResponse:
        content: Any = (
            exc.payload
            if isinstance(exc.payload, dict | list)
            else {"code": "kaly_error", "detail": exc.detail}
        )
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.exception_handler(KalyTransportError)
    async def _handle_kaly_transport_error(
        _request: Request, exc: KalyTransportError
    ) -> JSONResponse:
        status_code = (
            status.HTTP_504_GATEWAY_TIMEOUT
            if exc.is_timeout
            else status.HTTP_502_BAD_GATEWAY
        )
        code = "kaly_timeout" if exc.is_timeout else "kaly_unavailable"
        return JSONResponse(
            status_code=status_code,
            content={"code": code, "detail": exc.message},
        )

    @app.exception_handler(KalyMemberHTTPError)
    async def _handle_kaly_member_http_error(
        _request: Request, exc: KalyMemberHTTPError
    ) -> JSONResponse:
        payload: dict[str, Any] = {
            "code": exc.code,
            "message": exc.message,
            "detail": exc.message,
        }
        if exc.details:
            payload["details"] = exc.details
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(KalyMemberTransportError)
    async def _handle_kaly_member_transport_error(
        _request: Request, exc: KalyMemberTransportError
    ) -> JSONResponse:
        is_timeout = isinstance(exc.__cause__, httpx.TimeoutException)
        status_code = (
            status.HTTP_504_GATEWAY_TIMEOUT
            if is_timeout
            else status.HTTP_502_BAD_GATEWAY
        )
        code = "kaly_timeout" if is_timeout else "kaly_unavailable"
        return JSONResponse(
            status_code=status_code,
            content={"code": code, "detail": str(exc)},
        )


def create_app(
    settings: KapySettings | None = None,
    *,
    kaly_client: KalyHTTPClient | None = None,
    member_http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Create the Kapy FastAPI application with graceful resource lifecycle.

    ``kaly_client`` and ``member_http_client`` may be injected (e.g. backed by
    ``httpx.MockTransport``) for deterministic contract testing; lifespan closes
    only clients it created and always disposes the async database engine on
    shutdown.
    """
    resolved = settings or KapySettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        db_engine = create_async_db_engine(resolved.database_url)
        session_maker = create_session_maker(db_engine)
        secret_manager = SecretManager(resolved.secret_encryption_key)
        repository = KapyRepository(session_maker, secret_manager)

        api_token = (
            resolved.kaly_api_token.get_secret_value()
            if resolved.kaly_api_token is not None
            else None
        )
        owns_client = kaly_client is None
        va_client = kaly_client or KalyHTTPClient(
            base_url=resolved.kaly_base_url,
            api_token=api_token,
            timeout_seconds=resolved.kaly_timeout_seconds,
        )
        va_relay = KalyStreamRelay(
            base_url=resolved.kaly_base_url,
            api_token=api_token,
        )
        owns_member_http = member_http_client is None
        pooled_member_http = member_http_client or httpx.AsyncClient(
            base_url=va_client.base_url,
            timeout=httpx.Timeout(va_client.timeout_seconds, connect=5.0),
            transport=va_client.transport,
        )

        app.state.secret_manager = secret_manager
        app.state.repository = repository
        app.state.kaly_client = va_client
        app.state.stream_relay = va_relay
        app.state.member_http_client = pooled_member_http

        logger.info(
            "kapy_backend_started",
            extra={
                "kaly_base_url": resolved.kaly_base_url,
                "web_auth_enabled": resolved.web_token is not None,
                "internal_auth_configured": resolved.internal_token is not None,
                "secret_encryption_enabled": secret_manager.encryption_enabled,
            },
        )
        try:
            yield
        finally:
            if owns_member_http:
                await pooled_member_http.aclose()
            if owns_client:
                await va_client.aclose()
            await db_engine.dispose()
            logger.info("kapy_backend_stopped")

    app = FastAPI(title="Kapy Backend", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved

    if resolved.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved.cors_origins),
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    _register_exception_handlers(app)

    app.include_router(config_router)
    app.include_router(proxy_http_router)
    app.include_router(proxy_ws_router)
    app.include_router(internal_router)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        """Unauthenticated liveness probe returning service identity and upstream URL."""
        return {
            "status": "ok",
            "service": "kapy-backend",
            "kaly_base_url": resolved.kaly_base_url,
        }

    @app.get("/readyz", tags=["ops"])
    async def readyz(
        request: Request,
        check_kaly: Annotated[bool, Query()] = False,
    ) -> JSONResponse:
        """Unauthenticated readiness probe verifying Kapy DB connectivity.

        Executes ``SELECT 1`` against Kapy's database (returning ``503`` on
        failure). When ``check_kaly=true`` is passed, also probes external
        Kaly ``GET /healthz`` (returning ``503`` if unreachable).
        """
        checks: dict[str, str] = {}
        repo: KapyRepository = request.app.state.repository
        try:
            await repo.ping()
            checks["database"] = "ok"
        except Exception as exc:
            logger.warning("readyz_database_failed", extra={"error": str(exc)})
            checks["database"] = "error"
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "not_ready",
                    "service": "kapy-backend",
                    "checks": checks,
                    "detail": "Kapy database is unreachable",
                },
            )

        if check_kaly:
            client: KalyHTTPClient = request.app.state.kaly_client
            try:
                await client.healthz()
                checks["kaly"] = "ok"
            except KalyError as exc:
                logger.warning("readyz_kaly_failed", extra={"error": str(exc)})
                checks["kaly"] = "error"
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={
                        "status": "not_ready",
                        "service": "kapy-backend",
                        "checks": checks,
                        "detail": "Kaly service is unreachable",
                    },
                )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ready",
                "service": "kapy-backend",
                "checks": checks,
            },
        )

    return app


def main() -> None:
    """Run the Kapy backend server using environment configuration."""
    configure_logging()
    settings = KapySettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
