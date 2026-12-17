"""Pluggable ``MachineBackendRegistry`` and default 6-backend OpenSOL factory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, get_args

from .backend import (
    MachineBackend,
    MachineBackendCapabilities,
    MachineBackendProfile,
    MachineConfigError,
    OpenSolBackendKind,
)

ALL_OPENSOL_BACKENDS: tuple[OpenSolBackendKind, ...] = get_args(OpenSolBackendKind)


class MachineBackendRegistry:
    """In-memory registry mapping ``backend_type`` identifiers to ``MachineBackend`` instances.

    Allows VoltAgent to ship the 6 built-in OpenSOL backends by default while
    enabling host integrations to register custom or proprietary backends without
    modifying VoltAgent core (Design 07 §1).
    """

    def __init__(self) -> None:
        self._backends: dict[str, MachineBackend] = {}

    def register(self, backend: MachineBackend, *, replace: bool = False) -> None:
        """Register ``backend`` under ``backend.backend_type``."""
        key = backend.backend_type.strip()
        if not key:
            raise MachineConfigError("backend_type must be a non-empty string")
        if key in self._backends and not replace:
            raise MachineConfigError(
                f"MachineBackend '{key}' is already registered; pass replace=True to override"
            )
        self._backends[key] = backend

    def get(self, backend_type: str) -> MachineBackend:
        """Look up a registered backend by ``backend_type``, raising ``MachineConfigError``."""
        backend = self._backends.get(backend_type)
        if backend is None:
            raise MachineConfigError(
                f"Unknown machine backend '{backend_type}'",
                details={"backend_type": backend_type, "registered": list(self._backends)},
            )
        return backend

    def list_capabilities(self) -> dict[str, MachineBackendCapabilities]:
        """Return static capability metadata for every registered backend (zero I/O)."""
        return {key: backend.capabilities() for key, backend in self._backends.items()}

    def registered_types(self) -> tuple[str, ...]:
        """Return registered ``backend_type`` keys in registration order."""
        return tuple(self._backends)

    def __contains__(self, backend_type: object) -> bool:
        return isinstance(backend_type, str) and backend_type in self._backends

    async def aclose(self) -> None:
        """Close all registered backends that expose an async ``aclose()`` method."""
        for backend in self._backends.values():
            aclose = getattr(backend, "aclose", None)
            if callable(aclose):
                await aclose()


def create_default_registry(
    *,
    profiles: Mapping[str, MachineBackendProfile] | None = None,
    opensol_module: Any | None = None,
    prefer_opensol: bool = True,
    local_root: str | None = None,
    oar_sessions_root: str | None = None,
    transportd_binary: str = "voltagent-transportd",
    transportd_args: tuple[str, ...] = (),
) -> MachineBackendRegistry:
    """Create a ``MachineBackendRegistry`` populated with all 6 OpenSOL backend kinds.

    Args:
        profiles: Optional mapping keyed by ``backend_type`` (e.g. ``"local"``,
            ``"docker"``, ``"e2b"``) supplying each backend's default ephemeral
            ``MachineBackendProfile``.
        opensol_module: Optional pre-loaded/fake ``opensol`` module injected into
            every registered ``OpenSolMachineBackend``.
        prefer_opensol: When ``True`` (default), use ``opensol`` whenever available.
        local_root: Convenience local directory root used to synthesize a default
            ``local`` profile (with ``transport_dial_mode="local_uds"`` and
            ephemeral ``control_port=0``) when ``profiles`` does not supply ``"local"``.
        oar_sessions_root: Convenience OAR sessions root (must resolve strictly
            outside ``$HOME`` and outside ``/tmp`` in Landlock deployments) used
            alongside ``local_root`` when synthesizing the default ``local`` profile.
        transportd_binary: Path or executable name of the Machine transport daemon
            binary (e.g. ``/usr/local/bin/kapy``) passed to the synthesized default
            ``local`` profile (ignored if ``profiles["local"]`` is explicitly provided).
        transportd_args: Optional leading subcommand/arguments (e.g. ``("daemon",)``)
            passed before daemon flags when launching ``transportd_binary`` on the
            synthesized default ``local`` profile.
    """
    from .opensol_backend import OpenSolMachineBackend

    registry = MachineBackendRegistry()
    profile_map = dict(profiles) if profiles is not None else {}
    resolved_transportd_args = tuple(transportd_args)

    for kind in ALL_OPENSOL_BACKENDS:
        profile = profile_map.get(kind)
        if (
            profile is None
            and kind == "local"
            and (
                local_root
                or oar_sessions_root
                or transportd_binary != "voltagent-transportd"
                or bool(resolved_transportd_args)
            )
        ):
            profile = MachineBackendProfile(
                profile_id="local-default",
                backend="local",
                transport_dial_mode="local_uds",
                control_port=0,
                local_root=local_root,
                oar_sessions_root=oar_sessions_root,
                transportd_binary=transportd_binary,
                transportd_args=resolved_transportd_args,
            )
        registry.register(
            OpenSolMachineBackend(
                kind,
                default_profile=profile,
                opensol_module=opensol_module,
                prefer_opensol=prefer_opensol,
            )
        )
    return registry


__all__ = [
    "ALL_OPENSOL_BACKENDS",
    "MachineBackendRegistry",
    "create_default_registry",
]
