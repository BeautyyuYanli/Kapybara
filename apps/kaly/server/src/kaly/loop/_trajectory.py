"""Faithful ``Thread`` trajectory payload builders and bounded ``ArtifactStore`` spill.

Shared by ``ThreadLoopRunner``, ``OarTurnDriver``, and ``checkpoint.py`` so both
``pydantic_ai`` (``control_plane``) and ``oar`` (``machine_local``) harnesses
persist lossless, schema-consistent trajectory facts into ``kaly_thread_events``.

Isolation invariant:
- Zero imports of ``Channel``, ``ChannelMember``, ``ChannelMessage``,
  ``ChannelMemberService``, ``MessageRouter``, or ``kaly.egress``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from kaly.spi.plumbing import write_artifact_blob
from kaly.spi.protocols import ArtifactStore
from kaly.storage.models import HarnessType

logger = logging.getLogger(__name__)

DEFAULT_TRAJECTORY_INLINE_MAX_BYTES = 262_144  # 256 KiB
SPILL_PREVIEW_WITH_ARTIFACT_BYTES = 16_384  # 16 KiB
SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES = 65_536  # 64 KiB

ContextInjectedKind = Literal[
    "recovery_notice",
    "machine_state_update",
    "egress_recovery_prompt",
    "context_rebuilt_notice",
]
ToolCallOrigin = Literal["builtin", "runtime_mcp", "ext_mcp", "oar_native"]
ToolResultStatus = Literal[
    "completed",
    "failed",
    "policy_denied",
    "cancelled",
    "interrupted",
]


@dataclass(frozen=True, slots=True)
class ToolResultTrajectoryPayload:
    """Bounded inline output + lossless spill metadata for ``tool_result`` events."""

    output: Any
    artifact_id: str | None = None
    sha256: str | None = None
    truncated: bool = False


def _utf8_prefix(raw_bytes: bytes, max_bytes: int) -> str:
    """Return a valid UTF-8 prefix of ``raw_bytes`` strictly ``<= max_bytes`` bytes."""
    if max_bytes <= 0:
        return ""
    if len(raw_bytes) <= max_bytes:
        return raw_bytes.decode("utf-8", errors="replace")
    return raw_bytes[:max_bytes].decode("utf-8", errors="ignore")


def stringify_or_compact_json(value: Any) -> str:
    """Return ``value`` as a string directly or as deterministic compact UTF-8 JSON."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )


def parse_tool_arguments(raw: Any) -> dict[str, Any]:
    """Parse tool-call arguments from a mapping or JSON string into a plain dict."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            if isinstance(parsed, Mapping):
                return dict(parsed)
            return {"value": parsed}
        except ValueError:
            return {"_raw": raw}
    return {}


def _serialize_output_for_storage(output: Any) -> tuple[bytes, str, Any]:
    """Serialize ``output`` into ``(utf8_bytes, mime, jsonb_safe_value)``."""
    if isinstance(output, str):
        return output.encode("utf-8"), "text/plain; charset=utf-8", output
    try:
        serialized = json.dumps(
            output, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return serialized.encode("utf-8"), "application/json", output
    except (TypeError, ValueError):
        serialized = json.dumps(
            output,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return serialized.encode("utf-8"), "application/json", json.loads(serialized)


async def prepare_tool_result_output(
    output: Any,
    *,
    inline_max_bytes: int = DEFAULT_TRAJECTORY_INLINE_MAX_BYTES,
    artifact_store: ArtifactStore | None = None,
    namespace: str = "default",
    resource_group_id: str = "",
    tool_call_id: str = "",
    http_client: httpx.AsyncClient | None = None,
) -> ToolResultTrajectoryPayload:
    """Bound ``tool_result.output`` inline storage with lossless ``ArtifactStore`` spill.

    Contract:
    - If serialized UTF-8 size ``<= inline_max_bytes``: stores verbatim ``output``
      with ``artifact_id=None, sha256=None, truncated=False``.
    - If ``> inline_max_bytes``:
      - When ``artifact_store`` is configured (and ``resource_group_id`` is non-empty):
        uploads the full UTF-8 JSON/text blob via ``write_artifact_blob`` and returns
        ``artifact_id=<artifact_uri>, sha256=<hex>, truncated=True, output=<preview <= 16 KiB>``.
        If the upload raises, logs a warning and degrades safely to the non-artifact
        preview so a completed tool result is never lost.
      - When ``artifact_store`` is ``None``: returns ``artifact_id=None, sha256=<hex>,
        truncated=True, output=<preview <= 64 KiB>``.
    """
    max_bytes = max(1, inline_max_bytes)
    raw_bytes, mime, jsonb_safe = _serialize_output_for_storage(output)
    if len(raw_bytes) <= max_bytes:
        return ToolResultTrajectoryPayload(
            output=jsonb_safe,
            artifact_id=None,
            sha256=None,
            truncated=False,
        )

    digest = hashlib.sha256(raw_bytes).hexdigest()
    ext = "txt" if mime.startswith("text/") else "json"
    safe_tc_id = "".join(ch for ch in tool_call_id if ch.isalnum() or ch in ("_", "-"))[:64]
    filename = f"tool_result_{safe_tc_id or 'output'}.{ext}"

    if artifact_store is not None and resource_group_id:
        try:
            artifact_uri = await write_artifact_blob(
                artifact_store,
                namespace=namespace,
                resource_group_id=resource_group_id,
                data=raw_bytes,
                filename=filename,
                mime=mime,
                http_client=http_client,
            )
            preview_limit = min(SPILL_PREVIEW_WITH_ARTIFACT_BYTES, max_bytes)
            return ToolResultTrajectoryPayload(
                output=_utf8_prefix(raw_bytes, preview_limit),
                artifact_id=artifact_uri,
                sha256=digest,
                truncated=True,
            )
        except Exception:
            logger.warning(
                "Failed to spill oversized tool_result '%s' (%d bytes) to ArtifactStore; "
                "falling back to bounded inline preview",
                tool_call_id,
                len(raw_bytes),
                exc_info=True,
            )

    preview_limit = min(SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES, max_bytes)
    return ToolResultTrajectoryPayload(
        output=_utf8_prefix(raw_bytes, preview_limit),
        artifact_id=None,
        sha256=digest,
        truncated=True,
    )


def build_context_injected_payload(
    *,
    turn_id: str | None,
    kind: ContextInjectedKind,
    text: str,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical ``context_injected`` event payload."""
    return {
        "turn_id": turn_id,
        "kind": kind,
        "text": text,
        "details": dict(details) if details is not None else {},
    }


