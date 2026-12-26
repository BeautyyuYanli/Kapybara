# Sub-Proposal 1 (Slice 1 of 2): `Switchboard v1` Framework, `Priority × Timeline` Scheduler, and `Thread` <-> `Channel` Decoupling

Parent umbrella proposal:
- [261225-switchboard-v1-and-thread-trajectory.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261225-switchboard-v1-and-thread-trajectory.md)
Sibling follow-up proposal (Slice 2 of 2, executed immediately after Slice 1):
- [261225-02-faithful-thread-trajectory-and-rebuild.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261225-02-faithful-thread-trajectory-and-rebuild.md)
Authoritative updated design docs:
- [concepts.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/concepts.md), [01-runtime-and-storage.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/01-runtime-and-storage.md), [02-agent-loop.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/02-agent-loop.md), [03-egress-and-messaging.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/03-egress-and-messaging.md), [05-interfaces.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/05-interfaces.md), [06-transport-mcp-and-oar.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/06-transport-mcp-and-oar.md)

---

## 1. Slice 1 Scope and Boundary with Slice 2

This sub-proposal implements **Slice 1**: building the standalone **`Switchboard v1`** subsystem (`kaly.switchboard`), migrating PostgreSQL to the 18-table schema (`0005_switchboard_v1_and_trajectory.py`), plugging both **`Thread`** (as a Consumer & Replier Endpoint) and **`Channel`** (as an external Source Producer & `SwitchboardReplySink` via `kaly.channel_switchboard`) into `Switchboard v1`, removing all `Channel` coupling from `kaly.loop`, exposing the `/v3/switchboard/*` and `/v3/threads/{id}/{inbox,poll,withdraw}` APIs, and updating Kapy backend/frontend and test suites so 100% of checks pass.

**Explicit Slice 1 <-> Slice 2 Boundary**:
- **Included in Slice 1**:
  - Full 18-table Alembic migration `0005_switchboard_v1_and_trajectory.py` (including renaming `kaly_thread_checkpoints.last_transcript_event_seq` -> `last_folded_event_seq` and dropping obsolete `ix_kaly_tev_thread_transcript_seq` so Slice 2 needs zero schema migration).
  - Switching `Thread` inbound/outbound transcript records in `kaly_thread_events` from Channel-coupled `transcript_input` / `transcript_output` to `Switchboard v1`-pure **`input_ingested`** and **`reply_committed`** (carrying `source_id`, `inbox_seq`, `arrived_at`, `deferred_out_of_order`, `priority`, etc.), keeping baseline `rebuild_context_from_thread` working over `input_ingested` + `reply_committed`.
- **Deferred to Slice 2 ([261225-02-faithful-thread-trajectory-and-rebuild.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261225-02-faithful-thread-trajectory-and-rebuild.md))**:
  - Expanding `kaly_thread_events` to full step-level faithful trajectory capture (`context_injected`, `assistant_step` with full `thinking`/`thought_signature`/intermediate `text` across `pydantic_ai` and `oar`, full `tool_result` outputs + `policy_denied`/`cancelled` + `ArtifactStore` spill, `egress_held`, `turn_silent_done`), step-aware best-effort `rebuild_context_from_thread` degradation, and Kapy UI trajectory inspector upgrades.
  - **Important note on `design/`**: The official `design/` documents in the workspace have already been updated to the target architecture covering both Slice 1 and Slice 2. Slice 1 MUST NOT revert Slice 2's trajectory specifications in `design/`; only adjust `design/` if needed for factual Slice 1 wire/schema accuracy.

---

## 2. Storage Layer & Alembic Migration (`0005_switchboard_v1_and_trajectory.py`)

Update [models.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/models.py), [repositories.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/repositories.py), and add reversible migration `apps/kaly/server/migrations/versions/0005_switchboard_v1_and_trajectory.py` revising `0004_member_plane_and_callbacks`:

