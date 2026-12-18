# Orthogonal `M:N` `Channel <-> Thread` Architecture — Implementation Delivery Report

Authoritative proposal:
- [261218-orthogonal-channel-thread.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261218-orthogonal-channel-thread.md)

This implementation refactors Kaly, Kapy (backend and frontend), `kapy_integration`, the Compose E2E verification script, and the `design/` specifications so that `Channel` and `Thread` are fully orthogonal `M:N` peers under flat `ResourceGroup`s, `namespace` is Kaly's sole isolation boundary, `Channel` participation uses a unified polymorphic membership and write-gating model, `Thread` context rebuild projects deterministically from `kaly_thread_events`, and blocking `PendingAction` approvals are removed without backward-compatibility shims.

---

## 1. Interfaces & Contracts

### 1.1 Kaly HTTP v3 API & WebSocket Stream

#### Channels & Unified Membership ([routes_channels.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_channels.py), [schemas.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/schemas.py))
- **`POST /v3/channels`** (`201`): Creates a standalone `Channel` (`resource_group_id`, optional `channel_id`, `dispatch_policy: "mention_only" | "moderator" | "broadcast"`). Does not accept initial subscriptions, `default_responder`, or `allow_cross_group_join`; creates zero built-in `system` member rows.
- **`GET /v3/channels/{channel_id}`**: Returns `Channel` metadata (including `default_responder`) and its active `members` list (`actor_kind`, `actor_id`, `role`, `auto_wake`, `last_consumed_seq`, `joined_at`, `updated_at`).
- **`PATCH /v3/channels/{channel_id}`**: Updates `dispatch_policy` and/or `default_responder`. Setting `default_responder` requires the target `Thread` to be an active `member | moderator` of the channel with `auto_wake=true`; otherwise fails closed with `409 invalid_state`.
- **`POST /v3/channels/{channel_id}/members`**: Idempotent upsert registering or updating an actor's membership (`actor_kind`, `actor_id`, `role: "member" | "moderator" | "observer"`, optional `auto_wake: bool`).
  - Non-`thread` actors (`user`, `external_actor`, etc.) are registered directly with caller-supplied opaque `(actor_kind, actor_id)` (no external auth lookup in Kaly; `auto_wake` defaults to `false` and rejects `true` with `422`/`409 invalid_state`).
  - `actor_kind == "thread"` verifies the `Thread` exists, is not `archived` (`409 target_archived`), and shares the channel's `namespace` (`403 cross_namespace_forbidden`). Joining a non-empty channel initializes `last_consumed_seq = channel.last_seq` (join-from-now); subsequent upserts preserve `last_consumed_seq`.
  - When `auto_wake` is omitted on insert: defaults to `true` for `thread` with `role IN ('member', 'moderator')` and `false` otherwise. When omitted on update: demoting to `observer` sets `auto_wake=false`, promoting from `observer` sets `auto_wake=true`, and updating between `member`/`moderator` preserves the existing `auto_wake`. Demoting a `default_responder` to `observer` or `auto_wake=false` clears `channel.default_responder`.
- **`DELETE /v3/channels/{channel_id}/members?actor_kind=...&actor_id=...`**: Detaches the membership edge without archiving either endpoint; clears `channel.default_responder` if the detached actor was `default_responder`.
- **`POST /v3/channels/{channel_id}/deliver`**: Sole message delivery entrypoint across the entire runtime.
  - Enforces uniform write gating across all writers (`from` must exist in `kaly_channel_members` with `role IN ('member', 'moderator')`, and if `from.kind == "thread"` the thread must not be `archived`; otherwise fails closed with `403 channel_write_forbidden`).
  - Accepts `idempotency_key`, `input_id`, `from`, `content`, `origin`, `when`, optional `mentions`, `causation_id`, `correlation_id`, `metadata`. Rejects removed `message_kind` and `to` fields.
  - Returns `message` (containing persisted canonical `mentions: list[str]` in `"kind:id"` format and no `message_kind` or `to`), `message_id`, `channel_id`, `seq`, `created`, `woken_thread_ids`, `delivery_ids`, `blocked_threads: [{thread_id, reason, remaining_credits}]` (replacing `system_notices`), and `budget_hints`.
