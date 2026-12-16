"""Independent lightweight SQLModel database layer for Kapy.

Stores only Kapy-owned product configuration (providers, machine profiles,
agents) and thin channel bookmarks. Never duplicates VoltAgent runtime state.
"""

from sqlmodel import SQLModel

target_metadata = SQLModel.metadata

__all__ = ["target_metadata"]
