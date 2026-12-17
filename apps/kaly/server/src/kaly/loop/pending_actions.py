"""Non-blocking ``PendingAction`` approval gate and in-lease execution handlers (LD-2).

Implements Design 02 §3.2, §6 and Proposal §3.2:
- ``compute_args_hash``: canonical sorted JSON hashed with SHA-256
  (``sha256:<hex>``) for active ``status="pending"`` deduplication.
- ``PendingActionGate``: acquires locks in strict ``Channel -> Thread`` order
  (matching ``repositories.py`` deadlock prevention), persists deduplicated
  ``PendingAction`` rows and ``message_kind="action_card"`` Channel messages
  atomically inside one PostgreSQL transaction without waking peer agents or
  deducting ``auto_wake_credits``, and publishes only the ``channel_stream_key``
  ``live_event`` frame post-commit.
- ``execute_approved_action`` / ``handle_denied_action``: run strictly inside a
  leased Worker turn upon consuming high-priority ``InboxDelivery`` rows,
  re-validating tool availability against the turn's locked ``tool_policies``,
  selecting ``override_args`` over frozen ``validated_args``, and wrapping
  execution in two-phase ``ToolEffect`` persistence.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from sqlmodel import col, select

from kaly.egress.gate import EgressGate
from kaly.egress.router import (
    MessageRouter,
    PostCommitNotification,
    publish_notifications_best_effort,
    serialize_channel_message,
)
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import NotFoundError
from kaly.storage.ids import new_id
from kaly.storage.models import Channel, PendingAction
from kaly.storage.redis import channel_stream_key
from kaly.transport.context import TunnelContext
from kaly.transport.runtime_mcp import (
    RuntimeToolExecutor,
    is_tool_error_result,
    resolve_effective_tool_policy,
)

from .checkpoint import compact_json, record_tool_effect_finished, record_tool_effect_started


def compute_args_hash(tool_name: str, validated_args: Mapping[str, Any]) -> str:
    """Compute canonical ``sha256:<hex>`` digest over ``(tool_name, validated_args)``."""
    canonical = compact_json({"tool_name": tool_name, "validated_args": dict(validated_args)})
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


@dataclass(frozen=True)
class PendingApprovalOutcome:
    """Result returned when a tool call is gated behind a non-blocking ``PendingAction``."""

    action_id: str
    created: bool
    yield_turn: bool
    payload: dict[str, Any]
    channel_message_id: str | None = None


@dataclass(frozen=True)
class ApprovedActionExecutionResult:
    """Result of executing (or rejecting) an approved ``PendingAction`` inside a Thread lease."""

    action_id: str
    tool_name: str
    status: Literal["executed", "failed", "rejected_by_config_change", "skipped"]
    injected_text: str
    result: Any = None


class PendingActionGate:
    """Deduplicating approval gate writing ``PendingAction`` + ``action_card`` atomically.

    Transaction, lock-ordering, and deduplication contract:
    - Acquires row locks in strict ``Channel -> Thread`` order before writing so
      concurrent Channel deliveries cannot deadlock against approval creation.
    - Deduplicates active ``status="pending"`` rows by ``(thread_id, args_hash)``:
      repeated identical calls return ``created=False`` and emit zero duplicate
      ``action_card`` messages.
    - Persists ``action_card`` directly via ``repositories.append_channel_message``
      (never waking peer Threads or deducting ``auto_wake_credits``), links
      ``PendingAction.channel_message_id`` in the same PostgreSQL transaction,
      commits, and publishes ONLY the ``channel_stream_key`` ``live_event`` frame
      post-commit.
    """

    def __init__(self, *, database: Database, router: MessageRouter) -> None:
        self._database = database
        self._router = router

    async def request_approval(
        self,
        *,
        thread_id: str,
        channel_id: str,
        expected_token: int,
        tool_name: str,
        validated_args: Mapping[str, Any],
        turn_id: str | None = None,
        tool_call_id: str | None = None,
        summary: str | None = None,
        yield_turn: bool = False,
        causation_id: str | None = None,
        correlation_id: str | None = None,
        now: datetime | None = None,
    ) -> PendingApprovalOutcome:
        """Freeze args, deduplicate active pending rows, and emit one ``action_card``."""
        frozen_args = copy.deepcopy(dict(validated_args))
        args_hash = compute_args_hash(tool_name, frozen_args)
        summary_text = (
            summary.strip()
            if isinstance(summary, str) and summary.strip()
            else f"Approval required to execute tool '{tool_name}'"
        )

        live_note: PostCommitNotification | None = None
        async with self._database.session() as session:
            # Strictly preserve Channel -> Thread lock ordering (repositories.py:13-15).
            ch_row = (
                await session.execute(
                    select(Channel)
                    .where(col(Channel.channel_id) == channel_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if ch_row is None:
                raise NotFoundError(
                    f"Channel '{channel_id}' not found",
                    details={"channel_id": channel_id},
                )

            action, created = await repositories.create_or_get_pending_action(
                session,
                thread_id=thread_id,
                expected_token=expected_token,
                tool_name=tool_name,
                args_hash=args_hash,
                validated_args=frozen_args,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                now=now,
            )
            if created:
                card_metadata: dict[str, Any] = {
                    "action_id": action.action_id,
                    "tool_name": tool_name,
                    "validated_args": frozen_args,
                    "summary": summary_text,
                    "status": "pending",
                }
                if turn_id is not None:
                    card_metadata["turn_id"] = turn_id
                append_res = await repositories.append_channel_message(
                    session,
                    channel_id=channel_id,
                    message_kind="action_card",
                    from_kind="thread",
                    from_id=thread_id,
                    to_kind="channel",
                    to_id=channel_id,
                    body_text=summary_text,
                    origin="automation",
                    causation_id=causation_id,
                    correlation_id=correlation_id,
                    metadata_json=card_metadata,
                    expected_thread_fencing=(thread_id, expected_token),
                    now=now,
                )
                msg = append_res.message
                action.channel_message_id = msg.message_id
                await session.flush()

                frame: dict[str, Any] = {
                    "type": "live_event",
                    "channel_id": msg.channel_id,
                    "seq": msg.seq,
                    "message_kind": msg.message_kind,
                    "event": serialize_channel_message(msg),
                }
                if turn_id is not None:
                    frame["turn_id"] = turn_id
                live_note = PostCommitNotification(
                    topic=channel_stream_key(msg.channel_id),
                    payload=frame,
                )
            await session.commit()
            action_id = action.action_id
            channel_message_id = action.channel_message_id

        if live_note is not None:
            await publish_notifications_best_effort(self._router.redis, (live_note,))

        payload: dict[str, Any] = {
            "status": "pending_approval",
            "action_id": action_id,
            "tool_name": tool_name,
        }
        if not created:
            payload["deduplicated"] = True
        return PendingApprovalOutcome(
            action_id=action_id,
            created=created,
            yield_turn=yield_turn,
            payload=payload,
            channel_message_id=channel_message_id,
        )


def _format_result_for_context(result: Any, *, max_chars: int = 8000) -> str:
    text = result if isinstance(result, str) else compact_json(result)
    if len(text) > max_chars:
        return text[:max_chars] + "...(truncated)"
    return text


async def execute_approved_action(
    *,
    database: Database,
    egress_gate: EgressGate,
    tool_executor: RuntimeToolExecutor,
    tunnel_ctx: TunnelContext,
    action_id: str,
    channel_id: str,
    turn_id: str,
    causation_message_id: str | None = None,
) -> ApprovedActionExecutionResult:
    """Re-validate and execute an approved ``PendingAction`` strictly inside the Thread lease.

    Execution & status semantics:
    - Never lets the LLM regenerate arguments: selects ``action.override_args``
      when present, otherwise the originally frozen ``action.validated_args``.
    - Re-validates ``tool_name`` against ``tunnel_ctx.tool_policies``; if the tool
      is now denied, marks the DB row ``rejected_by_config_change`` without executing
      any side effects.
    - Commits ``ToolEffect(status="started")`` BEFORE invoking ``tool_executor.call_tool``.
    - After execution, marks ``ToolEffect`` as ``"completed"`` or ``"failed"``, and
      transitions the ``PendingAction`` DB row to ``"executed"`` even on tool failure
      (preventing duplicate replay of non-idempotent approved side effects; the
      returned ``ApprovedActionExecutionResult.status`` reports ``"failed"`` so the
      model receives honest error context).
    """
    async with database.session() as session:
        action = await session.get(PendingAction, action_id)
        if action is None or action.thread_id != tunnel_ctx.thread_id:
            return ApprovedActionExecutionResult(
                action_id=action_id,
                tool_name="unknown",
                status="skipped",
                injected_text=f"[system:action_skipped]\nPendingAction '{action_id}' not found.",
            )
        if action.status != "approved":
            return ApprovedActionExecutionResult(
                action_id=action.action_id,
                tool_name=action.tool_name,
                status="skipped",
                injected_text=(
                    f"[system:action_skipped]\nPendingAction '{action.action_id}' "
                    f"is in state '{action.status}'."
                ),
            )
        tool_name = action.tool_name
        effective_args = (
            copy.deepcopy(dict(action.override_args))
            if action.override_args is not None
            else copy.deepcopy(dict(action.validated_args))
        )
        tool_call_id = action.tool_call_id or new_id("tc_act")
        answered_by = action.answered_by

    # Re-validate against the turn's effective locked tool_policies (Design 02 §6).
    policy = resolve_effective_tool_policy(tunnel_ctx.tool_policies, tool_name, effective_args)
    if policy == "deny":
        async with database.session() as session:
            await repositories.resolve_pending_action(
                session,
                action_id=action_id,
                status="rejected_by_config_change",
                expected_token=tunnel_ctx.fencing_token,
            )
            step = await egress_gate.emit_execution_step(
                session,
                channel_id=channel_id,
                thread_id=tunnel_ctx.thread_id,
                expected_token=tunnel_ctx.fencing_token,
                turn_id=turn_id,
                event_type="action_rejected_by_config_change",
                payload={
                    "action_id": action_id,
                    "tool_name": tool_name,
                    "reason": "tool_removed_in_new_config",
                },
                causation_message_id=causation_message_id,
                auto_commit=False,
            )
            await session.commit()
        await egress_gate.publish(step)
        return ApprovedActionExecutionResult(
            action_id=action_id,
            tool_name=tool_name,
            status="rejected_by_config_change",
            injected_text=(
                "[system:action_rejected_by_config_change]\n"
                f"Approved action '{action_id}' for tool '{tool_name}' was rejected "
                "(reason: tool_removed_in_new_config). Do not retry this tool."
            ),
        )

    # Phase 1: commit ToolEffect(status="started") BEFORE executing side effects.
    async with database.session() as session:
        await record_tool_effect_started(
            session,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            idempotency_class="non_idempotent",
            turn_id=turn_id,
        )
        start_step = await egress_gate.emit_execution_step(
            session,
            channel_id=channel_id,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            turn_id=turn_id,
            event_type="tool_call",
            payload={
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "action_id": action_id,
                "approved": True,
                "args": effective_args,
            },
            causation_message_id=causation_message_id,
            auto_commit=False,
        )
        await session.commit()
    await egress_gate.publish(start_step)

    # Execute the approved tool strictly using effective_args (override_args or validated_args).
    succeeded = True
    outcome: Any
    try:
        if tool_name == "request_user_approval":
            # Confirmation-only approval card: do not re-create a PendingAction.
            outcome = {
                "status": "approved",
                "action_id": action_id,
                "summary": effective_args.get("summary"),
                "payload": effective_args.get("payload"),
                "answered_by": answered_by,
            }
        else:
            # Promote the human-approved tool (and machine_fork when create_machine forks)
            # from "require_approval" to "allow" on a shallow copy; never promote "deny".
            approved_policies = dict(tunnel_ctx.tool_policies)
            if approved_policies.get(tool_name) == "require_approval":
                approved_policies[tool_name] = "allow"
            if (
                tool_name == "create_machine"
                and isinstance(effective_args.get("source"), Mapping)
                and effective_args["source"].get("kind") == "machine"
                and approved_policies.get("machine_fork") == "require_approval"
            ):
                approved_policies["machine_fork"] = "allow"
            approved_ctx = replace(tunnel_ctx, tool_policies=approved_policies)
            outcome = await tool_executor.call_tool(approved_ctx, tool_name, effective_args)
            if is_tool_error_result(outcome):
                succeeded = False
    except Exception as exc:
        succeeded = False
        outcome = {
            "error": "approved_action_execution_failed",
            "tool_name": tool_name,
            "message": str(exc),
        }

    # Phase 2: persist ToolEffect completion, mark PendingAction executed, emit audit events.
    effect_status: Literal["completed", "failed"] = "completed" if succeeded else "failed"
    summary_payload = (
        {"ok": succeeded, "result": outcome}
        if isinstance(outcome, (Mapping, list, str, int, float, bool)) or outcome is None
        else {"ok": succeeded, "result": str(outcome)}
    )
    ts = datetime.now(UTC)
    async with database.session() as session:
        await record_tool_effect_finished(
            session,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            status=effect_status,
            turn_id=turn_id,
            result_summary=summary_payload,
            now=ts,
        )
        await repositories.resolve_pending_action(
            session,
            action_id=action_id,
            status="executed",
            expected_token=tunnel_ctx.fencing_token,
            now=ts,
        )
        tool_res_step = await egress_gate.emit_execution_step(
            session,
            channel_id=channel_id,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            turn_id=turn_id,
            event_type="tool_result",
            payload={
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "action_id": action_id,
                "status": effect_status,
            },
            causation_message_id=causation_message_id,
            auto_commit=False,
            now=ts,
        )
        exec_step = await egress_gate.emit_execution_step(
            session,
            channel_id=channel_id,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            turn_id=turn_id,
            event_type="action_executed",
            payload={
                "action_id": action_id,
                "tool_name": tool_name,
                "status": effect_status,
                "answered_by": answered_by,
            },
            causation_message_id=causation_message_id,
            auto_commit=False,
            now=ts,
        )
        await session.commit()
    await egress_gate.publish(tool_res_step)
    await egress_gate.publish(exec_step)

    rendered = _format_result_for_context(outcome)
    return ApprovedActionExecutionResult(
        action_id=action_id,
        tool_name=tool_name,
        status="executed" if succeeded else "failed",
        injected_text=(
            f"[system:action_executed]\n"
            f"Approved action '{action_id}' ({tool_name}) finished with status={effect_status}.\n"
            f"Result: {rendered}"
        ),
        result=outcome,
    )


async def handle_denied_action(
    *,
    database: Database,
    egress_gate: EgressGate,
    tunnel_ctx: TunnelContext,
    action_id: str,
    channel_id: str,
    turn_id: str,
    causation_message_id: str | None = None,
) -> str:
    """Record an ``action_denied`` event and build the structured notice for the model."""
    async with database.session() as session:
        action = await session.get(PendingAction, action_id)
        tool_name = action.tool_name if action is not None else "unknown"
        answered_by = action.answered_by if action is not None else None
        await egress_gate.emit_execution_step(
            session,
            channel_id=channel_id,
            thread_id=tunnel_ctx.thread_id,
            expected_token=tunnel_ctx.fencing_token,
            turn_id=turn_id,
            event_type="action_denied",
            payload={
                "action_id": action_id,
                "tool_name": tool_name,
                "answered_by": answered_by,
            },
            causation_message_id=causation_message_id,
            auto_commit=True,
        )

    actor_label = answered_by or "approver"
    return (
        f"[system:action_denied]\n"
        f"Action '{action_id}' for tool '{tool_name}' was denied by {actor_label}. "
        "Do not attempt to bypass this denial."
    )


__all__ = [
    "ApprovedActionExecutionResult",
    "PendingActionGate",
    "PendingApprovalOutcome",
    "compute_args_hash",
    "execute_approved_action",
    "handle_denied_action",
]