1. **Drop `kaly_inbox_deliveries` (`InboxDelivery`)** and replace with 3 `Switchboard v1` tables (18 tables total):
   - **`kaly_switchboard_endpoints` (`SwitchboardEndpoint`)**:
     - `endpoint_id: str` PK (canonical `"<consumer_kind>:<consumer_id>"`, e.g. `"thread:th_019..."`).
     - `namespace: str` (`TEXT NOT NULL DEFAULT 'default'`), `resource_group_id: str` (`FK kaly_resource_groups.resource_group_id`, `NOT NULL`).
     - `consumer_kind: str` (`TEXT NOT NULL`), `consumer_id: str` (`TEXT NOT NULL`), `uq_kaly_swep_consumer UNIQUE (consumer_kind, consumer_id)`.
     - `status: Literal["active", "retired"]` (`TEXT NOT NULL DEFAULT 'active'`), `protocol_version: Literal["v1"]` (`TEXT NOT NULL DEFAULT 'v1'`).
     - `last_inbox_seq: int` (`BIGINT NOT NULL DEFAULT 0`, `CHECK >= 0`), `max_consumed_inbox_seq: int` (`BIGINT NOT NULL DEFAULT 0`, `CHECK >= 0`).
     - `low_max_defer_seconds: int | None` (`INTEGER NULL`, `CHECK (low_max_defer_seconds IS NULL OR low_max_defer_seconds > 0)`).
     - `created_at: datetime`, `updated_at: datetime`, `retired_at: datetime | None`; index `ix_kaly_swep_rg_status (resource_group_id, status)`.
     - *(Migration `0005` backfills one `SwitchboardEndpoint` row for every existing `kaly_threads` row with `status = 'retired'` if `thread.status == 'archived'` else `'active'`, and backfills `kaly_switchboard_sources` for existing active `kaly_channel_members` where `actor_kind = 'thread'`.)*
   - **`kaly_switchboard_sources` (`SwitchboardSource`)**:
     - Composite PK `(endpoint_id, source_id)` (`endpoint_id FK kaly_switchboard_endpoints.endpoint_id ON DELETE CASCADE`).
     - `display_name: str | None`, `writable: bool` (`DEFAULT true`), `coalesce_low: bool` (`DEFAULT true`), `sink_kind: Literal["direct", "channel"]` (`DEFAULT 'direct'`), `sink_config_json: dict[str, Any]` (`JSONB NOT NULL DEFAULT '{}'`), `created_at`, `updated_at`.
   - **`kaly_switchboard_inbox` (`SwitchboardInboxItem`)**:
     - PK `inbox_id: str` (`new_id("inb")`), `endpoint_id: str` (`FK kaly_switchboard_endpoints.endpoint_id ON DELETE CASCADE`, `NOT NULL`).
     - `inbox_seq: int` (`BIGINT NOT NULL`, `CHECK > 0`, `uq_kaly_swinb_endpoint_seq UNIQUE (endpoint_id, inbox_seq)`).
     - `source_id: str` (`TEXT NOT NULL`), `priority: Literal["low", "normal", "high"]` (`TEXT NOT NULL DEFAULT 'normal'`).
     - `arrived_at: datetime` (`TIMESTAMPTZ NOT NULL`), `due_at: datetime | None` (`TIMESTAMPTZ NULL`).
     - `status: Literal["pending", "consumed", "withdrawn", "dropped"]` (`TEXT NOT NULL DEFAULT 'pending'`).
     - `idempotency_key: str | None` (partial unique `uq_kaly_swinb_endpoint_idem (endpoint_id, idempotency_key) WHERE idempotency_key IS NOT NULL`), `external_message_id: str | None` (partial index `ix_kaly_swinb_ext_msg (endpoint_id, external_message_id) WHERE external_message_id IS NOT NULL`).
     - `sender_label: str | None`, `body_text: str` (`DEFAULT ''`), `attachments_json: list[dict[str, Any]]` (`DEFAULT '[]'`), `metadata_json: dict[str, Any]` (`DEFAULT '{}'`), `sink_context_json: dict[str, Any]` (`DEFAULT '{}'`), `drop_reason: str | None`, `consumed_at: datetime | None`.
     - Partial indexes: `ix_kaly_swinb_pending_src_seq (endpoint_id, source_id, inbox_seq) WHERE status = 'pending'` and `ix_kaly_swinb_pending_due (endpoint_id, due_at, inbox_seq) WHERE status = 'pending'`.
