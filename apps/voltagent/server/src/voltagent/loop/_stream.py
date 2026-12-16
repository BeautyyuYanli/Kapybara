"""Internal streaming delta coalescer, ephemeral frame, and machine-lifecycle helpers."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from voltagent.egress.gate import EgressGate, FirstLineFilterState, TurnStreamFilter
from voltagent.egress.router import ActorRef
from voltagent.spi.protocols import TelemetrySink
from voltagent.storage import repositories
from voltagent.storage.db import Database
from voltagent.storage.errors import ConflictError, FencingError
from voltagent.storage.models import Machine
from voltagent.storage.redis import RedisClient, channel_stream_key, thread_events_key

logger = logging.getLogger(__name__)


class DeltaCoalescer:
    """Coalesce authorized text deltas before emitting via ``EgressGate.emit_text_delta``."""

    def __init__(
        self,
        *,
        egress_gate: EgressGate,
        channel_id: str,
        thread_id: str,
        turn_id: str,
        flush_interval_seconds: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> None:
        self._egress_gate = egress_gate
        self._channel_id = channel_id
        self._thread_id = thread_id
        self._turn_id = turn_id
        self._interval = max(0.01, flush_interval_seconds)
        self._max_chars = max(1, flush_max_chars)
        self._buf: list[str] = []
        self._buffered_chars = 0
        self._last_flush = time.monotonic()
        self._emitted_any = False

    @property
    def emitted_any(self) -> bool:
        """Return ``True`` if at least one text delta frame has been published."""
        return self._emitted_any

    async def append(self, text: str) -> None:
        """Buffer ``text`` and flush when the size or interval window expires."""
        if not text:
            return
        self._buf.append(text)
        self._buffered_chars += len(text)
        now = time.monotonic()
        if (
            self._buffered_chars >= self._max_chars
            or (now - self._last_flush) >= self._interval
        ):
            await self.flush(force=True)

    async def flush(self, *, force: bool = True) -> None:
        """Emit any buffered deltas (immediately when ``force=True``)."""
        if not self._buf:
            return
        now = time.monotonic()
        if (
            not force
            and self._buffered_chars < self._max_chars
            and (now - self._last_flush) < self._interval
        ):
            return
        joined = "".join(self._buf)
        self._buf.clear()
        self._buffered_chars = 0
        self._last_flush = now
        self._emitted_any = True
        await self._egress_gate.emit_text_delta(
            self._channel_id,
            self._thread_id,
            self._turn_id,
            joined,
        )

    def discard_buffered(self) -> None:
        """Drop buffered deltas that have not been published yet."""
        self._buf.clear()
        self._buffered_chars = 0


async def publish_thinking_delta(
    redis: RedisClient | None,
    *,
    thread_id: str,
    turn_id: str,
    text: str,
    part_index: int = 0,
) -> None:
    """Publish an ephemeral ``thinking_delta`` onto ``thread_events_key(thread_id)``."""
    if not text or redis is None:
        return
    with contextlib.suppress(Exception):
        await redis.publish_json(
            thread_events_key(thread_id),
            {
                "type": "ephemeral_delta",
                "thread_id": thread_id,
                "turn_id": turn_id,
                "part_index": part_index,
                "delta": {"kind": "thinking_delta", "text": text},
            },
        )


async def publish_draft_reset(
    redis: RedisClient | None,
    *,
    channel_id: str,
    thread_id: str,
    turn_id: str,
    reason: str,
    part_index: int = 0,
) -> None:
    """Signal live Channel subscribers to discard uncommitted streamed text for ``turn_id``."""
    if redis is None:
        return
    with contextlib.suppress(Exception):
        await redis.publish_json(
            channel_stream_key(channel_id),
            {
                "type": "ephemeral_delta",
                "channel_id": channel_id,
                "thread_id": thread_id,
                "turn_id": turn_id,
                "part_index": part_index,
                "delta": {"kind": "draft_reset", "reason": reason},
            },
        )


async def touch_machine_last_used(database: Database, machine_id: str) -> None:
    """Refresh ``last_used_at`` / ``updated_at`` for an active ``Machine`` row."""
    async with database.session() as session:
        machine = await repositories.get_machine(session, machine_id)
        if machine is None or machine.status != "active":
            return
        ts = datetime.now(UTC)
        machine.last_used_at = ts
        machine.updated_at = ts
        await session.commit()


@dataclass(frozen=True)
class EgressFinalizationResult:
    """Outcome of finalizing a ``TurnStreamFilter`` against ``EgressGate``."""

    action: Literal["committed", "suppressed", "violation"]
    committed_message_id: str | None = None
    staged_draft_id: str | None = None
    violation_reason: str | None = None
    recovery_prompt: str | None = None


async def finalize_turn_stream_filter(
    *,
    database: Database,
    egress_gate: EgressGate,
    stream_filter: TurnStreamFilter,
    channel_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    default_target: ActorRef | None,
    causation_message_id: str | None = None,
    coalescer: DeltaCoalescer | None = None,
    authorized_target_keys: Sequence[str] | None = None,
) -> EgressFinalizationResult:
    """Flush ``stream_filter``, commit authorized text, suppress ``DONE``, or stage a draft."""
    tail = stream_filter.finish()
    if coalescer is not None:
        if tail:
            await coalescer.append(tail)
        await coalescer.flush(force=True)
    elif tail:
        await egress_gate.emit_text_delta(channel_id, thread_id, turn_id, tail)

    if stream_filter.state == FirstLineFilterState.STREAMING_AUTHORIZED:
        target = stream_filter.target or default_target
        assert target is not None
        async with database.session() as session:
            commit_res = await egress_gate.commit_chat_message(
                session,
                channel_id=channel_id,
                thread_id=thread_id,
                turn_id=turn_id,
                content=stream_filter.body,
                to_kind=target.kind,
                to_id=target.id,
                expected_token=fencing_token,
                causation_id=causation_message_id,
                auto_commit=True,
            )
        return EgressFinalizationResult(
            action="committed",
            committed_message_id=commit_res.message.message_id,
        )

    if stream_filter.state == FirstLineFilterState.SILENT_SUPPRESS:
        return EgressFinalizationResult(action="suppressed")

    # VIOLATION_HOLD: capture reason BEFORE callers reset stream_filter.
    violation_reason = stream_filter.violation_reason
    staged = egress_gate.stage_draft(
        turn_id,
        stream_filter.held_content,
        draft_id=(
            stream_filter.staged_draft.draft_id
            if stream_filter.staged_draft is not None
            else None
        ),
        reason=violation_reason,
    )
    effective_reason = violation_reason or staged.reason
    recovery_lines = [
        "[system:egress_recovery]",
        (
            f"Your previous response lacked a valid addressing header "
            f"(reason: {effective_reason}). "
            f"It was staged as draft_id={staged.draft_id} and NOT delivered. "
            f"Call deliver_draft(draft_id='{staged.draft_id}', to='<target>') "
            f"or discard_draft(draft_id='{staged.draft_id}') and finish with DONE."
        ),
    ]
    if authorized_target_keys:
        targets_hint = ", ".join(sorted(authorized_target_keys)[:10])
        recovery_lines.append(f"Authorized targets: {targets_hint}")
    return EgressFinalizationResult(
        action="violation",
        staged_draft_id=staged.draft_id,
        violation_reason=effective_reason,
        recovery_prompt="\n".join(recovery_lines),
    )


async def emit_execution_step_committed(
    *,
    database: Database,
    egress_gate: EgressGate,
    channel_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    causation_message_id: str | None = None,
    suppress_errors: bool = False,
) -> None:
    """Persist and publish a single execution step via ``auto_commit=True`` (once)."""
    try:
        async with database.session() as session:
            await egress_gate.emit_execution_step(
                session,
                channel_id=channel_id,
                thread_id=thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type=event_type,
                payload=payload,
                causation_message_id=causation_message_id,
                auto_commit=True,
            )
    except (FencingError, ConflictError):
        if not suppress_errors:
            raise


async def report_machine_lost(
    *,
    database: Database,
    egress_gate: EgressGate,
    telemetry: TelemetrySink | None,
    thread_id: str,
    channel_id: str | None,
    resource_group_id: str,
    namespace: str,
    fencing_token: int,
    turn_id: str,
    machine: Machine,
    alias: str,
    exc: Exception,
    causation_message_id: str | None = None,
) -> None:
    """Record ``machine_lost`` telemetry and emit a ``machine_lost`` ``ThreadEvent``."""
    if telemetry is not None:
        try:
            await telemetry.record_usage(
                metrics={
                    "event": "machine_lost",
                    "machine_id": machine.machine_id,
                    "backend_type": machine.backend_type,
                    "machine_owner_rg_id": machine.resource_group_id,
                    "resource_group_id": resource_group_id,
                    "namespace": namespace,
                    "thread_id": thread_id,
                }
            )
        except Exception:
            logger.warning("Failed to emit machine_lost telemetry", exc_info=True)

    if not channel_id:
        return
    try:
        async with database.session() as session:
            await egress_gate.emit_execution_step(
                session,
                channel_id=channel_id,
                thread_id=thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type="machine_lost",
                payload={
                    "machine_id": machine.machine_id,
                    "alias": alias,
                    "backend_type": machine.backend_type,
                    "message": str(exc),
                },
                causation_message_id=causation_message_id,
                auto_commit=True,
            )
    except Exception:
        logger.warning("Failed to record machine_lost ThreadEvent", exc_info=True)


__all__ = [
    "DeltaCoalescer",
    "EgressFinalizationResult",
    "emit_execution_step_committed",
    "finalize_turn_stream_filter",
    "publish_draft_reset",
    "publish_thinking_delta",
    "report_machine_lost",
    "touch_machine_last_used",
]
