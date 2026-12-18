# Proposal: Orthogonal `Channel` & `Thread` M:N Model, Unified Channel Membership, Thread Transcript, and Approval Removal

## 1. Scope and Core Invariants

This proposal refactors Kaly's `Channel` and `Thread` primitives from an immutable `N:1` containment model into fully orthogonal `M:N` peers under flat `ResourceGroup`s—symmetric with `Thread <-> Machine`—while establishing **`namespace` as Kaly's sole isolation boundary** and **`ResourceGroup` strictly as a flat resource lifecycle (fate-sharing reclamation) and anti-loop credit identifier (never a permission boundary)**, unifying `Channel` participation around a pure actor-agnostic `ChannelMember` model with uniform write gating and `auto_wake` control, constraining all `Thread` reads and writes exclusively through homogeneous `Channel`s (zero built-in system members, zero `message_kind` split), collapsing `Thread` context rebuildability onto `kaly_thread_events`, and removing the blocking `PendingAction` approval subsystem ahead of a future unified human-in-the-loop (HITL) paradigm.

Clean-slate breaking change (zero legacy `N:1` or `PendingAction` compatibility shims) covering:

- `apps/kaly/server/`: storage models and errors, Alembic migration `0003_orthogonal_channel_thread.py`, repositories, `egress/{router,gate}.py`, `loop/{checkpoint,runner,tools,oar_driver,_stream}.py` (removing `loop/pending_actions.py`), `transport/{context,runtime_mcp}.py`, `spi/protocols.py`, `gateway/{schemas,routes_resource_groups,routes_machines,routes_channels,routes_threads,routes_governance,stream}.py`, `app.py`, and tests.
- `apps/kapy/backend/`: `kaly_client/{__init__,http}.py`, `api/{proxy_routes,schemas}.py`, and tests.
- `apps/kapy/frontend/`: `api/{types,http,stream}.ts`, `utils/helpers.ts`, `views/{ChannelsView,MachinesPanel}.vue`, `components/{ChannelCreateModal,AddMemberModal,ThreadInspector,MessageTimeline}.vue`, `styles/theme.css`, deletion of `components/ActionCard.vue`, and tests (`__tests__/views.spec.ts`).
- `packages/kapy_integration/tests/test_live_contract.py`, `deploy/scripts/e2e_compose_verify.py`, and `design/` specifications (`design/kaly/*`, `design/decisions.md`, `design/kapy/*`, `design/kaly_dify_integration/*`).

### 1.1 Orthogonal Topology Under Flat `ResourceGroup`

```text
namespace (sole isolation / tenant boundary)
  └── ResourceGroup (flat fate-sharing lifecycle & anti-loop credit identifier; NOT a permission boundary)
        ├── 0..N Machine  <──M:N (same namespace)──> kaly_thread_machines
        ├── 0..N Channel  <──M:N (same namespace)──> kaly_channel_members (registered thread + user/external actors)
        └── 0..N Thread   (standalone execution actor; 0..N Channels, 0..N Machines; all I/O strictly via Channels)
              ├── kaly_thread_events       (sole monotonic seq log: observation/control facts + transcript_input/output)
              ├── kaly_thread_checkpoints  (disposable control_plane | machine_local hot cache)
              ├── kaly_tool_effects        (two-phase tool side-effect ledger)
              ├── kaly_inbox_deliveries    (durable Channel message delivery pointers)
              └── kaly_control_signals     (cancel | compact | revocation_check | rebuild_context)
```

### 1.2 Ownership, Isolation, and Lifecycle Matrix

| Entity / Edge | Lifecycle Owner | Isolation & Edge Scope | Retirement / Archive Semantics |
| --- | --- | --- | --- |
| `Machine` | Single `ResourceGroup` | Any `Thread` within the same `namespace` may mount via `kaly_thread_machines` (`rw \| ro`) with zero cross-group opt-in flag | `POST /v3/machines/{id}/retire` retires (`managed`) or detaches (`attached`) the `Machine` and forcefully detaches all mounts; never affects `Thread` or `Channel` liveness |
| `Channel` | Single `ResourceGroup` | Any `Thread` within the same `namespace` may join via `kaly_channel_members` with zero cross-group opt-in flag | `POST /v3/channels/{id}/archive` transitions only the `Channel` to `archived` (write-locked, read-retained) and detaches all `Thread` memberships (`thread_id IS NOT NULL`), preserving historical non-Thread member roster; **never archives attached `Thread`s** |
| `Thread` | Single `ResourceGroup` | Standalone (`0..N` `Channel` memberships, `0..N` `Machine` mounts within the same `namespace`); reads and writes exclusively through joined `Channel`s | `POST /v3/threads/{id}/archive` force-cancels if running, transitions only the `Thread` to `archived`, detaches its `Channel` memberships and `Machine` mounts (returning `detached_machine_ids`), and **never archives or mutates any `Channel`** (`Channel.default_responder` is a non-cascading soft reference) |
| `ChannelMember` | Non-owning `M:N` edge `(channel_id, actor_kind, actor_id)` | For `actor_kind = "thread"`: same `namespace` only (`cross_namespace_forbidden` on mismatch). For non-`thread` actors: host-registered opaque IDs trusted by `Channel` without external auth | Removing a member detaches that actor from the `Channel` (and clears `default_responder` if matched for a `Thread`); never archives either endpoint |
| `ResourceGroup` | `namespace` | Strictly flat lifecycle and anti-loop credit identifier (no parent-child RG hierarchy; never a permission boundary) | `POST /v3/resource-groups/{id}/retire` synchronously archives owned `Channel`s and `Thread`s, retires/detaches owned `Machine`s, and detaches all `Thread` `kaly_channel_members` and `kaly_thread_machines` referencing owned entities without mutating entities owned by other `ResourceGroup`s |

### 1.3 Removed Concepts and Shims

