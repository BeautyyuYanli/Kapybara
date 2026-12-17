"""Worker-side ``/mcp/runtime`` Streamable HTTP JSON-RPC 2.0 MCP Server.

Completely decoupled from ``kaly.machine`` imports so Wave 3 (N8) can bind
real storage/egress/machine handlers through ``RuntimeToolExecutor`` without
creating circular dependencies or touching the transport layer.

Implements Design 05 §4, Design 06 §2, and Proposal §3.5:
- ``POST /mcp/runtime``: ``initialize`` (issues ``Mcp-Session-Id``),
  ``notifications/initialized`` (``202``), ``ping``, ``tools/list``, ``tools/call``
  (supporting ``application/json`` and ``text/event-stream`` negotiation with a
  4 MiB body cap).
- ``GET /mcp/runtime``: SSE notification stream emitting ``: keepalive\\n\\n``
  heartbeats until client disconnect.
- ``DELETE /mcp/runtime``: removes the active ``Mcp-Session-Id`` in memory (``204``).
- Fail-closed policy enforcement before invoking ``RuntimeToolExecutor``:
  - Standard tools default to ``"allow"``.
  - Policy-gated and custom tools default to ``"deny"`` unless explicitly
    overridden in ``TunnelContext.tool_policies``.
  - ``"deny"`` -> ``CallToolResult(isError=True)`` with ``{"error": "policy_denied", ...}``.
  - ``"require_approval"`` -> invokes ``executor.request_approval(...)`` and
    returns ``{"status": "pending_approval", "action_id": ..., "tool_name": ...}``
    (or fails closed with ``isError=True`` ``"approval_handler_unavailable"`` when
    no approval handler is configured).
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from kaly.storage.ids import new_id
from kaly.storage.models import VALID_CHANNEL_MEMBER_ROLES

from ._asgi import (
    ClientDisconnectedError,
    PayloadTooLargeError,
    read_bounded_body,
    require_tunnel_context,
)
from .context import ToolPolicyDecision, TunnelContext
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

MCP_PROTOCOL_VERSION = "2025-03-26"

STANDARD_RUNTIME_TOOLS: frozenset[str] = frozenset(
    {
        "deliver_draft",
        "list_channel_members",
        "read_channel_messages",
        "search_channel_messages",
        "list_attached_machines",
        "machine_keep_awake",
        "request_user_approval",
    }
)

POLICY_GATED_RUNTIME_TOOLS: frozenset[str] = frozenset(
    {
        "create_machine",
        "attach_machine",
        "detach_machine",
        "retire_machine",
        "machine_fork",
        "machine_snapshot",
        "update_channel_members",
        "send_to_channel",
    }
)

BUILTIN_RUNTIME_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "deliver_draft": {
        "name": "deliver_draft",
        "description": "Deliver a staged draft message through Kaly EgressGate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft_id": {"type": "string"},
                "to": {
                    "type": "string",
                    "description": (
                        "Target actor ('channel:<id>', 'thread:<id>', or 'external_actor:<id>')."
                    ),
                },
            },
            "required": ["draft_id", "to"],
        },
    },
    "list_channel_members": {
        "name": "list_channel_members",
        "description": "List members and roles subscribed to the active Thread's owning Channel.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "read_channel_messages": {
        "name": "read_channel_messages",
        "description": "Read visible committed messages from the active Thread's owning Channel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "after_seq": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
        },
    },
    "search_channel_messages": {
        "name": "search_channel_messages",
        "description": "Full-text search visible messages scoped to the active Thread's Channel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
        },
    },
    "list_attached_machines": {
        "name": "list_attached_machines",
        "description": "List logical Machines mounted on the active Thread and their permissions.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "machine_keep_awake": {
        "name": "machine_keep_awake",
        "description": "Request a bounded keep-awake window on a mounted Machine (0 cancels).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_seconds": {"type": "integer", "minimum": 0},
                "machine": {"type": "string"},
            },
            "required": ["duration_seconds"],
        },
    },
    "machine_fork": {
        "name": "machine_fork",
        "description": (
            "Live-fork a mounted Machine into a new same-group Machine (policy-gated)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "machine": {"type": "string"},
                "fidelity": {
                    "type": "string",
                    "enum": ["auto", "memory_and_fs", "filesystem_only"],
                    "default": "auto",
                },
                "alias": {"type": "string"},
                "keep_awake_seconds": {"type": "integer", "minimum": 0},
            },
        },
    },
    "machine_snapshot": {
        "name": "machine_snapshot",
        "description": (
            "Capture a pure logical immutable Snapshot fork point from a mounted Machine "
            "(policy-gated)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "machine": {"type": "string"},
                "fidelity": {
                    "type": "string",
                    "enum": ["auto", "memory_and_fs", "filesystem_only"],
                    "default": "auto",
                },
                "label": {"type": "string"},
                "metadata": {"type": "object"},
            },
        },
    },
    "request_user_approval": {
        "name": "request_user_approval",
        "description": "Submit a non-blocking PendingAction approval card to the Channel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "payload": {"type": "object"},
            },
            "required": ["summary"],
        },
    },
    "create_machine": {
        "name": "create_machine",
        "description": "Provision a new same-group logical Machine (policy-gated).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend_type": {"type": "string", "default": "local"},
                "ownership_mode": {
                    "type": "string",
                    "enum": ["managed", "attached"],
                    "default": "managed",
                },
                "source": {
                    "type": "object",
                    "description": (
                        "Optional derivation source: {'kind': 'machine', 'machine_id': ..., "
                        "'fidelity': ...} or {'kind': 'snapshot', 'snapshot_id': ...}."
                    ),
                },
                "alias": {"type": "string"},
                "access_mode": {"type": "string", "enum": ["concurrent", "exclusive_shell"]},
                "keep_awake_seconds": {"type": "integer", "minimum": 0},
            },
        },
    },
    "attach_machine": {
        "name": "attach_machine",
        "description": "Attach an existing same-group Machine to the active Thread (policy-gated).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string"},
                "alias": {"type": "string"},
                "permissions": {"type": "string", "enum": ["rw", "ro"], "default": "rw"},
            },
            "required": ["machine_id", "alias"],
        },
    },
    "detach_machine": {
        "name": "detach_machine",
        "description": "Detach a mounted Machine from the active Thread (policy-gated).",
        "inputSchema": {
            "type": "object",
            "properties": {"machine_id": {"type": "string"}},
            "required": ["machine_id"],
        },
    },
    "retire_machine": {
        "name": "retire_machine",
        "description": (
            "Retire a same-group owned Machine: destroys managed instances or detaches "
            "attached external hosts without destroying them (policy-gated)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"machine_id": {"type": "string"}},
            "required": ["machine_id"],
        },
    },
    "update_channel_members": {
        "name": "update_channel_members",
        "description": (
            "Update membership roles strictly on the Thread's owning Channel (policy-gated)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "update", "remove"]},
                "actor_kind": {"type": "string"},
                "actor_id": {"type": "string"},
                "role": {
                    "type": "string",
                    "enum": sorted(VALID_CHANNEL_MEMBER_ROLES),
                    "description": (
                        "Channel member role (required for action 'add'/'update'; "
                        "omitted for 'remove')."
                    ),
                },
            },
            "required": ["action", "actor_kind", "actor_id"],
        },
    },
    "send_to_channel": {
        "name": "send_to_channel",
        "description": (
            "Deliver a structured message to an authorized Channel via EgressGate (policy-gated)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel_id": {"type": "string"},
                "content": {"type": "string"},
                "attachments": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["channel_id", "content"],
        },
    },
}

_BUILTIN_TOOL_DEFINITIONS = BUILTIN_RUNTIME_TOOL_DEFINITIONS


def is_tool_error_result(outcome: Any) -> bool:
    """Return True when a structured tool outcome signals a fail-closed error payload."""
    if not isinstance(outcome, Mapping):
        return False
    if "isError" in outcome and isinstance(outcome.get("content"), list):
        return bool(outcome.get("isError"))
    raw_err = outcome.get("error")
    return isinstance(raw_err, str) and bool(raw_err.strip())

ToolHandler = Callable[[TunnelContext, Mapping[str, Any]], Awaitable[Any] | Any]
ApprovalHandler = Callable[
    [TunnelContext, str, Mapping[str, Any]],
    Awaitable[str | Mapping[str, Any] | None] | str | Mapping[str, Any] | None,
]


@runtime_checkable
class RuntimeToolExecutor(Protocol):
    """Pluggable executor invoked by ``RuntimeMcpApp`` after policy enforcement.

    Implementations may optionally define
    ``extra_tool_definitions() -> Sequence[Mapping[str, Any]]`` returning full MCP
    tool descriptors (``{"name", "description", "inputSchema"}``) to advertise
    additional tools beyond the built-in catalog.
    """

    async def call_tool(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        """Execute an authorized runtime tool call.

        Return value may be a raw MCP ``CallToolResult`` dict (containing
        ``"content"`` and ``"isError"``), a plain ``str``, or any JSON-serializable
        object. Raised exceptions are caught by ``RuntimeMcpApp`` and wrapped into
        ``CallToolResult(isError=True, {"error": "tool_execution_error", ...})``.
        """
        ...

    async def request_approval(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str | Mapping[str, Any] | None:
        """Persist a non-blocking ``PendingAction`` when policy is ``"require_approval"``.

        Returns either a non-empty ``action_id`` string, a mapping containing
        ``"action_id"`` (plus optional extra metadata fields merged into the
        ``pending_approval`` tool result), or ``None`` (or raises
        ``NotImplementedError``) when no approval workflow is configured, causing
        ``RuntimeMcpApp`` to fail closed with ``"approval_handler_unavailable"``.
        """
        ...


class DefaultRuntimeToolExecutor:
    """Thin generic callable-backed ``RuntimeToolExecutor`` for Wave 3 wiring and tests.

    Args:
        handlers: Optional mapping of ``tool_name -> callable(ctx, arguments)``.
        approval_handler: Optional callback invoked for ``"require_approval"`` tools.
        extra_schemas: Optional mapping of ``tool_name -> full MCP tool definition``
            (``{"name": str, "description": str, "inputSchema": dict}``) for custom
            tools not in the built-in catalog.
    """

    def __init__(
        self,
        *,
        handlers: Mapping[str, ToolHandler] | None = None,
        approval_handler: ApprovalHandler | None = None,
        extra_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._handlers: dict[str, ToolHandler] = dict(handlers) if handlers is not None else {}
        self._approval_handler: ApprovalHandler | None = approval_handler
        self._extra_schemas: dict[str, dict[str, Any]] = (
            {name: dict(schema) for name, schema in extra_schemas.items()}
            if extra_schemas is not None
            else {}
        )

    def register_tool(
        self,
        tool_name: str,
        handler: ToolHandler,
        *,
        description: str = "",
        input_schema: Mapping[str, Any] | None = None,
    ) -> None:
        """Register or replace a tool handler callable.

        Note: Custom tools outside ``STANDARD_RUNTIME_TOOLS`` default to policy
        ``"deny"`` (fail-closed) and must be explicitly enabled via
        ``TunnelContext.tool_policies`` to appear in ``tools/list`` or run.
        """
        self._handlers[tool_name] = handler
        if tool_name not in _BUILTIN_TOOL_DEFINITIONS:
            self._extra_schemas[tool_name] = {
                "name": tool_name,
                "description": description or f"Runtime tool '{tool_name}'.",
                "inputSchema": dict(input_schema)
                if input_schema is not None
                else {"type": "object", "properties": {}},
            }

    def extra_tool_definitions(self) -> list[dict[str, Any]]:
        """Return schemas for any custom tools registered beyond the built-in catalog."""
        defs: list[dict[str, Any]] = []
        for name in sorted(self._handlers):
            if name in _BUILTIN_TOOL_DEFINITIONS:
                continue
            defs.append(
                self._extra_schemas.get(
                    name,
                    {
                        "name": name,
                        "description": f"Runtime tool '{name}'.",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                )
            )
        return defs

    async def call_tool(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        handler = self._handlers.get(tool_name)
        if handler is None:
            raise KeyError(f"No runtime handler bound for tool '{tool_name}'")
        result = handler(ctx, arguments)
        if inspect.isawaitable(result):
            return await result
        return result

    async def request_approval(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str | Mapping[str, Any] | None:
        if self._approval_handler is None:
            return None
        result = self._approval_handler(ctx, tool_name, arguments)
        if inspect.isawaitable(result):
            return await result
        return result


@dataclass
class _McpSession:
    session_id: str
    tunnel_id: str


_POLICY_STRICTNESS: dict[ToolPolicyDecision, int] = {
    "allow": 0,
    "require_approval": 1,
    "deny": 2,
}


def resolve_effective_tool_policy(
    tool_policies: Mapping[str, ToolPolicyDecision] | Mapping[str, Any],
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    default_standard_allow: bool = False,
) -> ToolPolicyDecision:
    """Resolve effective tool policy (fail-closed ``"deny"`` by default).

    For ``create_machine(source.kind == "machine")``, intersects ``create_machine``
    and ``machine_fork`` taking the stricter decision (``deny`` > ``require_approval``
    > ``allow``) so live-forking via ``create_machine`` can never bypass ``machine_fork``
    governance while human-approved ``PendingAction``s still complete cleanly.
    """

    def _lookup(name: str) -> ToolPolicyDecision:
        raw = tool_policies.get(name)
        if raw in ("allow", "require_approval", "deny"):
            return raw  # type: ignore[return-value]
        if default_standard_allow and name in STANDARD_RUNTIME_TOOLS:
            return "allow"
        return "deny"

    primary = _lookup(tool_name)
    if tool_name == "create_machine" and isinstance(arguments, Mapping):
        src = arguments.get("source")
        if isinstance(src, Mapping) and src.get("kind") == "machine":
            fork_policy = _lookup("machine_fork")
            return (
                fork_policy
                if _POLICY_STRICTNESS[fork_policy] > _POLICY_STRICTNESS[primary]
                else primary
            )
    return primary


def _resolve_tool_policy(
    ctx: TunnelContext,
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
) -> ToolPolicyDecision:
    return resolve_effective_tool_policy(
        ctx.tool_policies,
        tool_name,
        arguments,
        default_standard_allow=True,
    )


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _make_tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    if (
        isinstance(payload, Mapping)
        and isinstance(payload.get("content"), list)
        and "isError" in payload
    ):
        result = dict(payload)
        result["isError"] = bool(payload.get("isError")) or is_error
        return result
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def _header_value(scope: Mapping[str, Any], name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for raw_k, raw_v in scope.get("headers") or []:
        if raw_k.lower() == target:
            return raw_v.decode("latin-1")
    return None


async def _wait_disconnect(receive: ASGIReceive) -> None:
    while True:
        event = await receive()
        if event.get("type") == "http.disconnect":
            return


class RuntimeMcpApp:
    """ASGI Streamable HTTP JSON-RPC 2.0 MCP server for ``/mcp/runtime``."""

    def __init__(
        self,
        executor: RuntimeToolExecutor | None = None,
        *,
        extra_tools: Sequence[Mapping[str, Any]] = (),
        max_request_body_bytes: int = 4 * 1024 * 1024,
        sse_keepalive_seconds: float = 15.0,
    ) -> None:
        self._executor: RuntimeToolExecutor = (
            executor if executor is not None else DefaultRuntimeToolExecutor()
        )
        self._extra_tools: tuple[dict[str, Any], ...] = tuple(dict(t) for t in extra_tools)
        self._max_request_body_bytes = max_request_body_bytes
        self._sse_keepalive_seconds = max(0.01, sse_keepalive_seconds)
        self._sessions: dict[str, _McpSession] = {}

    def clear_tunnel_sessions(self, tunnel_id: str) -> int:
        """Evict all in-memory ``Mcp-Session-Id`` entries bound to ``tunnel_id`` on tunnel close."""
        stale_ids = [
            sid for sid, sess in self._sessions.items() if sess.tunnel_id == tunnel_id
        ]
        for sid in stale_ids:
            self._sessions.pop(sid, None)
        return len(stale_ids)

    def _collect_extra_tool_definitions(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for tool_def in self._extra_tools:
            name = tool_def.get("name")
            if isinstance(name, str) and name and name not in _BUILTIN_TOOL_DEFINITIONS:
                seen[name] = dict(tool_def)
        extra_fn = getattr(self._executor, "extra_tool_definitions", None)
        if callable(extra_fn):
            for tool_def in extra_fn():
                if isinstance(tool_def, Mapping):
                    name = tool_def.get("name")
                    if isinstance(name, str) and name and name not in _BUILTIN_TOOL_DEFINITIONS:
                        seen[name] = dict(tool_def)
        return [seen[name] for name in sorted(seen)]

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        ctx = await require_tunnel_context(scope, send)
        if ctx is None:
            return

        method = str(scope.get("method") or "GET").upper()
        if method == "POST":
            await self._handle_post(scope, ctx, receive, send)
        elif method == "GET":
            await self._handle_get_sse(scope, ctx, receive, send)
        elif method == "DELETE":
            await self._handle_delete(scope, ctx, send)
        else:
            await send_json_response(
                send,
                405,
                {"error": "method_not_allowed", "message": f"method {method} not allowed"},
            )

    def _validate_session_header(
        self, scope: Mapping[str, Any], ctx: TunnelContext
    ) -> tuple[bool, str | None]:
        sid = _header_value(scope, "mcp-session-id")
        if not sid:
            return True, None
        session = self._sessions.get(sid)
        if session is None or session.tunnel_id != ctx.tunnel_id:
            return False, sid
        return True, sid

    async def _handle_post(
        self,
        scope: dict[str, Any],
        ctx: TunnelContext,
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        try:
            raw_body = await read_bounded_body(receive, self._max_request_body_bytes)
        except ClientDisconnectedError:
            return
        except PayloadTooLargeError:
            await send_json_response(
                send,
                413,
                {
                    "error": "payload_too_large",
                    "message": f"MCP request body exceeds {self._max_request_body_bytes} bytes",
                },
            )
            return

        try:
            message = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            await send_json_response(
                send, 400, _rpc_error(None, -32700, "Parse error: invalid JSON")
            )
            return

        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            msg_id = message.get("id") if isinstance(message, dict) else None
            await send_json_response(send, 400, _rpc_error(msg_id, -32600, "Invalid Request"))
            return

        rpc_method = message.get("method")
        if not isinstance(rpc_method, str) or not rpc_method:
            await send_json_response(
                send,
                400,
                _rpc_error(message.get("id"), -32600, "Invalid Request: missing method"),
            )
            return

        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")
        params_map: Mapping[str, Any] = params if isinstance(params, Mapping) else {}

        # Notifications (no id, e.g. notifications/initialized) return 202 Accepted.
        if rpc_method == "notifications/initialized" or not has_id:
            if rpc_method != "initialize":
                valid, _ = self._validate_session_header(scope, ctx)
                if not valid:
                    await send_json_response(
                        send,
                        404,
                        {"error": "session_not_found", "message": "unknown MCP session id"},
                    )
                    return
            await send({"type": "http.response.start", "status": 202, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        extra_headers: list[tuple[bytes, bytes]] = []
        if rpc_method == "initialize":
            sid = new_id("mcps")
            self._sessions[sid] = _McpSession(session_id=sid, tunnel_id=ctx.tunnel_id)
            extra_headers.append((b"mcp-session-id", sid.encode("ascii")))
            response_obj = _rpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "kaly-runtime", "version": "0.1.0"},
                },
            )
        else:
            valid, _ = self._validate_session_header(scope, ctx)
            if not valid:
                await send_json_response(
                    send,
                    404,
                    {"error": "session_not_found", "message": "unknown MCP session id"},
                )
                return

            if rpc_method == "ping":
                response_obj = _rpc_result(req_id, {})
            elif rpc_method == "tools/list":
                response_obj = _rpc_result(req_id, {"tools": self._build_tools_list(ctx)})
            elif rpc_method == "tools/call":
                response_obj = await self._handle_tools_call(ctx, req_id, params_map)
            else:
                response_obj = _rpc_error(req_id, -32601, f"Method not found: {rpc_method}")

        accept = (_header_value(scope, "accept") or "").lower()
        wants_sse_only = "text/event-stream" in accept and "application/json" not in accept
        if wants_sse_only:
            data_str = json.dumps(response_obj, separators=(",", ":"), ensure_ascii=False)
            frame = f"event: message\ndata: {data_str}\n\n".encode()
            headers: list[tuple[bytes, bytes]] = [
                (b"content-type", b"text/event-stream"),
                (b"cache-control", b"no-cache"),
                (b"x-accel-buffering", b"no"),
                *extra_headers,
            ]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": frame, "more_body": False})
            return

        await send_json_response(send, 200, response_obj, extra_headers=extra_headers)

    def _build_tools_list(self, ctx: TunnelContext) -> list[dict[str, Any]]:
        catalog: list[dict[str, Any]] = []
        for name in sorted(_BUILTIN_TOOL_DEFINITIONS):
            if _resolve_tool_policy(ctx, name) != "deny":
                catalog.append(_BUILTIN_TOOL_DEFINITIONS[name])

        for extra in self._collect_extra_tool_definitions():
            tool_name = str(extra["name"])
            if _resolve_tool_policy(ctx, tool_name) != "deny":
                catalog.append(extra)
        return catalog

    async def _handle_tools_call(
        self,
        ctx: TunnelContext,
        req_id: Any,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _rpc_error(req_id, -32602, "Invalid params: 'name' must be a string")
        raw_args = params.get("arguments")
        if raw_args is None:
            arguments: Mapping[str, Any] = {}
        elif isinstance(raw_args, Mapping):
            arguments = raw_args
        else:
            return _rpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")

        known_tools = set(_BUILTIN_TOOL_DEFINITIONS)
        known_tools.update(str(d["name"]) for d in self._collect_extra_tool_definitions())
        known_tools.update(ctx.tool_policies.keys())
        if tool_name not in known_tools:
            return _rpc_result(
                req_id,
                _make_tool_result({"error": "unknown_tool", "tool_name": tool_name}, is_error=True),
            )

        decision = _resolve_tool_policy(ctx, tool_name, arguments)
        if decision == "deny":
            return _rpc_result(
                req_id,
                _make_tool_result(
                    {"error": "policy_denied", "tool_name": tool_name}, is_error=True
                ),
            )

        if decision == "require_approval":
            try:
                approval = await self._executor.request_approval(ctx, tool_name, arguments)
            except NotImplementedError:
                approval = None
            except Exception as exc:
                return _rpc_result(
                    req_id,
                    _make_tool_result(
                        {
                            "error": "approval_request_failed",
                            "tool_name": tool_name,
                            "message": str(exc),
                        },
                        is_error=True,
                    ),
                )

            action_id: str | None = None
            extra_fields: dict[str, Any] = {}
            if isinstance(approval, str) and approval.strip():
                action_id = approval.strip()
            elif isinstance(approval, Mapping):
                raw_action_id = approval.get("action_id")
                if isinstance(raw_action_id, str) and raw_action_id.strip():
                    action_id = raw_action_id.strip()
                    extra_fields = {
                        k: v
                        for k, v in approval.items()
                        if k not in ("status", "action_id", "tool_name")
                    }

            if not action_id:
                # Fail closed rather than fabricating a fake persisted PendingAction.
                return _rpc_result(
                    req_id,
                    _make_tool_result(
                        {"error": "approval_handler_unavailable", "tool_name": tool_name},
                        is_error=True,
                    ),
                )

            payload: dict[str, Any] = {
                "status": "pending_approval",
                "action_id": action_id,
                "tool_name": tool_name,
                **extra_fields,
            }
            return _rpc_result(req_id, _make_tool_result(payload, is_error=False))

        # decision == "allow"
        try:
            outcome = await self._executor.call_tool(ctx, tool_name, arguments)
        except Exception as exc:
            return _rpc_result(
                req_id,
                _make_tool_result(
                    {
                        "error": "tool_execution_error",
                        "tool_name": tool_name,
                        "message": str(exc),
                    },
                    is_error=True,
                ),
            )

        return _rpc_result(
            req_id,
            _make_tool_result(outcome, is_error=is_tool_error_result(outcome)),
        )

    async def _handle_get_sse(
        self,
        scope: dict[str, Any],
        ctx: TunnelContext,
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        valid, _ = self._validate_session_header(scope, ctx)
        if not valid:
            await send_json_response(
                send,
                404,
                {"error": "session_not_found", "message": "unknown MCP session id"},
            )
            return

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                    (b"x-accel-buffering", b"no"),
                ],
            }
        )

        disconnect_task = asyncio.create_task(_wait_disconnect(receive))
        try:
            await send(
                {"type": "http.response.body", "body": b": keepalive\n\n", "more_body": True}
            )
            while not disconnect_task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(disconnect_task),
                        timeout=self._sse_keepalive_seconds,
                    )
                    break
                except TimeoutError:
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b": keepalive\n\n",
                            "more_body": True,
                        }
                    )
        finally:
            if not disconnect_task.done():
                disconnect_task.cancel()
                try:
                    await disconnect_task
                except asyncio.CancelledError:
                    pass
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_delete(
        self,
        scope: dict[str, Any],
        ctx: TunnelContext,
        send: ASGISend,
    ) -> None:
        sid = _header_value(scope, "mcp-session-id")
        if sid:
            existing = self._sessions.get(sid)
            if existing is not None and existing.tunnel_id == ctx.tunnel_id:
                self._sessions.pop(sid, None)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


__all__ = [
    "BUILTIN_RUNTIME_TOOL_DEFINITIONS",
    "DefaultRuntimeToolExecutor",
    "POLICY_GATED_RUNTIME_TOOLS",
    "RuntimeMcpApp",
    "RuntimeToolExecutor",
    "STANDARD_RUNTIME_TOOLS",
    "is_tool_error_result",
    "resolve_effective_tool_policy",
]
