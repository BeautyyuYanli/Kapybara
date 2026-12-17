"""Unified VoltAgent runtime tool catalog, policy resolver, and ``RuntimeToolExecutor``.

Serves both the Worker-hosted built-in Agent Loop (native tool calls) and
Machine-hosted OAR harnesses (``/mcp/runtime`` Streamable HTTP MCP over
Reverse-H2) from a single canonical JSON-Schema catalog and policy map
(Design 05 §4, Design 06 §2.2, Proposal §3.3):

- ``build_effective_tool_policies`` resolves one normalized
  ``dict[str, ToolPolicyDecision]`` at turn start stored on
  ``TunnelContext.tool_policies`` and shared between both harnesses.
- Standard tools default to ``"allow"``; policy-gated tools default to
  ``"deny"`` (fail-closed) unless explicitly set to ``"allow"`` or
  ``"require_approval"`` in ``runtime_config["tool_policies"]``.
- Workspace tools share one 4-handler implementation exposing
  ``machine_{exec,files_list,files_read,files_write}`` in the built-in loop
  (when 1+ Machines are mounted) and
  ``remote_machine_{exec,files_list,files_read,files_write}`` in OAR
  ``/mcp/runtime`` (only when 2+ Machines are mounted).
- Enforces mount ``ro`` permissions, same-RG ownership on ``create_machine`` /
  ``retire_machine``, visibility isolation on Channel reads/search, and honest
  ``MachineLostError`` reporting without silently recreating empty Machines.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import httpx
from sqlmodel import col, select

from voltagent.egress.gate import EgressGate
from voltagent.egress.router import serialize_channel_message
from voltagent.gateway.errors import GatewayHTTPError
from voltagent.gateway.machine_dispatch import MachineCommandDispatcher
from voltagent.machine.backend import MachineLostError
from voltagent.spi.plumbing import ManagedAsyncClient
from voltagent.spi.protocols import ArtifactStore, TelemetrySink
from voltagent.spi.standalone import LocalFsArtifactStore
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.errors import ConflictError, ForbiddenError, NotFoundError
from voltagent.storage.ids import new_artifact_uri, new_id
from voltagent.storage.models import (
    VALID_CHANNEL_MEMBER_ROLES,
    VALID_MACHINE_ACCESS_MODES,
    VALID_MOUNT_PERMISSIONS,
    HarnessType,
    Machine,
    Thread,
    ThreadMachine,
)
from voltagent.transport.context import ToolPolicyDecision, TunnelContext
from voltagent.transport.runtime_mcp import (
    POLICY_GATED_RUNTIME_TOOLS,
    STANDARD_RUNTIME_TOOLS,
)

from ._stream import report_machine_lost, touch_machine_last_used
from .checkpoint import (
    get_thread_channel_role,
    is_message_visible_to_thread,
    normalize_provider_family,
)
from .pending_actions import PendingActionGate

logger = logging.getLogger(__name__)

_VALID_POLICY_DECISIONS: frozenset[str] = frozenset({"allow", "deny", "require_approval"})

STANDARD_LOOP_TOOLS: frozenset[str] = STANDARD_RUNTIME_TOOLS | frozenset(
    {"reply_to", "discard_draft"}
)

ARTIFACT_RUNTIME_TOOLS: frozenset[str] = frozenset({"upload_artifact", "download_artifact"})

BUILTIN_MACHINE_TOOLS: tuple[str, ...] = (
    "machine_exec",
    "machine_files_list",
    "machine_files_read",
    "machine_files_write",
)

OAR_REMOTE_MACHINE_TOOLS: tuple[str, ...] = (
    "remote_machine_exec",
    "remote_machine_files_list",
    "remote_machine_files_read",
    "remote_machine_files_write",
)


def _workspace_tool_schemas(prefix: str, scope_label: str) -> dict[str, dict[str, Any]]:
    return {
        f"{prefix}_exec": {
            "name": f"{prefix}_exec",
            "description": f"Execute a shell or argv command on a {scope_label} Machine.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cmd": {
                        "description": "Shell command string or argv array.",
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "machine": {
                        "type": "string",
                        "description": "Mounted Machine alias (defaults to default/sole mount).",
                    },
                    "cwd": {"type": "string"},
                    "env": {"type": "object", "additionalProperties": {"type": "string"}},
                    "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["cmd"],
            },
        },
        f"{prefix}_files_list": {
            "name": f"{prefix}_files_list",
            "description": f"List directory entries inside a {scope_label} Machine.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                    "machine": {"type": "string"},
                },
            },
        },
        f"{prefix}_files_read": {
            "name": f"{prefix}_files_read",
            "description": f"Read file contents from a {scope_label} Machine.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "machine": {"type": "string"},
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Byte offset to begin reading from.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum number of bytes to return.",
                    },
                },
                "required": ["path"],
            },
        },
        f"{prefix}_files_write": {
            "name": f"{prefix}_files_write",
            "description": f"Write text content to a file on a {scope_label} Machine.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "machine": {"type": "string"},
                    "create_dirs": {"type": "boolean", "default": True},
                },
                "required": ["path", "content"],
            },
        },
    }


CANONICAL_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "deliver_draft": {
        "name": "deliver_draft",
        "description": "Deliver a staged draft message through VoltAgent EgressGate.",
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
    "discard_draft": {
        "name": "discard_draft",
        "description": "Discard a previously staged draft without delivering it.",
        "inputSchema": {
            "type": "object",
            "properties": {"draft_id": {"type": "string"}},
            "required": ["draft_id"],
        },
    },
    "reply_to": {
        "name": "reply_to",
        "description": "Send a structured message to an authorized recipient through EgressGate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": (
                        "Target actor ('channel:<id>', 'thread:<id>', or 'external_actor:<id>')."
                    ),
                },
                "content": {"type": "string"},
                "attachments": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["to", "content"],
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
    "create_snapshot": {
        "name": "create_snapshot",
        "description": "Capture an immutable portable Snapshot of a mounted Machine.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "machine": {"type": "string"},
                "labels": {"type": "object"},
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
    "upload_artifact": {
        "name": "upload_artifact",
        "description": "Persist a managed artifact in the active Thread's namespace/ResourceGroup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "content": {"type": "string", "description": "UTF-8 text or base64 payload."},
                "encoding": {"type": "string", "enum": ["utf-8", "base64"], "default": "utf-8"},
                "mime": {"type": "string", "default": "application/octet-stream"},
            },
            "required": ["filename", "content"],
        },
    },
    "download_artifact": {
        "name": "download_artifact",
        "description": "Fetch a managed artifact by URI strictly within the active namespace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "artifact_uri": {"type": "string"},
                "encoding": {"type": "string", "enum": ["utf-8", "base64"], "default": "utf-8"},
            },
            "required": ["artifact_uri"],
        },
    },
    "create_machine": {
        "name": "create_machine",
        "description": "Provision a new same-group logical Machine (policy-gated).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend_type": {"type": "string", "default": "local"},
                "snapshot_ref": {"type": "string"},
                "alias": {"type": "string"},
                "access_mode": {"type": "string", "enum": ["concurrent", "exclusive_shell"]},
            },
        },
    },
    "attach_machine": {
        "name": "attach_machine",
        "description": "Attach an existing authorized Machine to the active Thread (policy-gated).",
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
        "description": "Retire and destroy a same-group owned Machine (policy-gated).",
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
    **_workspace_tool_schemas("machine", "mounted"),
    **_workspace_tool_schemas("remote_machine", "remote mounted peer"),
}


# ---------------------------------------------------------------------------
# Single Normalized Policy Resolution & Provider Schema Translation
# ---------------------------------------------------------------------------


def build_effective_tool_policies(
    runtime_config: Mapping[str, Any] | None,
    *,
    harness_type: HarnessType = "pydantic_ai",
    mounted_machine_count: int = 0,
    artifact_store_enabled: bool = False,
) -> dict[str, ToolPolicyDecision]:
    """Build one normalized ``tool_name -> ToolPolicyDecision`` map at turn start.

    Shared by both the built-in ``pydantic_ai`` loop and OAR ``RuntimeMcpApp``:
    - Standard tools default to ``"allow"``.
    - Policy-gated tools default to ``"deny"`` (fail-closed).
    - Artifact tools (``upload_artifact``, ``download_artifact``) default to
      ``"allow"`` when ``artifact_store_enabled=True``, else ``"deny"``.
    - Built-in loop exposes ``machine_*`` when ``mounted_machine_count >= 1``
      (keeping ``remote_machine_*`` denied).
    - OAR exposes ``remote_machine_*`` ONLY when ``mounted_machine_count >= 2``
      (keeping ``machine_*`` denied).
    - Explicit overrides in ``runtime_config["tool_policies"]`` win, accepting
      canonical decisions (``"allow"``, ``"require_approval"``, ``"deny"``) or
      boolean shorthands (``True -> "allow"``, ``False -> "deny"``).
    """
    policies: dict[str, ToolPolicyDecision] = {}

    for name in STANDARD_LOOP_TOOLS:
        policies[name] = "allow"
    for name in POLICY_GATED_RUNTIME_TOOLS:
        policies[name] = "deny"
    for name in ARTIFACT_RUNTIME_TOOLS:
        policies[name] = "allow" if artifact_store_enabled else "deny"

    if harness_type == "pydantic_ai":
        ws_decision: ToolPolicyDecision = "allow" if mounted_machine_count >= 1 else "deny"
        for name in BUILTIN_MACHINE_TOOLS:
            policies[name] = ws_decision
        for name in OAR_REMOTE_MACHINE_TOOLS:
            policies[name] = "deny"
    else:
        for name in BUILTIN_MACHINE_TOOLS:
            policies[name] = "deny"
        remote_decision: ToolPolicyDecision = "allow" if mounted_machine_count >= 2 else "deny"
        for name in OAR_REMOTE_MACHINE_TOOLS:
            policies[name] = remote_decision

    cfg = runtime_config if isinstance(runtime_config, Mapping) else {}
    raw_overrides = cfg.get("tool_policies")
    if isinstance(raw_overrides, Mapping):
        for tool_name, raw_decision in raw_overrides.items():
            if not isinstance(tool_name, str) or not tool_name:
                continue
            if isinstance(raw_decision, str) and raw_decision in _VALID_POLICY_DECISIONS:
                policies[tool_name] = raw_decision  # type: ignore[assignment]
            elif raw_decision is False:
                policies[tool_name] = "deny"
            elif raw_decision is True:
                policies[tool_name] = "allow"

    return policies


def should_yield_turn_on_pending(
    runtime_config: Mapping[str, Any] | None,
    tool_name: str,
) -> bool:
    """Resolve ``yield_turn_on_pending`` policy (global bool or per-tool mapping)."""
    if not isinstance(runtime_config, Mapping):
        return False
    raw = runtime_config.get("yield_turn_on_pending")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, Mapping):
        if tool_name in raw:
            return bool(raw[tool_name])
        return bool(raw.get("*", False))
    return False


def get_active_tool_definitions(
    tool_policies: Mapping[str, ToolPolicyDecision],
    *,
    extra_definitions: Sequence[Mapping[str, Any]] = (),
    only_tools: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return canonical MCP-shaped schemas for all non-denied tools."""
    catalog: dict[str, dict[str, Any]] = dict(CANONICAL_TOOL_DEFINITIONS)
    for extra in extra_definitions:
        name = extra.get("name")
        if isinstance(name, str) and name:
            catalog[name] = dict(extra)

    active: list[dict[str, Any]] = []
    for name in sorted(catalog):
        if only_tools is not None and name not in only_tools:
            continue
        if tool_policies.get(name, "deny") != "deny":
            active.append(catalog[name])
    return active


