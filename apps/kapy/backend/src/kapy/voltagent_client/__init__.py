"""Typed external HTTP (/v3/*) and WebSocket (WS /v3/stream) client for VoltAgent.

Must never import ``voltagent.*`` modules or connect directly to VoltAgent
PostgreSQL/Redis.
"""

from __future__ import annotations

from .http import (
    ActionDecision,
    MachineFileOp,
    VoltAgentError,
    VoltAgentHTTPClient,
    VoltAgentHTTPStatusError,
    VoltAgentRawResponse,
    VoltAgentTransportError,
)
from .ws import FORWARDABLE_CLOSE_CODES, VoltAgentStreamRelay, build_voltagent_ws_url

__all__ = [
    "ActionDecision",
    "FORWARDABLE_CLOSE_CODES",
    "MachineFileOp",
    "VoltAgentError",
    "VoltAgentHTTPClient",
    "VoltAgentHTTPStatusError",
    "VoltAgentRawResponse",
    "VoltAgentStreamRelay",
    "VoltAgentTransportError",
    "build_voltagent_ws_url",
]