- `kaly_machines.allow_cross_group_mount`, `cross_group_mount_forbidden`, and all `cross_group_*_forbidden` runtime permission gates (`cross_group_keep_awake_forbidden`, `cross_group_fork_forbidden`, `cross_group_snapshot_forbidden`, `cross_group_attach_forbidden`, `cross_group_retire_forbidden`, and `_resolve_machine_arg_or_reject_foreign`). `namespace` is the sole isolation boundary; `ResourceGroup` is strictly a lifecycle and credit identifier.
- `kaly_threads.channel_id`, `kaly_threads.last_consumed_channel_seq`, `kaly_threads.addressing_mode`, and `ThreadAddressingMode`.
- Overloaded legacy member roles (`direct`, `chat_user`, `external_sender`), legacy `member_id` / `_infer_actor_kind` shims, `PATCH /v3/channels/{id}/members`, and cross-channel `outbound_mirror` records (`mirror_source_channel_id`, `target_message_id`, `"mirrored"` tool payload).
- `POST /v3/threads` implicit `ResourceGroup`/`Channel` creation and `default_responder` side-effect mutation; `POST /v3/threads/{id}/archive` upward cascade flags (`archive_channel_if_last`, `cascade_channel`).
- `MessageRouter` `@mention` resolution against `Thread.profile_id` (`profile_id` returns strictly to an opaque host correlation/telemetry tag).
- Blocking/gated tool approval subsystem (`kaly_pending_actions`, `loop/pending_actions.py`, `PendingActionGate`, `ToolPolicyDecision="require_approval"`, `request_user_approval`, `yield_turn_on_pending`, `ApprovalHandler`, `DefaultRuntimeToolExecutor.approval_handler`, `_POLICY_STRICTNESS`, `POST /v3/threads/{id}/actions/{action_id}/{approve,deny,cancel}`, `AdmissionPurpose="approved_action"`, `kaly_inbox_deliveries.priority`, `ActionCard.vue`).
- `kaly_channel_messages.message_kind` (`MessageKind` / `VALID_MESSAGE_KINDS` / `message_kinds` query & WS filters / `invalid_message_kinds`), Kaly-generated `system_notices` on `Channel`s, built-in `system` channel members, private `actor_signal` multiplexing inside shared `kaly_channel_messages`, and non-Channel direct delivery paths (`to_kind in ("thread", "user", "external_actor")` in `EgressGate`). A `Channel` is a homogeneous message bus visible to all its members; host announcements or handoff summaries are posted by ordinary registered host members (e.g., `external_actor:host`), and private 1:1, subagent, or external-orchestrator communication uses dedicated 2-member `Channel`s enabled by `M:N` membership.

---

## 2. Storage Layer and Schema Migration (`apps/kaly/server/src/kaly/storage/`)

### 2.1 Domain Literals and Errors (`storage/models.py`, `storage/errors.py`)

- `ChannelMemberRole = Literal["member", "moderator", "observer"]` (replaces `ThreadChannelRole` and narrows `ChannelMemberRole`).
- Remove `MessageKind`, `ThreadAddressingMode`, `DeliveryKind`, `PendingActionStatus`, and their `VALID_*` sets.
- Update `ForbiddenError` docstring in `storage/errors.py` to remove `allow_cross_group_mount` and `message_kinds` examples (leaving `cross_namespace_forbidden` and `channel_write_forbidden`).

### 2.2 Table Changes (14 Tables Total)

1. **`kaly_machines`**:
   - Drop `allow_cross_group_mount` column.
2. **`kaly_threads`**:
   - Drop `channel_id`, `last_consumed_channel_seq`, `addressing_mode`, and index `ix_kaly_threads_channel`.
   - Retain `thread_id`, `namespace`, `profile_id`, `resource_group_id`, `status` (`idle | running | interrupted | archived`), `has_pending_work`, `wake_requested_at`, `next_wake_at`, `last_config_hash`, `harness_config`, `inline_runtime_config`, `lease_owner`, `lease_expires_at`, `fencing_token`, `last_seq`, timestamps.
3. **`kaly_channel_members`**:
   - Composite PK: `(channel_id, actor_kind, actor_id)` with FK `channel_id -> kaly_channels.channel_id ON DELETE CASCADE`.
   - Columns:
     - `thread_id: str | None` (FK `kaly_threads.thread_id ON DELETE CASCADE`, nullable)
     - `role: str` (`member | moderator | observer`, default `"member"`)
     - `auto_wake: bool` (`BOOLEAN NOT NULL`, default `true` for `member | moderator` `Thread`s and `false` for `observer` / non-`Thread` actors)
     - `last_consumed_seq: int = 0` (`BIGINT NOT NULL DEFAULT 0`)
     - `created_at: datetime`, `updated_at: datetime`
   - Constraints:
     - `ck_kaly_cm_role`: `role IN ('member', 'moderator', 'observer')`
     - `ck_kaly_cm_thread_fk`: `(actor_kind = 'thread' AND thread_id = actor_id) OR (actor_kind <> 'thread' AND thread_id IS NULL)`
     - `ck_kaly_cm_auto_wake`: `NOT auto_wake OR (actor_kind = 'thread' AND role IN ('member', 'moderator'))`
     - `ck_kaly_cm_last_consumed_nonneg`: `last_consumed_seq >= 0`
   - Indexes: drop `ix_kaly_cm_actor`; add single partial index `ix_kaly_cm_thread` on `(thread_id) WHERE thread_id IS NOT NULL` (serving `Thread -> Channels` lookups and `kaly_threads ON DELETE CASCADE`).
4. **`kaly_channel_messages`**:
   - Drop `message_kind`, `ck_kaly_cmsg_kind`, `ix_kaly_cmsg_channel_kind_seq` (the unique index `(channel_id, seq)` serves all channel timeline scans), `to_kind`, `to_id`, and `target_message_id` (every message belongs strictly to `channel_id` and is visible to all members of `channel_id`).
   - Add `mentions: list[str]` (`TEXT[] NOT NULL DEFAULT '{}'`) with GIN index `ix_kaly_cmsg_mentions` using `gin`, storing canonical deduplicated `ActorRef.compact()` strings (e.g., `["thread:t_1", "user:chat_user"]`) resolved against active `kaly_channel_members`.
   - Retain `message_id`, `channel_id`, `seq`, `idempotency_key`, `from_kind`, `from_id`, `from_display_name`, `origin`, `causation_id`, `correlation_id`, `body_text`, `attachments_json`, `metadata_json`, `search_vector`, `created_at`.
5. **`kaly_inbox_deliveries`**:
   - Drop `delivery_kind`, `action_id`, and `priority`.
   - Tighten `channel_message_id` to `NOT NULL` (`FK kaly_channel_messages.message_id ON DELETE CASCADE`).
   - Indexes: `(target_thread_id, status, created_at)` (FIFO consumption; `when` distinguishes immediate vs `when_idle`), `(target_thread_id, input_id)`.
6. **`kaly_thread_events`**:
   - Retain existing columns (`event_id`, `thread_id`, `seq`, `turn_id`, `causation_message_id`, `event_type`, `payload_json`, `created_at`).
   - Add partial index `ix_kaly_tev_thread_transcript_seq` on `(thread_id, seq) WHERE event_type IN ('transcript_input', 'transcript_output')` for fast context rebuild projection.
7. **`kaly_thread_checkpoints`**:
   - Rename `last_consumed_channel_seq` -> `last_transcript_event_seq` (`BIGINT NOT NULL DEFAULT 0 CHECK >= 0`).