2. **`kaly_channel_members` extensions**:
   - Add `wake_priority: Literal["normal", "high"]` (`TEXT NOT NULL DEFAULT 'normal'`, `ck_kaly_cm_wake_priority`) and `ambient_delivery: Literal["context_on_wake", "low", "none"]` (`TEXT NOT NULL DEFAULT 'context_on_wake'`, `ck_kaly_cm_ambient_delivery`).
3. **`kaly_thread_checkpoints` & `kaly_thread_events` schema alignment**:
   - Rename `kaly_thread_checkpoints.last_transcript_event_seq` -> `last_folded_event_seq` (updating check constraint `ck_kaly_chk_last_folded_seq_nonneg`).
   - Drop partial index `ix_kaly_tev_thread_transcript_seq` on `kaly_thread_events` (migration `0005` also normalizes any pre-existing `transcript_input` / `transcript_output` rows to `input_ingested` / `reply_committed` on upgrade and restores on downgrade).
4. **Lifecycle cascades**:
   - `create_thread` creates `SwitchboardEndpoint(endpoint_id=f"thread:{tid}", ...)` (plus optional initial `sources` and `low_max_defer_seconds`).
   - `archive_thread` retires `SwitchboardEndpoint(f"thread:{tid}")` (marking pending `kaly_switchboard_inbox` items `dropped(drop_reason="endpoint_retired")`).
   - `archive_channel` unbinds `"channel:<channel_id>"` from `kaly_switchboard_sources` (and marks pending `kaly_switchboard_inbox` items on that `source_id` `dropped(drop_reason="source_retired")`).
   - `retire_resource_group` retires owned `SwitchboardEndpoint`s and unbinds retired channels from cross-group `SwitchboardSource`s.
   - `purge_tombstoned_scope` purges `kaly_switchboard_endpoints` (cascading `sources` and `inbox`) for tombstoned scopes.

---

## 3. Standalone `Switchboard v1` Package (`apps/kaly/server/src/kaly/switchboard/`)

Implement `kaly/switchboard/{__init__,models,scheduler,egress,service}.py` (re-exported via `kaly.switchboard.v1` / `kaly.switchboard`) with **zero imports** of `kaly.loop`, `kaly.member`, or `kaly.egress.router`:

1. **`SwitchboardWakeHook` & `SwitchboardReplySink` Protocols**:
   - `SwitchboardWakeHook`: `on_schedule_updated(session, endpoint, *, has_immediate_work: bool, next_due_at: datetime | None, steer_running: bool, now: datetime) -> Awaitable[Sequence[PostCommitNotification]]`.
   - `SwitchboardReplySink`:
     - `on_delta(endpoint_id, source, *, stream_id, part_index, kind: "text_delta" | "reset" | "abort", text?, reason?) -> Awaitable[bool]`
     - `on_reply(session, endpoint_id, source, *, stream_id, content, sink_context, idempotency_key?, metadata?, expected_fencing_token?, now?) -> Awaitable[SwitchboardReplyReceipt]`
