"""Independent PostgreSQL (SQLModel) and Redis storage layer for VoltAgent.

All 14 voltagent_* runtime tables belong exclusively to this package and migrate
via apps/voltagent/server/migrations/. Plaintext credentials must never be
stored here.
"""

from sqlmodel import SQLModel

target_metadata = SQLModel.metadata

__all__ = ["target_metadata"]
