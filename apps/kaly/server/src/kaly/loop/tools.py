"""In-process Kaly runtime tool catalog, policy resolver, and ``KalyRuntimeToolExecutor``.

Implements Design 04 §3.1 and Design 05 §4:
- Frozen per-session LLM ``tools`` JSON Schema derived strictly from
  ``runtime_config`` (``enabled_capability_families`` & ``tool_policies``) so
  KV Prompt Cache prefixes stay stable across dynamic Machine mounts/unmounts.
- Binary ``allow | deny`` tool policy enforcement.
- Direct execution over ``MachineService`` (zero Redis RPC) and
  ``SwitchboardService.commit_reply`` (writing ``reply_committed`` + durable
  ``OutboundDelivery`` atomically).
- Optional direct Worker-side upstream MCP client for ``runtime_config["mcp_servers"]``.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx2

from kaly.machine.backend import (
    MachineCapabilities,
    MachineError,
    MachineLostError,
    MachineUnsupportedError,
    RequestedForkFidelity,
)
from kaly.machine.registry import extract_static_machine_capabilities
from kaly.machine.service import MachineService, ProcessAction
from kaly.spi.plumbing import ManagedAsyncClient, read_artifact_blob, write_artifact_blob
from kaly.spi.protocols import ArtifactStore, TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, ForbiddenError, NotFoundError
from kaly.storage.models import Machine, ThreadMachine
from kaly.storage.redis import RedisClient, publish_notifications_best_effort
from kaly.switchboard.service import SwitchboardService

from ._stream import report_machine_lost, touch_machine_last_used
from .checkpoint import normalize_provider_family

logger = logging.getLogger(__name__)

ToolPolicyDecision = Literal["allow", "deny"]
_VALID_POLICY_DECISIONS: frozenset[str] = frozenset({"allow", "deny"})


@dataclass(frozen=True)
class ToolContext:
    """Non-forgeable execution context bound to one active Worker lease & turn."""

    namespace: str
    resource_group_id: str
    thread_id: str
    fencing_token: int
    turn_id: str
    tool_policies: Mapping[str, ToolPolicyDecision] = field(default_factory=dict)
    enqueue_callbacks: bool = True


ToolImpl = Callable[[ToolContext, Mapping[str, Any]], Awaitable[Any]]

STANDARD_TOOLS: frozenset[str] = frozenset(
    {
        "reply",
        "list_sources",
        "list_attached_machines",
        "machine_exec",
        "machine_files_read",
        "machine_files_write",
        "machine_keep_awake",
    }
)

ARTIFACT_TOOLS: frozenset[str] = frozenset({"upload_artifact", "download_artifact"})

POLICY_GATED_TOOLS: frozenset[str] = frozenset(
    {
        "compact_context",
        "create_machine",
        "attach_machine",
        "detach_machine",
        "retire_machine",
        "machine_fork",
        "machine_snapshot",
    }
)

PROCESS_TOOLS: tuple[str, ...] = (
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

CAPABILITY_TOOL_FAMILIES: dict[str, tuple[str, ...]] = {
    "exec": ("machine_exec",),
    "files": ("machine_files_read", "machine_files_write"),
    "liveness": ("machine_keep_awake",),
    "derivation": ("machine_fork", "machine_snapshot"),
    "processes": PROCESS_TOOLS,
}


def _process_tool_schemas() -> dict[str, dict[str, Any]]:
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
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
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
            "description": "Write stdin data to a Layer-3 managed process.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "data": {"type": "string"},
                    "close": {"type": "boolean", "default": False},
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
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
                    "pty": {"type": "boolean"},
                    "machine": {"type": "string"},
                },
                "required": ["process_id"],
            },
        },
    }


CANONICAL_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "reply": {
        "name": "reply",
        "description": (
            "Commit a formal reply to a bound writable Switchboard source_id "
            "(required for multi-source threads, mid-run replies, or attachments)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string"},
                "content": {"type": "string"},
                "attachments": {
                    "type": "array",
                    "items": {"type": "object"},
                },
            },
            "required": ["source_id", "content"],
        },
    },
    "list_sources": {
        "name": "list_sources",
        "description": "List Switchboard source_id lines bound to this Thread.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "list_attached_machines": {
        "name": "list_attached_machines",
        "description": "List logical Machines currently mounted onto this Thread.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "machine_exec": {
        "name": "machine_exec",
        "description": "Execute a shell or argv command on a mounted Machine.",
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
                "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
            },
            "required": ["cmd"],
        },
    },
    "machine_files_read": {
        "name": "machine_files_read",
        "description": "Read text file contents from a mounted Machine via OpenSOL transfer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "machine": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    },
    "machine_files_write": {
        "name": "machine_files_write",
        "description": "Write UTF-8 text to a file on a writable mounted Machine.",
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
    "machine_keep_awake": {
        "name": "machine_keep_awake",
        "description": "Extend or cancel bounded Layer-1 keep-awake on a managed mounted Machine.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_seconds": {"type": "integer", "minimum": 0},
                "machine": {"type": "string"},
            },
            "required": ["duration_seconds"],
        },
    },
    "upload_artifact": {
        "name": "upload_artifact",
        "description": "Persist a managed artifact in the active Thread's namespace/ResourceGroup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "content": {"type": "string"},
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
    "compact_context": {
        "name": "compact_context",
        "description": "Request TieredCompaction on this Thread's working memory.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "create_machine": {
        "name": "create_machine",
        "description": "Create a new managed Machine owned by this Thread's ResourceGroup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend_type": {"type": "string"},
                "alias": {"type": "string"},
                "permissions": {"type": "string", "enum": ["rw", "ro"], "default": "rw"},
                "is_default": {"type": "boolean", "default": False},
                "keep_awake_seconds": {"type": "integer", "minimum": 0},
                "options": {"type": "object"},
            },
            "required": ["backend_type"],
        },
    },
    "attach_machine": {
        "name": "attach_machine",
        "description": "Mount an existing same-namespace Machine onto this Thread.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string"},
                "alias": {"type": "string"},
                "permissions": {"type": "string", "enum": ["rw", "ro"], "default": "rw"},
                "is_default": {"type": "boolean", "default": False},
            },
            "required": ["machine_id", "alias"],
        },
    },
    "detach_machine": {
        "name": "detach_machine",
        "description": "Unmount a mounted Machine from this Thread without destroying it.",
        "inputSchema": {
            "type": "object",
            "properties": {"machine": {"type": "string"}},
            "required": ["machine"],
        },
    },
    "retire_machine": {
        "name": "retire_machine",
        "description": "Retire a mounted Machine owned by this Thread's ResourceGroup.",
        "inputSchema": {
            "type": "object",
            "properties": {"machine": {"type": "string"}},
            "required": ["machine"],
        },
    },
    "machine_fork": {
        "name": "machine_fork",
        "description": "Live-fork a mounted managed Machine into a new Machine in this group.",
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
                "mount": {"type": "boolean", "default": True},
                "keep_awake_seconds": {"type": "integer", "minimum": 0},
            },
        },
    },
    "machine_snapshot": {
        "name": "machine_snapshot",
        "description": "Capture an immutable logical Snapshot fork point of a mounted Machine.",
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
            },
        },
    },
    **_process_tool_schemas(),
}


def build_effective_tool_policies(
    runtime_config: Mapping[str, Any] | None,
    *,
    artifact_store_enabled: bool = False,
    external_tool_names: Sequence[str] = (),
) -> dict[str, ToolPolicyDecision]:
    """Resolve one session-frozen ``tool_name -> 'allow' | 'deny'`` policy map."""
    cfg = runtime_config if isinstance(runtime_config, Mapping) else {}
    raw_families = cfg.get("enabled_capability_families")
    enabled_families: frozenset[str] = (
        frozenset(f.strip() for f in raw_families if isinstance(f, str) and f.strip())
        if isinstance(raw_families, Sequence) and not isinstance(raw_families, (str, bytes))
        else frozenset()
    )

    policies: dict[str, ToolPolicyDecision] = {}
    for name in STANDARD_TOOLS:
        policies[name] = "allow"
    for name in POLICY_GATED_TOOLS:
        policies[name] = "deny"
    for name in ARTIFACT_TOOLS:
        policies[name] = "allow" if artifact_store_enabled else "deny"
    for name in PROCESS_TOOLS:
        policies[name] = "deny"
    for name in external_tool_names:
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


def get_active_tool_definitions(
    tool_policies: Mapping[str, ToolPolicyDecision],
    *,
    extra_definitions: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Return canonical tool schemas for all allowed tools sorted deterministically."""
    catalog: dict[str, dict[str, Any]] = dict(CANONICAL_TOOL_DEFINITIONS)
    for extra in extra_definitions:
        name = extra.get("name")
        if isinstance(name, str) and name:
            catalog[name] = dict(extra)
    return [
        catalog[name]
        for name in sorted(catalog)
        if tool_policies.get(name, "deny") == "allow"
    ]