- **`GET /v3/channels/{channel_id}/messages`**: Paginates committed messages via `after_seq`, `limit`, and optional `mentioned_actor` (canonical `"kind:id"`). Removes `message_kinds`.
- **`POST /v3/channels/{channel_id}/archive`**: Idempotently archives the channel (`status -> "archived"`), detaches `Thread` memberships on that channel without archiving participating `Thread`s, preserves historical non-`Thread` member rows, and publishes subscription retirement control for `channel_id`.

#### Threads, ResourceGroups, Machines & Governance ([routes_threads.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_threads.py), [routes_resource_groups.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_resource_groups.py), [routes_machines.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_machines.py), [routes_governance.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_governance.py))
- **`GET /v3/resource-groups/{group_id}/channels`**: Lists channels owned by a `ResourceGroup` (symmetric with `GET /v3/resource-groups/{group_id}/threads` and `.../machines`).
- **`POST /v3/threads`** (`201`): Creates a standalone `Thread` inside an active `ResourceGroup`, with optional transactional `channel_memberships: [{channel_id, role?, auto_wake?}]` and `machine_mounts` (both accepting any active target within the same `namespace`). Removes `channel_id`, `channel_role`, and `addressing_mode`.
- **`GET /v3/threads/{thread_id}`**: Returns `Thread` metadata (no `channel_id`, `last_consumed_channel_seq`, or `addressing_mode`), `channel_memberships`, and mounted `machines`.
- **`GET /v3/threads/{thread_id}/events`**: Paginates durable `ThreadEvent` rows (including `transcript_input`, `transcript_output`, and `auto_wake_blocked`).
- **`POST /v3/threads/{thread_id}/archive`**: Archives only the `Thread` without cascading to any `Channel`; detaches its channel memberships and machine mounts. Accepts only `retire_exclusive_machines: bool` (retiring exclusively mounted active `Machine`s owned by the same `ResourceGroup`, never borrowed external `Machine`s). Removes `cascade_channel` and `archive_channel_if_last`.
- **`POST /v3/threads/{thread_id}/machines`**, **`POST /v3/resource-groups/{group_id}/machines`**, **`POST /v3/machines/{machine_id}/fork`**: Remove `allow_cross_group_mount` from all request and response schemas; same-`namespace` cross-`ResourceGroup` mounting and derivation are permitted directly while cross-`namespace` attempts fail closed with `403 cross_namespace_forbidden`.
- **`POST /v3/messages/search`**: Scopes FTS queries by `resource_group_ids` / `channel_ids` and optional canonical `mentioned_actor` (`"kind:id"`). Removes `message_kinds`.
- **`POST /v3/revocations`**: Accepts `channel_ids` in addition to `thread_ids`, `resource_group_ids`, `machine_ids`, `profile_ids`, and `namespace`.
- **`WS /v3/stream`** ([stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py)): Channel subscriptions use pure cursor replay (`channel_id`, `after_seq`, `include_execution_steps`, `include_deltas`, `include_live_events`) without `message_kinds` filtering.

#### Breaking API & SPI Removals
- Removed `POST /v3/threads/{thread_id}/deliver` (all `Thread` I/O flows strictly through `Channel`s).
- Removed `GET /v3/threads/{thread_id}/actions`, `POST /v3/threads/{thread_id}/actions/{action_id}/resolve`, `PendingAction` models/schemas, `action_card` events, `require_approval` tool policy, and `approved_action` on `AdmissionPurpose` (`AdmissionPurpose = Literal["wake", "renew"]` in [protocols.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/spi/protocols.py)).
- Removed `PATCH /v3/channels/{channel_id}/members/{member_id}`, `message_kind` / `message_kinds`, `allow_cross_group_mount`, `cross_group_mount_forbidden`, `cross_group_join_forbidden`, `cross_group_*_forbidden`, and `addressing_mode`.
- Domain errors ([errors.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/errors.py)): `ForbiddenError` uses `cross_namespace_forbidden` (cross-namespace join/mount/derivation/tool access) and `channel_write_forbidden` (non-writable or non-member channel write).

