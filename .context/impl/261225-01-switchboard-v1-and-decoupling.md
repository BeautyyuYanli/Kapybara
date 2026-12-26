# Switchboard v1 Framework, Priority × Timeline Scheduler, and Thread–Channel Decoupling (Slice 1)

## Interfaces and Contracts

### Kaly Control Plane HTTP (`/v3/switchboard/*`, `/v3/threads/*`, `/v3/channels/*`)

- **Switchboard v1 Control Plane (`/v3/switchboard/endpoints/{endpoint_id}`)** — new authenticated Control Plane surface managing generic Switchboard endpoints (for Threads, `endpoint_id = "thread:<thread_id>"`):
  - `GET /v3/switchboard/endpoints/{endpoint_id}`: returns endpoint state (`endpoint_id`, `namespace`, `resource_group_id`, `consumer_kind`, `consumer_id`, `status`, `protocol_version`, `last_inbox_seq`, `max_consumed_inbox_seq`, `low_max_defer_seconds`, timestamps) and bound `sources` ordered by `(created_at ASC, source_id ASC)`. Returns `404` when missing and `410` when tombstoned.
  - `PATCH /v3/switchboard/endpoints/{endpoint_id}`: accepts `{"low_max_defer_seconds": int | null}` (`> 0` or `null`; invalid values return `400 invalid_defer_seconds`). Rejects retired endpoints with `409 endpoint_retired`, including on an empty `{}` body.
  - `POST /v3/switchboard/endpoints/{endpoint_id}/sources`: idempotently binds or updates a `SwitchboardSource` (`source_id`, `display_name`, `writable`, `coalesce_low`, `sink_kind`, `sink_config`). Rejects empty or whitespace-containing `source_id` (`400 invalid_source_id`), new `channel:*` prefixes (`400 invalid_source_id`), and `sink_kind="channel"` on direct bindings (`400 invalid_sink_kind`). Updating an already-bound `channel:*` source updates `display_name` and `coalesce_low` while preserving `sink_kind` and `writable`.
  - `DELETE /v3/switchboard/endpoints/{endpoint_id}/sources?source_id=...`: unbinds a direct source, marks its pending inbox items `dropped(drop_reason="source_unbound")`, and resynchronizes endpoint wake state. Rejects `channel:*` sources with `400 invalid_source_id` (channel sources are detached via Channel membership routes).
  - `POST /v3/switchboard/endpoints/{endpoint_id}/inbox`: enqueues an inbox item (`source_id`, default `"direct:default"`; `priority`: `"low" | "normal" | "high"`, default `"normal"`; `content`: string or `{text, attachments}`; optional `sender`, `idempotency_key`, `external_message_id`, `metadata`). Returns the serialized inbox item plus `"created": bool`. Auto-binds an unbound `direct:*` source as writable `sink_kind="direct"`; other unbound sources (including `channel:*`) fail closed with `403 source_not_bound`. Retired endpoints return `409 endpoint_retired`; namespace mismatches return `403 cross_namespace_forbidden`; idempotent replay on `(endpoint_id, idempotency_key)` returns `created: false` without allocating a new `inbox_seq` or firing wake hooks.
  - `POST /v3/switchboard/endpoints/{endpoint_id}/poll`: wakes an active endpoint when pending work exists so undue `low` items (`Tier B`) can be drained; returns `{endpoint_id, woken, pending_low_count}` (`woken: false` when empty).
  - `POST /v3/switchboard/endpoints/{endpoint_id}/withdraw`: withdraws matching `pending` items by `inbox_id`, `external_message_id`, or alias `message_id` (at least one required; `422` otherwise), returning `{endpoint_id, inbox_id, external_message_id, withdrawn_count}` and resynchronizing wake state.