8. **Drop `kaly_pending_actions`**: remove table, SQLModel class, constraints, and indexes.
9. **`kaly_channels`** requires no DDL changes (`default_responder: str | None` remains a non-cascading soft reference validated on `PATCH /v3/channels/{id}` and filtered against active `auto_wake=true` `member | moderator` `Thread`s at routing time).

### 2.3 Alembic Migration (`0003_orthogonal_channel_thread.py`)

Single forward/backward migration revising `0002_machine_opensol_unification` applying all schema additions, drops, renames, CHECK constraint updates, and indexes above (clean-slate schema transform; `kaly_pending_actions` is dropped, `kaly_machines.allow_cross_group_mount` is dropped, and `kaly_channel_members` is rebuilt with the new constraints and partial index).

### 2.4 Repository Contracts and Lock Ordering (`storage/repositories.py`)

- **Canonical lock ordering**: `ResourceGroup` (ascending `resource_group_id` when multiple credit pools are updated) -> `Channel` (ascending `channel_id`) -> `Thread` (ascending `thread_id`) -> `Machine` (ascending `machine_id`).
- **`create_machine`**: removes `allow_cross_group_mount` parameter.
- **`mount_machine`**: locks `Thread -> Machine`, verifies both are active and not tombstoned, and enforces strictly `thread.namespace == machine.namespace` (else `ForbiddenError(code="cross_namespace_forbidden")`); removes outer `resource_group_id` check and `cross_group_mount_forbidden`.
- **`retire_machine(session, machine_id, *, expected_namespace: str | None = None)`**: adds optional `expected_namespace` validated inside its existing `FOR UPDATE` lock (`machine.namespace != expected_namespace` raises `ForbiddenError(code="cross_namespace_forbidden")`).
- **`create_channel`**: accepts `resource_group_id`, `channel_id?`, `dispatch_policy`, and optional `initial_members: Sequence[MemberSpec]`, applying `initial_members` via `upsert_channel_member` under canonical lock order (`ResourceGroup -> Channel -> referenced Threads asc`). Seeds zero built-in members; `default_responder` is configured via `update_channel`.
- **`update_channel`**: accepts `dispatch_policy` and `default_responder`. When setting a non-null `default_responder`, locks `Channel -> Thread` and verifies the Thread is active and holds a `member | moderator` membership with `auto_wake = True` on `channel_id` (else `ConflictError(code="invalid_state")`).
- **`list_channels(session, resource_group_id)`** & **`list_threads(session, resource_group_id)`**: symmetric with `list_machines`.
- **`upsert_channel_member(session, *, channel_id, actor_kind, actor_id, role="member", auto_wake=None)`**:
  - Locks `Channel`; verifies `Channel` is active and not tombstoned.
  - When `actor_kind == "thread"`: locks `Thread`, verifies active & not tombstoned, sets `thread_id = actor_id`, and enforces strictly `thread.namespace == channel.namespace` (else `ForbiddenError(code="cross_namespace_forbidden")`).
  - When `actor_kind != "thread"`: trusts the host-supplied opaque `(actor_kind, actor_id)` without external auth (`thread_id = None`); rejects explicit `auto_wake=True` with native `ValueError` (mapped to HTTP `422 validation_error` by `gateway/errors.py`).
  - Idempotent upsert on `(channel_id, actor_kind, actor_id)`:
    - On insert: initializes `last_consumed_seq = channel.last_seq` (join-from-now) and `auto_wake = (actor_kind == "thread" and role in ("member", "moderator"))` if `auto_wake is None`.
    - On conflict: preserves `last_consumed_seq`, updates `role` and `updated_at`; resolves `auto_wake` (explicit value validated against `ck_kaly_cm_auto_wake` raising `ValueError`; if omitted, forces `False` on downgrade to `observer`, defaults to `True` on `Thread` upgrade from `observer` to `member | moderator`, and preserves existing value otherwise); clears `channel.default_responder = None` if `actor_kind == "thread"` matches `default_responder` and becomes `observer` or `auto_wake=False`.
- **`remove_channel_member(session, *, channel_id, actor_kind, actor_id) -> bool`**: locks `Channel`, deletes the member row, and clears `channel.default_responder = None` if matched (`actor_kind == "thread"`).
- **`advance_member_watermark(session, *, channel_id, thread_id, expected_token, last_consumed_seq)`**: fenced update advancing `kaly_channel_members.last_consumed_seq = GREATEST(last_consumed_seq, :seq)` for `(channel_id, "thread", thread_id)`.
- **`create_thread`**: requires `resource_group_id` (no implicit RG/Channel creation; drops `channel_id`, `channel_role`, `addressing_mode`, `auto_wake_credit_limit`, `credit_pool_group_id`); accepts optional `channel_memberships` (`[{channel_id, role?, auto_wake?}]`) and `machine_mounts` applied transactionally under canonical lock ordering (`ResourceGroup -> Channels (asc) -> Thread -> Machines (asc)`).
- **`archive_channel`**: locks `Channel`, sets `status = "archived"`, deletes `kaly_channel_members` rows with `thread_id IS NOT NULL` for `channel_id` (preserving non-Thread member history on the read-only Channel), and returns `ArchiveChannelResult(channel, detached_thread_ids)` without archiving Threads.
- **`archive_thread`**: locks `Thread`, transitions `Thread` to `archived` (emitting `cancel(mode="force", reason="archived")` + bumping `fencing_token` if running), deletes `kaly_channel_members` rows with `thread_id == tid`, and deletes `kaly_thread_machines` using `DELETE ... RETURNING machine_id`, returning `ArchiveThreadResult(thread, detached_machine_ids)`. Never scans, locks, or mutates `kaly_channels`. Removes `archive_channel_if_last`.
- **`retire_resource_group`**: locks `ResourceGroup -> owned Channels (asc) -> owned Threads (asc) -> owned Machines (asc)`, archives owned Channels & Threads, retires/detaches owned Machines, deletes `kaly_channel_members` rows where `(channel_id IN owned_channels AND thread_id IS NOT NULL) OR thread_id IN owned_threads`, and detaches `kaly_thread_machines` referencing owned Threads/Machines without locking or mutating entities owned by other `ResourceGroup`s.
- **`purge_tombstoned_scope`**: deletes `kaly_channel_members` referencing purged `channel_id`s or `thread_id`s and `kaly_inbox_deliveries` referencing purged `thread_id`s or messages belonging to purged `channel_id`s; removes `kaly_pending_actions` references.
- **`append_channel_message`**: drops `message_kind`, `to_kind`, `to_id`, `target_message_id`, `mirror_source_channel_id`, `AppendChannelMessageResult.mirror_message`, and internal premature `expected_thread_fencing` locking (Thread locking and fencing validation happen in canonical ascending order in `MessageRouter.deliver`). Persists `mentions: Sequence[str]`.
- **`list_channel_messages` & `search_channel_messages`**: drop `message_kinds` and `invalid_message_kinds` validation; add optional `mentioned_actor: str | None = None` (`mentions @> ARRAY[:actor]` backed by `ix_kaly_cmsg_mentions`).
- **`append_thread_event`**: remains strictly fenced on `expected_token` (single-writer invariant on `kaly_thread_events`).
- **`list_thread_events`**: adds optional `event_types: Sequence[str] | None = None` filter backed by `ix_kaly_tev_thread_transcript_seq`.
- **`enqueue_inbox_delivery` & `consume_inbox_deliveries`**: single channel-message delivery helper (`channel_message_id: str`, non-null) and FIFO consumption ordered by `created_at ASC` (with `when` separating immediate vs `when_idle`).