### 1.2 Agent Runtime Tools & Egress Addressing ([tools.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/tools.py), [runtime_mcp.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/transport/runtime_mcp.py))
- **Binary Tool Policy**: `runtime_config.tool_policies` accepts only `"allow" | "deny"` (rejecting `"require_approval"`).
- **Standard Tools (Enabled by Default)**:
  - `reply_to(to, content, mentions?, attachments?)` and `deliver_draft(draft_id, to, mentions?)`: `to` must strictly match `"channel:<channel_id>"` for a joined writable (`member | moderator`) active `Channel` (non-channel targets and `observer`/unjoined channels fail closed).
  - `list_joined_channels()`: Returns joined channels with `channel_id`, `role`, `auto_wake`, `last_consumed_seq`, and `status`.
  - `list_channel_members(channel_id)`: Returns active members of a joined channel; rejects unjoined channels fail closed (`channel_access_forbidden`).
  - `read_channel_messages(channel_id, after_seq=0, limit=50, only_mentioned_me=False, unread_only=False)`: Read-only channel history inspection for joined channels (never advances `last_consumed_seq`; `unread_only=True` resolves `after_seq = max(after_seq, member.last_consumed_seq)`).
  - `search_channel_messages(query, channel_id=None, limit=20, only_mentioned_me=False)`: Full-text search restricted to the thread's joined channels (or a specific joined `channel_id`; unjoined `channel_id` fails closed).
  - `list_attached_machines()` and `machine_keep_awake(...)` (operates on any mounted `rw` managed machine, including cross-`ResourceGroup` mounts in the same `namespace`).
- **Policy-Gated Tools (Denied by Default)**: `POLICY_GATED_RUNTIME_TOOLS = {create_machine, attach_machine, detach_machine, retire_machine, machine_fork, machine_snapshot}`. When explicitly enabled via `"allow"`, all six enforce `ctx.namespace` as the sole isolation boundary (allowing cross-`ResourceGroup` operations within the same `namespace`), while newly created or derived `Machine`s and `Snapshot`s are owned by `ctx.resource_group_id`.
- **Removed Runtime Tools**: `request_user_approval` is removed.

### 1.3 Kapy Backend, Frontend & E2E Contracts
- **Kapy Backend Proxy** ([proxy_routes.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/proxy_routes.py), [http.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/kaly_client/http.py)): Exposes `/api/resource-groups/{group_id}/channels`, `/api/channels/{channel_id}/members` (`POST` upsert and `DELETE` with `actor_kind`/`actor_id` query params), `mentioned_actor` on `/api/channels/{channel_id}/messages` and `/api/messages/search`, and removes `/api/threads/{thread_id}/deliver`, `/api/threads/{thread_id}/actions/*`, `message_kinds`, and `allow_cross_group_mount`.
- **Kapy Frontend** ([types.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/types.ts), [http.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/http.ts), [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue)):
  - Channel creation registers human and agent participants as explicit members via `POST /api/channels/{id}/members` (or `POST /api/threads` with `channel_memberships`) and sets `default_responder` via `PATCH /api/channels/{id}`.
  - Supports managing polymorphic members (`actor_kind`, `actor_id`, `role`, `auto_wake`), toggling `auto_wake`, filtering timeline/search by `mentioned_actor`, and displaying `blocked_threads` / `auto_wake_blocked` notices.
  - Removes `ActionCard.vue`, `message_kind` filters/badges, `allow_cross_group_mount` toggles/badges, `deliverThreadMessage`, and `ChannelMember.display_name` / `Thread.harness` legacy fields.
