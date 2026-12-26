"""FastAPI application factory and process entrypoint for ``apps/kapy/backend``."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from kaly_client import (
    KalyHTTPClient,
    KalySseClient,
    KalyUnavailableError,
    KalyUpstreamError,
)

from .api import UnauthorizedError, config_routes, internal_routes, room_routes
from .config import KapySettings
from .rooms import RoomEventHub, RoomService
from .storage import (
    ConflictError,
    KapyRepository,
    NotFoundError,
    SecretManager,
    SecretValidationError,
    create_async_db_engine,
    create_session_maker,
)


def create_app(
    settings: KapySettings | None = None,
    *,
    kaly_client: KalyHTTPClient | None = None,
    kaly_sse_client: KalySseClient | None = None,
) -> FastAPI:
    """Create Kapy's standalone full-stack backend FastAPI app."""
    resolved = settings if settings is not None else KapySettings()
    engine = create_async_db_engine(resolved.database_url)
    session_maker = create_session_maker(engine)
    secret_manager = SecretManager(resolved.secret_encryption_key)
    repo = KapyRepository(session_maker, secret_manager)

    api_token = (
        resolved.kaly_api_token.get_secret_value()
        if resolved.kaly_api_token is not None
        else None
    )
    resolved_kaly_http = (
        kaly_client
        if kaly_client is not None
        else KalyHTTPClient(
            base_url=resolved.kaly_base_url,
            api_token=api_token,
            timeout_seconds=resolved.kaly_timeout_seconds,
        )
    )
    resolved_kaly_sse = (
        kaly_sse_client
        if kaly_sse_client is not None
        else KalySseClient(
            base_url=resolved.kaly_base_url,
            api_token=api_token,
        )
    )
    owns_http = kaly_client is None
    owns_sse = kaly_sse_client is None
    room_hub = RoomEventHub()
    room_service = RoomService(repo=repo, kaly=resolved_kaly_http, hub=room_hub)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            if owns_http:
                await resolved_kaly_http.aclose()
            if owns_sse:
                await resolved_kaly_sse.aclose()
            await engine.dispose()

    app = FastAPI(title="Kapy Backend", version="3.0.0", lifespan=lifespan)
    app.state.settings = resolved
    app.state.engine = engine
    app.state.session_maker = session_maker
    app.state.secret_manager = secret_manager
    app.state.repo = repo
    app.state.kaly_client = resolved_kaly_http
    app.state.kaly_sse_client = resolved_kaly_sse
    app.state.room_hub = room_hub
    app.state.room_service = room_service

    if resolved.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=resolved.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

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
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"code": "invalid_secret_ref", "detail": str(exc)},
        )

    @app.exception_handler(KalyUpstreamError)
    async def _handle_kaly_upstream(
        _request: Request, exc: KalyUpstreamError
    ) -> JSONResponse:
        content: dict[str, object] = {
            "code": exc.code or "kaly_upstream_error",
            "detail": exc.detail,
        }
        if exc.body is not None:
            content["upstream"] = exc.body
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.exception_handler(KalyUnavailableError)
    async def _handle_kaly_unavailable(
        _request: Request, exc: KalyUnavailableError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "kaly_unavailable", "detail": str(exc)},
        )

    app.include_router(config_routes.router)
    app.include_router(room_routes.router)
    app.include_router(internal_routes.router)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "kapy-backend"}

    @app.get("/readyz", tags=["ops"])
    async def readyz() -> JSONResponse:
        db_ok = False
        kaly_ok = False
        db_detail = "ok"
        kaly_detail = "ok"
        try:
            await repo.ping()
            db_ok = True
        except Exception as exc:
            db_detail = str(exc) or type(exc).__name__
        try:
            await resolved_kaly_http.healthz()
            kaly_ok = True
        except Exception as exc:
            kaly_detail = str(exc) or type(exc).__name__
        healthy = db_ok and kaly_ok
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={
                "status": "ready" if healthy else "not_ready",
                "checks": {"database": db_detail, "kaly": kaly_detail},
            },
        )

    return app


def main() -> None:
    import uvicorn

    settings = KapySettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


__all__ = ["create_app", "main"]