2. **`Priority × Timeline` Enqueue & 4-Law Dequeue Engine (`scheduler.py`)**:
   - **`enqueue`**: locks `SwitchboardEndpoint` (`409 endpoint_retired` if retired; `403 cross_namespace_forbidden` on namespace mismatch); if `source_id` is unbound, auto-binds a writable `direct` source **only** when `auto_bind_direct=True` (e.g. direct `/inbox` calls where `source_id` is not `"channel:*"`), otherwise raises `ForbiddenError(code="source_not_bound")`. Computes `inbox_seq = endpoint.last_inbox_seq + 1` and `due_at` (`arrived_at` for `high`/`normal`; `arrived_at + low_max_defer_seconds` or `None` for `low`), handles idempotent replay on `(endpoint_id, idempotency_key)`, persists `SwitchboardInboxItem`, and invokes `SwitchboardWakeHook` (`steer_running = (priority == "high")`).
   - **`withdraw`**: accepts `inbox_id` or `external_message_id` (with `message_id` accepted at HTTP schema layer as an alias for `external_message_id`), transitions matching `pending` rows to `withdrawn`, recomputes pending schedule, and invokes `SwitchboardWakeHook(..., steer_running=False)`.
   - **`trigger_poll`**: checks if `pending` items exist on `endpoint_id`; if so, invokes `SwitchboardWakeHook(..., has_immediate_work=True, next_due_at=None, steer_running=False)` returning `PollResult(woken=True, pending_low_count=...)`, else `woken=False`.
   - **`claim_mid_run_steer(session, endpoint_id, *, now)`**:
     - Queries `pending` items with `priority == "high"`. If none, returns `None`.
     - Orders distinct `source_id`s by `min(high.inbox_seq) ASC`; for each such `source_id`, selects **all** `pending` items (`low`, `normal`, `high`) on that `source_id` with `inbox_seq <= max_high_seq(source_id)` in `inbox_seq ASC` order (**Law 2 Causal Prefix Promotion**).
     - Marks selected items `consumed`, compares each item's `inbox_seq` against `prior_max = endpoint.max_consumed_inbox_seq` (**Law 1 & 4 `deferred_out_of_order`**), advances `endpoint.max_consumed_inbox_seq`, and formats prompt blocks.
   - **`claim_next_run_batch(session, endpoint_id, *, allow_undue_low: bool, now)`**:
     - **Tier A (Due Work)**: finds all `source_id`s having at least one `pending` item where `priority in ("high", "normal") or (due_at is not None and due_at <= effective_now)`. Picks **1 `source_id`** ordered by `(has_pending_high DESC, min_due_at ASC, min_inbox_seq ASC)` and consumes all `pending` items on that `source_id` with `inbox_seq <= max_due_inbox_seq(source_id)` in `inbox_seq ASC` order.
     - **Tier B (Undue `low` Continuation — only when Tier A is empty and `allow_undue_low=True`)**: picks **1 `source_id`** having `pending` `low` items ordered by `min(inbox_seq) ASC`. Loads `SwitchboardSource(endpoint_id, source_id)`: if `coalesce_low` is `True` (default), consumes all currently pending `low` items on that `source_id` in `inbox_seq ASC` order; if `coalesce_low` is `False`, consumes strictly `LIMIT 1` oldest `low` item (`inbox_seq ASC`).
     - Recomputes remaining schedule (`has_immediate_work`, `next_due_at`) on `endpoint`.
3. **`SwitchboardEgressGate` & `DirectSwitchboardSink` (`egress.py`)**:
   - Generalized 4-state `SourceStreamFilter` (`@to: <source_id>` / single-writable-source `default_source_id` / `DONE` / `VIOLATION_HOLD` `StagedDraft`) and `SwitchboardEgressGate` (`emit_text_delta`, `reset_draft`, `abort_turn`, `deliver_draft`, `reply`, `commit_chat_message`).
   - `DirectSwitchboardSink` (`sink_kind="direct"`): publishes `ephemeral_delta` (`source_id`, `stream_id`, `delta`) and durable `switchboard_reply` notifications to `thread_events_key` / `ActorCallbackSink`.

---

## 4. `Channel` Adapter (`kaly/channel_switchboard.py`) and `Thread` Loop Decoupling (`kaly/loop/`)

