"""FastAPI application factory and process entrypoint for apps/kapy/backend."""

from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from .config import KapySettings


def create_app(settings: KapySettings | None = None) -> FastAPI:
    """Create the Kapy FastAPI application.

    Exposes /api/* and WS /api/stream for apps/kapy/frontend plus minimal
    /internal/voltagent/* endpoints called by packages/kapy_integration over HTTP.
    """
    resolved = settings or KapySettings()
    app = FastAPI(title="Kapy Backend", version="0.1.0")
    app.state.settings = resolved

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "voltagent_base_url": resolved.voltagent_base_url}

    return app


def main() -> None:
    """Run the Kapy backend server using environment configuration."""
    settings = KapySettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