- **Compose E2E Script** ([e2e_compose_verify.py](file:///home/beautyyu/Development/kapy_v2/deploy/scripts/e2e_compose_verify.py)): Exercises orthogonal `Channel` + `Thread` creation, explicit member registration (`user` + `thread`), `mentioned_actor` search filtering (verifying positive inclusion and non-mentioned exclusion), and non-cascading `archive_thread` / `archive_channel`.

---

## 2. Underlying Data Models & Storage

### 2.1 Kaly PostgreSQL Schema (`0003_orthogonal_channel_thread`)
Migration: [0003_orthogonal_channel_thread.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/migrations/versions/0003_orthogonal_channel_thread.py); ORM models: [models.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/models.py).

Kaly retains **14 core tables** with the following schema contract changes:
- **Dropped Table**: `kaly_pending_actions` is dropped completely.
- **`kaly_channel_members` (Polymorphic M:N Membership Edge)**:
  - Composite primary key `(channel_id, actor_kind, actor_id)` with `channel_id FK kaly_channels.channel_id ON DELETE CASCADE`.
  - Nullable `thread_id FK kaly_threads.thread_id ON DELETE CASCADE` for database-level cleanup when a `Thread` is purged, paired with partial index `ix_kaly_cm_thread` on `(thread_id) WHERE thread_id IS NOT NULL`.
  - Check constraints:
    - `ck_kaly_cm_role`: `role IN ('member', 'moderator', 'observer')`.
    - `ck_kaly_cm_thread_fk`: `(actor_kind = 'thread' AND thread_id IS NOT NULL AND thread_id = actor_id) OR (actor_kind <> 'thread' AND thread_id IS NULL)` (explicit `IS NOT NULL` prevents PostgreSQL three-valued `UNKNOWN` bypass).
    - `ck_kaly_cm_auto_wake`: `NOT auto_wake OR (actor_kind = 'thread' AND role IN ('member', 'moderator'))`.
  - Per-membership watermark `last_consumed_seq BIGINT NOT NULL DEFAULT 0` (replacing `kaly_threads.last_consumed_channel_seq`).
- **`kaly_threads`**:
  - Drops `channel_id`, `last_consumed_channel_seq`, `addressing_mode`, and `ix_kaly_threads_channel`.
  - Status enum restricted to `idle | running | interrupted | archived`.
- **`kaly_channel_messages`**:
  - Drops `message_kind`, `to_kind`, `to_id`, `ck_kaly_cmsg_kind`, and `ix_kaly_cmsg_channel_kind_seq`.
  - Adds `mentions TEXT[] NOT NULL DEFAULT '{}'` with GIN index `ix_kaly_cmsg_mentions`.
- **`kaly_inbox_deliveries`**:
  - `channel_message_id` is strictly `NOT NULL FK kaly_channel_messages.message_id ON DELETE CASCADE`.
  - Drops `delivery_kind`, `action_id`, and `priority`; FIFO polling index is `ix_kaly_inbox_thread_status_created (target_thread_id, status, created_at)`.
- **`kaly_thread_events` & `kaly_thread_checkpoints`**:
  - `kaly_thread_events` adds partial index `ix_kaly_tev_thread_transcript_seq (thread_id, seq) WHERE event_type IN ('transcript_input', 'transcript_output')` to back deterministic context rebuild without a separate transcript table.
  - `kaly_thread_checkpoints` adds `last_transcript_event_seq BIGINT NOT NULL DEFAULT 0` to track the highest `kaly_thread_events.seq` already folded into the checkpoint snapshot.
- **`kaly_machines`**:
  - Drops `allow_cross_group_mount`.

### 2.2 Ownership & Isolation Invariants
- **`namespace` as Sole Isolation Boundary**: Cross-`ResourceGroup` `M:N` edges (`kaly_channel_members` and `kaly_thread_machines`), `Machine` derivation (`create_machine` from `source`, `machine_fork`, `machine_snapshot`), and agent machine tools require only `source.namespace == target.namespace`. Cross-`namespace` access fails closed with `403 cross_namespace_forbidden`.
- **`ResourceGroup` as Flat Lifecycle & Credit-Pool Scope Only**: Each `ResourceGroup` owns flat sets of `Channel`s, `Thread`s, `Machine`s, and `Snapshot`s for fate-sharing retirement/tombstone reclamation and anti-loop credit pooling; it imposes zero access-control boundary between resources in the same `namespace`.

---

## 3. Lifecycles

### 3.1 `Channel` & Membership Lifecycle
- **Creation**: Creating a `Channel` initializes `status="active"`, `last_seq=0`, and zero initial members. Hosts explicitly register human, external, and `Thread` members before writing.
- **Membership Mutations & `default_responder`**:
  - Leaving a channel (`DELETE /v3/channels/{id}/members`) or demoting a member to `observer` / `auto_wake=false` immediately clears `kaly_channels.default_responder` if it pointed to that `Thread`.
  - Archiving a `Channel` transitions `status -> "archived"`, locks further writes (`409 channel_retired`), detaches all `Thread` membership rows on that channel (without archiving those `Thread`s), and preserves historical non-`Thread` member rows for read-only auditability.

### 3.2 `Thread`, `ResourceGroup` & Tombstone Lifecycle
- **Thread States**: Four orthogonal states (`idle`, `running`, `interrupted`, `archived`) with no `waiting_deferred` state.
- **`archive_thread`**: Transitions only the target `Thread` to `archived`, cancels any active run with `force` + incremented `fencing_token`, deletes all `kaly_channel_members` rows where `thread_id == target`, and detaches all `kaly_thread_machines` mounts. Never cascades to any `Channel` and does not scan/mutate `kaly_channels.default_responder` on peer channels (archived defaults are filtered at routing time). When `retire_exclusive_machines=True`, retires only active exclusively mounted `Machine`s owned by the `Thread`'s own `ResourceGroup`.
- **`retire_resource_group`**:
  - Synchronously transitions the RG to `retired`, owned `Channel`s and `Thread`s to `archived`, owned active `ownership_mode="managed"` `Machine`s to `retired` (queued for Worker GC), and owned active `ownership_mode="attached"` `Machine`s synchronously to `detached`.
  - Detaches `Thread` memberships on owned `Channel`s (preserving historical non-`Thread` rows) and all memberships held by owned `Thread`s across all channels, without archiving external `Channel`s/`Thread`s or mutating external `default_responder` columns.
  - Force-detaches mounts on owned `Machine`s (invalidating `machine_local` checkpoints referencing them) and detaches mounts held by owned `Thread`s on borrowed external `Machine`s without mutating those external `Machine` rows.
- **`purge_tombstoned_scope`**: Physically deletes all owned scope entities plus any dangling cross-`ResourceGroup` `kaly_channel_members` and `kaly_thread_machines` rows pointing to purged `Thread`s or `Machine`s.

### 3.3 Turn Ingestion, Crash Recovery & Deterministic Context Rebuild
- **Scoped Multi-Channel Ingestion** ([checkpoint.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/checkpoint.py)):
  - Consumes pending `InboxDelivery` rows in FIFO order, verifies active `ChannelMember` existence before including a channel in `touched_channel_ids`, `origin_channel_id`, or `causation_message_id` (stale deliveries from detached or archived channels are skipped cleanly), and catches up unread messages strictly on touched channels up to any `min_pending_deferred_seq` barrier.
  - Untouched joined channels (including `observer` channels) are never scanned and their `last_consumed_seq` watermarks remain unchanged.
  - Each ingested message writes a self-contained `ThreadEvent(event_type="transcript_input")` (`channel_id`, `channel_message_id`, `channel_seq`, `from`, `origin`, `mentions`, `text`, `attachments`) and advances `kaly_channel_members.last_consumed_seq`.
  - Each committed outbound reply writes a self-contained `ThreadEvent(event_type="transcript_output")` (`channel_id`, `channel_message_id`, `channel_seq`, `mentions`, `text`, `attachments`, `source`).
- **Deterministic Rebuild & Crash Recovery** ([runner.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/runner.py), [oar_driver.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/oar_driver.py)):
  - `rebuild_context_from_thread` reconstructs model history solely from `kaly_thread_events` (`transcript_input` / `transcript_output`) with standardized inbound headers `[from: <kind>:<id> | channel: <channel_id> | seq: <channel_seq>]`, remaining 100% functional even after a `Thread` leaves a `Channel` or a cross-group `Channel` is archived/purged.
  - Automatic rebuild (`missing_checkpoint` when `checkpoint is None and thread.last_seq > 0`, `invalidated` checkpoint, `corrupted_checkpoint`, or `harness_switched`) preserves `was_interrupted` during crash recovery (only explicit `POST /v3/threads/{id}/rebuild-context` clears `was_interrupted`), ensuring Turn-1 post-ingest crashes or crash+invalidation recoveries execute the turn instead of dropping to `noop`.
  - On normal resumed turns (both `control_plane` and OAR `machine_local`), any `transcript_input` / `transcript_output` events committed at `seq > checkpoint.last_transcript_event_seq` are folded exactly once before advancing `last_transcript_event_seq`.

---

## 4. Other Externally Observable Behavior

- **Mention Resolution & Routing** ([router.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/router.py)):
  - Explicit `mentions` and inline `@<actor>` tokens are normalized against active channel members into canonical `"kind:id"` strings persisted in `kaly_channel_messages.mentions`. `@mention` matching never resolves `Thread.profile_id`.
  - Only non-archived `Thread` members with `role IN ('member', 'moderator')` and `auto_wake=true` are eligible wake candidates under `dispatch_policy` (`mention_only` with `default_responder` fallback on `origin="user"` when no explicit mentions exist; `moderator`; `broadcast`). Self-echo is always suppressed.
- **Anti-Loop Credit Handling & Off-Bus Diagnostics**:
  - When a `Thread` wake is blocked by `auto_wake_paused` or exhausted `auto_wake_credits`, no synthetic message is inserted into `kaly_channel_messages`. Instead, `DeliveryResult` / HTTP `deliver` returns `blocked_threads`, and when the delivery originates from a `Thread` via `EgressGate`, a fenced `ThreadEvent(event_type="auto_wake_blocked", causation_message_id=msg.message_id, payload={channel_id, blocked_threads})` is appended to the sender `Thread` and fanned out as an `execution_step` to `target_channel_id`.
  - Human deliveries (`origin="user"`) reset `auto_wake_credits` on both the channel's credit pool and the distinct credit pools of any cross-`ResourceGroup` woken `Thread`s.
- **Egress Addressing & Streaming Isolation** ([gate.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/gate.py), [_stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/_stream.py)):
  - `TurnStreamFilter` authorizes plain-text output strictly against joined writable `Channel`s: explicit `@to: channel:<id>` first-line addressing or standalone `DONE`. Implicit fallback to `origin_channel_id` is enabled **only** when the `Thread` has exactly one active writable joined channel (`set(authorized_channel_ids) == {origin_channel_id}`); multi-channel `Thread`s have no implicit default and enter `VIOLATION_HOLD` if `@to:` is omitted.
  - `DeltaCoalescer` flushes the first authorized text delta immediately (0ms TTFT), registering the target channel in `streamed_channel_ids` before short-lived `draft_reset` / `turn_aborted` broadcasts.
- **Proposal Refinements Preserved in Implementation**:
  - `ck_kaly_cm_thread_fk` explicitly includes `thread_id IS NOT NULL` under `actor_kind = 'thread'` to close the PostgreSQL three-valued-logic bypass.
  - `archive_thread` and `retire_resource_group` leave `kaly_channels.default_responder` unmutated on peer channels and rely on routing-time archived-thread filtering (avoiding cross-RG channel table scans/locks), while `archive_channel` / `retire_resource_group` retain non-`Thread` member rows on archived channels for read-only auditability.
