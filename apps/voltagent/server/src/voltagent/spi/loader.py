"""Dynamic startup loader for VoltAgent Outbound SPI integration packages."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from importlib.metadata import entry_points

from .protocols import IntegrationAdapter

ENTRY_POINT_GROUP = "voltagent.integrations"


def _resolve_factory(spec: str) -> Callable[[], IntegrationAdapter]:
    if ":" in spec:
        module_name, attr_name = spec.split(":", 1)
        module = importlib.import_module(module_name)
        factory = getattr(module, attr_name)
        if not callable(factory):
            raise TypeError(f"Integration target '{spec}' is not callable")
        return factory

    matches = entry_points(group=ENTRY_POINT_GROUP).select(name=spec)
    resolved = list(matches)
    if len(resolved) == 1:
        factory = resolved[0].load()
        if not callable(factory):
            raise TypeError(f"Integration entry point '{spec}' is not callable")
        return factory
    if len(resolved) > 1:
        raise ValueError(f"Ambiguous VoltAgent integration entry point '{spec}'")

    if spec == "standalone":
        from .standalone import build_adapter

        return build_adapter

    raise ValueError(
        f"Unknown VoltAgent integration '{spec}'. Provide a registered '{ENTRY_POINT_GROUP}' "
        "entry point name or an explicit 'module:factory' reference."
    )


def load_integration(spec: str) -> IntegrationAdapter:
    """Load and validate an IntegrationAdapter configured at startup."""
    adapter = _resolve_factory(spec)()
    if not isinstance(adapter, IntegrationAdapter):
        raise TypeError(
            f"Integration factory '{spec}' must return IntegrationAdapter, got {type(adapter)!r}"
        )
    return adapter
