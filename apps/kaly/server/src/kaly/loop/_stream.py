"""Internal streaming delta coalescer, Switchboard egress, and machine-lifecycle helpers.

Isolation invariant:
- Zero imports of ``Channel``, ``ChannelMember``, ``ChannelMessage``,
  ``ChannelMemberService``, ``MessageRouter``, or ``kaly.egress``.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from kaly.spi.protocols import TelemetrySink
from kaly.storage import repositories
from kaly.storage.db import Database
from kaly.storage.errors import ConflictError, FencingError
from kaly.storage.models import Machine, SwitchboardSource, ThreadEvent, serialize_thread_event
from kaly.storage.redis import (
    PostCommitNotification,
    RedisClient,
    publish_notifications_best_effort,
    thread_events_key,
)
from kaly.switchboard.egress import (
    FirstLineFilterState,
    SourceStreamFilter,
    SwitchboardEgressGate,
)
from kaly.switchboard.models import SwitchboardReplyReceipt
from kaly.switchboard.service import SwitchboardService

from .checkpoint import (
    IngestBatchResult,
    build_thread_live_notification,
    claim_and_record_mid_run_steer,
)

logger = logging.getLogger(__name__)


class DeltaCoalescer:
    """Coalesce authorized text deltas and resolve the target Switchboard source on flush."""

    def __init__(
        self,
        *,
        egress_gate: SwitchboardEgressGate,
        endpoint_id: str,
        source_resolver: Callable[[], SwitchboardSource | None],
        stream_id: str,
        flush_interval_seconds: float = 0.08,
        flush_max_chars: int = 4096,
    ) -> None:
        self._egress_gate = egress_gate
        self._endpoint_id = endpoint_id
        self._source_resolver = source_resolver
        self._stream_id = stream_id
        self._interval = max(0.01, flush_interval_seconds)
        self._max_chars = max(1, flush_max_chars)
        self._buf: list[str] = []
        self._buffered_chars = 0
        # Start at 0.0 so the first authorized text delta flushes immediately (0ms TTFT
        # and instant source registration in SwitchboardEgressGate before any rapid abort_turn).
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
        source = self._source_resolver()
        joined = "".join(self._buf)
        self._buf.clear()
        self._buffered_chars = 0
        self._last_flush = now
        if source is None:
            return
        self._emitted_any = True
        await self._egress_gate.emit_text_delta(
            self._endpoint_id,
            source,
            self._stream_id,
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
    """Outcome of finalizing a ``SourceStreamFilter`` against ``SwitchboardEgressGate``."""

    action: Literal["committed", "suppressed", "violation"]
    committed_message_id: str | None = None
    target_source_id: str | None = None
    staged_draft_id: str | None = None
    violation_reason: str | None = None
    recovery_prompt: str | None = None


async def commit_and_record_reply(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    redis: RedisClient | None = None,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    source_id: str,
    method: Literal["stream", "reply_tool", "deliver_draft"],
    commit_fn: Callable[[AsyncSession], Awaitable[SwitchboardReplyReceipt]],
    attachments: Sequence[Mapping[str, Any]] = (),
    draft_id: str | None = None,
    fallback_text: str | None = None,
) -> SwitchboardReplyReceipt:
    """Commit one reply + ``reply_committed`` ``ThreadEvent`` atomically, then publish."""
    attachments_list = [dict(a) for a in attachments]
    async with database.session() as session:
        receipt = await commit_fn(session)
        committed_text = (
            receipt.committed_text
            if receipt.committed_text or fallback_text is None
            else fallback_text
        )
        payload: dict[str, Any] = {
            "turn_id": turn_id,
            "source_id": source_id,
            "method": method,
            "text": committed_text,
            "attachments": attachments_list,
            "external_message_id": receipt.external_message_id,
            "receipt": dict(receipt.details),
        }
        if draft_id is not None:
            payload["draft_id"] = draft_id
        reply_ev = await repositories.append_thread_event(
            session,
            thread_id=thread_id,
            expected_token=fencing_token,
            event_type="reply_committed",
            turn_id=turn_id,
            causation_message_id=receipt.external_message_id,
            payload_json=payload,
        )
        await session.commit()
    await egress_gate.publish_receipt(receipt)
    publish_redis = redis if redis is not None else egress_gate.redis
    await publish_notifications_best_effort(
        publish_redis,
        [build_thread_live_notification(reply_ev, turn_id=turn_id)],
    )
    return receipt


async def finalize_source_stream_filter(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    stream_filter: SourceStreamFilter,
    endpoint_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    sources_by_id: Mapping[str, SwitchboardSource],
    sink_context_builder: Callable[[str], Mapping[str, Any]],
    coalescer: DeltaCoalescer | None = None,
    authorized_source_ids: Sequence[str] | None = None,
    step: int | None = None,
    origin_source: SwitchboardSource | None = None,
    causation_message_id: str | None = None,
) -> EgressFinalizationResult:
    """Flush ``stream_filter``, commit authorized text + ``reply_committed``, or stage draft.

    Persists faithful egress trajectory facts:
    - ``reply_committed`` on ``STREAMING_AUTHORIZED``;
    - ``turn_silent_done`` on ``SILENT_SUPPRESS``;
    - ``egress_held`` on ``VIOLATION_HOLD`` before returning the recovery prompt.
    """
    tail = stream_filter.finish()
    if coalescer is not None:
        if tail:
            await coalescer.append(tail)
        await coalescer.flush(force=True)
    elif tail and stream_filter.target_source_id is not None:
        target_src = sources_by_id.get(stream_filter.target_source_id)
        if target_src is not None:
            await egress_gate.emit_text_delta(endpoint_id, target_src, turn_id, tail)

    if stream_filter.state == FirstLineFilterState.STREAMING_AUTHORIZED:
        target_source_id = stream_filter.target_source_id
        assert target_source_id is not None
        receipt = await commit_and_record_reply(
            database=database,
            egress_gate=egress_gate,
            thread_id=thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            source_id=target_source_id,
            method="stream",
            fallback_text=stream_filter.body,
            commit_fn=lambda session: egress_gate.commit_chat_message(
                session,
                endpoint_id=endpoint_id,
                source_id=target_source_id,
                stream_id=turn_id,
                content=stream_filter.body,
                sink_context=sink_context_builder(target_source_id),
                expected_fencing_token=fencing_token,
                auto_commit=False,
            ),
        )
        return EgressFinalizationResult(
            action="committed",
            committed_message_id=receipt.external_message_id,
            target_source_id=target_source_id,
        )

    if stream_filter.state == FirstLineFilterState.SILENT_SUPPRESS:
        silent_payload: dict[str, Any] = {"turn_id": turn_id, "step": step}
        await emit_execution_step_committed(
            database=database,
            egress_gate=egress_gate,
            endpoint_id=endpoint_id,
            thread_id=thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            event_type="turn_silent_done",
            payload=silent_payload,
            origin_source=origin_source,
            causation_message_id=causation_message_id,
        )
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
    held_payload: dict[str, Any] = {
        "turn_id": turn_id,
        "draft_id": staged.draft_id,
        "reason": effective_reason,
        "held_text": stream_filter.held_content,
    }
    if step is not None:
        held_payload["step"] = step
    await emit_execution_step_committed(
        database=database,
        egress_gate=egress_gate,
        endpoint_id=endpoint_id,
        thread_id=thread_id,
        fencing_token=fencing_token,
        turn_id=turn_id,
        event_type="egress_held",
        payload=held_payload,
        origin_source=origin_source,
        causation_message_id=causation_message_id,
    )
    recovery_lines = [
        "[system:egress_recovery]",
        (
            f"Your previous response lacked a valid addressing header "
            f"(reason: {effective_reason}). "
            f"It was staged as draft_id={staged.draft_id} and NOT delivered. "
            f"Call deliver_draft(draft_id='{staged.draft_id}', source_id='<id>') "
            f"or discard_draft(draft_id='{staged.draft_id}') and finish with DONE."
        ),
    ]
    if authorized_source_ids:
        targets_hint = ", ".join(sorted(authorized_source_ids)[:10])
        recovery_lines.append(f"Authorized source IDs: {targets_hint}")
    return EgressFinalizationResult(
        action="violation",
        staged_draft_id=staged.draft_id,
        violation_reason=effective_reason,
        recovery_prompt="\n".join(recovery_lines),
    )


async def append_and_build_execution_step(
    session: AsyncSession,
    *,
    egress_gate: SwitchboardEgressGate,
    endpoint_id: str,
    thread_id: str,
    expected_token: int,
    turn_id: str,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    origin_source: SwitchboardSource | None = None,
    causation_message_id: str | None = None,
    now: datetime | None = None,
) -> tuple[ThreadEvent, tuple[PostCommitNotification, ...]]:
    """Append a fenced ``ThreadEvent`` and assemble Thread + optional sink notifications."""
    event = await repositories.append_thread_event(
        session,
        thread_id=thread_id,
        expected_token=expected_token,
        event_type=event_type,
        payload_json=payload,
        turn_id=turn_id,
        causation_message_id=causation_message_id,
        now=now,
    )
    event_dict = serialize_thread_event(event)
    notifications: list[PostCommitNotification] = [
        build_thread_live_notification(event, turn_id=turn_id)
    ]
    notifications.extend(
        egress_gate.build_execution_step_notifications(
            endpoint_id,
            origin_source,
            event_dict=event_dict,
            thread_seq=event.seq,
            turn_id=turn_id,
            causation_message_id=causation_message_id,
        )
    )
    return event, tuple(notifications)


async def emit_execution_step_committed(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    endpoint_id: str,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    origin_source: SwitchboardSource | None = None,
    causation_message_id: str | None = None,
    suppress_errors: bool = False,
) -> None:
    """Persist and publish a single execution step in its own committed transaction."""
    try:
        async with database.session() as session:
            _ev, notes = await append_and_build_execution_step(
                session,
                egress_gate=egress_gate,
                endpoint_id=endpoint_id,
                thread_id=thread_id,
                expected_token=fencing_token,
                turn_id=turn_id,
                event_type=event_type,
                payload=payload,
                origin_source=origin_source,
                causation_message_id=causation_message_id,
            )
            await session.commit()
        await publish_notifications_best_effort(egress_gate.redis, notes)
    except (FencingError, ConflictError):
        if not suppress_errors:
            raise


async def report_machine_lost(
    *,
    database: Database,
    egress_gate: SwitchboardEgressGate,
    telemetry: TelemetrySink | None,
    endpoint_id: str,
    thread_id: str,
    resource_group_id: str,
    namespace: str,
    fencing_token: int,
    turn_id: str,
    machine: Machine,
    alias: str | None,
    exc: Exception,
    origin_source: SwitchboardSource | None = None,
    causation_message_id: str | None = None,
) -> None:
    """Record ``machine_lost`` telemetry and persist a ``machine_lost`` ``ThreadEvent``."""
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
        await emit_execution_step_committed(
            database=database,
            egress_gate=egress_gate,
            endpoint_id=endpoint_id,
            thread_id=thread_id,
            fencing_token=fencing_token,
            turn_id=turn_id,
            event_type="machine_lost",
            payload={
                "machine_id": machine.machine_id,
                "alias": alias,
                "backend_type": machine.backend_type,
                "message": str(exc),
            },
            origin_source=origin_source,
            causation_message_id=causation_message_id,
            suppress_errors=False,
        )
    except Exception:
        logger.warning("Failed to record machine_lost ThreadEvent", exc_info=True)


async def drain_mid_run_steer(
    *,
    database: Database,
    redis: RedisClient | None,
    switchboard: SwitchboardService,
    thread_id: str,
    fencing_token: int,
    turn_id: str,
) -> list[IngestBatchResult]:
    """Claim pending ``high`` mid-run steer batches (Law 2) and publish ``input_ingested``."""
    async with database.session() as session:
        results = await claim_and_record_mid_run_steer(
            session,
            switchboard=switchboard,
            thread_id=thread_id,
            expected_token=fencing_token,
            turn_id=turn_id,
        )
        await session.commit()
    notes: list[PostCommitNotification] = []
    for res in results:
        notes.extend(res.post_commit_events)
    if notes:
        await publish_notifications_best_effort(redis, notes)
    return results


__all__ = [
    "DeltaCoalescer",
    "EgressFinalizationResult",
    "append_and_build_execution_step",
    "commit_and_record_reply",
    "drain_mid_run_steer",
    "emit_execution_step_committed",
    "finalize_source_stream_filter",
    "publish_thinking_delta",
    "report_machine_lost",
    "touch_machine_last_used",
]