- **Thread Control Plane (`/v3/threads/*`)**:
  - `POST /v3/threads` accepts optional `low_max_defer_seconds`, `sources` (direct sources only; same validation rules as `POST /v3/switchboard/endpoints/{id}/sources`), and per-membership `wake_priority` / `ambient_delivery` inside `channel_memberships`.
  - `GET /v3/threads/{thread_id}` and `GET /v3/resource-groups/{group_id}/threads` include `low_max_defer_seconds` and `sources` (ordered by `(created_at ASC, source_id ASC)`).
  - `GET /v3/threads/{thread_id}/events` adds optional `turn_id` query filtering.
  - New convenience aliases `POST /v3/threads/{thread_id}/inbox` and `POST /v3/threads/{thread_id}/poll` delegate directly to `endpoint_id = "thread:<thread_id>"`, and `POST /v3/threads/{thread_id}/withdraw` accepts `inbox_id`, `external_message_id`, or `message_id`.
- **Channel Control Plane (`/v3/channels/*`)**:
  - `POST /v3/channels` and `POST /v3/channels/{channel_id}/members` accept optional `wake_priority` (`"normal" | "high"`) and `ambient_delivery` (`"context_on_wake" | "low" | "none"`). Omitted fields default to `"normal"` / `"context_on_wake"` on insert and preserve existing values on conflict upsert. Responses expose both fields on every member entry.

### Member Plane HTTP, `kaly_member` SDK, and WebSocket Streaming

- **Member Plane (`POST /v3/member/channels/{channel_id}/messages`) & `kaly_member` SDK**:
  - `MemberSendMessageRequest`, `MemberClient.send_message`, `MessageContext.reply`, `MessageContext.stream_reply`, and `DeltaCoalescer` accept optional `priority_hint: Literal["low", "normal", "high"] | None = None` (`PriorityHint` exported from `kaly_member`).
  - Effective wake priority for a woken `thread` member resolves as: `"low"` whenever `priority_hint == "low"`; `"high"` when `priority_hint == "high"` and the sender is `user` or a channel `moderator` (non-moderator bots/threads cannot escalate); otherwise the target member's configured `wake_priority` (`"normal" | "high"`).
- **WebSocket (`WS /v3/stream`) & `ThreadEvent` Wire Shape**:
  - `ThreadEvent` payloads are serialized uniformly with 8 keys (`event_id`, `thread_id`, `seq`, `turn_id`, `causation_message_id`, `event_type`, `payload`, `created_at`) across HTTP pagination, WS `replay_event`, live WS `live_event`, and channel `execution_step` frames.
  - On `target.kind == "thread"` subscriptions, direct-source streaming deltas arrive as `type: "ephemeral_delta"` carrying `endpoint_id`, `source_id`, and `stream_id`, and committed direct-source replies arrive as `type: "switchboard_reply"` (also emitted to `ActorCallbackSink` when configured). No separate `switchboard_delta` frame type exists.
  - Channel `execution_step` fan-out suppresses private Switchboard/transcript events (`input_ingested`, `reply_committed`, and legacy `transcript_*`).

### Agent-Facing Runtime Tools (`Native Tools` and `/mcp/runtime`)

- **Breaking runtime tool surface change**:
  - Replaced channel-specific reply tools with Switchboard-native tools: `reply(source_id, content, attachments=[])`, `deliver_draft(draft_id, source_id)`, `discard_draft(draft_id)`, and `list_sources()`.
  - Removed built-in Channel room-query tools (`reply_to`, `list_joined_channels`, `list_channel_members`, `read_channel_messages`, `search_channel_messages`) from the core Thread runtime catalog.
  - Plain-text streaming addressing uses `@to: <source_id>\n`, single-writable-source `default_source_id` fast release, `DONE` silent completion, and fail-closed `VIOLATION_HOLD` draft staging. Writes to unbound or read-only sources fail closed with `403 source_not_bound` or `403 source_write_forbidden`.

### Kapy Backend Proxy and Frontend UI

