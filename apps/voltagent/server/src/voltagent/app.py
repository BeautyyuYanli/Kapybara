"""FastAPI application factory and process entrypoint for apps/voltagent/server."""

from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from .config import VoltAgentSettings
from .spi.loader import load_integration


def create_app(settings: VoltAgentSettings | None = None) -> FastAPI:
    """Create the VoltAgent FastAPI application (API v3) for the configured mode.

    Loads the startup-configured SPI integration package dynamically without
    statically importing any host-specific package.
    """
    resolved = settings or VoltAgentSettings()
    adapter = load_integration(resolved.integration)

    app = FastAPI(title="VoltAgent Runtime (API v3)", version="3.0.0")
    app.state.settings = resolved
    app.state.integration = adapter

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {
            "status": "ok",
            "api_version": "v3",
            "mode": resolved.mode,
            "integration": resolved.integration,
        }

    return app


def main() -> None:
    """Run the VoltAgent server using environment configuration."""
    settings = VoltAgentSettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
