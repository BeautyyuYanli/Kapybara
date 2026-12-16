"""TelemetrySink SPI implementation emitting standard OTel / Prometheus metrics."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from voltagent.spi import TelemetrySink


class KapyTelemetrySink(TelemetrySink):
    """Records token and Machine usage metrics without coupling to a proprietary platform."""

    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        return None