- `kapy-backend` exposes pass-through proxy routes under `/api/switchboard/endpoints/{endpoint_id}{,/sources,/inbox,/poll,/withdraw}` and `/api/threads/{thread_id}/{inbox,poll}`, forwards `turn_id` on `GET /api/threads/{thread_id}/events`, and forwards `priority_hint` (and `stream_id`) on `POST /api/channels/{channel_id}/deliver` without introducing any dependency on `kaly`, `kapy_integration`, or `opensol`.
- `kapy-frontend` displays `low_max_defer_seconds`, Switchboard `sources`, `wake_priority`/`ambient_delivery` membership badges, and `input_ingested`/`reply_committed` trajectory summaries in `ThreadInspector`, and supports configuring and resetting `wake_priority`/`ambient_delivery` for thread members in `AddMemberModal` (always submitting explicit values in attach mode so defaults reset prior settings).

### Package & Module Boundary Contracts

- `kaly.switchboard` is standalone with zero imports of `kaly.loop`, `kaly.member`, `kaly.egress`, or `kaly.channel_switchboard`.
- `kaly.loop` and `kaly.transport.runtime_mcp` have zero imports of `Channel`, `ChannelMember`, `ChannelMessage`, `ChannelMemberService`, `MessageRouter`, `kaly.egress`, `kaly.member`, or `kaly.channel_switchboard`.
- `kaly.egress.router` has zero imports of `kaly.loop`, and legacy `kaly.egress.gate` (`EgressGate` / `TurnStreamFilter`) has been removed in favor of `SwitchboardEgressGate` / `SourceStreamFilter` + `ChannelSwitchboardSink`.
- `packages/kaly_member`, `apps/kapy/backend`, `deploy/docker/kapy-backend.Dockerfile`, and `packages/kapy_integration` preserve strict packaging isolation (`kapy_integration` does not depend on `kaly-member`).

---

## Underlying Data Models and Storage

### PostgreSQL 18-Table Schema (`0005_switchboard_v1_and_trajectory.py`, revision `0005_switchboard_v1_trajectory`)

- **Dropped table**: `kaly_inbox_deliveries` (`InboxDelivery`).
- **Added tables (owned by `Switchboard v1`)**:
  - `kaly_switchboard_endpoints`: PK `endpoint_id` (`"<consumer_kind>:<consumer_id>"`), `namespace`, `resource_group_id` FK, `consumer_kind`, `consumer_id` (`UNIQUE (consumer_kind, consumer_id)`), `status` (`"active" | "retired"`), `protocol_version` (`"v1"`), `last_inbox_seq` (`BIGINT >= 0`), `max_consumed_inbox_seq` (`BIGINT >= 0`), `low_max_defer_seconds` (`INTEGER NULL`, `> 0`), timestamps, and index `(resource_group_id, status)`.
  - `kaly_switchboard_sources`: composite PK `(endpoint_id, source_id)` with `ON DELETE CASCADE`, `display_name`, `writable`, `coalesce_low`, `sink_kind` (`"direct" | "channel"`), `sink_config_json`, timestamps.
  - `kaly_switchboard_inbox`: PK `inbox_id`, `endpoint_id` FK (`ON DELETE CASCADE`), `inbox_seq` (`BIGINT > 0`, `UNIQUE (endpoint_id, inbox_seq)`), `source_id`, `priority` (`"low" | "normal" | "high"`), `arrived_at`, `due_at`, `status` (`"pending" | "consumed" | "withdrawn" | "dropped"`), `idempotency_key` (partial unique `(endpoint_id, idempotency_key) WHERE idempotency_key IS NOT NULL`), `external_message_id` (partial index), `sender_label`, `body_text`, `attachments_json`, `metadata_json`, `sink_context_json`, `drop_reason`, `consumed_at`, and partial scheduling indexes on `(endpoint_id, source_id, inbox_seq)` and `(endpoint_id, due_at, inbox_seq)` where `status = 'pending'`.