def build_provider_tools(
    tool_definitions: Sequence[Mapping[str, Any]],
    provider_family: str | None,
) -> list[dict[str, Any]]:
    """Translate canonical MCP tool schemas to OpenAI, Anthropic, or Gemini tool definitions."""
    if not tool_definitions:
        return []
    family = normalize_provider_family(provider_family) or "openai"
    if family == "anthropic":
        return [
            {
                "name": str(t["name"]),
                "description": str(t.get("description") or ""),
                "input_schema": dict(t.get("inputSchema") or {"type": "object", "properties": {}}),
            }
            for t in tool_definitions
        ]
    if family == "google":
        # Use Gemini v1beta `parametersJsonSchema` rather than `parameters`
        # because `parameters` only accepts Gemini's restricted OpenAPI subset
        # and rejects standard JSON Schema keywords (`oneOf`, `exclusiveMinimum`,
        # `additionalProperties`) used by tools such as `machine_exec`.
        return [
            {
                "functionDeclarations": [
                    {
                        "name": str(t["name"]),
                        "description": str(t.get("description") or ""),
                        "parametersJsonSchema": dict(
                            t.get("inputSchema") or {"type": "object", "properties": {}}
                        ),
                    }
                    for t in tool_definitions
                ]
            }
        ]
    # Default: OpenAI / OpenAI-compatible chat completions format.
    return [
        {
            "type": "function",
            "function": {
                "name": str(t["name"]),
                "description": str(t.get("description") or ""),
                "parameters": dict(t.get("inputSchema") or {"type": "object", "properties": {}}),
            },
        }
        for t in tool_definitions
    ]


