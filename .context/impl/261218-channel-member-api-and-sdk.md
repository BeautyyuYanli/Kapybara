# Channel Member-Perspective API, Python Member SDK, Streaming, Callbacks, and Unified Member Invocation Framework — Implementation Delivery Report

Authoritative proposal:
- [261218-channel-member-api-and-sdk.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261218-channel-member-api-and-sdk.md)

This implementation separates Kaly's Host Control Plane (`/v3/*` and `WS /v3/stream`) from a runtime-decoupled Channel Member Plane (`/v3/member/*` and full-duplex `WS /v3/member/stream`), replaces free-text mention scanning and legacy correlation fields with structured `to` + `reply_to` addressing and `stream_id`-correlated streaming deltas, adds worker-dispatched zero-delay signed webhook callbacks, delivers the standalone zero-kernel-dependency Python SDK (`kaly-member`), and unifies internal `Thread` channel operations, external bots/workflows, and Kapy onto the Member Plane framework.

---

## 1. Interfaces & Contracts

### 1.1 Member Plane Authentication ([member_auth.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/member_auth.py), [tokens.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/member/tokens.py))

All `/v3/member/*` HTTP routes and `WS /v3/member/stream` upgrades authenticate a `MemberPrincipal(namespace, actor_kind, actor_id, display_name)` from HTTP / WebSocket upgrade headers (never URL query parameters):

- **Stateless Member Token**: `Authorization: Bearer kmt_v1.<claims_b64url>.<sig_b64url>` carrying HMAC-SHA256-signed claims `{"ns": str, "ak": str, "ai": str, "dn"?: str, "exp": int}`. Expired, malformed, or invalid signatures fail closed with HTTP `401 unauthorized` (WS close `4001`).
- **Control-Plane On-Behalf-Of (OBO) Delegation**: Control Plane `Authorization: Bearer <KALY_API_TOKEN>` (or open local dev mode when `api_token` is unset) paired with `X-Kaly-Member: <actor_kind>:<actor_id>` and optional `X-Kaly-Namespace` (default `"default"`) and `X-Kaly-Display-Name`.
- **Internal Actor Impersonation Guard**: External authentication via either mechanism rejects `actor_kind == "thread"` with HTTP `403 thread_impersonation_forbidden` (WS close `4003`).

### 1.2 Member Plane HTTP Surface (`/v3/member/*`, [routes_member.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_member.py))

All request schemas enforce `extra="forbid"` and omit Kaly-internal runtime fields (`resource_group_id`, `namespace`, `thread_id`, `turn_id`, `execution_step`, `when`, `input_id`, `origin`, and credit/block internals):