---

## 3. Egress Gate and Message Router (`apps/kaly/server/src/kaly/egress/`)

### 3.1 `MessageRouter` (`egress/router.py`)

Single unified delivery entry point **`deliver(session, payload: DeliverInput) -> DeliveryResult`** (removes `message_kind`, `to_actor`, `target_thread_id`, `target_message_id`, `mirror_source_channel_id`, `mirror_message`, and `system_notices`; adds `blocked_threads: tuple[BlockedThreadInfo, ...] = ()` where each item carries `{thread_id, reason, remaining_credits}`):

- Locks `Channel` (`FOR UPDATE`), verifies active & not tombstoned, and checks `idempotency_key` deduplication.
- Executes **1 `kaly_channel_members` query + 1 batch scalar query on member `Thread` statuses/RGs**, performing three steps in a single in-memory pass:
  1. **Uniform write gate (zero exceptions)**: verifies `(payload.from_actor.kind, payload.from_actor.id)` exists in `kaly_channel_members` with `role IN ('member', 'moderator')` (else `ForbiddenError(code="channel_write_forbidden")`).
  2. **All-member `@mention` resolution**: extracts mentions from `payload.mentions` and inline `@<token>` in `body_text`, matching exact `ActorRef.compact()` (`thread:<id>`, `user:<id>`, `external_actor:<id>`) or bare `actor_id` when uniquely matching an active member in `kaly_channel_members` (never `Thread.profile_id`).
  3. **`auto_wake` routing & dispatch**: builds eligible wake candidates from members where `actor_kind == "thread"`, `role IN ('member', 'moderator')`, `auto_wake is True`, `Thread.status != "archived"`, and `actor_id != from_id` (no self-echo when `from_kind == "thread"`). Applies `dispatch_policy` (`mention_only` with `origin == "user"` `default_responder` fallback only when `default_responder` is in the eligible wake set; `moderator` waking eligible `moderator`s plus mentioned eligible `member`s; `broadcast` waking all eligible candidates).
- **Canonical ascending lock acquisition**:
  - Computes `thread_lock_ids = sorted(({sender_tid} if expected_thread_fencing else set()) | set(routed_woken_tids))`, locks those `Thread` rows in ascending `thread_id` order, and verifies `expected_thread_fencing` on `sender_tid` (eliminating AB-BA deadlocks during concurrent cross-channel `@mention`s).
  - Appends `ChannelMessage(mentions=resolved_mentions)` via `append_channel_message`.
- **Credits (LD-11)** (never writes `ChannelMessage` notices on failure):
  - `origin == "user"`: resets distinct `credit_pool_group_id`s (`channel.resource_group_id` and any woken `target_thread.resource_group_id`s) sorted in ascending order.
  - `origin != "user"`: atomically decrements each woken Thread's `credit_pool_group_id` (in ascending order); on failure, skips `InboxDelivery` and records `{thread_id, reason, remaining_credits}` in `blocked_threads`.
- Enqueues `InboxDelivery(channel_message_id=msg.message_id, target_thread_id=tid, input_id=..., when=...)` for each unblocked woken Thread and queues post-commit Redis frames (`live_event` without `message_kind` to `channel_stream_key`, `WAKE_CHANNEL`, and `steer`/`interrupt` to `thread_control_key`).

### 3.2 `EgressGate` and `TurnStreamFilter` (`egress/gate.py`)

- **`TurnStreamFilter`**:
  - Removes `addressing_mode`, `allow_implicit_default`, `is_implicit_default_eligible`, and `ActorRef` target polymorphism. Accepts strictly `authorized_channel_ids: Collection[str]` and `default_channel_id: str | None = None`.
  - When `default_channel_id is not None`, transitions to `STREAMING_AUTHORIZED(default_channel_id)` as soon as leading tokens cannot form `@to:` or `DONE`; when `default_channel_id is None`, requires explicit `@to: channel:<id>` (where `<id> in authorized_channel_ids`) or `DONE`. Exposes `target_channel_id: str | None`.
- **Single-target channel commit (`_deliver_from_thread`, `commit_chat_message`, `reply_to`, `deliver_draft`)**:
  - Drops `_resolve_and_authorize_target`, `message_kind`, and all non-channel target branches (`to_kind in ("thread", "user", "external_actor")`). Every egress path requires `expected_token: int` (non-optional) and accepts `(target_channel_id: str, mentions: Sequence[str] = ())`.
  - Inside one transaction (locking `Channel -> Thread`s in ascending order), delegates directly to `router.deliver(..., channel_id=target_channel_id, from_actor=ActorRef("thread", thread_id), mentions=mentions, expected_thread_fencing=(thread_id, expected_token))`—reusing the router's locked write gate—AND appends `ThreadEvent(event_type="transcript_output", causation_message_id=msg.message_id, payload={channel_id, channel_message_id, channel_seq, mentions, text, attachments})` to sender's `kaly_thread_events`.
  - When `result.blocked_threads` is non-empty, appends a fenced `ThreadEvent(event_type="auto_wake_blocked", turn_id=turn_id, causation_message_id=msg.message_id, payload={channel_id: target_channel_id, blocked_threads})` in the **same transaction** directly via `repositories.append_thread_event` (bypassing `emit_execution_step` state transitions) and appends its post-commit Redis frames to `result.post_commit_events`: `live_event` to `thread_events_key(thread_id)` and `execution_step` to `channel_stream_key(target_channel_id)` (preventing cross-channel leakage on multi-channel turns and avoiding `origin_channel_id` plumbing through `TunnelContext`).