def build_provider_tools(
    tool_definitions: Sequence[Mapping[str, Any]],
    provider_family: str | None,
) -> list[dict[str, Any]]:
    """Translate canonical tool schemas to OpenAI, Anthropic, or Gemini tool definitions."""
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


class KalyRuntimeToolExecutor:
    """In-process tool executor backed directly by PG, SwitchboardService, and MachineService."""

    def __init__(
        self,
        *,
        database: Database,
        switchboard: SwitchboardService,
        machine_service: MachineService,
        artifact_store: ArtifactStore | None = None,
        telemetry: TelemetrySink | None = None,
        redis: RedisClient | None = None,
        max_keep_awake_seconds: int = 3600,
        custom_handlers: Mapping[str, ToolImpl] | None = None,
        custom_schemas: Sequence[Mapping[str, Any]] = (),
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._database = database
        self._switchboard = switchboard
        self._machine_service = machine_service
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
            timeout=httpx2.Timeout(60.0, connect=10.0),
        )
        self._handlers: dict[str, ToolImpl] = {
            "reply": self._tool_reply,
            "list_sources": self._tool_list_sources,
            "list_attached_machines": self._tool_list_attached_machines,
            "machine_exec": self._tool_machine_exec,
            "machine_files_read": self._tool_machine_files_read,
            "machine_files_write": self._tool_machine_files_write,
            "machine_keep_awake": self._tool_machine_keep_awake,
            "upload_artifact": self._tool_upload_artifact,
            "download_artifact": self._tool_download_artifact,
            "compact_context": self._tool_compact_context,
            "create_machine": self._tool_create_machine,
            "attach_machine": self._tool_attach_machine,
            "detach_machine": self._tool_detach_machine,
            "retire_machine": self._tool_retire_machine,
            "machine_fork": self._tool_machine_fork,
            "machine_snapshot": self._tool_machine_snapshot,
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
    def artifact_store(self) -> ArtifactStore | None:
        return self._artifact_store

    @property
    def artifact_store_enabled(self) -> bool:
        return self._artifact_store is not None

    @property
    def http_client(self) -> httpx2.AsyncClient:
        return self._http.get()

    @property
    def custom_schemas(self) -> list[dict[str, Any]]:
        return list(self._custom_schemas)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call_tool(
        self,
        ctx: ToolContext,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        handler = self._custom_handlers.get(tool_name) or self._handlers.get(tool_name)
        if handler is None:
            raise KeyError(f"Unknown runtime tool '{tool_name}'")
        return await handler(ctx, arguments)

    # ------------------------------------------------------------------
    # Mount resolution & MachineLostError handling
    # ------------------------------------------------------------------

    async def _resolve_mount(
        self,
        thread_id: str,
        alias: str | None,
    ) -> tuple[ThreadMachine, Machine]:
        async with self._database.session() as session:
            rows = await repositories.list_thread_mounts(session, thread_id)
        if not rows:
            raise NotFoundError(
                f"Thread '{thread_id}' has no mounted Machines",
                details={"thread_id": thread_id},
            )
        if alias is not None and alias.strip():
            wanted = alias.strip()
            for mount, machine in rows:
                if mount.alias == wanted or mount.machine_id == wanted:
                    return mount, machine
            raise NotFoundError(
                f"Mounted Machine '{wanted}' not found on Thread '{thread_id}'",
                details={"available_aliases": [m.alias for m, _ in rows]},
            )
        defaults = [(m, mc) for m, mc in rows if m.is_default]
        if len(defaults) == 1:
            return defaults[0]
        if len(rows) == 1:
            return rows[0]
        raise ConflictError(
            "Multiple Machines mounted; specify 'machine' alias explicitly",
            details={"available_aliases": [m.alias for m, _ in rows]},
        )

    def _require_active_machine(self, mount: ThreadMachine, machine: Machine) -> None:
        if machine.status != "active":
            raise ConflictError(
                f"Mounted Machine '{mount.alias}' ({machine.machine_id}) is '{machine.status}'",
                code="invalid_state",
            )

    async def _handle_machine_lost(
        self,
        ctx: ToolContext,
        mount: ThreadMachine,
        machine: Machine,
        exc: MachineLostError,
    ) -> dict[str, Any]:
        await report_machine_lost(
            database=self._database,
            redis=self._redis,
            telemetry=self._telemetry,
            thread_id=ctx.thread_id,
            resource_group_id=ctx.resource_group_id,
            namespace=ctx.namespace,
            fencing_token=ctx.fencing_token,
            turn_id=ctx.turn_id,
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
    # Switchboard I/O tools
    # ------------------------------------------------------------------

    async def _tool_reply(self, ctx: ToolContext, args: Mapping[str, Any]) -> dict[str, Any]:
        source_id = str(args.get("source_id") or "").strip()
        if not source_id:
            return {"error": "invalid_arguments", "message": "source_id is required"}
        content = str(args.get("content") or "")
        raw_atts = args.get("attachments")
        attachments = (
            [dict(a) for a in raw_atts if isinstance(a, Mapping)]
            if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
            else []
        )
        try:
            async with self._database.session() as session:
                res = await self._switchboard.commit_reply(
                    session,
                    thread_id=ctx.thread_id,
                    expected_token=ctx.fencing_token,
                    turn_id=ctx.turn_id,
                    source_id=source_id,
                    text=content,
                    method="reply_tool",
                    attachments=attachments,
                    enqueue_callback=ctx.enqueue_callbacks,
                )
                await session.commit()
            await publish_notifications_best_effort(self._redis, res.notifications)
            return {
                "ok": True,
                "source_id": res.source_id,
                "event_id": res.event.event_id,
                "seq": res.event.seq,
            }
        except (NotFoundError, ForbiddenError) as exc:
            return {"error": exc.code, "message": exc.message, "source_id": source_id}

    async def _tool_list_sources(
        self, ctx: ToolContext, _args: Mapping[str, Any]
    ) -> dict[str, Any]:
        async with self._database.session() as session:
            sources = await self._switchboard.list_sources(session, ctx.thread_id)
        return {
            "sources": [
                {
                    "source_id": s.source_id,
                    "display_name": s.display_name,
                    "writable": s.writable,
                    "metadata": dict(s.metadata_json),
                }
                for s in sources
            ]
        }

    # ------------------------------------------------------------------
    # Mounted Machine tools
    # ------------------------------------------------------------------

    async def _tool_list_attached_machines(
        self, ctx: ToolContext, _args: Mapping[str, Any]
    ) -> dict[str, Any]:
        async with self._database.session() as session:
            rows = await repositories.list_thread_mounts(session, ctx.thread_id)
        return {
            "machines": [
                {
                    "machine_id": machine.machine_id,
                    "alias": mount.alias,
                    "is_default": mount.is_default,
                    "permissions": mount.permissions,
                    "backend_type": machine.backend_type,
                    "ownership_mode": machine.ownership_mode,
                    "status": machine.status,
                    "capabilities": extract_static_machine_capabilities(machine),
                }
                for mount, machine in rows
            ]
        }

    async def _tool_machine_exec(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        cmd = args.get("cmd")
        if not isinstance(cmd, (str, list)) or not cmd:
            return {"error": "invalid_arguments", "message": "cmd must be a non-empty string/list"}
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        try:
            res = await self._machine_service.exec_machine(
                machine=machine,
                cmd=cmd,
                cwd=str(args["cwd"]) if args.get("cwd") else None,
                env=dict(args["env"]) if isinstance(args.get("env"), Mapping) else None,
                timeout_seconds=(
                    float(args["timeout_seconds"])
                    if args.get("timeout_seconds") is not None
                    else None
                ),
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}
        await touch_machine_last_used(self._database, machine.machine_id)
        return {"alias": mount.alias, "machine_id": machine.machine_id, **res}

    async def _tool_machine_files_read(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(args.get("path") or "").strip()
        if not path:
            return {"error": "invalid_arguments", "message": "path is required"}
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        caps = MachineCapabilities.from_dict(extract_static_machine_capabilities(machine))
        if not caps.files.enabled:
            return {
                "error": "unsupported",
                "message": f"Machine '{mount.alias}' does not support OpenSOL file transfer",
            }
        try:
            res = await self._machine_service.read_file(
                machine=machine,
                path=path,
                offset=int(args["offset"]) if args.get("offset") is not None else None,
                limit=int(args["limit"]) if args.get("limit") is not None else None,
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}
        await touch_machine_last_used(self._database, machine.machine_id)
        return {"alias": mount.alias, "machine_id": machine.machine_id, **res}

    async def _tool_machine_files_write(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = str(args.get("path") or "").strip()
        if not path:
            return {"error": "invalid_arguments", "message": "path is required"}
        content = str(args.get("content") or "")
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        if mount.permissions != "rw":
            return {
                "error": "permission_denied",
                "message": f"Machine '{mount.alias}' is mounted read-only",
            }
        caps = MachineCapabilities.from_dict(extract_static_machine_capabilities(machine))
        if not caps.files.enabled or caps.files.mode == "ro":
            return {
                "error": "unsupported",
                "message": f"Machine '{mount.alias}' does not support writable file transfer",
            }
        try:
            res = await self._machine_service.write_file(
                machine=machine,
                path=path,
                content=content,
                create_dirs=bool(args.get("create_dirs", True)),
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}
        await touch_machine_last_used(self._database, machine.machine_id)
        return {"alias": mount.alias, "machine_id": machine.machine_id, **res}

    async def _tool_machine_keep_awake(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        raw_dur = args.get("duration_seconds")
        if raw_dur is None:
            return {"error": "invalid_arguments", "message": "duration_seconds is required"}
        duration = max(0, min(int(raw_dur), self._max_keep_awake_seconds))
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        try:
            res = await self._machine_service.keep_awake(
                machine=machine, duration_seconds=duration
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}

        if res.get("supported"):
            async with self._database.session() as session:
                await repositories.set_machine_awake_until(
                    session, machine.machine_id, res.get("awake_until_dt")
                )
                await session.commit()
        return {
            "alias": mount.alias,
            "machine_id": machine.machine_id,
            "supported": bool(res.get("supported")),
            "duration_seconds": res.get("duration_seconds", 0),
            "awake_until": res.get("awake_until"),
        }

    async def _tool_machine_process_op(
        self,
        ctx: ToolContext,
        args: Mapping[str, Any],
        *,
        action: ProcessAction,
        require_rw: bool,
    ) -> dict[str, Any]:
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        if require_rw and mount.permissions != "rw":
            return {
                "error": "permission_denied",
                "message": f"Machine '{mount.alias}' is mounted read-only",
            }
        params = {k: v for k, v in args.items() if k != "machine"}
        try:
            res = await self._machine_service.process_operation(
                machine=machine, action=action, params=params
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineUnsupportedError as exc:
            return {"error": "unsupported", "message": str(exc), "alias": mount.alias}
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}
        await touch_machine_last_used(self._database, machine.machine_id)
        return {"alias": mount.alias, "machine_id": machine.machine_id, **res}

    # ------------------------------------------------------------------
    # Artifact Bus tools
    # ------------------------------------------------------------------

    async def _tool_upload_artifact(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self._artifact_store is None:
            return {"error": "unsupported", "message": "ArtifactStore is not configured"}
        filename = str(args.get("filename") or "").strip()
        if not filename:
            return {"error": "invalid_arguments", "message": "filename is required"}
        raw_content = str(args.get("content") or "")
        encoding = str(args.get("encoding") or "utf-8")
        mime = str(args.get("mime") or "application/octet-stream")
        data = (
            base64.b64decode(raw_content)
            if encoding == "base64"
            else raw_content.encode("utf-8")
        )
        uri = await write_artifact_blob(
            self._artifact_store,
            namespace=ctx.namespace,
            resource_group_id=ctx.resource_group_id,
            data=data,
            filename=filename,
            mime=mime,
            http_client=self._http.get(),
        )
        return {
            "artifact_uri": uri,
            "filename": filename,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    async def _tool_download_artifact(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        if self._artifact_store is None:
            return {"error": "unsupported", "message": "ArtifactStore is not configured"}
        uri = str(args.get("artifact_uri") or "").strip()
        if not uri:
            return {"error": "invalid_arguments", "message": "artifact_uri is required"}
        encoding = str(args.get("encoding") or "utf-8")
        data, _meta = await read_artifact_blob(
            self._artifact_store,
            namespace=ctx.namespace,
            artifact_uri=uri,
            http_client=self._http.get(),
        )
        content = (
            base64.b64encode(data).decode("ascii")
            if encoding == "base64"
            else data.decode("utf-8", errors="replace")
        )
        return {
            "artifact_uri": uri,
            "encoding": encoding,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content": content,
        }

    # ------------------------------------------------------------------
    # Policy-gated self-service tools (default: deny)
    # ------------------------------------------------------------------

    async def _tool_compact_context(
        self, _ctx: ToolContext, _args: Mapping[str, Any]
    ) -> dict[str, Any]:
        return {"ok": True, "compact_requested": True}

    async def _tool_create_machine(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        backend_type = str(args.get("backend_type") or "").strip()
        if not backend_type:
            return {"error": "invalid_arguments", "message": "backend_type is required"}
        keep_awake = (
            int(args["keep_awake_seconds"])
            if args.get("keep_awake_seconds") is not None
            else None
        )
        created = await self._machine_service.create_machine(
            resource_group_id=ctx.resource_group_id,
            namespace=ctx.namespace,
            backend_type=backend_type,
            ownership_mode="managed",
            keep_awake_seconds=keep_awake,
            options=args.get("options") if isinstance(args.get("options"), Mapping) else None,
        )
        awake_dt = (
            datetime.fromisoformat(created["awake_until"])
            if isinstance(created.get("awake_until"), str)
            else None
        )
        async with self._database.session() as session:
            row = await repositories.create_machine(
                session,
                resource_group_id=ctx.resource_group_id,
                backend_type=backend_type,
                ownership_mode="managed",
                machine_ref=created["machine_ref"],
                machine_id=created["machine_id"],
                capabilities=created.get("capabilities"),
                awake_until=awake_dt,
            )
            alias = str(args.get("alias") or "").strip()
            if alias:
                perms = "ro" if args.get("permissions") == "ro" else "rw"
                await repositories.mount_machine(
                    session,
                    thread_id=ctx.thread_id,
                    machine_id=row.machine_id,
                    alias=alias,
                    is_default=bool(args.get("is_default", False)),
                    permissions=perms,
                )
            await session.commit()
        return {
            "machine_id": row.machine_id,
            "backend_type": row.backend_type,
            "alias": alias or None,
            "capabilities": created.get("capabilities"),
        }

    async def _tool_attach_machine(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        machine_id = str(args.get("machine_id") or "").strip()
        alias = str(args.get("alias") or "").strip()
        if not machine_id or not alias:
            return {"error": "invalid_arguments", "message": "machine_id and alias are required"}
        perms = "ro" if args.get("permissions") == "ro" else "rw"
        async with self._database.session() as session:
            mount = await repositories.mount_machine(
                session,
                thread_id=ctx.thread_id,
                machine_id=machine_id,
                alias=alias,
                is_default=bool(args.get("is_default", False)),
                permissions=perms,
            )
            await session.commit()
        return {
            "machine_id": mount.machine_id,
            "alias": mount.alias,
            "permissions": mount.permissions,
            "is_default": mount.is_default,
        }

    async def _tool_detach_machine(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias = str(args.get("machine") or "").strip()
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        async with self._database.session() as session:
            removed = await repositories.unmount_machine(
                session, thread_id=ctx.thread_id, machine_id=machine.machine_id
            )
            await session.commit()
        return {"removed": removed, "machine_id": machine.machine_id, "alias": mount.alias}

    async def _tool_retire_machine(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias = str(args.get("machine") or "").strip()
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        if machine.resource_group_id != ctx.resource_group_id:
            return {
                "error": "forbidden",
                "message": "Cannot retire a Machine owned by another ResourceGroup",
            }
        async with self._database.session() as session:
            retired = await repositories.retire_machine(session, machine.machine_id)
            await session.commit()
        try:
            await self._machine_service.retire_machine(retired)
        except Exception:
            logger.debug("Best-effort physical retire deferred to GC", exc_info=True)
        return {
            "machine_id": retired.machine_id,
            "alias": mount.alias,
            "status": retired.status,
        }

    async def _tool_machine_fork(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        raw_fid = str(args.get("fidelity") or "auto")
        fidelity: RequestedForkFidelity = (
            raw_fid  # type: ignore[assignment]
            if raw_fid in ("auto", "memory_and_fs", "filesystem_only")
            else "auto"
        )
        keep_awake = (
            int(args["keep_awake_seconds"])
            if args.get("keep_awake_seconds") is not None
            else None
        )
        try:
            forked = await self._machine_service.fork_machine(
                source_machine=machine,
                target_resource_group_id=ctx.resource_group_id,
                target_namespace=ctx.namespace,
                fidelity=fidelity,
                keep_awake_seconds=keep_awake,
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}

        awake_dt = (
            datetime.fromisoformat(forked["awake_until"])
            if isinstance(forked.get("awake_until"), str)
            else None
        )
        async with self._database.session() as session:
            child = await repositories.create_machine(
                session,
                resource_group_id=ctx.resource_group_id,
                backend_type=machine.backend_type,
                ownership_mode="managed",
                machine_ref=forked["machine_ref"],
                machine_id=forked["machine_id"],
                parent_machine_id=machine.machine_id,
                capabilities=forked.get("capabilities"),
                awake_until=awake_dt,
            )
            new_alias = str(args.get("alias") or "").strip()
            if bool(args.get("mount", True)):
                resolved_alias = new_alias or f"{mount.alias}-fork"
                await repositories.mount_machine(
                    session,
                    thread_id=ctx.thread_id,
                    machine_id=child.machine_id,
                    alias=resolved_alias,
                    permissions="rw",
                )
            else:
                resolved_alias = None
            await session.commit()
        return {
            "machine_id": child.machine_id,
            "parent_machine_id": machine.machine_id,
            "actual_fidelity": forked["actual_fidelity"],
            "alias": resolved_alias,
        }

    async def _tool_machine_snapshot(
        self, ctx: ToolContext, args: Mapping[str, Any]
    ) -> dict[str, Any]:
        alias = str(args["machine"]) if args.get("machine") else None
        mount, machine = await self._resolve_mount(ctx.thread_id, alias)
        self._require_active_machine(mount, machine)
        raw_fid = str(args.get("fidelity") or "auto")
        fidelity: RequestedForkFidelity = (
            raw_fid  # type: ignore[assignment]
            if raw_fid in ("auto", "memory_and_fs", "filesystem_only")
            else "auto"
        )
        label = str(args["label"]) if args.get("label") else None
        try:
            snapped = await self._machine_service.create_snapshot(
                machine=machine,
                fidelity=fidelity,
                label=label,
            )
        except MachineLostError as exc:
            return await self._handle_machine_lost(ctx, mount, machine, exc)
        except MachineError as exc:
            return {"error": exc.code, "message": str(exc), "alias": mount.alias}

        meta = dict(snapped.get("metadata") or {})
        if label:
            meta["label"] = label
        async with self._database.session() as session:
            record = await repositories.create_snapshot(
                session,
                resource_group_id=ctx.resource_group_id,
                source_machine_id=machine.machine_id,
                backend_type=machine.backend_type,
                snapshot_ref=snapped["snapshot_ref"],
                actual_fidelity=snapped["actual_fidelity"],
                metadata=meta,
                now=datetime.now(UTC),
            )
            await session.commit()
        return {
            "snapshot_id": record.snapshot_id,
            "source_machine_id": machine.machine_id,
            "actual_fidelity": record.actual_fidelity,
        }


__all__ = [
    "ARTIFACT_TOOLS",
    "CANONICAL_TOOL_DEFINITIONS",
    "CAPABILITY_TOOL_FAMILIES",
    "POLICY_GATED_TOOLS",
    "PROCESS_TOOLS",
    "STANDARD_TOOLS",
    "KalyRuntimeToolExecutor",
    "ToolContext",
    "ToolImpl",
    "ToolPolicyDecision",
    "build_effective_tool_policies",
    "build_provider_tools",
    "get_active_tool_definitions",
]