- **`GET /v3/member/channels`**: Returns `{"channels": [...]}` for all channels joined by `principal` in `principal.namespace` (`channel_id`, `status`, `dispatch_policy`, `default_responder`, `role`, `auto_wake`, `last_consumed_seq`, `last_seq`, `created_at`, `updated_at`, `archived_at`).
- **`GET /v3/member/channels/{channel_id}`**: Returns Member-plane channel metadata plus `members: [{actor_kind, actor_id, role, auto_wake, last_consumed_seq, joined_at, updated_at}]`. Rejects non-members with `403 channel_access_forbidden` and cross-namespace channels with `403 cross_namespace_forbidden`.
- **`GET /v3/member/channels/{channel_id}/messages`**: Read-only cursor pagination (`after_seq=0`, `limit=100`, `unread_only=false`, `woken_only=false`) returning `{channel_id, messages, last_seq}` without advancing `last_consumed_seq`. `unread_only=true` resolves `effective_after_seq = max(after_seq, member.last_consumed_seq)`; `woken_only=true` filters messages where `principal` is in `woken_members`.
- **`POST /v3/member/messages/search`**: Full-text search (`query`, optional `channel_id`, `woken_only=false`, `limit=50`, `offset=0`) scoped strictly to `principal`'s joined channels (verifying membership if `channel_id` is specified). Returns `{messages, count}`.
- **`POST /v3/member/channels/{channel_id}/ack`**: Monotonically advances `last_consumed_seq` (`{"last_consumed_seq": int}`), clamped to `[existing.last_consumed_seq, channel.last_seq]`. Returns `{channel_id, last_consumed_seq}`.
- **`POST /v3/member/channels/{channel_id}/deltas`**: Publishes an outbound `ephemeral_delta` (`stream_id`, `kind: "text_delta" | "reset" | "abort"`, optional `text`, optional `reason`, `part_index=0`) for an active writable (`member | moderator`) member. Fails closed with `403 channel_access_forbidden` (unjoined), `403 channel_write_forbidden` (`observer`), or `409 channel_retired` (archived channel). Returns `{published, channel_id, stream_id, kind, part_index}`.
- **`POST /v3/member/channels/{channel_id}/messages`**: Sole HTTP message-commit endpoint.
  - Accepts `content` (`str | {text, attachments}`), `to: list[str] = []` (canonical `"<actor_kind>:<actor_id>"` active channel members), `reply_to: str | None = None` (`message_id` in the same `channel_id`), `stream_id: str | None = None`, `display_name: str | None = None`, `idempotency_key: str | None = None`, and `metadata: dict = {}`.
  - Stamps `from` from the authenticated `principal` and verifies `expected_namespace`, tombstones, membership (`403 channel_access_forbidden`), and writable role (`403 channel_write_forbidden`) under the channel row lock prior to resolving `idempotency_key` (`409 duplicate` with `details={"idempotency_key": ...}` and zero foreign `channel_id` disclosure on cross-channel key collisions; idempotent `200` with `created=false` and persisted `woken_members` on same-channel retries, including retries after channel archival).
  - Rejects unknown or non-canonical recipients with `400 invalid_recipient`, missing or cross-channel `reply_to` targets with `400 invalid_reply_target`, and non-idempotent writes to archived channels with `409 channel_retired`.
  - Returns `{message, message_id, channel_id, seq, created, woken_members}` where `MessageEnvelope` contains `{message_id, channel_id, seq, idempotency_key, from, to, reply_to, stream_id, hop_count, woken_members, content, metadata, created_at}`.
- **`PUT /v3/member/callback`**, **`GET /v3/member/callback`**, **`DELETE /v3/member/callback`**:
  - Manages the member's webhook subscription (`target_url`, `mode: "wake" | "all" = "wake"`, `channel_ids: list[str] | None = None`) without mutating `kaly_channel_members.auto_wake`.
  - `target_url` must be a valid `http` or `https` URL with a valid host and port; IPv4/IPv6 link-local (`169.254.0.0/16`, `fe80::/10`) and unspecified (`0.0.0.0`, `::`) literals are rejected, and when `KALY_MEMBER_CALLBACK_ALLOWED_HOSTS` is configured, only listed hosts (`host` or `host:port`) are accepted (`400 invalid_callback_url`).
  - `GET` returns `404` when unregistered; `DELETE` returns `{"deleted": bool}`.

### 1.3 Full-Duplex Member Plane WebSocket (`WS /v3/member/stream`, [stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py))

Shares the single deduplication and per-`sub_id` backpressure engine with Control Plane `WS /v3/stream` while enforcing Member-plane isolation:

- **Downstream `channel` subscription**: `{"type": "subscribe", "sub_id": str, "target": {"kind": "channel", "id": "<channel_id>"} | "channel:<channel_id>", "after_seq": int | "unread" = 0, "woken_only": bool = false, "include_deltas": bool = true, "include_live_events": bool = true}`.
  - Rejects `include_execution_steps` (`extra="forbid"`) and never forwards `execution_step` frames.
  - `"unread"` resolves to `member.last_consumed_seq`; streams `replay_event` -> `replay_end` -> live `live_event` and Channel-pure `ephemeral_delta` (`{type: "ephemeral_delta", sub_id, channel_id, from, stream_id, part_index, delta: {kind: "text_delta" | "reset" | "abort", text?, reason?}}`).
  - Terminates the subscription with `error(sub_id, code="revoked" | "retired")` upon membership removal, channel archival, resource-group retirement, revocation, or tombstoning.