- **Modified tables**:
  - `kaly_channel_members`: added `wake_priority` (`TEXT NOT NULL DEFAULT 'normal'`, check `normal | high`) and `ambient_delivery` (`TEXT NOT NULL DEFAULT 'context_on_wake'`, check `context_on_wake | low | none`).
  - `kaly_thread_checkpoints`: renamed `last_transcript_event_seq` to `last_folded_event_seq` (with non-negativity check `ck_kaly_chk_last_folded_seq_nonneg`).
  - `kaly_thread_events`: dropped partial index `ix_kaly_tev_thread_transcript_seq`. Inbound/outbound trajectory records now use `event_type = "input_ingested"` and `"reply_committed"` (carrying Switchboard `source_id`, `inbox_seq`, `arrived_at`, `deferred_out_of_order`, `priority`, and `rendered_text`).
- **Migration compatibility & caveats**:
  - Revision ID is `"0005_switchboard_v1_trajectory"` (30 chars) to fit PostgreSQL Alembic's `VARCHAR(32)` `alembic_version.version_num` column.
  - `upgrade()` backfills one `SwitchboardEndpoint` per existing Thread (`status='retired'` for archived threads, `'active'` otherwise), backfills `SwitchboardSource` rows for active `thread` memberships on active channels, migrates `status='pending'` rows from `kaly_inbox_deliveries` into `kaly_switchboard_inbox` (advancing `last_inbox_seq`), and normalizes `transcript_input`/`transcript_output` events to `input_ingested`/`reply_committed`.
  - `downgrade()` reverses column/index/event-type changes and recreates `kaly_inbox_deliveries`, but is lossy with respect to pending Switchboard inbox rows (the recreated `kaly_inbox_deliveries` table starts empty).
- **Canonical PostgreSQL lock ordering**: `ResourceGroup -> Channel -> SwitchboardEndpoint -> Thread -> Machine`.

---

## Lifecycles

### Endpoint, Source, and Wake-State Synchronization

- **Thread creation (`create_thread`)**: atomically creates `Thread`, `SwitchboardEndpoint("thread:<tid>")`, any initial direct `SwitchboardSource` bindings, and any initial `ChannelMember` + `channel:<cid>` `SwitchboardSource` rows.
- **Channel membership sync**: `upsert_channel_member` on `actor_kind="thread"` creates/updates `SwitchboardSource(source_id="channel:<cid>", sink_kind="channel", writable=role in ("member", "moderator"), coalesce_low=True)` (updating `writable` on `member <-> observer` transitions). `remove_channel_member` deletes the `channel:<cid>` source, marks its pending inbox items `dropped(drop_reason="source_unbound")`, and resynchronizes `kaly_threads.(has_pending_work, next_wake_at, wake_requested_at)` on surviving `idle`/`interrupted` Threads so dropped work cannot spuriously wake undue `low` items.
- **Archive, retire, and purge cascades**:
  - `archive_thread` retires `SwitchboardEndpoint("thread:<tid>")` and drops pending inbox items with `drop_reason="endpoint_retired"`.
  - `archive_channel` unbinds `"channel:<cid>"` from all endpoints, drops pending items with `drop_reason="source_retired"`, and resynchronizes affected `idle`/`interrupted` Threads.
  - `retire_resource_group` retires owned endpoints (`endpoint_retired`), unbinds retired channels from surviving cross-group endpoints (`source_retired`), and resynchronizes surviving external Threads.
  - `purge_tombstoned_scope` physically deletes tombstoned endpoints (cascading sources and inbox items), detaches cross-group sources/inbox items for purged channels, and resynchronizes surviving external Threads.

### Scheduling, Wake Clamping, and Intra-Lease Execution