- **Turn-scoped delta tracking (`_TurnRecord`) and fan-out**:
  - `_TurnRecord` tracks `streamed_channel_ids: set[str]`, populated by `emit_text_delta` and consumed/cleared by `commit_chat_message`, `reset_draft`, and `abort_turn` (callers in `runner.py` and `oar_driver.py` do not pass `streamed_channel_id`).
  - `emit_text_delta(channel_id, thread_id, turn_id, delta, *, part_index=0)`: publishes `ephemeral_delta` (`delta.kind = "text_delta"`) to both `channel_stream_key(channel_id)` and `thread_events_key(thread_id)`.
  - `emit_execution_step(session, *, thread_id, expected_token, turn_id, event_type, payload, origin_channel_id: str | None = None, causation_message_id=None, auto_commit=True)`: persists `ThreadEvent` and publishes `live_event` to `thread_events_key(thread_id)`; publishes `execution_step` to `channel_stream_key(origin_channel_id)` **only** when `origin_channel_id is not None` and `event_type` is not a `transcript_*` event.
  - `publish_thinking_delta` (`loop/_stream.py`): remains isolated to `thread_events_key(thread_id)` only (never fans out to `channel_stream_key`).
  - `report_machine_lost` (`loop/_stream.py`) & `_handle_machine_lost` (`loop/tools.py`): drop reliance on removed `thread.channel_id`; always persist `ThreadEvent(event_type="machine_lost")` and publish `live_event` to `thread_events_key(thread_id)`, fanning out `execution_step` only when `origin_channel_id is not None`.
  - `reset_draft(thread_id, turn_id, reason=...)` / `abort_turn(thread_id, turn_id, reason=...)`: publish to `thread_events_key(thread_id)` and to `channel_stream_key(cid)` for each `cid` in `_TurnRecord.streamed_channel_ids`.

---

## 4. Thread Loop, Unified `kaly_thread_events` Rebuild, and Runtime Tools (`apps/kaly/server/src/kaly/loop/`, `transport/`, `spi/`)

### 4.1 Transcript Event Contract and `rebuild_context_from_thread` (`loop/checkpoint.py`)

`kaly_thread_events` serves as both the execution observation stream and the deterministic LLM context rebuild source via two self-contained channel-backed event types (both populating `causation_message_id = channel_message_id`):

- **`transcript_input`**:
  ```json
  {
    "channel_id": "ch_...",
    "channel_message_id": "msg_...",
    "channel_seq": 42,
    "from": {"kind": "...", "id": "...", "display_name": "..."},
    "origin": "user | notification | automation",
    "mentions": ["thread:t_1"],
    "text": "...",
    "attachments": []
  }
  ```
- **`transcript_output`**:
  ```json
  {
    "channel_id": "ch_...",
    "channel_message_id": "msg_...",
    "channel_seq": 43,
    "mentions": ["user:chat_user"],
    "text": "...",
    "attachments": []
  }
  ```

Because both records carry self-contained `text`, `attachments`, and `mentions` alongside provenance IDs, a `Thread` remains 100% rebuildable even after leaving a `Channel` or after a `Channel` in another `ResourceGroup` is archived or tombstoned.

**4-step `rebuild_context_from_thread` pipeline**:
1. Query `kaly_thread_events` for `thread_id` with `event_types=("transcript_input", "transcript_output")` (indexed by `ix_kaly_tev_thread_transcript_seq`).
2. Project `transcript_input` -> `user` message using a single shared formatting helper (`[from: <kind>:<id> | channel: <ch> | seq: <cseq>]\n<text>`, removing the `kind:` header prefix and unifying `format_inbound_channel_message`) and `transcript_output` -> `assistant` message (`@to: channel:<ch>\n<text>`). If projected count exceeds `max_verbatim_messages`, run Tier 2 `summarize_history` over older entries.
3. Append `[system:context_rebuilt]` (merging any unresolved `ToolEffect(status="started")` and transitioning them to `"interrupted"`) and normalize role alternation.
4. Atomically save `ThreadCheckpoint(last_transcript_event_seq=last_seq)` and append `ThreadEvent(event_type="context_rebuilt" | "harness_switched" | "harness_session_rebuilt")` under `fencing_token`.

Remove `rebuild_context_from_channel`, `takeover` / `[system:channel_catchup]`, `exclude_message_ids` / `pending_message_ids` pre-collection, `is_message_visible_to_thread`, `get_thread_channel_role`, and `last_consumed_channel_seq` parameters from `save_checkpoint` and `release_lease`.

### 4.2 Turn Ingestion, Multi-Channel Catch-Up, and Dynamic Addressing (`loop/runner.py`, `loop/oar_driver.py`)

1. **Checkpoint & Unfolded Transcript Catch-Up**:
   - Load latest `Checkpoint`. If `checkpoint is None and thread.last_seq == 0`, initialize a fresh empty `ContinuableSnapshot` (never emitting a spurious `context_rebuilt` event on Turn 1). If `(checkpoint is None and thread.last_seq > 0)`, invalidated, harness-switched, or `rebuild_context` signal present, invoke `rebuild_context_from_thread` (persisting `last_transcript_event_seq`).
   - Otherwise, run `repair_interrupted_history` first; then, if a prior turn crashed after recording `transcript_input`/`transcript_output` events before saving `Checkpoint`, load `kaly_thread_events` with `event_types=("transcript_input", "transcript_output")` and `seq > checkpoint.last_transcript_event_seq`, appending them to `snapshot.messages` (for `control_plane`) or merging them into `inbound_blocks` (for OAR `machine_local`).
