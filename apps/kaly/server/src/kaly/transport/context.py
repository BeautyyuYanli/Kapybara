"""Immutable Worker-side ``TunnelContext`` injected into Reverse-H2 ASGI scopes.

Every inbound HTTP/2 stream multiplexed over a ``TransportTunnel`` carries a
non-forgeable ``TunnelContext`` under ``scope["kaly.tunnel"]`` (Design 06
§1.3, LD-6). Downstream handlers (``/llm/*``, ``/mcp/runtime``,
``/mcp/ext/{server_id}``, ``/artifacts/*``, ``/host/*``) derive identity,
policy decisions, and ephemeral in-memory credentials exclusively from this
context — never trusting sandbox-supplied auth headers or query params.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

ToolPolicyDecision = Literal["allow", "deny"]

TUNNEL_SCOPE_KEY: str = "kaly.tunnel"


@dataclass(frozen=True)
class ExternalMcpServerConfig:
    """Configuration for a zero-secrets upstream MCP server at ``/mcp/ext/{server_id}``.

    Credential & header-injection contract:
    - ``headers`` are injected into every upstream request after stripping
      sandbox-supplied auth/forwarding headers.
    - When ``credential_key`` is set, ``ExternalMcpProxyApp`` resolves it from
      ``TunnelContext.ephemeral_credentials`` (first exact key match, then
      dot-separated nested path) and injects the resolved secret on top of
      ``headers`` (failing closed with HTTP ``503`` if absent or empty):
      - A ``str`` secret populates ``authorization`` (preserving an existing
        ``Bearer `` / ``Basic `` / ``Token `` prefix, otherwise prepending
        ``Bearer ``).
      - A ``Mapping`` secret maps ``token``/``access_token``/``bearer_token``/
        ``api_key`` to ``authorization: Bearer <value>`` (via ``setdefault``)
        and copies all other non-empty string entries as lowercase headers.
    - ``timeout_seconds`` bounds ``POST``/``DELETE`` upstream calls (``GET`` SSE
      streams disable read timeout); non-positive values fall back to
      ``ExternalMcpProxyApp``'s default timeout.
    """

    server_id: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    credential_key: str | None = None
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class TunnelContext:
    """Trusted Worker-side execution and credential context bound to one ``TransportTunnel``."""

    tunnel_id: str
    namespace: str
    resource_group_id: str
    thread_id: str
    machine_id: str
    turn_id: str | None = None
    fencing_token: int = 0
    sink_contexts_by_source: Mapping[str, Sequence[Mapping[str, Any]]] = field(
        default_factory=dict
    )
    all_sink_contexts: Sequence[Mapping[str, Any]] = ()
    runtime_config: Mapping[str, Any] = field(default_factory=dict)
    ephemeral_credentials: Mapping[str, Any] = field(default_factory=dict, repr=False)
    tool_policies: Mapping[str, ToolPolicyDecision] = field(default_factory=dict)
    mcp_servers: Mapping[str, ExternalMcpServerConfig] = field(default_factory=dict)
    capabilities: Mapping[str, Any] = field(default_factory=dict)

    def build_sink_context(self, source_id: str) -> dict[str, Any]:
        """Build opaque ``sink_context`` envelope forwarded to a ``SwitchboardReplySink``."""
        source_entries = self.sink_contexts_by_source.get(source_id, ())
        return {
            "namespace": self.namespace,
            "source_items": [dict(item) for item in source_entries],
            "all_items": [dict(item) for item in self.all_sink_contexts],
        }


def get_tunnel_context(scope: Mapping[str, Any]) -> TunnelContext | None:
    """Extract the trusted ``TunnelContext`` from an ASGI scope, or ``None`` if absent."""
    ctx = scope.get(TUNNEL_SCOPE_KEY)
    return ctx if isinstance(ctx, TunnelContext) else None


__all__ = [
    "ExternalMcpServerConfig",
    "TUNNEL_SCOPE_KEY",
    "ToolPolicyDecision",
    "TunnelContext",
    "get_tunnel_context",
]
