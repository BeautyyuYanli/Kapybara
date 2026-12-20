"""Internal streaming delta coalescer, ephemeral frame, and machine-lifecycle helpers."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from kaly.egress.gate import EgressGate, FirstLineFilterState, TurnStreamFilter
from kaly.egress.router import publish_notifications_best_effort
from kaly.spi.protocols import TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.models import ChannelMessage, Machine, Thread
from kaly.storage.redis import RedisClient, thread_events_key

from .checkpoint import IngestDeliveriesResult, ingest_inbox_deliveries

logger = logging.getLogger(__name__)


class DeltaCoalescer:
    """Coalesce authorized text deltas and resolve the target Channel dynamically on flush."""

    def __init__(
        self,
        *,
        egress_gate: EgressGate,
        channel_id_resolver: Callable[[], str | None],
        thread_id: str,
        turn_id: str,
        flush_interval_seconds: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> None:
        self._egress_gate = egress_gate
        self._channel_id_resolver = channel_id_resolver
        self._thread_id = thread_id
        self._turn_id = turn_id
        self._interval = max(0.01, flush_interval_seconds)
        self._max_chars = max(1, flush_max_chars)
        self._buf: list[str] = []
        self._buffered_chars = 0
        # Start at 0.0 so the first authorized text delta flushes immediately (0ms TTFT
        # and instant Channel registration in EgressGate before any rapid abort_turn).
        self._last_flush = 0.0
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
        channel_id = self._channel_id_resolver()
        joined = "".join(self._buf)
        self._buf.clear()
        self._buffered_chars = 0
        self._last_flush = now
        if not channel_id:
            return
        self._emitted_any = True
        await self._egress_gate.emit_text_delta(
            channel_id,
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
    """Publish an ephemeral ``thinking_delta`` strictly onto ``thread_events_key(thread_id)``."""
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
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    min_hop_count: int = 0,
    trigger_messages_by_channel: Mapping[str, ChannelMessage] | None = None,
    namespace: str | None = None,
    coalescer: DeltaCoalescer | None = None,
    authorized_channel_ids: Sequence[str] | None = None,
) -> EgressFinalizationResult:
    """Flush ``stream_filter``, commit authorized text, suppress ``DONE``, or stage a draft."""
    tail = stream_filter.finish()
    if coalescer is not None:
        if tail:
            await coalescer.append(tail)
        await coalescer.flush(force=True)
    elif tail and stream_filter.target_channel_id is not None:
        await egress_gate.emit_text_delta(
            stream_filter.target_channel_id, thread_id, turn_id, tail
        )

    if stream_filter.state == FirstLineFilterState.STREAMING_AUTHORIZED:
        target_channel_id = stream_filter.target_channel_id
        assert target_channel_id is not None
        trigger_msg = (
            trigger_messages_by_channel.get(target_channel_id)
            if trigger_messages_by_channel is not None
            else None
        )
        async with database.session() as session:
            commit_res = await egress_gate.commit_chat_message(
                session,
                target_channel_id=target_channel_id,
                thread_id=thread_id,
                turn_id=turn_id,
                expected_token=fencing_token,
                content=stream_filter.body,
                trigger_message=trigger_msg,
                min_hop_count=min_hop_count,
                namespace=namespace,
                auto_commit=True,
            )
        return EgressFinalizationResult(
            action="committed",
            committed_message_id=commit_res.message.message_id,
        )

    if stream_filter.state == FirstLineFilterState.SILENT_SUPPRESS:
        return EgressFinalizationResult(action="suppressed")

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
            f"Call deliver_draft(draft_id='{staged.draft_id}', channel_id='<id>') "
            f"or discard_draft(draft_id='{staged.draft_id}') and finish with DONE."
        ),
    ]
    if authorized_channel_ids:
        targets_hint = ", ".join(sorted(authorized_channel_ids)[:10])
        recovery_lines.append(f"Authorized channel IDs: {targets_hint}")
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
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    origin_channel_id: str | None = None,
    causation_message_id: str | None = None,
    suppress_errors: bool = False,
) -> None:
    """Persist and publish a single execution step via ``auto_commit=True`` (once)."""
    try:
        async with database.session() as session:
            await egress_gate.emit_execution_step(
                session,
                thread_id=thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type=event_type,
                payload=payload,
                origin_channel_id=origin_channel_id,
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
    resource_group_id: str,
    namespace: str,
    fencing_token: int,
    turn_id: str,
    machine: Machine,
    alias: str | None,
    exc: Exception,
    origin_channel_id: str | None = None,
    causation_message_id: str | None = None,
) -> None:
    """Record ``machine_lost`` telemetry and always persist a ``machine_lost`` ``ThreadEvent``.

    Always publishes ``live_event`` to ``thread_events_key(thread_id)``, fanning out
    ``execution_step`` to ``channel_stream_key(origin_channel_id)`` only when
    ``origin_channel_id is not None``.
    """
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

    try:
        async with database.session() as session:
            await egress_gate.emit_execution_step(
                session,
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
                origin_channel_id=origin_channel_id,
                causation_message_id=causation_message_id,
                auto_commit=True,
            )
    except Exception:
        logger.warning("Failed to record machine_lost ThreadEvent", exc_info=True)


async def drain_mid_turn_inbox(
    *,
    database: Database,
    redis: RedisClient | None,
    thread: Thread,
    fencing_token: int,
    turn_id: str,
) -> IngestDeliveriesResult:
    """Drain pending FIFO inbox deliveries mid-turn via shared ingestion."""
    async with database.session() as session:
        ingest_res = await ingest_inbox_deliveries(
            session,
            thread=thread,
            expected_token=fencing_token,
            turn_id=turn_id,
        )
        await session.commit()
    if ingest_res.post_commit_events:
        await publish_notifications_best_effort(redis, ingest_res.post_commit_events)
    return ingest_res


__all__ = [
    "DeltaCoalescer",
    "EgressFinalizationResult",
    "drain_mid_turn_inbox",
    "emit_execution_step_committed",
    "finalize_turn_stream_filter",
    "publish_thinking_delta",
    "report_machine_lost",
    "touch_machine_last_used",
]