2. **Shared Inbox Consumption & Transcript Recording** (`_ingest_deliveries`, shared by `runner.py` and `oar_driver.py` replacing `_default_consume_steer`):
   - Consume eligible `InboxDelivery` rows in FIFO order (`created_at ASC`; `now`/`interrupt`/`after_turn` first, `when_idle` only when no immediate deliveries exist).
   - Join consumed deliveries with `kaly_channel_messages` to obtain the distinct `channel_id`s touched in this turn (and **only** channels that woke this turn, so unrelated joined channels do not inject extraneous chatter). For each touched `channel_id`:
     - Load `kaly_channel_members(channel_id, "thread", thread_id)`; if the membership row no longer exists (e.g., detached via `remove_channel_member` or `archive_channel`), skip catch-up and watermark advance for that channel cleanly.
     - Run a single bounded query `kaly_inbox_deliveries JOIN kaly_channel_messages` for `status IN ('withdrawn', 'pending', 'consumed')` on `(target_thread_id, channel_id)` with `kaly_channel_messages.seq > last_consumed_seq` (excluding this turn's newly consumed `delivery_id`s) to collect `skip_message_ids` (`withdrawn` + previously `consumed`) and `min_pending_deferred_seq` (minimum `seq` among remaining `pending` rows).
     - Paginate unread `kaly_channel_messages` in batches up to `< min_pending_deferred_seq` (looping until exhausted, never silently truncating at a single `limit=200`), skipping self-authored messages (`from == thread:<self>`) and `skip_message_ids`; explicitly merge this turn's `consumed_rows` (covering out-of-order `now` deliveries beyond `min_pending_deferred_seq`) without querying `kaly_thread_events`.
     - Append each ingested message as a `transcript_input` `ThreadEvent` (with `causation_message_id = msg.message_id`, under `fencing_token`) and advance `kaly_channel_members.last_consumed_seq` to the highest contiguous `seq < min_pending_deferred_seq` atomically in the same transaction.
   - Withdrawn deliveries never enter `kaly_thread_events` and therefore never resurrect upon `rebuild-context`.
   - Mid-turn `_drain_mid_turn_inbox` (for both `pydantic_ai` and `oar` steer) calls the exact same shared `_ingest_deliveries` helper.
3. **Turn-Scoped `origin_channel_id` and Single-Query Addressing**:
   - `origin_channel_id`: equals `ch_id` if every consumed delivery in the turn came from the single channel `ch_id`; otherwise `None` (also passed as `channel_id` into `ActorCallbackSink.emit`).
   - `authorized_channel_ids`: single query over `kaly_channel_members JOIN kaly_channels` where `thread_id = :tid AND role IN ('member', 'moderator') AND kaly_channels.status = 'active'`.
   - `default_channel_id`: equals `origin_channel_id` if `origin_channel_id is not None and authorized_channel_ids == {origin_channel_id}`, else `None`.
4. **Dynamic Target Streaming (`_invoke_llm_step`, `loop/_stream.py`, `loop/oar_driver.py`)**:
   - `DeltaCoalescer` resolves the target channel from `stream_filter.target_channel_id` when flushing deltas (passing `channel_id` into `egress_gate.emit_text_delta`, which records it on `_TurnRecord.streamed_channel_ids`).
   - When `origin_channel_id` is set, execution milestone events (`turn_started`, `model_response`, `tool_call`, `tool_result`, `turn_ended`, `config_changed`, `context_rebuilt`, `cancelled`, `machine_lost`) also fan out to `channel_stream_key(origin_channel_id)`; `thinking_delta` stays exclusively on `thread_events_key(thread_id)`.
5. **Approval & `PendingAction` Removal**:
   - Delete `loop/pending_actions.py`.
   - Remove `PendingActionGate` from `app.py`, `ThreadLoopRunner`, `KalyRuntimeToolExecutor`, and `OarTurnDriver`.
   - Narrow `AdmissionPurpose = Literal["wake", "renew"]` in `kaly/spi/protocols.py`.

### 4.3 Runtime Tool Surface & Transport (`transport/context.py`, `transport/runtime_mcp.py`, `loop/tools.py`)

- Narrow `ToolPolicyDecision = Literal["allow", "deny"]`; remove `ApprovalHandler`, `DefaultRuntimeToolExecutor.approval_handler`, `_POLICY_STRICTNESS`, and `request_approval` from `RuntimeToolExecutor`, `DefaultRuntimeToolExecutor`, `RuntimeMcpApp`, and `oar_driver._ToolEffectRecordingExecutor`.
- Remove tools: `request_user_approval`, `update_channel_members`, `send_to_channel`, and `should_yield_turn_on_pending`.
- Align Machine runtime tools with `namespace` isolation (removing all `cross_group_*_forbidden` permission checks and `allow_cross_group_mount=False` kwargs):
  - Delete `_resolve_machine_arg_or_reject_foreign`; `machine_keep_awake`, `machine_fork`, and `machine_snapshot` resolve targets directly via `_run_mounted_machine_op` (which already matches by alias or `machine_id` and fails closed with `NotFoundError`) without `machine.resource_group_id != ctx.resource_group_id` checks. Newly forked/created Machines and Snapshots continue to be assigned `ctx.resource_group_id` for lifecycle ownership.
  - `_tool_create_machine` (`source="snapshot"` / `source="machine"`) keeps only the existing `namespace != ctx.namespace` checks (matching `gateway/routes_machines.py`) and drops its two `resource_group_id` checks.
  - `_tool_attach_machine` drops its unlocked `get_machine` pre-check and `cross_group_attach_forbidden`, delegating directly to `repositories.mount_machine(...)` (enforcing `thread.namespace == machine.namespace` under `Thread -> Machine` lock).
  - `_tool_retire_machine` drops its unlocked `get_machine` pre-check and `cross_group_retire_forbidden`, calling `repositories.retire_machine(session, machine_id, expected_namespace=ctx.namespace)` directly under `FOR UPDATE` lock (retaining default `ToolPolicy="deny"`).
  - Update tool descriptions in `transport/runtime_mcp.py` (`attach_machine` / `retire_machine` scoped to same-`namespace`; `create_machine` / `machine_fork` noting lifecycle ownership under `ctx.resource_group_id`) and module docstrings in `loop/tools.py`.
- Update channel-facing runtime tools (all fail-closed scoped to `kaly_channel_members` where `thread_id == ctx.thread_id`):
  - `list_joined_channels()` (standard): lists all Channels joined by `ctx.thread_id` with `channel_id`, `role`, `auto_wake`, `last_consumed_seq`, `status`.
  - `list_channel_members(channel_id)` (standard): requires `ctx.thread_id` membership (`member | moderator | observer`) on `channel_id`; returns all members (`actor_kind`, `actor_id`, `role`, `auto_wake`).
  - `read_channel_messages(channel_id, after_seq=0, limit=50, only_mentioned_me=False, unread_only=False)` (standard): loads `ChannelMember` row for `(channel_id, "thread", ctx.thread_id)` for fail-closed membership check, computes `effective_after_seq = max(after_seq, member.last_consumed_seq) if unread_only else after_seq`, and calls `list_channel_messages(channel_id, after_seq=effective_after_seq, limit=limit, mentioned_actor=f"thread:{ctx.thread_id}" if only_mentioned_me else None)` (strictly read-only; never mutates `last_consumed_seq`).
  - `search_channel_messages(query, channel_id=None, limit=20, only_mentioned_me=False)` (standard): restricts search scope to `[channel_id]` (verified member) or all currently joined `channel_id`s of `ctx.thread_id`, passing `mentioned_actor=f"thread:{ctx.thread_id}"` when `only_mentioned_me=True`.
  - `reply_to(to, content, mentions?, attachments?)`, `deliver_draft(draft_id, to, mentions?)`, `discard_draft(draft_id)`: `to` accepts strictly `channel:<id>`, enforced via `EgressGate` and `MessageRouter.deliver` (removing `"mirrored"` from tool responses).

---

## 5. Stateless HTTP & WebSocket Gateway (`apps/kaly/server/src/kaly/gateway/`)

### 5.1 HTTP API v3 Surface

| Endpoint | Contract Changes |
| --- | --- |
| `GET /v3/resource-groups/{group_id}/channels` | **New**: lists all `Channel`s owned by `group_id` (symmetric with `/machines`). |
| `GET /v3/resource-groups/{group_id}/threads` | **New**: lists all `Thread`s owned by `group_id` with status, `profile_id`, mounts, and `channel_memberships`. |
| `POST /v3/resource-groups/{group_id}/machines`<br/>`GET /v3/machines/{machine_id}`<br/>`POST /v3/machines/{machine_id}/fork` | Removes `allow_cross_group_mount` from `CreateMachineRequest`, `ForkMachineRequest` (existing `extra="forbid"` rejects legacy payloads with `422`), and `serialize_machine`. |
| `POST /v3/channels` | Accepts `resource_group_id`, `channel_id?`, `dispatch_policy`, `members?: [{actor_kind, actor_id, role?, auto_wake?}]`. Seeds zero built-in members; removes `default_responder` from create (`default_responder` is configured via `PATCH /v3/channels/{channel_id}`). |
| `GET /v3/channels/{channel_id}` | Returns Channel metadata and `members` (`actor_kind`, `actor_id`, `role`, `auto_wake`, `last_consumed_seq`, timestamps). |
| `PATCH /v3/channels/{channel_id}` | Updates `dispatch_policy` and `default_responder` (validated against active `auto_wake=true` `member \| moderator` `Thread`s). |
| `POST /v3/channels/{channel_id}/members` | **Sole member write endpoint** (removes `PATCH /v3/channels/{channel_id}/members` and legacy `member_id` / `_infer_actor_kind`): idempotent upsert of `{actor_kind, actor_id, role?, auto_wake?}` trusting opaque non-`thread` IDs without external auth, enforcing same `namespace` only for `thread`, preserving `last_consumed_seq` on conflict, and clearing `default_responder` if matched `Thread` becomes `observer` or `auto_wake=false`. |
| `DELETE /v3/channels/{channel_id}/members` | Requires query params `actor_kind` and `actor_id` (removes JSON body `DeleteChannelMemberRequest`, `member_id`, and fallback scan); removes membership without archiving `Thread` and clears `default_responder` if matched. |
| `POST /v3/channels/{channel_id}/deliver` | Sole message ingress: requires `from` (`{kind, id, display_name?}` — drops `user:anonymous` default), `content`, `origin`, `mentions?`, `when`, `idempotency_key`, `input_id`, `causation_id`, `correlation_id`, `metadata`. Enforces uniform writable-member check on `from`. Removes `message_kind`, `to`, `target_thread_id`, `target_message_id`. Response replaces `system_notices` with `blocked_threads: [{thread_id, reason, remaining_credits}]`. |
| `GET /v3/channels/{channel_id}/messages` | Removes `message_kinds` and `_parse_message_kinds_query`; adds optional `mentioned_actor` (`kind:id`). Returns top-level `mentions` (drops `message_kind` and `to`). |
| `POST /v3/channels/{channel_id}/archive` | Archives only the `Channel` and detaches `Thread` memberships (`detached_thread_ids`); removes `ArchiveChannelRequest` (`retire_exclusive_machines`) and Thread cascade archive. |
| `POST /v3/threads` | Requires `resource_group_id`; accepts `thread_id?`, `profile_id?`, `harness?`, `runtime_config?`, `channel_memberships?: [{channel_id, role?, auto_wake?}]`, `machine_mounts?: [...]`. Removes `channel_id`, `channel_role`, `addressing_mode`, `namespace`, `auto_wake_credit_limit`, `credit_pool_group_id`. |
| `GET /v3/threads/{thread_id}` | Returns `thread_id`, `namespace`, `resource_group_id`, `profile_id`, `status`, `has_pending_work`, `last_seq`, `last_config_hash`, `harness_config`, `channel_memberships`, `machines` (dropping `allow_cross_group_mount` from `serialize_thread_mount`), timestamps. Removes `channel_id`, `addressing_mode`, `last_consumed_channel_seq`, `pending_actions`. |
| `POST /v3/threads/{thread_id}/machines` | Enforces strictly same `namespace` (`cross_namespace_forbidden`); removes `allow_cross_group_mount` from serialized mount output. |
| `GET /v3/threads/{thread_id}/events` | Adds optional `event_types` query filter (comma-separated or repeated) supporting direct transcript queries (`event_types=transcript_input,transcript_output`). |
| `POST /v3/threads/{thread_id}/archive` | Archives only this `Thread` (optional `retire_exclusive_machines` handled directly via `ArchiveThreadResult.detached_machine_ids` in `routes_threads.py`, retiring only exclusive Machines with matching `resource_group_id`); removes `archive_channel_if_last` and `cascade_channel`. |
| `POST /v3/threads/{thread_id}/actions/{action_id}/*` | **Removed**. |
| `POST /v3/messages/search` | Removes `message_kinds` and `invalid_message_kinds`; adds optional `mentioned_actor` (`kind:id`); `resource_group_ids` / `channel_ids` fail-closed scope unchanged. |
| `POST /v3/revocations` | Resolves `channel_ids -> affected thread_ids` via `kaly_channel_members WHERE thread_id IS NOT NULL`. |

### 5.2 Multiplexed `WS /v3/stream` (`gateway/stream.py`)

Pure cursor-based stream (`after_seq`, `include_ephemeral`, `include_execution_steps`; removes `message_kinds` and all per-message payload filtering from `subscribe`, `_replay_channel_rows`, and `_forward_channel_live_frame`):

- **`target.kind == "channel"`**:
  - Replays `ChannelMessage` (carrying top-level `mentions`, without `message_kind` or `to`) -> `replay_end` -> live `live_event` (`ChannelMessage`).
  - Forwards `ephemeral_delta` (`text_delta` / `draft_reset` / `turn_aborted`) when `include_ephemeral=true`.
  - Forwards `execution_step` when `include_execution_steps=true` (for turns with `origin_channel_id == channel_id`, plus `auto_wake_blocked` targeting `channel_id`). Does not forward `thinking_delta`.
- **`target.kind == "thread"`**:
  - Replays `ThreadEvent` -> `replay_end` -> live `live_event` (`ThreadEvent`, including `transcript_input`, `transcript_output`, and `auto_wake_blocked`) + all `ephemeral_delta` kinds (`thinking_delta`, `text_delta`, `draft_reset`, `turn_aborted`) when `include_ephemeral=true`.
- **`target.kind == "resource_group"`**: unchanged aggregation over the RG's `Channel`s without `message_kinds` filtering.

---

## 6. Kapy Backend, Frontend, Integration Tests, E2E Script, and Design Docs

### 6.1 `apps/kapy/backend/` & `packages/kapy_integration/`

- `kaly_client/{__init__,http}.py` & `api/proxy_routes.py`:
  - Keep `upsert_channel_member` (`POST /channels/{id}/members`) and `delete_channel_member` (`DELETE /channels/{id}/members?actor_kind=...&actor_id=...`, removing `OptionalJsonObjectBody`); remove `patch_channel_member` (`PATCH /channels/{id}/members`).
  - Add `list_resource_group_channels` (`GET /resource-groups/{id}/channels`) and `list_resource_group_threads` (`GET /resource-groups/{id}/threads`).
  - Remove `_normalize_message_kinds` and `message_kinds` forwarding; forward optional `mentioned_actor` on `GET /api/channels/{channel_id}/messages` and `POST /api/messages/search`.
  - Remove `resolve_thread_action`, `ActionDecision` (including `__init__.py` export), and `POST /api/threads/{thread_id}/actions/{action_id}/{decision}`.
  - Remove `_sync_bookmark` call from `POST /api/threads` (bookmarks sync strictly from `POST /api/channels`).
- `api/schemas.py` & `packages/kapy_integration/tests/test_live_contract.py`: narrow `AdmissionPurpose = Literal["wake", "renew"]` (removing `approved_action`).

### 6.2 `apps/kapy/frontend/`

- `api/types.ts`, `api/http.ts`, `api/stream.ts`, `__tests__/views.spec.ts`:
  - Remove `allow_cross_group_mount` from `Machine`, `CreateMachineRequest`, `ForkMachineRequest`, and test fixtures.
  - Update `ChannelMember` / `ChannelMemberRole` (`member | moderator | observer`) with `auto_wake` and `last_consumed_seq`; remove unused `ChannelPatchRequest.status`; update `MessageEnvelope` with top-level `mentions: string[]` (removing `message_kind`, `to`, and duplicate `content.mentions`); replace `system_notices` with `blocked_threads` on `DeliverResponse`; remove `MessageKind`, `MESSAGE_KINDS`, `PendingAction`, `ActionDecision`, `addressing_mode`, `channel_id` on `Thread`, and `cascade_channel` / `archive_channel_if_last`.
  - Add `listResourceGroupThreads`, update `upsertChannelMember` / `deleteChannelMember(channelId, actorKind, actorId)`, and forward optional `mentioned_actor` on message reads and search; remove `message_kinds` parameters, `patchChannelMember`, and `resolveThreadAction`.
- Components & Views:
  - Delete `components/ActionCard.vue`; in `MessageTimeline.vue` and `styles/theme.css`, remove `ActionCard` imports, `extractPendingAction`, `kind-*` classes/badges (keeping `.kind-draft` only), `.kind-system` / `.kind-actor_signal` / `.kind-action_card` styles, and `-> to` display (render `mentions` chips instead).
  - `views/MachinesPanel.vue`: remove `createAllowCrossGroup` state/checkbox, `allow_cross_group_mount` badge, and inspector cross-group label (`access_mode / cross_group` -> `access_mode`).
  - `utils/helpers.ts`: `hydrateChannelThreads` filters `channel.members` strictly by `member.actor_kind === "thread"` (removing role guesswork and `default_responder` fallback).
  - `components/ChannelCreateModal.vue`: create `Channel` with initial writable workbench user member (`{actor_kind: "user", actor_id: "chat_user", role: "member"}`) -> create `Thread`(s) with `channel_memberships: [{channel_id, role: "member", auto_wake: true}]` -> patch `default_responder` when 1 agent is selected.
  - `components/AddMemberModal.vue`: streamline into **2 modes** aligned 1:1 with backend endpoints: (1) **Create new Agent Thread** (`createThread` with `channel_memberships` including `role` and `auto_wake`); (2) **Attach existing actor** (`upsertChannelMember` with `actor_kind: thread | user | external_actor`, `actor_id` using `listResourceGroupThreads(channel.resource_group_id)` as suggestions when `actor_kind === "thread"` while permitting any same-`namespace` `thread_id`, `role`, and `auto_wake`).
  - `views/ChannelsView.vue`:
    - Remove `searchKinds`, `res.message_kind` fallback, stale `"member Threads archived"` archive copy, `composer-target-select` (`targetChoice`), and duplicate `content.mentions`.
    - Support filtering timeline/search by `mentioned_actor` (e.g., `"user:chat_user"` or a selected member); the channel composer always calls `deliverChannelMessage` with `from: {kind: "user", id: "chat_user"}` and top-level `mentions`, recording `recentInputByThread` directly from `woken_thread_ids`.
  - `components/ThreadInspector.vue`: remove `pending_actions` and `addressing_mode` badges; render `channel_memberships` (`channel_id`, `role`, `auto_wake` toggle via `upsertChannelMember`, `last_consumed_seq`) plus a `Leave` button (`deleteChannelMember`, keeping the Thread alive); call `archiveThread(threadId)` without `cascade_channel`.

### 6.3 `deploy/scripts/e2e_compose_verify.py` & `design/`

- Update `deploy/scripts/e2e_compose_verify.py` to register writable `user` / `external_actor` members in `POST /v3/channels` (`members`) and attach `Thread`s via `channel_memberships` / `POST /v3/channels/{id}/members` (removing `channel_role`, `addressing_mode`, `message_kind`, `message_kinds`, and `to` on deliver).
- Update authoritative specs in `design/kaly/{concepts,01-runtime-and-storage,02-agent-loop,03-egress-and-messaging,04-machine-and-stub,05-interfaces,06-transport-mcp-and-oar}.md`, `design/decisions.md` (`LD-2`, `LD-3`, `LD-11`, `LD-12`), `design/kapy/{01-backend-and-storage,02-vue-frontend}.md`, and `design/kaly_dify_integration/{01-architecture,evolution/03-openapi-and-persistent-machines,foundation/01-host-adapter-and-auth}.md` to establish `namespace` as the sole isolation boundary and `ResourceGroup` strictly as a flat lifecycle & anti-loop credit identifier (removing `allow_cross_group_mount` / `allow_cross_group_join` and same-group permission gates), alongside M:N `Channel <-> Thread` orthogonality, pure homogeneous `Channel`s, unified `ChannelMember` with `auto_wake`, pure-Channel `Thread` I/O, persisted `mentions` filtering, `kaly_thread_events` transcript projection, and removal of `PendingAction`.