1. **`ChannelSwitchboardAdapter` & `ChannelSwitchboardSink` (`apps/kaly/server/src/kaly/channel_switchboard.py`)**:
   - Hooked into `repositories.upsert_channel_member`, `remove_channel_member`, `archive_channel`, and `MessageRouter.deliver`:
     - Membership upsert/remove/archive syncs `SwitchboardSource(endpoint_id=f"thread:{tid}", source_id=f"channel:{cid}", writable=role in WRITABLE_CHANNEL_ROLES, coalesce_low=True, sink_kind="channel", sink_config_json={"channel_id": cid})`.
     - `POST /v3/member/channels/{id}/messages` & `packages/kaly_member` (`MemberSendMessageRequest`, `MemberClient.send_message`, `MessageContext.reply`, `stream_reply`) accept optional `priority_hint: Literal["low", "normal", "high"] | None = None`:
       - Effective wake priority for `"thread:<tid>" in woken_members`: if `priority_hint == "low"`, `"low"`; if `priority_hint == "high"` and `(sender_kind == "user" or sender_member.role == "moderator")`, `"high"`; otherwise `member.wake_priority` (`"normal" | "high"`).
       - When `"thread:<tid>" in woken_members`: if `member.ambient_delivery == "context_on_wake"`, queries unread non-self `ChannelMessage`s on `cid` (`member.last_consumed_seq < seq < msg.seq`), enqueues them in ascending `seq` order as `priority="low"` items on `source_id = f"channel:{cid}"`, then enqueues `msg` at `effective_priority` (carrying `sink_context_json={"channel_id": cid, "trigger_message_id": msg.message_id, "trigger_from_kind": msg.from_kind, "hop_count": msg.hop_count}`), and advances `member.last_consumed_seq = msg.seq`.
       - When `"thread:<tid>" not in woken_members` and `member.ambient_delivery == "low"`: enqueues `msg` as `priority="low"` on `source_id = f"channel:{cid}"` and advances `member.last_consumed_seq = msg.seq`.
     - `ChannelSwitchboardSink`: forwards `on_delta` to `publish_channel_delta` and `on_reply` to `ChannelMemberService.send_message` (applying `min_hop_count = trigger_hop + 1`, auto-filling `reply_to = trigger_message_id` only when `trigger_from_kind == "user"`, and recording `auto_wake_blocked` when `result.blocked_members` is non-empty).
2. **`Thread` Loop, Intra-Lease Continuation & Core Tool Slimming (`kaly/loop/`, `transport/runtime_mcp.py`)**:
   - Remove all `Channel`, `ChannelMember`, `ChannelMessage`, `ChannelMemberService`, and `MessageRouter` imports from `kaly/loop/*` and `kaly/transport/runtime_mcp.py`.
   - `ThreadWakeHook`: maps `SwitchboardWakeHook` onto `kaly_threads.(has_pending_work, next_wake_at, wake_requested_at)` (`has_pending_work = has_immediate_work or (next_due_at is not None)`, `next_wake_at = None if has_immediate_work else next_due_at`) and queues post-commit `WAKE_CHANNEL` (when `has_immediate_work` and `thread.status in ("idle", "interrupted")`) or `thread_control_key(tid)` `"steer"` (when `steer_running` and `thread.status == "running"`).
   - **Intra-lease continuation loop** in `ThreadLoopRunner.run_turn` (spanning both `pydantic_ai` and `oar` runs):
     - First run in a claimed lease calls `claim_next_run_batch(..., allow_undue_low=explicit_poll_triggered)` (Wait: if woken by `next_wake_at <= now` due to aged `low`, those items already have `due_at <= now` and enter `Tier A` automatically! And if woken by explicit `/poll`, `trigger_poll` marks a poll flag or `claim_next_run_batch(..., allow_undue_low=True)` drains `Tier B`!). Specifically, calling `claim_next_run_batch(..., allow_undue_low=True)` whenever a lease is claimed or continues cleanly satisfies BOTH: `Tier A` always runs first if non-empty, and if `Tier A` is empty (explicit `/poll` or post-run continuation), `Tier B` runs!
     - After each clean run completion (`completed`), before releasing the lease: if `runs_in_lease < max_contiguous_runs_per_lease` (default `10`) and not `drain_event.is_set()` and no cancel/revocation signal is pending, renews the lease and checks `claim_next_run_batch(..., allow_undue_low=True)` to continue seamlessly (draining queued `Tier A` or post-run `Tier B` `low` items); if `runs_in_lease >= max_contiguous_runs_per_lease` while items remain, releases lease with `has_pending_work=True, next_wake_at=now` + `WAKE_CHANNEL` for fair multi-thread scheduling.
   - Core runtime tools (`tools.py` & `runtime_mcp.py`): replace `reply_to(channel_id, ...)` / `deliver_draft(draft_id, channel_id, ...)` with `reply(source_id, content, attachments=[])`, `deliver_draft(draft_id, source_id)`, `discard_draft(draft_id)`, and `list_sources()`. Remove `list_joined_channels`, `list_channel_members`, `read_channel_messages`, and `search_channel_messages`.
   - Record `input_ingested` and `reply_committed` events in `kaly_thread_events` and project them in `rebuild_context_from_thread` (`last_folded_event_seq`).

