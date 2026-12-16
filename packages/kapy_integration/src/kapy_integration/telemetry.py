"""``TelemetrySink`` SPI implementation delegating to VoltAgent's ``OtelTelemetrySink``.

Composes ``voltagent.spi.OtelTelemetrySink`` without importing ``opentelemetry.*``
directly inside ``packages/kapy_integration``. ``OtelTelemetrySink.record_usage()``
enforces ``scrub_telemetry_attributes`` on every call so credentials are redacted,
LLM token counters are preserved, and ``machine_owner_rg_id`` billing attribution
is normalized consistently.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from voltagent.spi import (
    OtelTelemetrySink,
    TelemetrySink,
    VoltAgentMetrics,
)

from .config import KapyIntegrationSettings


class KapyTelemetrySink(TelemetrySink):
    """Records scrubbed token and Machine usage metrics via ``OtelTelemetrySink``."""

    def __init__(
        self,
        settings: KapyIntegrationSettings | None = None,
        *,
        metrics: VoltAgentMetrics | None = None,
        span_exporter: Any = None,
        metric_reader: Any = None,
    ) -> None:
        resolved = settings if settings is not None else KapyIntegrationSettings()
        self._closed = False
        self._sink = OtelTelemetrySink(
            metrics=metrics,
            otlp_endpoint=resolved.otel_endpoint,
            service_name=resolved.otel_service_name,
            span_exporter=span_exporter,
            metric_reader=metric_reader,
        )

    @property
    def metrics(self) -> VoltAgentMetrics:
        """Prometheus ``VoltAgentMetrics`` instance updated by this sink."""
        return self._sink.metrics

    async def record_usage(self, *, metrics: Mapping[str, Any]) -> None:
        """Delegate usage telemetry to ``OtelTelemetrySink`` (enforces attribute scrubbing)."""
        await self._sink.record_usage(metrics=metrics)

    def shutdown(self) -> None:
        """Flush and shut down OTel trace/metric providers idempotently."""
        if self._closed:
            return
        self._closed = True
        self._sink.shutdown()

    async def aclose(self) -> None:
        """Async cleanup hook delegating to ``shutdown()``."""
        self.shutdown()


__all__ = ["KapyTelemetrySink"]
