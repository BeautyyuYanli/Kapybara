"""Entry point factory and lifecycle-aware ``IntegrationAdapter`` bundle for Kapy."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any

from voltagent.spi import IntegrationAdapter

from .admission import KapyAdmissionProvider
from .artifact_store import KapyArtifactStore
from .callbacks import KapyActorCallbackSink
from .config import KapyIntegrationSettings
from .model_gateway import KapyModelGateway
from .telemetry import KapyTelemetrySink


@dataclass(frozen=True)
class KapyIntegrationAdapter(IntegrationAdapter):
    """Frozen ``IntegrationAdapter`` subclass with async cleanup for all owned resources.

    Declares no extra dataclass fields beyond ``IntegrationAdapter`` so
    ``dataclasses.replace(adapter, host_asgi_app=...)`` (``register_host_asgi``)
    and structural SPI checks work transparently.
    """

    async def aclose(self) -> None:
        """Release all owned HTTP connection pools and telemetry exporters across all 5 SPIs.

        Invokes the first available cleanup hook (``aclose``, ``close``, or
        ``shutdown``) on every component even if an earlier component raises.
        Re-raises a single failure directly or aggregates multiple failures in
        an ``ExceptionGroup``.
        """
        errors: list[Exception] = []
        for component in (
            self.admission,
            self.model_gateway,
            self.artifact_store,
            self.actor_callbacks,
            self.telemetry,
        ):
            for method_name in ("aclose", "close", "shutdown"):
                cleanup = getattr(component, method_name, None)
                if callable(cleanup):
                    try:
                        res = cleanup()
                        if inspect.isawaitable(res):
                            await res
                    except Exception as exc:
                        errors.append(exc)
                    break
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Failed to close KapyIntegrationAdapter components", errors)


def build_adapter(
    settings: KapyIntegrationSettings | None = None,
    *,
    host_asgi_app: Any | None = None,
) -> KapyIntegrationAdapter:
    """Build the ``KapyIntegrationAdapter`` registered under ``voltagent.integrations`` ('kapy').

    Invoked with zero arguments by ``voltagent.spi.loader.load_integration("kapy")``.
    Succeeds even when ``KAPY_INTEGRATION_INTERNAL_TOKEN`` is unset; fail-closed
    token validation executes on internal Kapy HTTP calls.
    """
    resolved = settings if settings is not None else KapyIntegrationSettings()
    return KapyIntegrationAdapter(
        name="kapy",
        admission=KapyAdmissionProvider(resolved),
        model_gateway=KapyModelGateway(),
        artifact_store=KapyArtifactStore(resolved),
        actor_callbacks=KapyActorCallbackSink(resolved),
        telemetry=KapyTelemetrySink(resolved),
        host_asgi_app=host_asgi_app,
    )


__all__ = ["KapyIntegrationAdapter", "build_adapter"]