- **Priority × Timeline 4-Law Scheduler**:
  - `enqueue` computes `due_at = arrived_at` for `high`/`normal`, or `arrived_at + low_max_defer_seconds` (else `NULL`) for `low`. `ThreadWakeHook` sets `has_pending_work = True`, clears `next_wake_at = None` on immediate work (publishing `WAKE_CHANNEL` for `idle`/`interrupted` or `thread_control_key` `"steer"` for `running` when `priority == "high"`), or sets `next_wake_at = next_due_at` for aged `low` items only on non-`running` threads.
  - `create_control_signal(..., wake_thread=True)`, `reap_expired_leases(..., requeue=True)`, `claim_pending_threads`, and immediate `ThreadWakeHook` wakeups clear `next_wake_at = None` and clamp `wake_requested_at = min(existing, now)` so deferred `low` schedules never block `compact`/`rebuild-context`, stall crashed-lease recovery, or degrade claim-queue fairness.
  - `claim_next_run_batch` evaluates **Tier A (Due Work)** first—selecting one `source_id` ordered by `(has_pending_high DESC, min_due_at ASC, min_inbox_seq ASC)` and promoting all pending items on that source with `inbox_seq <= max_due_inbox_seq` in `inbox_seq ASC` order—and falls back to **Tier B (Undue `low`)** only when Tier A is empty and `allow_undue_low=True`, honoring `SwitchboardSource.coalesce_low` (all pending `low` items when `true`, strictly `LIMIT 1` oldest item when `false`).
  - `claim_mid_run_steer` claims pending `high` items (plus causal prefix items on each triggered `source_id`, ordered by `min(high.inbox_seq) ASC`), marks items with `inbox_seq < prior_max_consumed_inbox_seq` as `deferred_out_of_order = True` with dual-timestamp `DEFERRED` framing, and advances `max_consumed_inbox_seq`.
- **Bounded intra-lease continuation**: after each clean run completion, `ThreadLoopRunner` renews the lease and continues claiming Tier A / post-run Tier B work up to `max_contiguous_runs_per_lease` (default `10`), yielding fairly with `has_pending_work=True, next_wake_at=now` and a `WAKE_CHANNEL` nudge when work remains at the cap or on worker drain.
- **OAR mid-run steering lifecycle**: mid-run `high` steer draining (Redis `"steer"` nudges plus startup-race and periodic PostgreSQL fallback polling) is disabled during standalone `compact` turns (leaving `high` items `pending` for a subsequent full turn) and gated strictly after `td.oar_prompt(...)` completes on prompted turns so `oar_steer` is never dispatched before `oar_prompt`.

---

## Other Externally Observable Behavior

- **Zero-Channel Direct Thread Mode**: Threads operate end-to-end without creating or joining any `Channel`—accepting inputs via `POST /v3/threads/{id}/inbox` or `/v3/switchboard/endpoints/thread:{id}/inbox`, executing turns, streaming `ephemeral_delta` + `switchboard_reply` over `WS /v3/stream`, and firing `ActorCallbackSink` callbacks.
- **Channel Ambient Delivery Modes**: On `MessageRouter.deliver`, woken thread members with `ambient_delivery="context_on_wake"` receive unread non-self channel messages (`last_consumed_seq < seq < msg.seq`) backfilled as `low` items ahead of the waking message (promoted together as a causal prefix); members with `ambient_delivery="low"` receive non-waking channel messages as `low` items immediately; members with `ambient_delivery="none"` receive only waking messages.
- **Channel Reply Semantics**: `ChannelSwitchboardSink` computes `min_hop_count = trigger_hop + 1`, auto-populates `reply_to` only when the latest trigger item on the target channel came from a `user`, and records `auto_wake_blocked` `ThreadEvent`s when downstream wakes are blocked.
- **Context Rebuild Continuity**: `rebuild_context_from_thread` projects `input_ingested` (using `rendered_text`, `items`, or migrated `0004` fields) and `reply_committed` events using `last_folded_event_seq`. Full step-level trajectory capture and step-aware degradation remain scoped to Slice 2.
- **Specification Alignment**: Updated factual Slice 1 wire/error-code/symbol references in `design/kaly/05-interfaces.md`, `design/kaly/03-egress-and-messaging.md`, and `design/kapy/01-backend-and-storage.md` (`ephemeral_delta` + `switchboard_reply`, `403 source_not_bound` / `source_write_forbidden`, `SwitchboardEgressGate` / `ChannelSwitchboardSink`, `_tool_reply`, `priority_hint`, `/api/switchboard/*`) while leaving all Slice 2 trajectory specifications intact.
