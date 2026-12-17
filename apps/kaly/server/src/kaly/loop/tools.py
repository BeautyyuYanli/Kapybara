"""Unified Kaly runtime tool catalog, policy resolver, and ``RuntimeToolExecutor``.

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
- Frozen Prompt Cache tool catalog (Overlay §6.2 / Design 04 §3.1):
  ``build_effective_tool_policies`` resolves one session-stable
  ``dict[str, ToolPolicyDecision]`` from ``harness_type`` and ``runtime_config``
  (``enabled_capability_families`` & ``tool_policies``) — never mutating tool
  definitions when mounts are added/removed or permissions flip.
  - Built-in loop advertises canonical ``machine_{exec,files_list,files_read,files_write}``
    and ``machine_keep_awake``.
  - OAR ``/mcp/runtime`` advertises ``remote_machine_{exec,files_list,files_read,files_write}``.
  - Layer-3 ``machine_process_*`` / ``machine_terminal_*`` tools and
    ``machine_fork`` / ``machine_snapshot`` derive declaratively from
    ``CAPABILITY_TOOL_FAMILIES``.
- Enforces fail-closed runtime validation (capabilities ∩ mount.permissions ∩
  same-RG ownership ∩ tool_policies), visibility isolation on Channel reads/search,
  and honest ``MachineLostError`` reporting without silently recreating empty Machines.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlmodel import col, select

from kaly.egress.gate import EgressGate
from kaly.egress.router import serialize_channel_message
from kaly.gateway.deps import publish_keep_awake_cancel
from kaly.gateway.errors import GatewayHTTPError
from kaly.gateway.machine_dispatch import MachineCommandDispatcher
from kaly.machine.backend import (
    VALID_OWNERSHIP_MODES,
    VALID_REQUESTED_FORK_FIDELITIES,
    MachineCapabilities,
    MachineLostError,
)
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.spi.plumbing import ManagedAsyncClient, read_artifact_blob, write_artifact_blob
from kaly.spi.protocols import ArtifactStore, TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, ForbiddenError, NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import (
    VALID_CHANNEL_MEMBER_ROLES,
    VALID_MACHINE_ACCESS_MODES,
    VALID_MOUNT_PERMISSIONS,
    HarnessType,
    Machine,
    Thread,
    ThreadMachine,
)
from kaly.storage.redis import RedisClient
from kaly.transport.context import ToolPolicyDecision, TunnelContext
from kaly.transport.runtime_mcp import (
    BUILTIN_RUNTIME_TOOL_DEFINITIONS,
    POLICY_GATED_RUNTIME_TOOLS,
    STANDARD_RUNTIME_TOOLS,
    resolve_effective_tool_policy,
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

PROCESS_RUNTIME_TOOLS: tuple[str, ...] = (
    "machine_process_spawn",
    "machine_process_inspect",
    "machine_process_wait",
    "machine_process_list",
    "machine_process_input",
    "machine_process_signal",
    "machine_process_kill",
    "machine_process_output_read",
    "machine_terminal_screen",
    "machine_terminal_tail",
)

# Declarative OpenSOL capability-facet -> canonical tool family registry (Overlay §6.2).
CAPABILITY_TOOL_FAMILIES: dict[str, tuple[str, ...]] = {
    "exec": ("machine_exec",),
    "files": ("machine_files_list", "machine_files_read", "machine_files_write"),
    "liveness": ("machine_keep_awake",),
    "derivation": ("machine_fork", "machine_snapshot"),
    "processes": PROCESS_RUNTIME_TOOLS,
    "remote_machines": OAR_REMOTE_MACHINE_TOOLS,
}


def _process_tool_schemas() -> dict[str, dict[str, Any]]:
    """Declarative Layer-3 OpenSOL ProcessManager & Terminal tool schemas."""
    return {
        "machine_process_spawn": {
            "name": "machine_process_spawn",
            "description": "Spawn a managed background process via OpenSOL Layer-3 ProcessManager.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cmd": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ]
                    },
                    "machine": {"type": "string"},
                    "cwd": {"type": "string"},
                    "env": {"type": "object", "additionalProperties": {"type": "string"}},
                    "pty": {"type": "boolean", "default": False},
                    "cols": {"type": "integer", "minimum": 1, "default": 80},
                    "rows": {"type": "integer", "minimum": 1, "default": 24},
                    "stdin": {"type": "boolean", "default": False},
                },
                "required": ["cmd"],
            },
        },
        "machine_process_inspect": {
            "name": "machine_process_inspect",
            "description": "Inspect the current state of a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
        "machine_process_wait": {
            "name": "machine_process_wait",
            "description": "Wait for a Layer-3 managed process to exit.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                    "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
                },
                "required": ["process_id"],
            },
        },
        "machine_process_list": {
            "name": "machine_process_list",
            "description": "List Layer-3 managed processes on a mounted Machine.",
            "inputSchema": {
                "type": "object",
                "properties": {"machine": {"type": "string"}},
            },
        },
        "machine_process_input": {
            "name": "machine_process_input",
            "description": "Write stdin bytes to a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "data": {"type": "string"},
                    "close": {"type": "boolean", "default": False},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id", "data"],
            },
        },
        "machine_process_signal": {
            "name": "machine_process_signal",
            "description": "Send a POSIX signal number to a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "signal": {"type": "integer", "default": 15},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
        "machine_process_kill": {
            "name": "machine_process_kill",
            "description": "Forcefully terminate a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
        "machine_process_output_read": {
            "name": "machine_process_output_read",
            "description": "Read captured output from a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "cursor": {"type": "string"},
                    "direction": {
                        "type": "string",
                        "enum": ["forward", "backward"],
                        "default": "forward",
                    },
                    "max_bytes": {"type": "integer", "minimum": 1, "default": 65536},
                    "channel": {
                        "type": "string",
                        "enum": ["stdout", "stderr", "terminal", "combined"],
                    },
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
        "machine_terminal_screen": {
            "name": "machine_terminal_screen",
            "description": "Read the current terminal screen of a Layer-3 PTY process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
        "machine_terminal_tail": {
            "name": "machine_terminal_tail",
            "description": "Read trailing terminal lines from a Layer-3 PTY process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "lines": {"type": "integer", "minimum": 1, "default": 50},
                    "pty": {
                        "type": "boolean",
                        "description": (
                            "Optional PTY mode override; defaults to the spawned process mode."
                        ),
                    },
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
    }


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
    **BUILTIN_RUNTIME_TOOL_DEFINITIONS,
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
    **_workspace_tool_schemas("machine", "mounted"),
    **_workspace_tool_schemas("remote_machine", "remote mounted peer"),
    **_process_tool_schemas(),
}


# ---------------------------------------------------------------------------
# Single Normalized Policy Resolution & Provider Schema Translation
# ---------------------------------------------------------------------------


def build_effective_tool_policies(
    runtime_config: Mapping[str, Any] | None,
    *,
    harness_type: HarnessType = "pydantic_ai",
    artifact_store_enabled: bool = False,
) -> dict[str, ToolPolicyDecision]:
    """Build one normalized, session-stable ``tool_name -> ToolPolicyDecision`` map.

    Prompt Cache stability invariant (Overlay §6.2 / Design 04 §3.1):
    - Tool availability is derived strictly from ``harness_type`` and session
      ``runtime_config`` (``enabled_capability_families`` & ``tool_policies``) —
      NEVER mutated dynamically when mounts are added/removed, permissions flip
      ``rw``/``ro``, or Machines retire/detach/lose.
    - Standard tools default to ``"allow"``.
    - Policy-gated tools (including ``machine_fork``, ``machine_snapshot``,
      ``create_machine``, ``retire_machine``) default to ``"deny"`` (fail-closed).
    - Built-in loop always advertises canonical ``machine_{exec,files_*}`` +
      ``machine_keep_awake`` (unless explicitly denied by ``tool_policies``).
    - OAR advertises ``remote_machine_*`` (keeping ``machine_{exec,files_*}`` denied
      since OAR uses its native local tools on the execution host).
    - Layer-3 ``machine_process_*`` / ``machine_terminal_*`` tools default to ``"deny"``
      and enable declaratively when ``"processes"`` is in
      ``runtime_config["enabled_capability_families"]`` or explicitly allowed in
      ``runtime_config["tool_policies"]``.
    """
    cfg = runtime_config if isinstance(runtime_config, Mapping) else {}
    raw_families = cfg.get("enabled_capability_families")
    enabled_families: frozenset[str] = (
        frozenset(f.strip() for f in raw_families if isinstance(f, str) and f.strip())
        if isinstance(raw_families, Sequence) and not isinstance(raw_families, (str, bytes))
        else frozenset()
    )

    policies: dict[str, ToolPolicyDecision] = {}

    for name in STANDARD_LOOP_TOOLS:
        policies[name] = "allow"
    for name in POLICY_GATED_RUNTIME_TOOLS:
        policies[name] = "deny"
    for name in ARTIFACT_RUNTIME_TOOLS:
        policies[name] = "allow" if artifact_store_enabled else "deny"
    for name in CAPABILITY_TOOL_FAMILIES["processes"]:
        policies[name] = "deny"

    if harness_type == "pydantic_ai":
        for name in (
            *CAPABILITY_TOOL_FAMILIES["exec"],
            *CAPABILITY_TOOL_FAMILIES["files"],
            *CAPABILITY_TOOL_FAMILIES["liveness"],
        ):
            policies[name] = "allow"
        for name in CAPABILITY_TOOL_FAMILIES["remote_machines"]:
            policies[name] = "deny"
    else:
        for name in (
            *CAPABILITY_TOOL_FAMILIES["exec"],
            *CAPABILITY_TOOL_FAMILIES["files"],
        ):
            policies[name] = "deny"
        for name in CAPABILITY_TOOL_FAMILIES["remote_machines"]:
            policies[name] = "allow"

    for family_name in enabled_families:
        family_tools = CAPABILITY_TOOL_FAMILIES.get(family_name)
        if family_tools is not None:
            for name in family_tools:
                policies[name] = "allow"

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


class KalyRuntimeToolExecutor:
    """Production RuntimeToolExecutor backed by PG, EgressGate, PendingActionGate, and Machine RPC.

    Satisfies N5's ``kaly.transport.runtime_mcp.RuntimeToolExecutor`` protocol:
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
        redis: RedisClient | None = None,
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
        self._redis = redis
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
            "machine_fork": self._tool_machine_fork,
            "machine_snapshot": self._tool_machine_snapshot,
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
            "machine_process_spawn": functools.partial(
                self._tool_machine_process_op, action="spawn", require_rw=True
            ),
            "machine_process_inspect": functools.partial(
                self._tool_machine_process_op, action="inspect", require_rw=False
            ),
            "machine_process_wait": functools.partial(
                self._tool_machine_process_op, action="wait", require_rw=False
            ),
            "machine_process_list": functools.partial(
                self._tool_machine_process_op, action="list", require_rw=False
            ),
            "machine_process_input": functools.partial(
                self._tool_machine_process_op, action="input", require_rw=True
            ),
            "machine_process_signal": functools.partial(
                self._tool_machine_process_op, action="signal", require_rw=True
            ),
            "machine_process_kill": functools.partial(
                self._tool_machine_process_op, action="kill", require_rw=True
            ),
            "machine_process_output_read": functools.partial(
                self._tool_machine_process_op, action="output_read", require_rw=False
            ),
            "machine_terminal_screen": functools.partial(
                self._tool_machine_process_op, action="terminal_screen", require_rw=False
            ),
            "machine_terminal_tail": functools.partial(
                self._tool_machine_process_op, action="terminal_tail", require_rw=False
            ),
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
            *PROCESS_RUNTIME_TOOLS,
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
        mount: ThreadMachine | None,
        machine: Machine,
        exc: Exception,
    ) -> dict[str, Any]:
        """Record honest ``machine_lost`` telemetry + ``ThreadEvent`` without recreating."""
        try:
            thread = await self._load_thread(ctx.thread_id)
            channel_id: str | None = thread.channel_id
        except Exception:
            channel_id = None
        alias = mount.alias if mount is not None else None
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
            alias=alias,
            exc=exc,
        )

        return {
            "error": "machine_lost",
            "machine_id": machine.machine_id,
            "alias": alias,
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
            caps_dict = extract_static_machine_capabilities(m) if m is not None else None
            items.append(
                {
                    "machine_id": mount.machine_id,
                    "alias": mount.alias,
                    "is_default": mount.is_default,
                    "is_execution_host": mount.is_execution_host,
                    "permissions": mount.permissions,
                    "backend_type": m.backend_type if m is not None else None,
                    "ownership_mode": m.ownership_mode if m is not None else None,
                    "status": m.status if m is not None else None,
                    "parent_machine_id": m.parent_machine_id if m is not None else None,
                    "base_snapshot_id": m.base_snapshot_id if m is not None else None,
                    "awake_until": (
                        m.awake_until.isoformat() if m is not None and m.awake_until else None
                    ),
                    "capabilities": caps_dict,
                }
            )
        return {"thread_id": ctx.thread_id, "machines": items}

    @staticmethod
    def _machine_capabilities(machine: Machine) -> MachineCapabilities:
        return MachineCapabilities.from_dict(extract_static_machine_capabilities(machine))

    @staticmethod
    def _capability_unsupported_error(
        mount: ThreadMachine, machine: Machine, detail: str
    ) -> dict[str, Any]:
        return {
            "error": "capability_unsupported",
            "machine_id": machine.machine_id,
            "alias": mount.alias,
            "message": f"capability_unsupported: {detail}",
        }

    async def _run_mounted_machine_op(
        self,
        ctx: TunnelContext,
        alias: str | None,
        op: Callable[[ThreadMachine, Machine, MachineCapabilities], Awaitable[Mapping[str, Any]]],
        *,
        require_rw: bool = False,
        touch_last_used: bool = True,
    ) -> dict[str, Any]:
        """Resolve mount, enforce ``rw`` & capabilities fail-closed, execute ``op``, handle loss."""
        mount, machine = await self._resolve_mounted_machine(ctx.thread_id, alias)
        if require_rw and mount.permissions != "rw":
            return {
                "error": "permission_denied",
                "reason": "read_only_mount",
                "machine_id": machine.machine_id,
                "alias": mount.alias,
            }
        caps = self._machine_capabilities(machine)
        try:
            res = await op(mount, machine, caps)
        except GatewayHTTPError as exc:
            if _is_machine_lost_error(exc):
                return await self._handle_machine_lost(ctx, mount, machine, exc)
            if exc.status_code == 400 and exc.code == "unsupported":
                return self._capability_unsupported_error(mount, machine, exc.message)
            if exc.status_code == 409 and exc.code == "machine_busy":
                return {
                    "error": "machine_busy",
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                    "message": exc.message,
                }
            raise
        except Exception as exc:
            if _is_machine_lost_error(exc):
                return await self._handle_machine_lost(ctx, mount, machine, exc)
            raise
        if touch_last_used and "error" not in res:
            await touch_machine_last_used(self._database, machine.machine_id)
        out = dict(res)
        out.setdefault("machine_id", machine.machine_id)
        if "alias" not in out:
            out["alias"] = mount.alias
        return out

    async def _resolve_machine_arg_or_reject_foreign(
        self,
        ctx: TunnelContext,
        arguments: Mapping[str, Any],
        *,
        action_name: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Resolve ``machine`` alias or fail closed on an unmounted/foreign ``machine_id``."""
        raw_alias = str(arguments["machine"]).strip() if arguments.get("machine") else None
        raw_mid = str(arguments["machine_id"]).strip() if arguments.get("machine_id") else None
        if raw_alias or not raw_mid:
            return raw_alias, None
        async with self._database.session() as session:
            mounts = await repositories.list_thread_machines(session, ctx.thread_id)
            for m in mounts:
                if m.machine_id == raw_mid:
                    return m.alias, None
            machine = await repositories.get_machine(session, raw_mid)
        if machine is not None and machine.resource_group_id != ctx.resource_group_id:
            return None, {
                "error": "permission_denied",
                "reason": f"cross_group_{action_name}_forbidden",
                "machine_id": raw_mid,
            }
        return None, {
            "error": "permission_denied",
            "reason": "machine_not_mounted",
            "machine_id": raw_mid,
        }

    async def _tool_machine_keep_awake(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        raw_duration = arguments.get("duration_seconds")
        if raw_duration is None:
            raise ValueError("machine_keep_awake requires 'duration_seconds'")
        clamped = min(max(0, int(raw_duration)), self._max_keep_awake_seconds)
        alias, err = await self._resolve_machine_arg_or_reject_foreign(
            ctx, arguments, action_name="keep_awake"
        )
        if err is not None:
            return err

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> dict[str, Any]:
            if machine.resource_group_id != ctx.resource_group_id:
                return {
                    "error": "permission_denied",
                    "reason": "cross_group_keep_awake_forbidden",
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                }
            if machine.ownership_mode == "attached" or not caps.supports_keep_awake:
                await touch_machine_last_used(self._database, machine.machine_id)
                return {
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                    "supported": False,
                    "duration_seconds": 0,
                    "awake_until": None,
                }
            before_dispatch_ts = datetime.now(UTC)
            res = await self._machine_dispatcher.keep_awake(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                duration_seconds=clamped,
            )
            supported = bool(res.get("supported", True))
            now = datetime.now(UTC)
            awake_until_dt: datetime | None = None
            if supported:
                if clamped > 0:
                    raw_until = res.get("awake_until")
                    if isinstance(raw_until, str) and raw_until.strip():
                        awake_until_dt = datetime.fromisoformat(raw_until.strip())
                        if awake_until_dt.tzinfo is None:
                            awake_until_dt = awake_until_dt.replace(tzinfo=UTC)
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
                if self._redis is not None:
                    if clamped == 0:
                        await publish_keep_awake_cancel(self._redis, (machine.machine_id,))
                    else:
                        await publish_keep_awake_cancel(
                            self._redis,
                            (machine.machine_id,),
                            replace_before=before_dispatch_ts,
                        )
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

        return await self._run_mounted_machine_op(
            ctx, alias, _op, require_rw=True, touch_last_used=False
        )

    async def _execute_fork_record(
        self,
        ctx: TunnelContext,
        *,
        source_machine: Machine,
        caps: MachineCapabilities,
        fidelity: str,
        new_alias: str | None,
        access_mode: str,
        clamped_ka: int | None,
        source_alias: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch live fork, persist same-RG child Machine, and optionally mount."""
        if source_machine.ownership_mode == "attached":
            return {
                "error": "capability_unsupported",
                "machine_id": source_machine.machine_id,
                "alias": source_alias,
                "message": "capability_unsupported: attached machines cannot be forked",
            }
        if caps.fork_fidelity == "none" or (
            fidelity == "memory_and_fs" and caps.fork_fidelity != "memory_and_fs"
        ):
            target_desc = (
                f'alias="{source_alias}"'
                if source_alias
                else f"machine='{source_machine.machine_id}'"
            )
            return {
                "error": "capability_unsupported",
                "machine_id": source_machine.machine_id,
                "alias": source_alias,
                "message": (
                    f"capability_unsupported: fork({fidelity}) is not supported on "
                    f"{target_desc} (fork_fidelity={caps.fork_fidelity})"
                ),
            }
        child_id = new_id("m")
        # Agent forks are strictly locked to caller's own ResourceGroup (Design 05 §4.1).
        dispatched = await self._machine_dispatcher.fork_machine(
            source_machine_id=source_machine.machine_id,
            source_machine_ref=source_machine.machine_ref,
            source_backend_type=source_machine.backend_type,
            source_ownership_mode=source_machine.ownership_mode,
            target_resource_group_id=ctx.resource_group_id,
            target_namespace=ctx.namespace,
            fidelity=fidelity,
            keep_awake_seconds=clamped_ka,
            target_machine_id=child_id,
        )
        machine_ref = str(dispatched.get("machine_ref") or "")
        if not machine_ref:
            raise RuntimeError("fork_machine dispatcher did not return machine_ref")
        resolved_child_id = str(dispatched.get("machine_id") or child_id)
        awake_until_dt: datetime | None = None
        raw_awake = dispatched.get("awake_until")
        if isinstance(raw_awake, str) and raw_awake.strip():
            awake_until_dt = datetime.fromisoformat(raw_awake.strip())
            if awake_until_dt.tzinfo is None:
                awake_until_dt = awake_until_dt.replace(tzinfo=UTC)
        elif (
            clamped_ka is not None
            and clamped_ka > 0
            and source_machine.ownership_mode == "managed"
            and caps.supports_keep_awake
        ):
            awake_until_dt = datetime.now(UTC) + timedelta(seconds=clamped_ka)
        try:
            async with self._database.session() as session:
                child = await repositories.create_machine(
                    session,
                    resource_group_id=ctx.resource_group_id,
                    backend_type=source_machine.backend_type,
                    ownership_mode=source_machine.ownership_mode,  # type: ignore[arg-type]
                    machine_ref=machine_ref,
                    machine_id=resolved_child_id,
                    parent_machine_id=source_machine.machine_id,
                    access_mode=access_mode,  # type: ignore[arg-type]
                    allow_cross_group_mount=False,
                    awake_until=awake_until_dt,
                )
                mounted = False
                if new_alias:
                    await repositories.mount_machine(
                        session,
                        thread_id=ctx.thread_id,
                        machine_id=child.machine_id,
                        alias=new_alias,
                        permissions="rw",
                    )
                    mounted = True
                await session.commit()
        except BaseException:
            with contextlib.suppress(Exception):
                await self._machine_dispatcher.retire_machine(
                    machine_id=resolved_child_id,
                    machine_ref=machine_ref,
                    backend_type=source_machine.backend_type,
                )
            raise
        out: dict[str, Any] = {
            "machine_id": child.machine_id,
            "parent_machine_id": source_machine.machine_id,
            "resource_group_id": child.resource_group_id,
            "backend_type": child.backend_type,
            "ownership_mode": child.ownership_mode,
            "access_mode": child.access_mode,
            "actual_fidelity": dispatched.get("actual_fidelity") or caps.fork_fidelity,
            "awake_until": (
                child.awake_until.isoformat() if child.awake_until is not None else None
            ),
            "mounted": mounted,
            "alias": new_alias if mounted else None,
            "mounted_alias": new_alias if mounted else None,
        }
        if source_alias is not None:
            out["source_alias"] = source_alias
        return out

    def _parse_optional_keep_awake_seconds(self, raw_ka: Any) -> int | None:
        if raw_ka is None:
            return None
        if isinstance(raw_ka, bool) or not isinstance(raw_ka, int):
            raise ValueError("keep_awake_seconds must be a non-negative integer")
        if raw_ka < 0:
            raise ValueError("keep_awake_seconds must be >= 0")
        return min(raw_ka, self._max_keep_awake_seconds)

    async def _tool_machine_fork(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias, err = await self._resolve_machine_arg_or_reject_foreign(
            ctx, arguments, action_name="fork"
        )
        if err is not None:
            return err
        fidelity = str(arguments.get("fidelity") or "auto")
        if fidelity not in VALID_REQUESTED_FORK_FIDELITIES:
            raise ValueError(f"Invalid fork fidelity '{fidelity}'")
        new_alias = str(arguments["alias"]).strip() if arguments.get("alias") else None
        clamped_ka = self._parse_optional_keep_awake_seconds(arguments.get("keep_awake_seconds"))

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> dict[str, Any]:
            if machine.resource_group_id != ctx.resource_group_id:
                return {
                    "error": "permission_denied",
                    "reason": "cross_group_fork_forbidden",
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                }
            return await self._execute_fork_record(
                ctx,
                source_machine=machine,
                caps=caps,
                fidelity=fidelity,
                new_alias=new_alias,
                access_mode=machine.access_mode,
                clamped_ka=clamped_ka,
                source_alias=mount.alias,
            )

        return await self._run_mounted_machine_op(ctx, alias, _op)

    async def _tool_machine_snapshot(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias, err = await self._resolve_machine_arg_or_reject_foreign(
            ctx, arguments, action_name="snapshot"
        )
        if err is not None:
            return err
        fidelity = str(arguments.get("fidelity") or "auto")
        if fidelity not in VALID_REQUESTED_FORK_FIDELITIES:
            raise ValueError(f"Invalid snapshot fidelity '{fidelity}'")
        label = str(arguments["label"]) if arguments.get("label") else None
        raw_meta = arguments.get("metadata") or arguments.get("labels")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else None

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> dict[str, Any]:
            if machine.resource_group_id != ctx.resource_group_id:
                return {
                    "error": "permission_denied",
                    "reason": "cross_group_snapshot_forbidden",
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                }
            if caps.snapshot_fidelity == "none" or (
                fidelity == "memory_and_fs" and caps.snapshot_fidelity != "memory_and_fs"
            ):
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"snapshot({fidelity}) is not supported on alias=\"{mount.alias}\" "
                    f"(snapshot_fidelity={caps.snapshot_fidelity})",
                )
            dispatched = await self._machine_dispatcher.create_snapshot(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                fidelity=fidelity,
                label=label,
                metadata=meta,
            )
            snap_ref = str(dispatched.get("snapshot_ref") or dispatched.get("snapshot_id") or "")
            actual_fid = str(dispatched.get("actual_fidelity") or caps.snapshot_fidelity)
            try:
                async with self._database.session() as session:
                    record = await repositories.create_snapshot_record(
                        session,
                        namespace=ctx.namespace,
                        resource_group_id=ctx.resource_group_id,
                        source_machine_id=machine.machine_id,
                        backend_type=machine.backend_type,
                        snapshot_ref=snap_ref,
                        actual_fidelity=actual_fid,  # type: ignore[arg-type]
                        label=label,
                        metadata=meta,
                    )
                    await session.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._machine_dispatcher.delete_snapshot(
                        snapshot_id=snap_ref,
                        snapshot_ref=snap_ref,
                        backend_type=machine.backend_type,
                        namespace=ctx.namespace,
                        resource_group_id=ctx.resource_group_id,
                    )
                raise
            return {
                "snapshot_id": record.snapshot_id,
                "machine_id": machine.machine_id,
                "actual_fidelity": record.actual_fidelity,
                "label": record.label,
                "created_at": record.created_at.isoformat(),
            }

        return await self._run_mounted_machine_op(ctx, alias, _op)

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

        artifact_uri = await write_artifact_blob(
            self._artifact_store,
            namespace=ctx.namespace,
            resource_group_id=ctx.resource_group_id,
            filename=filename,
            mime=mime,
            data=data,
            http_client=self._http.get(),
        )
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
        data, meta = await read_artifact_blob(
            self._artifact_store,
            namespace=ctx.namespace,
            artifact_uri=artifact_uri,
            http_client=self._http.get(),
        )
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
        if "snapshot_ref" in arguments:
            raise ValueError(
                "Legacy 'snapshot_ref' is removed; pass source={'kind': 'snapshot', "
                "'snapshot_id': ...}"
            )
        backend_type = str(arguments.get("backend_type") or "local").strip()
        ownership_mode = str(arguments.get("ownership_mode") or "managed").strip()
        if ownership_mode not in VALID_OWNERSHIP_MODES:
            raise ValueError(f"Invalid ownership_mode '{ownership_mode}'")
        raw_source = arguments.get("source")
        if raw_source is not None and not isinstance(raw_source, Mapping):
            raise ValueError("create_machine 'source' must be an object or null")
        source = dict(raw_source) if isinstance(raw_source, Mapping) else None
        if source is not None:
            if "snapshot_ref" in source:
                raise ValueError(
                    "Legacy 'snapshot_ref' is removed; use source.snapshot_id"
                )
            if ownership_mode == "attached":
                raise ValueError(
                    "Attached machines cannot be derived from a machine or snapshot source"
                )
            source_kind = source.get("kind")
            if source_kind not in ("snapshot", "machine"):
                raise ValueError(
                    f"Invalid source.kind '{source_kind}'; expected 'machine' or 'snapshot'"
                )
        alias = str(arguments["alias"]).strip() if arguments.get("alias") else None
        access_mode = str(arguments.get("access_mode") or "concurrent")
        if access_mode not in VALID_MACHINE_ACCESS_MODES:
            raise ValueError(f"Invalid access_mode '{access_mode}'")
        clamped_ka = self._parse_optional_keep_awake_seconds(arguments.get("keep_awake_seconds"))
        effective_keep_awake = None if ownership_mode == "attached" else clamped_ka

        resolved_source: dict[str, Any] | None = None
        base_snapshot_id: str | None = None
        if source is not None and source.get("kind") == "snapshot":
            snap_id = str(source.get("snapshot_id") or "").strip()
            if not snap_id:
                raise ValueError("source.snapshot_id is required when source.kind == 'snapshot'")
            async with self._database.session() as session:
                snap = await repositories.get_snapshot_record(session, snap_id)
                if snap is None or snap.namespace != ctx.namespace:
                    raise NotFoundError(
                        f"Snapshot '{snap_id}' not found", details={"snapshot_id": snap_id}
                    )
                if snap.resource_group_id != ctx.resource_group_id:
                    raise ForbiddenError(
                        f"Thread '{ctx.thread_id}' cannot derive from Snapshot '{snap_id}' "
                        f"owned by another ResourceGroup '{snap.resource_group_id}'",
                        code="cross_group_snapshot_forbidden",
                        details={
                            "snapshot_id": snap_id,
                            "owner_rg": snap.resource_group_id,
                            "caller_rg": ctx.resource_group_id,
                        },
                    )
                base_snapshot_id = snap.snapshot_id
                resolved_source = {
                    "kind": "snapshot",
                    "snapshot_id": snap.snapshot_id,
                    "snapshot_ref": snap.snapshot_ref,
                    "actual_fidelity": snap.actual_fidelity,
                    "backend_type": snap.backend_type,
                }
        elif source is not None and source.get("kind") == "machine":
            src_mid = str(source.get("machine_id") or "").strip()
            if not src_mid:
                raise ValueError("source.machine_id is required when source.kind == 'machine'")
            # Fail closed (including empty ctx.tool_policies): live-forking via create_machine
            # requires effective policy (stricter of create_machine and machine_fork) == "allow".
            eff_policy = resolve_effective_tool_policy(
                ctx.tool_policies, "create_machine", arguments
            )
            if eff_policy != "allow":
                raise ForbiddenError(
                    "create_machine(source.kind='machine') requires 'create_machine' and "
                    "'machine_fork' tool policies to be 'allow'",
                    code="policy_denied",
                    details={
                        "tool_name": "machine_fork",
                        "policy": eff_policy,
                    },
                )
            fidelity = str(source.get("fidelity") or "auto")
            if fidelity not in VALID_REQUESTED_FORK_FIDELITIES:
                raise ValueError(f"Invalid fork fidelity '{fidelity}'")
            async with self._database.session() as session:
                src_machine = await repositories.get_machine(session, src_mid)
                if src_machine is None or src_machine.namespace != ctx.namespace:
                    raise NotFoundError(
                        f"Machine '{src_mid}' not found", details={"machine_id": src_mid}
                    )
                if src_machine.resource_group_id != ctx.resource_group_id:
                    raise ForbiddenError(
                        f"Thread '{ctx.thread_id}' cannot fork Machine '{src_mid}' owned by "
                        f"another ResourceGroup '{src_machine.resource_group_id}'",
                        code="cross_group_fork_forbidden",
                        details={
                            "machine_id": src_mid,
                            "owner_rg": src_machine.resource_group_id,
                            "caller_rg": ctx.resource_group_id,
                        },
                    )
                if src_machine.status != "active":
                    raise ConflictError(
                        f"Machine '{src_mid}' is '{src_machine.status}'",
                        code="invalid_state",
                        details={"machine_id": src_mid, "status": src_machine.status},
                    )
                if src_machine.ownership_mode == "attached":
                    raise ValueError(
                        "Attached machines cannot be forked via "
                        "create_machine(source.kind='machine')"
                    )
                if (
                    "backend_type" in arguments
                    and arguments["backend_type"] is not None
                    and backend_type != src_machine.backend_type
                ):
                    raise ValueError(
                        f"Cannot live-fork backend '{src_machine.backend_type}' "
                        f"into '{backend_type}'"
                    )
                mounts = await repositories.list_thread_machines(session, ctx.thread_id)
                src_mount = next((m for m in mounts if m.machine_id == src_mid), None)
            caps = self._machine_capabilities(src_machine)
            try:
                fork_out = await self._execute_fork_record(
                    ctx,
                    source_machine=src_machine,
                    caps=caps,
                    fidelity=fidelity,
                    new_alias=alias,
                    access_mode=access_mode,
                    clamped_ka=clamped_ka,
                    source_alias=src_mount.alias if src_mount is not None else None,
                )
            except GatewayHTTPError as exc:
                if _is_machine_lost_error(exc):
                    return await self._handle_machine_lost(ctx, src_mount, src_machine, exc)
                if exc.status_code == 400 and exc.code == "unsupported":
                    return {
                        "error": "capability_unsupported",
                        "machine_id": src_machine.machine_id,
                        "alias": src_mount.alias if src_mount is not None else None,
                        "message": f"capability_unsupported: {exc.message}",
                    }
                if exc.status_code == 409 and exc.code == "machine_busy":
                    return {
                        "error": "machine_busy",
                        "machine_id": src_machine.machine_id,
                        "alias": src_mount.alias if src_mount is not None else None,
                        "message": exc.message,
                    }
                raise
            except Exception as exc:
                if _is_machine_lost_error(exc):
                    return await self._handle_machine_lost(ctx, src_mount, src_machine, exc)
                raise
            if "error" not in fork_out:
                await touch_machine_last_used(self._database, src_machine.machine_id)
            return fork_out

        allocated_machine_id = new_id("m")
        dispatched = await self._machine_dispatcher.create_machine(
            resource_group_id=ctx.resource_group_id,
            namespace=ctx.namespace,
            backend_type=backend_type,
            ownership_mode=ownership_mode,
            source=source,
            resolved_source=resolved_source,
            access_mode=access_mode,
            keep_awake_seconds=effective_keep_awake,
            options={"machine_id": allocated_machine_id},
        )
        machine_ref = str(dispatched.get("machine_ref") or "")
        if not machine_ref:
            raise RuntimeError("create_machine dispatcher did not return machine_ref")
        resolved_machine_id = str(dispatched.get("machine_id") or allocated_machine_id)
        awake_until_dt: datetime | None = None
        if ownership_mode != "attached":
            raw_awake = dispatched.get("awake_until")
            if isinstance(raw_awake, str) and raw_awake.strip():
                awake_until_dt = datetime.fromisoformat(raw_awake.strip())
                if awake_until_dt.tzinfo is None:
                    awake_until_dt = awake_until_dt.replace(tzinfo=UTC)

        try:
            async with self._database.session() as session:
                machine = await repositories.create_machine(
                    session,
                    resource_group_id=ctx.resource_group_id,
                    backend_type=backend_type,
                    ownership_mode=ownership_mode,  # type: ignore[arg-type]
                    machine_ref=machine_ref,
                    machine_id=resolved_machine_id,
                    base_snapshot_id=base_snapshot_id or dispatched.get("base_snapshot_id"),
                    access_mode=access_mode,  # type: ignore[arg-type]
                    allow_cross_group_mount=False,
                    awake_until=awake_until_dt,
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
            if ownership_mode == "managed":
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
            "ownership_mode": machine.ownership_mode,
            "base_snapshot_id": machine.base_snapshot_id,
            "awake_until": (
                machine.awake_until.isoformat() if machine.awake_until is not None else None
            ),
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
            machine = await repositories.get_machine(session, machine_id)
            if machine is None:
                raise NotFoundError(
                    f"Machine '{machine_id}' not found", details={"machine_id": machine_id}
                )
            if machine.resource_group_id != ctx.resource_group_id:
                raise ForbiddenError(
                    f"Thread '{ctx.thread_id}' cannot attach Machine '{machine_id}' owned by "
                    f"another ResourceGroup '{machine.resource_group_id}'",
                    code="cross_group_attach_forbidden",
                    details={
                        "machine_id": machine_id,
                        "owner_rg": machine.resource_group_id,
                        "caller_rg": ctx.resource_group_id,
                    },
                )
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
            ownership_mode = res.machine.ownership_mode
            status = res.machine.status
            await session.commit()

        if self._redis is not None:
            await publish_keep_awake_cancel(self._redis, (machine_id,))

        try:
            if ownership_mode == "attached":
                await self._machine_dispatcher.detach_machine(
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    backend_type=backend_type,
                )
            else:
                await self._machine_dispatcher.retire_machine(
                    machine_id=machine_id,
                    machine_ref=machine_ref,
                    backend_type=backend_type,
                    ownership_mode=ownership_mode,
                )
        except Exception:
            logger.info("Best-effort retire/detach for '%s' deferred", machine_id)

        return {
            "machine_id": machine_id,
            "ownership_mode": ownership_mode,
            "status": status,
            "retired": status == "retired",
            "detached": status == "detached",
        }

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
    # Shared Workspace & Layer-3 Process Tools (Fail-Closed Capability Checks)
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
            lambda _mount, machine, _caps: self._machine_dispatcher.exec_machine(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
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

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> Mapping[str, Any]:
            if not caps.files.enabled or not caps.files.supports_list:
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"files.list is not supported on alias=\"{mount.alias}\" "
                    f"(via={caps.files.via}, supports_list={caps.files.supports_list})",
                )
            return await self._machine_dispatcher.list_files(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                path=path,
            )

        return await self._run_mounted_machine_op(ctx, alias, _op)

    async def _tool_machine_files_read(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise ValueError("machine_files_read requires non-empty 'path'")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        offset = int(arguments["offset"]) if arguments.get("offset") is not None else None
        limit = int(arguments["limit"]) if arguments.get("limit") is not None else None

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> Mapping[str, Any]:
            if not caps.files.enabled:
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"files.read is not supported on alias=\"{mount.alias}\" (files=disabled)",
                )
            return await self._machine_dispatcher.read_file(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                path=path,
                offset=offset,
                limit=limit,
            )

        return await self._run_mounted_machine_op(ctx, alias, _op)

    async def _tool_machine_files_write(
        self, ctx: TunnelContext, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        content = arguments.get("content")
        if not path or not isinstance(content, str):
            raise ValueError("machine_files_write requires non-empty 'path' and string 'content'")
        alias = str(arguments["machine"]) if arguments.get("machine") else None
        create_dirs = bool(arguments.get("create_dirs", True))

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> Mapping[str, Any]:
            if not caps.files.enabled or caps.files.mode == "ro":
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"files.write is not supported on alias=\"{mount.alias}\" "
                    f"(files.enabled={caps.files.enabled}, mode={caps.files.mode})",
                )
            return await self._machine_dispatcher.write_file(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                path=path,
                content=content,
                create_dirs=create_dirs,
            )

        return await self._run_mounted_machine_op(ctx, alias, _op, require_rw=True)

    async def _tool_machine_process_op(
        self,
        ctx: TunnelContext,
        arguments: Mapping[str, Any],
        *,
        action: str,
        require_rw: bool,
    ) -> dict[str, Any]:
        alias = str(arguments["machine"]) if arguments.get("machine") else None

        async def _op(
            mount: ThreadMachine, machine: Machine, caps: MachineCapabilities
        ) -> Mapping[str, Any]:
            procs = caps.processes
            if not bool(procs.get("enabled", False)):
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"process.{action} is not supported on alias=\"{mount.alias}\" "
                    "(processes=disabled)",
                )
            raw_term = procs.get("terminal")
            terminal_caps: Mapping[str, Any] = raw_term if isinstance(raw_term, Mapping) else {}
            raw_out = procs.get("output")
            output_caps: Mapping[str, Any] = raw_out if isinstance(raw_out, Mapping) else {}
            if action == "terminal_screen" and not bool(terminal_caps.get("screen", False)):
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"terminal.screen is not supported on alias=\"{mount.alias}\"",
                )
            if action == "terminal_tail" and not bool(terminal_caps.get("tail", False)):
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"terminal.tail is not supported on alias=\"{mount.alias}\"",
                )
            if action == "output_read" and not bool(output_caps.get("read", False)):
                return self._capability_unsupported_error(
                    mount,
                    machine,
                    f"process.output.read is not supported on alias=\"{mount.alias}\"",
                )
            params = {k: v for k, v in arguments.items() if k != "machine"}
            return await self._machine_dispatcher.process_operation(
                machine_id=machine.machine_id,
                machine_ref=machine.machine_ref,
                backend_type=machine.backend_type,
                ownership_mode=machine.ownership_mode,
                action=action,
                params=params,
            )

        return await self._run_mounted_machine_op(ctx, alias, _op, require_rw=require_rw)


__all__ = [
    "ARTIFACT_RUNTIME_TOOLS",
    "BUILTIN_MACHINE_TOOLS",
    "CANONICAL_TOOL_DEFINITIONS",
    "CAPABILITY_TOOL_FAMILIES",
    "OAR_REMOTE_MACHINE_TOOLS",
    "PROCESS_RUNTIME_TOOLS",
    "STANDARD_LOOP_TOOLS",
    "KalyRuntimeToolExecutor",
    "build_effective_tool_policies",
    "build_provider_tools",
    "get_active_tool_definitions",
    "should_yield_turn_on_pending",
]