---

## 5. Gateway Routes, Kapy Backend/Frontend, and Verification

- **Gateway Control Plane (`apps/kaly/server/src/kaly/gateway/`)**:
  - New `routes_switchboard.py` mounted under `/v3/switchboard`:
    - `GET /v3/switchboard/endpoints/{endpoint_id}` & `PATCH /v3/switchboard/endpoints/{endpoint_id}` (`low_max_defer_seconds`)
    - `POST /v3/switchboard/endpoints/{endpoint_id}/sources` & `DELETE /v3/switchboard/endpoints/{endpoint_id}/sources?source_id=...`
    - `POST /v3/switchboard/endpoints/{endpoint_id}/inbox`
    - `POST /v3/switchboard/endpoints/{endpoint_id}/poll`
    - `POST /v3/switchboard/endpoints/{endpoint_id}/withdraw` (accepting `inbox_id`, `external_message_id`, or `message_id`)
  - Extend `routes_threads.py`: `POST /v3/threads` (`low_max_defer_seconds`, `sources`, extended `channel_memberships`), `GET /v3/threads/{id}` (`low_max_defer_seconds`, `sources`), `POST /v3/threads/{id}/inbox`, `POST /v3/threads/{id}/poll`, and `POST /v3/threads/{id}/withdraw`.
  - Extend `routes_channels.py` & `routes_member.py`: `wake_priority` & `ambient_delivery` on `ChannelMember` schemas/responses, and `priority_hint` on `MemberSendMessageRequest`.
- **Kapy Backend & Frontend (`apps/kapy/`)**:
  - Proxy `/api/switchboard/*` and `/api/threads/{id}/{inbox,poll,withdraw}` in `kapy-backend`; forward optional `priority_hint` in `POST /api/channels/{id}/deliver`; keep zero `kaly` imports in `kapy-backend`.
  - Update `apps/kapy/frontend` (`types.ts`, `http.ts`, `helpers.ts`, `ThreadInspector.vue`, `AddMemberModal.vue`) for `sources`, `wake_priority` / `ambient_delivery`, and `input_ingested` / `reply_committed` event types.
- **Verification Requirements**:
  - Static AST isolation tests verifying `kaly/switchboard/` has zero imports of `kaly.loop` / `kaly.member` / `kaly.egress.router`, and `kaly/loop/` has zero imports of `Channel` / `ChannelMember` / `ChannelMessage` / `ChannelMemberService` / `MessageRouter`.
  - Full test matrix green: `apps/kaly/server/tests` (including reversible `0004 -> 0005 -> 0004 -> head` migration test, 4-law `Priority × Timeline` tests covering intra-source causal prefix promotion on `normal` & mid-run `high` steer, `due_at` deadline aging preventing starvation, post-run `Tier B` `coalesce_low=True` vs `coalesce_low=False` `LIMIT 1` continuation & `normal`/`high` preemption, `DEFERRED` dual-timestamp framing, and zero-`Channel` direct `Thread` mode), `packages/kaly_member/tests`, `apps/kapy/backend/tests`, `packages/kapy_integration/tests`, `apps/kapy/frontend` (`type-check`, `test:unit`, `build`), `ruff`, and `pyrefly`.