- **Downstream `membership` subscription**: `{"type": "subscribe", "sub_id": str, "target": {"kind": "membership"} | "membership"}` delivers zero-replay `{"type": "membership_event", "sub_id": str, "action": "joined" | "left", "channel_id": str}` frames.
- **Upstream `publish_delta` ingress**: Accepts `{"type": "publish_delta", "channel_id": str, "stream_id": str, "part_index": int = 0, "kind": "text_delta" | "reset" | "abort", "text"?: str, "reason"?: str}` on the open socket, emitting a non-fatal `{"type": "error", "code": ...}` frame on authorization/state errors (`403`/`404`/`409`) without closing the WebSocket connection.

### 1.4 Host Control Plane & Internal Agent Tool Contract Changes

- **Host Control Plane** ([routes_channels.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_channels.py), [routes_threads.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_threads.py), [routes_governance.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_governance.py)):
  - **Removed** `POST /v3/channels/{channel_id}/deliver`; all channel message writes flow through the Member Plane.
  - **Added** `POST /v3/member-tokens` (`201`): mints stateless `kmt_v1.*` tokens (`{namespace="default", actor_kind, actor_id, display_name?, ttl_seconds=3600}`, `1 <= ttl_seconds <= settings.member_token_max_ttl_seconds`, rejecting `actor_kind == "thread"`). Returns `{token, namespace, actor_kind, actor_id, display_name, expires_at}`.
  - **Updated** `POST /v3/channels` and `PATCH /v3/channels/{channel_id}`: `dispatch_policy` is `"targeted" | "moderator" | "broadcast"` (default `"targeted"`, replacing `"mention_only"`). `default_responder` requires canonical `"<actor_kind>:<actor_id>"` format referencing an active `member | moderator` on the channel with `auto_wake=true` (and non-`archived` if `actor_kind == "thread"`). `POST /v3/channels` also supports optional initial `members` registration; membership mutations publish post-commit `membership_changed` control events for non-`thread` members.
  - **Updated** `POST /v3/threads/{thread_id}/withdraw`: accepts `{"message_id": str}` (replacing `input_id`) and marks pending `InboxDelivery` rows matching `(target_thread_id, channel_message_id)` as `withdrawn`.
  - **Updated** `GET /v3/channels/{channel_id}/messages` and `POST /v3/messages/search`: replaces `mentioned_actor` with `target_member: str | None = None` (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`).
- **Internal Agent Runtime & MCP Tools** ([tools.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/tools.py), [runtime_mcp.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/transport/runtime_mcp.py)):
  - `reply_to(channel_id, content, to=[], reply_to=None, attachments=[])` and `deliver_draft(draft_id, channel_id, to=[])` replace `to="channel:<id>"` and `mentions` with `channel_id`, structured `to: list[str]`, and optional `reply_to: str`.
  - `read_channel_messages(channel_id, after_seq=0, limit=50, woken_only=False, unread_only=False)` and `search_channel_messages(query, channel_id=None, limit=20, woken_only=False)` replace `only_mentioned_me` with `woken_only` and execute through `ChannelMemberService`.

### 1.5 Standalone Python Member SDK (`packages/kaly_member`, [client.py](file:///home/beautyyu/Development/kapy_v2/packages/kaly_member/src/kaly_member/client.py))

Workspace package `kaly-member` (module `kaly_member`) depends solely on `httpx`, `websockets`, and `pydantic` with zero imports of `kaly`, `kapy`, `kapy_integration`, or `opensol`:

- **`MemberCredentials`** ([auth.py](file:///home/beautyyu/Development/kapy_v2/packages/kaly_member/src/kaly_member/auth.py)): `MemberCredentials.from_token(token)` and `MemberCredentials.on_behalf_of(api_token, actor_kind, actor_id, namespace="default", display_name=None)` (rejecting `actor_kind == "thread"` or `":"` in `actor_kind`).
- **`MemberClient`**:
  - HTTP methods: `list_channels()`, `get_channel(channel_id)`, `read_messages(channel_id, *, after_seq=0, limit=50, unread_only=False, woken_only=False)`, `search_messages(query, *, channel_id=None, woken_only=False, limit=20, offset=0)`, `ack(channel_id, last_consumed_seq)`, `send_message(channel_id, content, *, to=(), reply_to=None, stream_id=None, display_name=None, idempotency_key=None, metadata=None)`, `emit_delta(channel_id, *, stream_id, kind, text=None, reason=None, part_index=0)`, `set_callback(target_url, *, mode="wake", channel_ids=None)`, `get_callback()`, `delete_callback()`.
  - Streaming reply context manager `client.stream_reply(channel_id, *, to=(), reply_to=None, display_name=None, idempotency_key=None, metadata=None, flush_interval=0.08, flush_max_chars=4096) -> OutboundReplyStream` ([coalescer.py](file:///home/beautyyu/Development/kapy_v2/packages/kaly_member/src/kaly_member/coalescer.py)): flushes the initial chunk immediately and coalesces subsequent `.write(text)` chunks, supports `.reset(reason=...)`, emits `abort` on unhandled exceptions after delta emission, commits the final message with `stream_id` on clean exit, and exposes `stream.result: SendMessageResponse | None`.
  - Event handlers `@client.on_wake` and `@client.on_message` receive `MessageContext(client, channel_id, message, trigger)` where `ctx.reply(...)` and `ctx.stream_reply(...)` default `reply_to = ctx.message.message_id`.
  - Execution drivers: `await client.run_stream(*, channel_ids=None, woken_only=False, auto_ack=True, stop_event=None)` ([stream.py](file:///home/beautyyu/Development/kapy_v2/packages/kaly_member/src/kaly_member/stream.py)) and `await client.dispatch_webhook(*, headers, raw_body, webhook_secret=None, max_age_seconds=300.0, auto_ack=False) -> WebhookDispatchResult` ([webhook.py](file:///home/beautyyu/Development/kapy_v2/packages/kaly_member/src/kaly_member/webhook.py)).

### 1.6 Kapy Backend & Frontend Contracts

- **Kapy Backend** ([proxy_routes.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/proxy_routes.py), [http.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/kaly_client/http.py), [kapy-backend.Dockerfile](file:///home/beautyyu/Development/kapy_v2/deploy/docker/kapy-backend.Dockerfile)):
  - Depends on `kaly-member` (retaining zero imports/installs of `kaly`, `kapy_integration`, or `opensol`).
  - `POST /api/channels/{channel_id}/deliver` validates `{from?, display_name?, namespace="default", content, to=[], reply_to?, stream_id?, idempotency_key?, metadata?}` via Pydantic v2 (defaulting `from` to `user:chat_user`, returning `422` on malformed sender payloads) and commits through `MemberClient` using a shared pooled `httpx.AsyncClient` and `MemberCredentials.on_behalf_of(...)`.
  - `GET /api/channels/{channel_id}/messages` and `POST /api/messages/search` forward `target_member`; `POST /api/threads/{thread_id}/withdraw` forwards `{"message_id": str}`.
- **Kapy Frontend** ([types.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/types.ts), [stream.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/stream.ts), [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue), [MessageTimeline.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/MessageTimeline.vue)):
  - Adopts `DispatchPolicy = "targeted" | "moderator" | "broadcast"`, canonical `"thread:<id>"` `default_responder` values, structured `to` recipient chips, quote-reply `reply_to` composer selection, `woken_members` badges, and `target_member` filtering.
  - Removes the `deliveryWhen` selector and `blocked_threads` deliver banner, withdraws queued thread wakes via `{message_id}` derived from `response.woken_members` + `response.message_id`, and keys `EphemeralDraft` strictly by `(stream_id, part_index)` handling `text_delta | reset | abort` for any streaming member actor.

---

## 2. Underlying Data Models & Storage

### 2.1 PostgreSQL Schema Evolution (`0004_member_plane_and_callbacks`)

Migration: [0004_member_plane_and_callbacks.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/migrations/versions/0004_member_plane_and_callbacks.py); ORM models: [models.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/models.py).

Kaly's schema expands from 14 to **16 PostgreSQL tables** (reversibly downgradable to `0003`):

- **`kaly_channels`**:
  - `ck_kaly_channels_dispatch_policy` restricts `dispatch_policy` to `'targeted' | 'moderator' | 'broadcast'` (default `'targeted'`; existing `'mention_only'` rows migrate to `'targeted'`).
  - `default_responder` (`TEXT NULL`) stores canonical `"<actor_kind>:<actor_id>"` values (bare `<thread_id>` values migrate to `'thread:' || default_responder`).
- **`kaly_channel_members`**:
  - Relaxes `ck_kaly_cm_auto_wake` to `NOT auto_wake OR role IN ('member', 'moderator')`, enabling `auto_wake` on external `bot`, `workflow`, and opted-in `user` members in addition to `thread` members.
  - When `auto_wake` is omitted on insert, `upsert_channel_member` defaults `auto_wake` to `true` for non-`"user"` writable members (`role IN ('member', 'moderator')`) and `false` for `actor_kind == "user"` or `role == "observer"`.
  - Adds index `ix_kaly_cm_actor` on `(actor_kind, actor_id, channel_id)`.
- **`kaly_channel_messages`**:
  - Drops `origin` (`ck_kaly_cmsg_origin`), `causation_id`, `correlation_id`, and `mentions` (`ix_kaly_cmsg_mentions`).
  - Adds `to_members TEXT[] NOT NULL DEFAULT '{}'` (GIN index `ix_kaly_cmsg_to`), `reply_to TEXT NULL` (partial index `ix_kaly_cmsg_channel_reply_to` on `(channel_id, reply_to) WHERE reply_to IS NOT NULL`), `stream_id TEXT NULL`, `hop_count INTEGER NOT NULL DEFAULT 0` (`ck_kaly_cmsg_hop_nonneg`), and `woken_members TEXT[] NOT NULL DEFAULT '{}'` (GIN index `ix_kaly_cmsg_woken_members`).
- **`kaly_inbox_deliveries`**:
  - Drops `input_id`, `when` (`ck_kaly_inbox_when`), and `ix_kaly_inbox_thread_input`; adds `ix_kaly_inbox_thread_msg` on `(target_thread_id, channel_message_id)`.
- **`kaly_member_callbacks` (New)**:
  - Composite primary key `(namespace, actor_kind, actor_id)` with `target_url TEXT NOT NULL`, `mode TEXT NOT NULL DEFAULT 'wake'` (`ck_kaly_mcb_mode: mode IN ('wake', 'all')`), `channel_ids TEXT[] NULL`, `created_at`, `updated_at`, and `ck_kaly_mcb_non_thread: actor_kind <> 'thread'`.
- **`kaly_member_callback_deliveries` (New)**:
  - Primary key `delivery_id` (`cbk_...`), `(namespace, actor_kind, actor_id)`, `channel_id FK kaly_channels.channel_id ON DELETE CASCADE`, `channel_message_id FK kaly_channel_messages.message_id ON DELETE CASCADE`, `trigger` (`'wake' | 'message'`), `status` (`'pending' | 'delivering' | 'delivered' | 'failed' | 'dropped'`), `attempts`, `next_attempt_at` (serving both schedule time and active lease expiry), `lease_owner`, `last_error`, `created_at`, and `updated_at`.
  - Enforces `uq_kaly_mcbd_msg_actor UNIQUE (channel_message_id, actor_kind, actor_id)` and partial claim index `ix_kaly_mcbd_claim` on `(next_attempt_at) WHERE status IN ('pending', 'delivering')`.

### 2.2 Redis Topics & Runtime Configuration ([redis.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/redis.py), [config.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/config.py))

- **Redis Pub/Sub Channels**:
  - `kaly:member_callbacks:wake` (`MEMBER_CALLBACK_WAKE_CHANNEL`): post-commit wake nudge for `MemberCallbackWorker`.
  - `kaly:member:{namespace}:{actor_kind}:{actor_id}:control` (`member_control_key`): delivers `membership_changed` (`joined` / `left`) events to active `WS /v3/member/stream` connections.
- **Settings (`KALY_*`)**:
  - `KALY_MEMBER_SIGNING_SECRET` (falls back to domain-separated `HMAC-SHA256(api_token, b"kaly-member-token-v1")`, or an ephemeral per-process secret when `api_token` is unset in local dev mode) and `KALY_MEMBER_TOKEN_MAX_TTL_SECONDS` (`86400`).
  - `KALY_MEMBER_WEBHOOK_SECRET` (kept strictly in Worker memory; zero secrets stored in PostgreSQL or Redis) and `KALY_MEMBER_CALLBACK_ALLOWED_HOSTS`.
  - `KALY_MAX_WAKE_HOPS` (`16`), `KALY_AUTO_WAKE_IDLE_RESET_SECONDS` (`300`), and `KALY_MEMBER_WS_WRITABLE_CACHE_TTL_SECONDS` (`5.0`).

---

## 3. Lifecycles

### 3.1 Full-Duplex Stream Connection, Dynamic Membership & Writable Cache Lifecycle

- **Dynamic Membership Discovery**: When `MemberClient.run_stream(channel_ids=None)` connects to `WS /v3/member/stream`, it subscribes to `membership` and all currently joined channels (`after_seq="unread"`), opening new `channel:<id>` subscriptions on `membership_event(action="joined")` and closing/evicting cursors on `membership_event(action="left")` or `error(code="revoked")`.
- **Cursor Recovery & Auth Fail-Fast**: `run_stream` preserves per-channel `seq` cursors across transient disconnects and `slow_subscription` / `stream_interrupted` re-subscriptions, resets the affected channel cursor to `0` on `error(code="cursor_expired")` to replay from the earliest retained message, and fails fast without infinite retry on HTTP `401`/`403` or WS close `4001`/`4003`.
- **Per-Connection Writable Cache**: `WS /v3/member/stream` caches verified active writable `channel_id`s per connection (`TTL = 5.0s`, max `256` entries) so high-frequency upstream `publish_delta` frames avoid per-chunk database lookups, immediately evicting cached entries when the connection observes `left`, `revoked`, or `retired` on that channel.
- **Transport Fallback**: `MemberClient` attaches its active WebSocket transport while `run_stream` is connected so `OutboundReplyStream` publishes deltas directly as upstream `publish_delta` frames, falling back transparently to HTTP `POST /v3/member/channels/{id}/deltas` whenever no WebSocket is attached.

### 3.2 Worker-Only Callback Delivery & Tombstone Reclamation ([member_callbacks.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/worker/member_callbacks.py), [app.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/app.py))

- **Process Ownership**: `MemberCallbackWorker` runs exclusively inside `WorkerRuntime` (`KALY_MODE=worker` and `KALY_MODE=all`) which holds external egress network access, and is never started in `KALY_MODE=gateway`.
- **Claim, Re-Verification & Retry State Machine**:
  - Claims due rows (`status IN ('pending', 'delivering') AND next_attempt_at <= now()`) via `FOR UPDATE SKIP LOCKED` with a lease deadline (`next_attempt_at = now() + lease_ttl_seconds`) and incremented `attempts`.
  - Re-verifies live non-tombstoned scope, `MemberCallback` registration, and `ChannelMember` existence prior to HTTP dispatch; transitions stale rows to `dropped`.
  - POSTs signed JSON `{delivery_id, message_id, channel_id, seq, event_type: "channel.message", trigger: "wake" | "message", member, message}` with headers `X-Kaly-Message-Id`, `X-Kaly-Delivery-Id`, `X-Kaly-Timestamp`, and optional `X-Kaly-Signature: v1=<hmac-sha256>`.
  - `2xx` transitions to `delivered` **without** advancing `kaly_channel_members.last_consumed_seq` (keeping consumption watermarks explicitly member-controlled via `/ack`).
  - `429` (honoring `Retry-After`) and `5xx` / transient transport errors reschedule `status = 'pending'` with exponential backoff up to `max_attempts` (`6`), after which (or immediately on non-429 `4xx` / invalid URL errors) the row transitions to `failed`.
- **Tombstone Purge**: Stage-3 `purge_tombstoned_scope` deletes `kaly_member_callback_deliveries` for purged channels/namespaces and `kaly_member_callbacks` for tombstoned namespaces.

### 3.3 Internal `Thread` Turn Ingestion, Mid-Turn Steer & Egress Lifecycle

- **Single-Pass FIFO Ingestion** ([checkpoint.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/checkpoint.py)): `ingest_inbox_deliveries` consumes pending `InboxDelivery` rows in a single FIFO pass (with no deferred `when_idle` barrier), records structured `to` and `reply_to` in `transcript_input` events, computes `turn_min_hop_count = max(m.hop_count for m in ingested_messages) + 1`, and advances `last_consumed_seq` via `advance_member_watermark(..., expected_token=expected_token)`.
- **Mid-Turn `steer` Propagation** ([runner.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/runner.py), [oar_driver.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/oar_driver.py)): Both `control_plane` and `machine_local` OAR runs propagate escalated `min_hop_count` and latest per-channel trigger messages across mid-turn `steer` ingestions into live tool contexts and final `EgressGate` commits.
- **Channel vs. Thread Streaming Split & Auto-`reply_to`** ([gate.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/gate.py)): `EgressGate` emits pure `stream_id=turn_id` `ephemeral_delta` frames (`text_delta | reset | abort`) to `channel_stream_key(cid)` while preserving `thread_id`/`turn_id` frames on `thread_events_key(thread_id)` for Control Plane Thread streams. Plain-text turn completions (`commit_chat_message`) auto-populate `reply_to = trigger_msg.message_id` only when the channel's trigger message came from `actor_kind == "user"`, leaving `reply_to = None` after non-`user` wakes to prevent unintended automated reply ping-pong.

---

## 4. Other Externally Observable Behavior

- **Pure Structured Addressing & Three-Stage Dispatch** ([router.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/router.py)):
  - Markdown body text is never scanned for `@mentions`. Routing depends solely on validated `to`, same-channel `reply_to` (`parent_msg`), `hop_count`, `dispatch_policy`, and `auto_wake`:
    - `targeted`: wakes eligible (`role IN ('member', 'moderator')`, `auto_wake=true`, non-self) members in `to` when `to` is non-empty; otherwise wakes `parent_msg.from` if `reply_to` is set and eligible; otherwise falls back to `channel.default_responder` when `hop_count == 0` and eligible; otherwise wakes `[]`.
    - `moderator`: wakes all eligible `moderator` members plus explicit `to` (or `parent_msg.from` when `to` is empty and `reply_to` is set).
    - `broadcast`: wakes all eligible members.
- **Causal `hop_count`, Chain Cap & Quiet-Channel Budget Recovery**:
  - Messages from `actor_kind == "user"` always set `hop_count = 0` and unconditionally recharge touched `ResourceGroup` `auto_wake_credits`.
  - Messages from non-`"user"` members compute `hop_count = max(parent_msg.hop_count + 1 if parent_msg else 0, min_hop_count, max_unacked_wake_hop + 1 if unacked_wake_exists else 0)`. Proactive external posts (such as an external `workflow` posting a new root incident with `reply_to=None` and no unacknowledged wakes) evaluate to `hop_count = 0`, allowing them to route to `channel.default_responder` under `targeted` policy.
  - When `hop_count >= settings.max_wake_hops` (`16`), automatic wakes are blocked with `reason="max_wake_hops_exceeded"` (recorded on `ThreadEvent(event_type="auto_wake_blocked")` for internal `Thread` senders).
  - When a `hop_count == 0` message arrives on a channel that has been idle for at least `settings.auto_wake_idle_reset_seconds` (`300s` since prior `channel.updated_at`), non-paused touched `ResourceGroup` credit pools automatically recharge to `auto_wake_credit_limit` (still blocking non-`"user"` wakes with `auto_wake_exhausted` if `auto_wake_credit_limit == 0`). Waking an opted-in `user` member never deducts `ResourceGroup` credits.
- **Zero-Delay Parallel Fan-Out & Client-Side `message_id` Deduplication**:
  - Committed messages fan out simultaneously to `WS /v3/member/stream` subscribers and `kaly_member_callback_deliveries` (`MEMBER_CALLBACK_WAKE_CHANNEL`) with zero artificial delay and zero `last_consumed_seq` suppression on the server.
  - Both transports carry the immutable `message_id` (`live_event.payload.message_id` on WebSocket and `X-Kaly-Message-Id` / `payload.message_id` on Webhooks), and `MemberClient` shares a bounded `seen_message_ids` LRU cache (`4096` entries) across `run_stream` and `dispatch_webhook` so handlers execute at most once per message when both transports are active simultaneously.