def build_assistant_step_payload(
    *,
    turn_id: str,
    step: int,
    harness_type: HarnessType,
    provider_family: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    thought_signature: str | None = None,
    text: str | None = None,
    tool_calls: Sequence[Mapping[str, Any]] = (),
    finish_reason: str | None = None,
    usage: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Build canonical ``assistant_step`` trajectory payload."""
    normalized_calls: list[dict[str, Any]] = []
    for tc in tool_calls:
        raw_args = tc.get("args")
        args_dict = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        sig = tc.get("thought_signature")
        normalized_calls.append(
            {
                "tool_call_id": str(tc.get("tool_call_id") or ""),
                "tool_name": str(tc.get("tool_name") or ""),
                "args": args_dict,
                "thought_signature": str(sig) if sig else None,
            }
        )
    raw_usage = usage or {}
    in_tok = raw_usage.get("input_tokens") or 0
    out_tok = raw_usage.get("output_tokens") or 0
    tot_tok = raw_usage.get("total_tokens") or (in_tok + out_tok)
    return {
        "turn_id": turn_id,
        "step": step,
        "harness_type": harness_type,
        "provider_family": provider_family,
        "model": model,
        "thinking": thinking if thinking else None,
        "thought_signature": thought_signature if thought_signature else None,
        "text": text if text else None,
        "tool_calls": normalized_calls,
        "finish_reason": finish_reason,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": tot_tok,
        },
    }


def build_tool_call_payload(
    *,
    turn_id: str,
    tool_call_id: str,
    tool_name: str,
    args: Mapping[str, Any] | None,
    origin: ToolCallOrigin,
    step: int | None = None,
) -> dict[str, Any]:
    """Build canonical ``tool_call`` trajectory payload."""
    payload: dict[str, Any] = {
        "turn_id": turn_id,
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "args": dict(args) if isinstance(args, Mapping) else {},
        "origin": origin,
    }
    if step is not None:
        payload["step"] = step
    return payload


def build_tool_result_payload(
    *,
    turn_id: str | None,
    tool_call_id: str,
    tool_name: str,
    status: ToolResultStatus,
    result_payload: ToolResultTrajectoryPayload,
    step: int | None = None,
) -> dict[str, Any]:
    """Build canonical ``tool_result`` trajectory payload."""
    payload: dict[str, Any] = {
        "turn_id": turn_id,
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "status": status,
        "output": result_payload.output,
        "artifact_id": result_payload.artifact_id,
        "sha256": result_payload.sha256,
        "truncated": result_payload.truncated,
    }
    if step is not None:
        payload["step"] = step
    return payload


__all__ = [
    "DEFAULT_TRAJECTORY_INLINE_MAX_BYTES",
    "SPILL_PREVIEW_WITH_ARTIFACT_BYTES",
    "SPILL_PREVIEW_WITHOUT_ARTIFACT_BYTES",
    "ContextInjectedKind",
    "ToolCallOrigin",
    "ToolResultStatus",
    "ToolResultTrajectoryPayload",
    "build_assistant_step_payload",
    "build_context_injected_payload",
    "build_tool_call_payload",
    "build_tool_result_payload",
    "parse_tool_arguments",
    "prepare_tool_result_output",
    "stringify_or_compact_json",
]