# ---------------------------------------------------------------------------
# Unified RuntimeToolExecutor Implementation
# ---------------------------------------------------------------------------


def _parse_actor_target(raw_to: str) -> tuple[str, str]:
    cleaned = raw_to.strip()
    if ":" not in cleaned:
        raise ValueError(
            f"Invalid target '{raw_to}'; expected '<kind>:<id>' such as "
            "'channel:<id>' or 'thread:<id>'"
        )
    kind, target_id = cleaned.split(":", 1)
    kind = kind.strip()
    target_id = target_id.strip()
    if kind not in ("channel", "thread", "external_actor") or not target_id:
        raise ValueError(
            f"Unsupported target '{raw_to}'; kind must be channel, thread, or external_actor"
        )
    return kind, target_id


def _is_machine_lost_error(exc: Exception) -> bool:
    if isinstance(exc, MachineLostError):
        return True
    if isinstance(exc, GatewayHTTPError) and (exc.code == "machine_lost" or exc.status_code == 410):
        return True
    return False


ToolImpl = Callable[[TunnelContext, Mapping[str, Any]], Awaitable[Any]]


class VoltAgentRuntimeToolExecutor:
    """Production RuntimeToolExecutor backed by PG, EgressGate, PendingActionGate, and Machine RPC.

    Satisfies N5's ``voltagent.transport.runtime_mcp.RuntimeToolExecutor`` protocol:
    - Policy enforcement precondition: callers (``ThreadLoopRunner`` or
      ``RuntimeMcpApp``) MUST enforce ``ctx.tool_policies`` BEFORE invoking
      ``call_tool``.
    - Handler precedence: ``custom_handlers`` supplied at construction take
      precedence over built-in handlers of the same name.
    - Machine loss handling: workspace, keep-awake, and snapshot operations catch
      ``MachineLostError`` (or Gateway HTTP ``410 machine_lost``), record honest
      telemetry and a ``machine_lost`` ``ThreadEvent``, and return a structured
      ``{"error": "machine_lost", "machine_id", "alias", "message"}`` dict instead
      of recreating the Machine or crashing the loop.
    """

    def __init__(
        self,
        *,
        database: Database,
        egress_gate: EgressGate,
        pending_action_gate: PendingActionGate,
        machine_dispatcher: MachineCommandDispatcher,
        artifact_store: ArtifactStore | None = None,
        telemetry: TelemetrySink | None = None,
        max_keep_awake_seconds: int = 3600,
        custom_handlers: Mapping[str, ToolImpl] | None = None,
        custom_schemas: Sequence[Mapping[str, Any]] = (),
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._database = database
        self._egress_gate = egress_gate
        self._pending_action_gate = pending_action_gate
        self._machine_dispatcher = machine_dispatcher
        self._artifact_store = artifact_store
        self._telemetry = telemetry
        self._max_keep_awake_seconds = max(1, max_keep_awake_seconds)
        self._custom_handlers: dict[str, ToolImpl] = (
            dict(custom_handlers) if custom_handlers is not None else {}
        )
        self._custom_schemas: list[dict[str, Any]] = [dict(s) for s in custom_schemas]
        self._http = ManagedAsyncClient(
            client=http_client,
            timeout=httpx.Timeout(60.0, connect=10.0),
        )
        self._handlers: dict[str, ToolImpl] = {
            "deliver_draft": self._tool_deliver_draft,
            "discard_draft": self._tool_discard_draft,
            "reply_to": self._tool_reply_to,
            "list_channel_members": self._tool_list_channel_members,
            "read_channel_messages": self._tool_read_channel_messages,
            "search_channel_messages": self._tool_search_channel_messages,
            "list_attached_machines": self._tool_list_attached_machines,
            "machine_keep_awake": self._tool_machine_keep_awake,
            "create_snapshot": self._tool_create_snapshot,
            "request_user_approval": self._tool_request_user_approval,
            "upload_artifact": self._tool_upload_artifact,
            "download_artifact": self._tool_download_artifact,
            "create_machine": self._tool_create_machine,
            "attach_machine": self._tool_attach_machine,
            "detach_machine": self._tool_detach_machine,
            "retire_machine": self._tool_retire_machine,
            "update_channel_members": self._tool_update_channel_members,
            "send_to_channel": self._tool_send_to_channel,
            "machine_exec": self._tool_machine_exec,
            "machine_files_list": self._tool_machine_files_list,
            "machine_files_read": self._tool_machine_files_read,
            "machine_files_write": self._tool_machine_files_write,
            "remote_machine_exec": self._tool_machine_exec,
            "remote_machine_files_list": self._tool_machine_files_list,
            "remote_machine_files_read": self._tool_machine_files_read,
            "remote_machine_files_write": self._tool_machine_files_write,
        }

    @property
    def artifact_store_enabled(self) -> bool:
        """Return ``True`` when an ``ArtifactStore`` is configured on this executor."""
        return self._artifact_store is not None

    async def aclose(self) -> None:
        """Close the internal HTTP client if owned by this executor."""
        await self._http.aclose()

    def extra_tool_definitions(self) -> list[dict[str, Any]]:
        """Advertise tools beyond ``RuntimeMcpApp``'s built-in catalog."""
        extra_names = (
            "reply_to",
            "discard_draft",
            *BUILTIN_MACHINE_TOOLS,
            *OAR_REMOTE_MACHINE_TOOLS,
            *(ARTIFACT_RUNTIME_TOOLS if self._artifact_store is not None else ()),
        )
        defs = [CANONICAL_TOOL_DEFINITIONS[name] for name in extra_names]
        defs.extend(self._custom_schemas)
        return defs

    @property
    def custom_schemas(self) -> list[dict[str, Any]]:
        """Return registered custom tool schemas."""
        return list(self._custom_schemas)

    async def call_tool(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        """Execute an authorized runtime tool under ``ctx``.

        Callers MUST verify ``ctx.tool_policies[tool_name] == "allow"`` before
        invoking this method. ``custom_handlers`` override built-in handlers of
        the same name; unknown tools raise ``KeyError``.
        """
        handler = self._custom_handlers.get(tool_name) or self._handlers.get(tool_name)
        if handler is None:
            raise KeyError(f"Unknown runtime tool '{tool_name}'")
        return await handler(ctx, arguments)

    async def request_approval(
        self,
        ctx: TunnelContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Persist a deduplicated ``PendingAction`` + ``action_card`` via ``PendingActionGate``."""
        thread = await self._load_thread(ctx.thread_id)
        yield_turn = should_yield_turn_on_pending(ctx.runtime_config, tool_name)
        summary = (
            str(arguments.get("summary"))
            if isinstance(arguments.get("summary"), str)
            else f"Approval required for '{tool_name}'"
        )
        outcome = await self._pending_action_gate.request_approval(
            thread_id=ctx.thread_id,
            channel_id=thread.channel_id,
            expected_token=ctx.fencing_token,
            tool_name=tool_name,
            validated_args=arguments,
            turn_id=ctx.turn_id,
            summary=summary,
            yield_turn=yield_turn,
        )
        return dict(outcome.payload)

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    async def _load_thread(self, thread_id: str) -> Thread:
        async with self._database.session() as session:
            thread = await repositories.get_thread(session, thread_id)
            if thread is None:
                raise NotFoundError(
                    f"Thread '{thread_id}' not found", details={"thread_id": thread_id}
                )
            return thread

    async def _resolve_mounted_machine(
        self,
        thread_id: str,
        alias: str | None,
    ) -> tuple[ThreadMachine, Machine]:
        async with self._database.session() as session:
            mounts = await repositories.list_thread_machines(session, thread_id)
            if not mounts:
                raise NotFoundError(
                    f"Thread '{thread_id}' has no mounted Machines",
                    details={"thread_id": thread_id},
                )
            selected: ThreadMachine | None = None
            if alias is not None and alias.strip():
                wanted = alias.strip()
                for m in mounts:
                    if m.alias == wanted or m.machine_id == wanted:
                        selected = m
                        break
                if selected is None:
                    raise NotFoundError(
                        f"Mounted Machine '{wanted}' not found on Thread '{thread_id}'",
                        details={
                            "thread_id": thread_id,
                            "alias": wanted,
                            "available_aliases": [m.alias for m in mounts],
                        },
                    )
            else:
                defaults = [m for m in mounts if m.is_default]
                if len(defaults) == 1:
                    selected = defaults[0]
                elif len(mounts) == 1:
                    selected = mounts[0]
                else:
                    raise ConflictError(
                        "Multiple Machines are mounted without a default; specify 'machine' alias",
                        code="ambiguous_machine",
                        details={"available_aliases": [m.alias for m in mounts]},
                    )

            machine = await repositories.get_machine(session, selected.machine_id)
            if machine is None:
                raise NotFoundError(
                    f"Machine '{selected.machine_id}' not found",
                    details={"machine_id": selected.machine_id},
                )
            if machine.status != "active":
                raise ConflictError(
                    f"Machine '{machine.machine_id}' is '{machine.status}'",
                    code="invalid_state",
                    details={"machine_id": machine.machine_id, "status": machine.status},
                )
            return selected, machine

    async def _handle_machine_lost(
        self,
        ctx: TunnelContext,
        mount: ThreadMachine,
        machine: Machine,
        exc: Exception,
    ) -> dict[str, Any]:
        """Record honest ``machine_lost`` telemetry + ``ThreadEvent`` without recreating."""
        try:
            thread = await self._load_thread(ctx.thread_id)
            channel_id: str | None = thread.channel_id
        except Exception:
            channel_id = None
        await report_machine_lost(
            database=self._database,
            egress_gate=self._egress_gate,
            telemetry=self._telemetry,
            thread_id=ctx.thread_id,
            channel_id=channel_id,
            resource_group_id=ctx.resource_group_id,
            namespace=ctx.namespace,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id or new_id("turn"),
            machine=machine,
            alias=mount.alias,
            exc=exc,
        )

        return {
            "error": "machine_lost",
            "machine_id": machine.machine_id,
            "alias": mount.alias,
            "message": str(exc),
        }

    # ------------------------------------------------------------------
    # Standard Tools
    # ------------------------------------------------------------------

    async def _tool_deliver_draft(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        draft_id = str(arguments.get("draft_id") or "").strip()
        raw_to = str(arguments.get("to") or "").strip()
        if not draft_id or not raw_to:
            raise ValueError("deliver_draft requires non-empty 'draft_id' and 'to'")
        to_kind, to_id = _parse_actor_target(raw_to)
        thread = await self._load_thread(ctx.thread_id)
        turn_id = ctx.turn_id or new_id("turn")
        async with self._database.session() as session:
            res = await self._egress_gate.deliver_draft(
                session,
                channel_id=thread.channel_id,
                thread_id=ctx.thread_id,
                turn_id=turn_id,
                draft_id=draft_id,
                to_kind=to_kind,
                to_id=to_id,
                expected_token=ctx.fencing_token,
                auto_commit=True,
            )
        return {
            "delivered": True,
            "draft_id": draft_id,
            "message_id": res.message.message_id,
            "channel_id": res.message.channel_id,
            "seq": res.message.seq,
            "to": f"{to_kind}:{to_id}",
        }

    async def _tool_discard_draft(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        draft_id = str(arguments.get("draft_id") or "").strip()
        if not draft_id:
            raise ValueError("discard_draft requires non-empty 'draft_id'")
        discarded = self._egress_gate.discard_draft(ctx.turn_id or "", draft_id)
        return {"discarded": discarded, "draft_id": draft_id}

    async def _tool_reply_to(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        raw_to = str(arguments.get("to") or "").strip()
        content = arguments.get("content")
        if not raw_to or not isinstance(content, str):
            raise ValueError("reply_to requires 'to' and string 'content'")
        to_kind, to_id = _parse_actor_target(raw_to)
        raw_attachments = arguments.get("attachments")
        attachments: list[Mapping[str, Any]] | None = (
            [dict(a) for a in raw_attachments if isinstance(a, Mapping)]
            if isinstance(raw_attachments, list)
            else None
        )
        thread = await self._load_thread(ctx.thread_id)
        turn_id = ctx.turn_id or new_id("turn")
        async with self._database.session() as session:
            res = await self._egress_gate.reply_to(
                session,
                source_channel_id=thread.channel_id,
                thread_id=ctx.thread_id,
                turn_id=turn_id,
                to_kind=to_kind,
                to_id=to_id,
                content=content,
                attachments=attachments,
                expected_token=ctx.fencing_token,
                auto_commit=True,
            )
        return {
            "delivered": True,
            "message_id": res.message.message_id,
            "channel_id": res.message.channel_id,
            "seq": res.message.seq,
            "to": f"{to_kind}:{to_id}",
            "mirrored": res.mirror_message is not None,
        }

    async def _tool_list_channel_members(
        self, ctx: TunnelContext, _arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        thread = await self._load_thread(ctx.thread_id)
        async with self._database.session() as session:
            members = await repositories.list_channel_members(session, thread.channel_id)
        return {
            "channel_id": thread.channel_id,
            "members": [
                {
                    "actor_kind": m.actor_kind,
                    "actor_id": m.actor_id,
                    "role": m.role,
                }
                for m in members
            ],
        }

    async def _tool_read_channel_messages(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        after_seq = max(0, int(arguments.get("after_seq", 0)))
        limit = max(1, min(200, int(arguments.get("limit", 50))))
        thread = await self._load_thread(ctx.thread_id)
        async with self._database.session() as session:
            role = await get_thread_channel_role(
                session, channel_id=thread.channel_id, thread_id=ctx.thread_id
            )
            raw_msgs = await repositories.list_channel_messages(
                session, thread.channel_id, after_seq=after_seq, limit=limit * 2
            )
        visible = [
            m
            for m in raw_msgs
            if is_message_visible_to_thread(m, thread_id=ctx.thread_id, thread_role=role)
        ][:limit]
        return {
            "channel_id": thread.channel_id,
            "messages": [serialize_channel_message(m) for m in visible],
            "count": len(visible),
        }

    async def _tool_search_channel_messages(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("search_channel_messages requires a non-empty 'query'")
        limit = max(1, min(100, int(arguments.get("limit", 20))))
        thread = await self._load_thread(ctx.thread_id)
        async with self._database.session() as session:
            role = await get_thread_channel_role(
                session, channel_id=thread.channel_id, thread_id=ctx.thread_id
            )
            matches = await repositories.search_channel_messages(
                session,
                query=query,
                message_kinds=("chat", "action_card", "system", "actor_signal"),
                channel_ids=[thread.channel_id],
                limit=limit * 2,
            )
        visible = [
            m
            for m in matches
            if is_message_visible_to_thread(m, thread_id=ctx.thread_id, thread_role=role)
        ][:limit]
        return {
            "channel_id": thread.channel_id,
            "messages": [serialize_channel_message(m) for m in visible],
            "count": len(visible),
        }

    async def _tool_list_attached_machines(
        self, ctx: TunnelContext, _arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        async with self._database.session() as session:
            mounts = await repositories.list_thread_machines(session, ctx.thread_id)
            machines_by_id: dict[str, Machine] = {}
            if mounts:
                rows = (
                    (
                        await session.execute(
                            select(Machine).where(
                                col(Machine.machine_id).in_([m.machine_id for m in mounts])
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                machines_by_id = {m.machine_id: m for m in rows}
        items: list[dict[str, Any]] = []
        for mount in mounts:
            m = machines_by_id.get(mount.machine_id)
            items.append(
                {
                    "machine_id": mount.machine_id,
                    "alias": mount.alias,
                    "is_default": mount.is_default,
                    "is_execution_host": mount.is_execution_host,
                    "permissions": mount.permissions,
                    "backend_type": m.backend_type if m is not None else None,
                    "status": m.status if m is not None else None,
                    "base_snapshot_id": m.base_snapshot_id if m is not None else None,
                    "awake_until": (
                        m.awake_until.isoformat() if m is not None and m.awake_until else None
                    ),
                }
            )
        return {"thread_id": ctx.thread_id, "machines": items}

    async def _run_mounted_machine_op(
        self,
        ctx: TunnelContext,
        alias: str | None,
        op: Callable[[ThreadMachine, Machine], Awaitable[Mapping[str, Any]]],
        *,
        require_rw: bool = False,
        touch_last_used: bool = True,
    ) -> dict[str, Any]:
        """Resolve mount, enforce ``rw`` when required, execute ``op``, and handle loss."""
        mount, machine = await self._resolve_mounted_machine(ctx.thread_id, alias)
        if require_rw and mount.permissions != "rw":
            return {
                "error": "permission_denied",
                "reason": "read_only_mount",
                "machine_id": machine.machine_id,
                "alias": mount.alias,
            }
        try:
            res = await op(mount, machine)
        except Exception as exc:
            if _is_machine_lost_error(exc):
                return await self._handle_machine_lost(ctx, mount, machine, exc)
            raise
        if touch_last_used:
            await touch_machine_last_used(self._database, machine.machine_id)
        out = dict(res)
        out.setdefault("machine_id", machine.machine_id)
        out["alias"] = mount.alias
        return out

    async def _tool_machine_keep_awake(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        raw_duration = arguments.get("duration_seconds")
        if raw_duration is None:
            raise ValueError("machine_keep_awake requires 'duration_seconds'")
        clamped = min(max(0, int(raw_duration)), self._max_keep_awake_seconds)
        alias = str(arguments["machine"]) if arguments.get("machine") else None

        async def _op(mount: ThreadMachine, machine: Machine) -> dict[str, Any]:
            res = await self._machine_dispatcher.keep_awake(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                duration_seconds=clamped,
            )
            supported = bool(res.get("supported", True))
            now = datetime.now(UTC)
            awake_until_dt: datetime | None = None
            if supported:
                if clamped > 0:
                    raw_until = res.get("awake_until")
                    if isinstance(raw_until, str) and raw_until:
                        awake_until_dt = datetime.fromisoformat(raw_until)
                    else:
                        awake_until_dt = now + timedelta(seconds=clamped)
                async with self._database.session() as session:
                    updated = await repositories.update_machine_keep_awake(
                        session,
                        machine.machine_id,
                        awake_until=awake_until_dt,
                        now=now,
                    )
                    await session.commit()
                return {
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                    "supported": True,
                    "duration_seconds": clamped,
                    "awake_until": (
                        updated.awake_until.isoformat()
                        if updated.awake_until is not None
                        else None
                    ),
                }
            await touch_machine_last_used(self._database, machine.machine_id)
            return {
                "machine_id": machine.machine_id,
                "alias": mount.alias,
                "supported": False,
                "duration_seconds": 0,
                "awake_until": machine.awake_until.isoformat() if machine.awake_until else None,
            }

        return await self._run_mounted_machine_op(ctx, alias, _op, touch_last_used=False)

    async def _tool_create_snapshot(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        raw_labels = arguments.get("labels")
        labels = dict(raw_labels) if isinstance(raw_labels, Mapping) else None
        return await self._run_mounted_machine_op(
            ctx,
            alias,
            lambda _mount, machine: self._machine_dispatcher.create_snapshot(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                metadata=labels,
            ),
        )

    async def _tool_request_user_approval(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        summary = str(arguments.get("summary") or "").strip()
        if not summary:
            raise ValueError("request_user_approval requires a non-empty 'summary'")
        payload = arguments.get("payload")
        validated_args: dict[str, Any] = {
            "summary": summary,
            "payload": dict(payload) if isinstance(payload, Mapping) else {},
        }
        return await self.request_approval(ctx, "request_user_approval", validated_args)

    async def _tool_upload_artifact(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self._artifact_store is None:
            raise RuntimeError("ArtifactStore is not configured")
        filename = str(arguments.get("filename") or "").strip()
        raw_content = arguments.get("content")
        if not filename or not isinstance(raw_content, str):
            raise ValueError("upload_artifact requires 'filename' and string 'content'")
        encoding = str(arguments.get("encoding") or "utf-8").lower()
        mime = str(arguments.get("mime") or "application/octet-stream")
        data = (
            base64.b64decode(raw_content.encode("ascii"), validate=True)
            if encoding == "base64"
            else raw_content.encode("utf-8")
        )
        digest = hashlib.sha256(data).hexdigest()

        if isinstance(self._artifact_store, LocalFsArtifactStore):
            artifact_uri = new_artifact_uri()
            artifact_id = artifact_uri.removeprefix("artifact://")
            await anyio.to_thread.run_sync(
                functools.partial(
                    self._artifact_store.write_blob,
                    namespace=ctx.namespace,
                    resource_group_id=ctx.resource_group_id,
                    artifact_id=artifact_id,
                    data=data,
                    filename=filename,
                    mime=mime,
                )
            )
        else:
            desc = await self._artifact_store.issue_upload_url(
                namespace=ctx.namespace,
                resource_group_id=ctx.resource_group_id,
                filename=filename,
                mime=mime,
            )
            artifact_uri = desc["artifact_uri"]
            resp = await self._http.get().request(
                desc.get("method", "PUT").upper(),
                desc["upload_url"],
                content=data,
                headers={"Content-Type": mime},
            )
            resp.raise_for_status()
        return {
            "artifact_uri": artifact_uri,
            "filename": filename,
            "mime": mime,
            "size": len(data),
            "sha256": digest,
        }

    async def _tool_download_artifact(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self._artifact_store is None:
            raise RuntimeError("ArtifactStore is not configured")
        artifact_uri = str(arguments.get("artifact_uri") or "").strip()
        if not artifact_uri:
            raise ValueError("download_artifact requires 'artifact_uri'")
        encoding = str(arguments.get("encoding") or "utf-8").lower()
        if isinstance(self._artifact_store, LocalFsArtifactStore):
            data, meta = await anyio.to_thread.run_sync(
                functools.partial(
                    self._artifact_store.read_blob,
                    namespace=ctx.namespace,
                    artifact_uri=artifact_uri,
                )
            )
        else:
            url = await self._artifact_store.issue_download_url(
                namespace=ctx.namespace,
                artifact_uri=artifact_uri,
            )
            resp = await self._http.get().get(url)
            resp.raise_for_status()
            data = resp.content
            meta = {"mime": resp.headers.get("content-type", "application/octet-stream")}
        content_out = (
            base64.b64encode(data).decode("ascii")
            if encoding == "base64"
            else data.decode("utf-8", errors="replace")
        )
        return {
            "artifact_uri": artifact_uri,
            "encoding": encoding,
            "content": content_out,
            "size": len(data),
            "mime": meta.get("mime", "application/octet-stream"),
        }

    # ------------------------------------------------------------------
    # Policy-Gated Tools
    # ------------------------------------------------------------------

    async def _tool_create_machine(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        backend_type = str(arguments.get("backend_type") or "local").strip()
        snapshot_ref = str(arguments["snapshot_ref"]) if arguments.get("snapshot_ref") else None
        alias = str(arguments["alias"]).strip() if arguments.get("alias") else None
        access_mode = str(arguments.get("access_mode") or "concurrent")
        if access_mode not in VALID_MACHINE_ACCESS_MODES:
            raise ValueError(f"Invalid access_mode '{access_mode}'")

        # Pre-generate machine_id so backend, keep-awake leases, DB row, and compensating
        # retire all reference the identical Machine identifier.
        allocated_machine_id = new_id("m")
        dispatched = await self._machine_dispatcher.create_machine(
            resource_group_id=ctx.resource_group_id,
            namespace=ctx.namespace,
            backend_type=backend_type,
            snapshot_ref=snapshot_ref,
            access_mode=access_mode,
            options={"machine_id": allocated_machine_id},
        )
        machine_ref = str(dispatched.get("machine_ref") or "")
        if not machine_ref:
            raise RuntimeError("create_machine dispatcher did not return machine_ref")
        resolved_machine_id = str(dispatched.get("machine_id") or allocated_machine_id)

        try:
            async with self._database.session() as session:
                machine = await repositories.create_machine(
                    session,
                    resource_group_id=ctx.resource_group_id,
                    backend_type=backend_type,
                    machine_ref=machine_ref,
                    machine_id=resolved_machine_id,
                    base_snapshot_id=dispatched.get("base_snapshot_id") or snapshot_ref,
                    access_mode=access_mode,  # type: ignore[arg-type]
                    # Enforce same-RG non-shareable machines from agent tools (Design 05 §4.1).
                    allow_cross_group_mount=False,
                )
                mounted = False
                if alias:
                    await repositories.mount_machine(
                        session,
                        thread_id=ctx.thread_id,
                        machine_id=machine.machine_id,
                        alias=alias,
                        permissions="rw",
                    )
                    mounted = True
                await session.commit()
        except BaseException:
            try:
                await self._machine_dispatcher.retire_machine(
                    machine_id=resolved_machine_id,
                    machine_ref=machine_ref,
                    backend_type=backend_type,
                )
            except Exception:
                logger.warning("Compensating destroy after create_machine DB failure failed")
            raise

        return {
            "machine_id": machine.machine_id,
            "resource_group_id": machine.resource_group_id,
            "backend_type": machine.backend_type,
            "base_snapshot_id": machine.base_snapshot_id,
            "mounted": mounted,
            "alias": alias if mounted else None,
        }

    async def _tool_attach_machine(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        machine_id = str(arguments.get("machine_id") or "").strip()
        alias = str(arguments.get("alias") or "").strip()
        permissions = str(arguments.get("permissions") or "rw")
        if not machine_id or not alias:
            raise ValueError("attach_machine requires 'machine_id' and 'alias'")
        if permissions not in VALID_MOUNT_PERMISSIONS:
            raise ValueError(f"Invalid mount permissions '{permissions}'")
        async with self._database.session() as session:
            mount = await repositories.mount_machine(
                session,
                thread_id=ctx.thread_id,
                machine_id=machine_id,
                alias=alias,
                permissions=permissions,  # type: ignore[arg-type]
            )
            await session.commit()
        return {
            "attached": True,
            "thread_id": mount.thread_id,
            "machine_id": mount.machine_id,
            "alias": mount.alias,
            "permissions": mount.permissions,
        }

    async def _tool_detach_machine(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        machine_id = str(arguments.get("machine_id") or "").strip()
        if not machine_id:
            raise ValueError("detach_machine requires 'machine_id'")
        async with self._database.session() as session:
            removed = await repositories.unmount_machine(
                session, thread_id=ctx.thread_id, machine_id=machine_id
            )
            await session.commit()
        return {"detached": removed, "thread_id": ctx.thread_id, "machine_id": machine_id}

    async def _tool_retire_machine(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        machine_id = str(arguments.get("machine_id") or "").strip()
        if not machine_id:
            raise ValueError("retire_machine requires 'machine_id'")
        async with self._database.session() as session:
            machine = await repositories.get_machine(session, machine_id)
            if machine is None:
                raise NotFoundError(
                    f"Machine '{machine_id}' not found", details={"machine_id": machine_id}
                )
            if machine.resource_group_id != ctx.resource_group_id:
                raise ForbiddenError(
                    f"Thread '{ctx.thread_id}' cannot retire Machine '{machine_id}' owned by "
                    f"another ResourceGroup '{machine.resource_group_id}'",
                    code="cross_group_retire_forbidden",
                    details={
                        "machine_id": machine_id,
                        "owner_rg": machine.resource_group_id,
                        "caller_rg": ctx.resource_group_id,
                    },
                )
            res = await repositories.retire_machine(session, machine_id)
            machine_ref = res.machine.machine_ref
            backend_type = res.machine.backend_type
            status = res.machine.status
            await session.commit()

        # Best-effort physical destroy; Worker GC handles retries if unavailable.
        try:
            await self._machine_dispatcher.retire_machine(
                machine_id=machine_id,
                machine_ref=machine_ref,
                backend_type=backend_type,
            )
        except Exception:
            logger.info("Best-effort retire_machine for '%s' deferred to Worker GC", machine_id)

        return {"machine_id": machine_id, "status": status, "retired": True}

    async def _tool_update_channel_members(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        action = str(arguments.get("action") or "").strip()
        actor_kind = str(arguments.get("actor_kind") or "").strip()
        actor_id = str(arguments.get("actor_id") or "").strip()
        role = arguments.get("role")
        if action not in ("add", "update", "remove") or not actor_kind or not actor_id:
            raise ValueError(
                "update_channel_members requires action ('add'|'update'|'remove'), "
                "actor_kind, and actor_id"
            )
        thread = await self._load_thread(ctx.thread_id)
        async with self._database.session() as session:
            if action == "remove":
                removed = await repositories.remove_channel_member(
                    session,
                    channel_id=thread.channel_id,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                )
                await session.commit()
                return {
                    "channel_id": thread.channel_id,
                    "action": "remove",
                    "removed": removed,
                    "actor_kind": actor_kind,
                    "actor_id": actor_id,
                }
            if not isinstance(role, str) or role not in VALID_CHANNEL_MEMBER_ROLES:
                raise ValueError(f"update_channel_members '{action}' requires a valid 'role'")
            member = await repositories.upsert_channel_member(
                session,
                channel_id=thread.channel_id,
                actor_kind=actor_kind,
                actor_id=actor_id,
                role=role,  # type: ignore[arg-type]
            )
            await session.commit()
            return {
                "channel_id": thread.channel_id,
                "action": action,
                "actor_kind": member.actor_kind,
                "actor_id": member.actor_id,
                "role": member.role,
            }

    async def _tool_send_to_channel(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        channel_id = str(arguments.get("channel_id") or "").strip()
        content = arguments.get("content")
        if not channel_id or not isinstance(content, str):
            raise ValueError("send_to_channel requires 'channel_id' and string 'content'")
        delegated: dict[str, Any] = {"to": f"channel:{channel_id}", "content": content}
        if "attachments" in arguments:
            delegated["attachments"] = arguments["attachments"]
        return await self._tool_reply_to(ctx, delegated)

    # ------------------------------------------------------------------
    # Shared Workspace Tools (machine_* and remote_machine_*)
    # ------------------------------------------------------------------

    async def _tool_machine_exec(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        cmd = arguments.get("cmd")
        if not isinstance(cmd, (str, list)) or (isinstance(cmd, list) and not cmd):
            raise ValueError("machine_exec requires non-empty string or argv list 'cmd'")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        cwd = str(arguments["cwd"]) if arguments.get("cwd") else None
        raw_env = arguments.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else None
        )
        raw_timeout = arguments.get("timeout_seconds")
        timeout = float(raw_timeout) if raw_timeout is not None else None
        return await self._run_mounted_machine_op(
            ctx,
            alias,
            lambda _mount, machine: self._machine_dispatcher.exec_machine(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                cmd=cmd,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout,
            ),
            require_rw=True,
        )

    async def _tool_machine_files_list(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(arguments.get("path") or ".")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        return await self._run_mounted_machine_op(
            ctx,
            alias,
            lambda _mount, machine: self._machine_dispatcher.list_files(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                path=path,
            ),
        )

    async def _tool_machine_files_read(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise ValueError("machine_files_read requires non-empty 'path'")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        offset = int(arguments["offset"]) if arguments.get("offset") is not None else None
        limit = int(arguments["limit"]) if arguments.get("limit") is not None else None
        return await self._run_mounted_machine_op(
            ctx,
            alias,
            lambda _mount, machine: self._machine_dispatcher.read_file(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                path=path,
                offset=offset,
                limit=limit,
            ),
        )

    async def _tool_machine_files_write(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        content = arguments.get("content")
        if not path or not isinstance(content, str):
            raise ValueError("machine_files_write requires non-empty 'path' and string 'content'")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        create_dirs = bool(arguments.get("create_dirs", True))
        return await self._run_mounted_machine_op(
            ctx,
            alias,
            lambda _mount, machine: self._machine_dispatcher.write_file(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                path=path,
                content=content,
                create_dirs=create_dirs,
            ),
            require_rw=True,
        )


__all__ = [
    "ARTIFACT_RUNTIME_TOOLS",
    "BUILTIN_MACHINE_TOOLS",
    "CANONICAL_TOOL_DEFINITIONS",
    "OAR_REMOTE_MACHINE_TOOLS",
    "STANDARD_LOOP_TOOLS",
    "VoltAgentRuntimeToolExecutor",
    "build_effective_tool_policies",
    "build_provider_tools",
    "get_active_tool_definitions",
    "should_yield_turn_on_pending",
]
