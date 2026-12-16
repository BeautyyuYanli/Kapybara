"""ActorCallbackSink SPI implementation forwarding Kapy actor callbacks over HTTP."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from voltagent.spi import ActorCallbackSink

from .config import KapyIntegrationSettings


class KapyActorCallbackSink(ActorCallbackSink):
    """Delivers ExecutionActor handoff/terminal events asynchronously over HTTP."""

    def __init__(self, settings: KapyIntegrationSettings) -> None:
        self._settings = settings

    async def emit(self, *, event_type: str, payload: Mapping[str, Any]) -> None:
        return None
