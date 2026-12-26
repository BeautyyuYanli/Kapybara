"""Standalone ``Switchboard v1`` (`source_id`-isolated ``Priority × Timeline``) subsystem."""

from __future__ import annotations

from . import v1
from .v1 import *  # noqa: F403

__all__ = [*v1.__all__, "v1"]
