# Proposal: Channel Member-Perspective API, Python Member SDK, Streaming, Callbacks, and Unified Member Invocation Framework

## 1. Scope and Core Invariants

This proposal introduces a pure, runtime-decoupled **Channel Member Plane** alongside Kaly's Host Control Plane, redesigns `Channel` addressing and dispatch around structured `reply_to` + `to` semantics and full-duplex online/offline member symmetry, and unifies every member-perspective `Channel` interaction—across internal Kaly `Thread`s, host user frontends (Kapy), external bots, and external workflows—onto one shared Member domain framework and standalone Python SDK:

1. **Strict Plane Separation & Member-Plane Purity (`Control Plane` vs. `Member Plane`)**:
   - **Host Control Plane (`/v3/*` + `WS /v3/stream`)** owns resource lifecycle (`ResourceGroup`, `Machine`, `Thread`), `Channel` & `ChannelMember` roster/`auto_wake` governance, token minting (`POST /v3/member-tokens`), pending `Thread` inbox withdrawal (`POST /v3/threads/{thread_id}/withdraw` by `message_id`), white-box `Thread` `execution_step` streaming (`include_execution_steps=true`), credit governance, and non-participating read-only admin audit (`GET /v3/channels/{id}/messages`, `POST /v3/messages/search`, `WS /v3/stream`).
   - **Pure Member Plane (`/v3/member/*` + `WS /v3/member/stream` + `packages/kaly_member`)**: exposes zero Kaly-internal runtime concepts (`ResourceGroup`, `Thread`, `Turn`, `execution_step`, `when`, `input_id`, `origin`, or credit/block internals). `POST /v3/channels/{channel_id}/deliver` is removed from the Control Plane; 100% of channel message commits, streaming deltas, consumption watermarks (`ack`), member-scoped reads/searches/streams, and webhook callback registrations execute as an authenticated **`MemberPrincipal(namespace, actor_kind, actor_id)`** authorized solely against `kaly_channel_members` (**LD-11**).
2. **Pure Structured Addressing and Reply-Derived Causality (`reply_to` + `to`)**:
   - `ChannelMessage` eliminates `causation_id`, `correlation_id`, `origin`, and `mentions`, and `MessageRouter` eliminates free-text Markdown `@` regex scanning.
   - Every message addresses the Channel purely via structured **`reply_to: str | None`** (`None` for a direct post to the Channel; `<message_id>` for a reply to an existing message in the same Channel) and canonical `"kind:id"` **`to: list[str]`** recipients, deriving causal `hop_count` and `"targeted" | "moderator" | "broadcast"` wake targets deterministically.
3. **Unified Internal Member Framework (`kaly.member.ChannelMemberService` + Decoupled Helpers)**:
   - Both external `/v3/member/*` endpoints and internal `Thread` runtime channel operations (`KalyRuntimeToolExecutor` channel tools in [loop/tools.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/tools.py), `/mcp/runtime` in [transport/runtime_mcp.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/transport/runtime_mcp.py), and `EgressGate._deliver_from_thread` durable commits in [egress/gate.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/gate.py)) execute through `ChannelMemberService`.
   - Sessionless `publish_channel_delta` publishes pure Channel-plane `ephemeral_delta` frames (`stream_id`, `from`, `delta.kind in {"text_delta", "reset", "abort"}`) strictly to `channel_stream_key(cid)` without `Thread`-plane coupling, while `repositories.advance_member_watermark` backs both `ChannelMemberService.ack_messages` and FIFO `ingest_inbox_deliveries` ([loop/checkpoint.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/checkpoint.py)).
4. **Full-Duplex Bidirectional Streaming on a Single WebSocket Engine**:
   - **Channel Ingress (`Member -> Channel`)**: Any writable member (`role IN ('member', 'moderator')`) can emit `stream_id`-correlated `ephemeral_delta` frames (`text_delta`, `reset`, `abort`) either directly as upstream `publish_delta` frames over an open `WS /v3/member/stream` connection (backed by a bounded short-TTL per-connection writable-channel cache) or via stateless HTTP `POST /v3/member/channels/{id}/deltas`, closing the stream with a committed `ChannelMessage(stream_id=...)` (or `abort`).
   - **Channel Egress (`Channel -> Member`)**: `WS /v3/member/stream` reuses `_StreamConnection` in [gateway/stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py), multiplexing `channel:<id>` (`after_seq: int | "unread"`, `woken_only: bool = False`) alongside a lightweight zero-replay `target="membership"` subscription for dynamic join/leave discovery.
5. **Three-Stage Outbound Dispatch, Zero-Delay Parallel Fan-Out, and Anti-Loop Decoupling (`LD-5` / `LD-6` / `LD-11`)**:
   - Channel commit dispatch separates **visibility** (member-owned `last_consumed_seq`), **attention routing** (persisting `woken_members` on `kaly_channel_messages`; `auto_wake` defaulting to `True` for non-`user` writable members and `False` for `user`/`observer`; `hop_count < settings.max_wake_hops` chain cap + quiet-channel cooldown credit recharge allowing proactive external `workflow` root posts to hit `default_responder`), and **transport delivery**.
   - Online `WS /v3/member/stream` fan-out and worker-claimed signed HTTP webhooks (`kaly_member_callbacks` + `kaly_member_callback_deliveries`, `mode: "wake" | "all"`) fire in parallel with **zero artificial delay and zero server-side suppression**, sharing immutable `message_id` (`X-Kaly-Message-Id`) so clients deduplicate deterministically.
6. **Standalone Python Member SDK (`packages/kaly_member`)**:
   - Zero-kernel-dependency workspace package (`kaly-member`, module `kaly_member`) providing `MemberClient`, `OutboundReplyStream` (WS upstream `publish_delta` when connected or HTTP `/deltas` fallback), `MemberCredentials`, and a unified `@client.on_wake` / `@client.on_message` runtime sharing a single bounded `seen_message_ids` LRU deduplicator across `run_stream` and `dispatch_webhook`.

### 1.1 Architectural Topology

```text
                       ┌────────────────────────────────────────────────────────┐
                       │      Host Control Plane (/v3/* + WS /v3/stream)        │
                       │  ResourceGroup · Machine · Thread · Channel Roster     │
                       │  member-tokens · withdraw(message_id) · execution_step │
                       └───────────────────────────┬────────────────────────────┘
                                                   │
┌──────────────────────────────────────┐           ▼           ┌──────────────────────────────────────┐
│ External Bots / Workflows / Kapy     │  /v3/member/*         │ Internal Kaly Thread (kaly-worker)   │
│ packages/kaly_member (MemberClient)  │  WS /v3/member/stream │ Loop Tools · /mcp/runtime · Egress   │
│  - OutboundReplyStream (WS / HTTP)   ├──────────►◄───────────┤  - MemberPrincipal("thread", tid)    │
│  - @on_wake / @on_message            │   (full-duplex delta  │  + fencing_token + transcript_* log  │
│  - Shared message_id LRU dedup       │    & live_event)      │  + FIFO InboxDelivery + steer        │
└──────────────────┬───────────────────┘           │           └──────────────────────────────────────┘
                   │                               ▼
                   │            ┌──────────────────────────────────────┐
                   │            │  kaly.member.ChannelMemberService    │
                   │            │  list/get/read/search/ack/deltas     │
                   │            │  send_message(to, reply_to, stream)  │
                   │            │           ──► MessageRouter          │
                   │            └──────────────────┬───────────────────┘
                   │                               │
                   │     Zero-Delay PG Outbox      ▼   SKIP LOCKED Claim (worker-egress)
                   │     kaly_member_callback_deliveries ──► MemberCallbackWorker (kaly-worker)
                   └───── Signed HTTP Webhook (X-Kaly-Message-Id + X-Kaly-Signature) ◄─────────┘
```

### 1.2 File Ownership

- `apps/kaly/server/`:
  - [config.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/config.py), [app.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/app.py)
  - [storage/models.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/models.py), [storage/redis.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/redis.py), [storage/repositories.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/repositories.py), and Alembic migration `migrations/versions/0004_member_plane_and_callbacks.py`
  - New `src/kaly/member/{__init__,principal,tokens,service}.py`
  - [egress/router.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/router.py), [egress/gate.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/gate.py)
  - [loop/tools.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/tools.py), [loop/checkpoint.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/checkpoint.py), [loop/_stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/_stream.py), [transport/runtime_mcp.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/transport/runtime_mcp.py)
  - [gateway/deps.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/deps.py), [gateway/schemas.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/schemas.py), [gateway/router.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/router.py), [gateway/routes_channels.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_channels.py), [gateway/routes_threads.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_threads.py), [gateway/routes_governance.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_governance.py), [gateway/stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py), and new `gateway/{member_auth,routes_member}.py`
  - New `src/kaly/worker/member_callbacks.py`
  - `apps/kaly/server/tests/`
- `packages/kaly_member/` (new workspace package) + root [pyproject.toml](file:///home/beautyyu/Development/kapy_v2/pyproject.toml):
  - `packages/kaly_member/pyproject.toml`, `src/kaly_member/{__init__,auth,models,coalescer,stream,webhook,client}.py`, and `tests/`
- `apps/kapy/backend/` & `apps/kapy/frontend/`:
  - [apps/kapy/backend/pyproject.toml](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/pyproject.toml), [kaly_client/http.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/kaly_client/http.py), [api/deps.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/deps.py), [api/proxy_routes.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/proxy_routes.py), [app.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/app.py), and `apps/kapy/backend/tests/`
  - [types.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/types.ts), [http.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/http.ts), [stream.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/stream.ts), [helpers.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/utils/helpers.ts), [ChannelCreateModal.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/ChannelCreateModal.vue), [MessageTimeline.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/MessageTimeline.vue), [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue), and [views.spec.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/__tests__/views.spec.ts)
- Packaging, Test Suites & Specifications:
  - [deploy/docker/kapy-backend.Dockerfile](file:///home/beautyyu/Development/kapy_v2/deploy/docker/kapy-backend.Dockerfile), [packages/kapy_integration/tests/test_live_contract.py](file:///home/beautyyu/Development/kapy_v2/packages/kapy_integration/tests/test_live_contract.py), [deploy/scripts/e2e_compose_verify.py](file:///home/beautyyu/Development/kapy_v2/deploy/scripts/e2e_compose_verify.py), and `design/` specifications.

---

## 2. Storage Layer and Schema Evolution (`apps/kaly/server/src/kaly/storage/`)

### 2.1 Existing Table & Repository Adjustments ([storage/models.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/models.py), [storage/repositories.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/repositories.py))

1. **`kaly_channels`**:
   - Update `ChannelDispatchPolicy` to `Literal["targeted", "moderator", "broadcast"]` (default `"targeted"`, updating `ck_kaly_channels_dispatch_policy`; migration `0004` converts `'mention_only'` rows to `'targeted'`).
   - `default_responder` (`TEXT NULL`) strictly stores canonical `"<actor_kind>:<actor_id>"` identifiers (migration `0004` normalizes any bare `<thread_id>` value lacking `:` to `'thread:' || default_responder`). `repositories.update_channel` requires canonical `"kind:id"` matching an active `member | moderator` row on `channel_id` with `auto_wake = True` (and non-`archived` when `kind == "thread"`). `remove_channel_member` and `upsert_channel_member` clear `default_responder` whenever the matching member leaves or transitions to `observer` / `auto_wake = False`.
2. **`kaly_channel_members`**:
   - Relax `ck_kaly_cm_auto_wake` to:
     ```sql
     NOT auto_wake OR role IN ('member', 'moderator')
     ```
   - Default rules in `upsert_channel_member`: when `auto_wake` is omitted on insert, defaults to `False` for `actor_kind == "user"` or `role == "observer"`, and `True` for non-`"user"` writable members (`role IN ('member', 'moderator')`, covering internal `thread`s, external `bot`s, and external `workflow`s); `observer` rows strictly enforce `auto_wake = False`.
   - Add index `ix_kaly_cm_actor` on `(actor_kind, actor_id, channel_id)` for member-perspective joined-channel listings and search scoping.
   - Generalize `repositories.advance_member_watermark(session, *, channel_id, actor_kind, actor_id, last_consumed_seq, expected_token: int | None = None)` to advance `last_consumed_seq = GREATEST(last_consumed_seq, LEAST(:seq, channel.last_seq))` monotonically for any `(channel_id, actor_kind, actor_id)` row (verifying `expected_token` on `kaly_threads` when `actor_kind == "thread"`).
3. **`kaly_channel_messages`**:
   - Drop columns `origin` (and `ck_kaly_cmsg_origin`), `causation_id`, `correlation_id`, and `mentions` (and `ix_kaly_cmsg_mentions`).
   - Add structured addressing, streaming correlation, causal hop depth, and wake provenance columns:
     - `to_members: list[str]` (`TEXT[] NOT NULL DEFAULT '{}'`, serialized as `"to"` in `MessageEnvelope`) with GIN index `ix_kaly_cmsg_to`;
     - `reply_to: str | None` (`TEXT NULL`, referencing a prior `message_id` in the same `channel_id`) with partial index `ix_kaly_cmsg_channel_reply_to` on `(channel_id, reply_to) WHERE reply_to IS NOT NULL`;
     - `stream_id: str | None` (`TEXT NULL`);
     - `hop_count: int` (`INTEGER NOT NULL DEFAULT 0`, `ck_kaly_cmsg_hop_nonneg: hop_count >= 0`);
     - `woken_members: list[str]` (`TEXT[] NOT NULL DEFAULT '{}'`) with GIN index `ix_kaly_cmsg_woken_members`.
   - Update `repositories.list_channel_messages` and `repositories.search_channel_messages` to support optional `woken_member: str | None = None` (`woken_members @> ARRAY[:m]`, backing member `woken_only=True`) and `target_member: str | None = None` (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`, backing Control Plane `target_member` audit queries).
4. **`kaly_inbox_deliveries`**:
   - Drop unused scheduling columns `input_id` and `when` (along with `ck_kaly_inbox_when`, `DeliveryWhen`, and `ix_kaly_inbox_thread_input`), replacing the index with `ix_kaly_inbox_thread_msg` on `(target_thread_id, channel_message_id)` to serve Control Plane `POST /v3/threads/{thread_id}/withdraw` by `message_id`.

### 2.2 New Member Callback Tables (16 Tables Total)

1. **`kaly_member_callbacks` (`MemberCallback`)**:
   - Composite PK: `(namespace, actor_kind, actor_id)`.
   - Columns:
     - `target_url: str` (`TEXT NOT NULL`)
     - `mode: MemberCallbackMode` (`Literal["wake", "all"]`, `TEXT NOT NULL DEFAULT 'wake'`)
     - `channel_ids: list[str] | None` (`ARRAY(TEXT) NULL`; `NULL` matches all joined channels of `(actor_kind, actor_id)` inside `namespace`)
     - `created_at: datetime`, `updated_at: datetime`
   - Constraints:
     - `ck_kaly_mcb_non_thread`: `actor_kind <> 'thread'`
     - `ck_kaly_mcb_mode`: `mode IN ('wake', 'all')`
2. **`kaly_member_callback_deliveries` (`MemberCallbackDelivery`)**:
   - PK: `delivery_id: str` (`new_id("cbk")`).
   - Columns:
     - `namespace: str` (`TEXT NOT NULL`)
     - `actor_kind: str` (`TEXT NOT NULL`), `actor_id: str` (`TEXT NOT NULL`)
     - `channel_id: str` (`FK kaly_channels.channel_id ON DELETE CASCADE`, `NOT NULL`)
     - `channel_message_id: str` (`FK kaly_channel_messages.message_id ON DELETE CASCADE`, `NOT NULL`)
     - `trigger: MemberCallbackTrigger` (`Literal["wake", "message"]`, `NOT NULL`)
     - `status: MemberCallbackDeliveryStatus` (`Literal["pending", "delivering", "delivered", "failed", "dropped"]`, `NOT NULL DEFAULT 'pending'`)
     - `attempts: int` (`INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0)`)
     - `next_attempt_at: datetime` (`TIMESTAMPTZ NOT NULL DEFAULT now()`; also serves as lease deadline while `status = 'delivering'`)
     - `lease_owner: str | None` (`TEXT NULL`)
     - `last_error: str | None` (`TEXT NULL`)
     - `created_at: datetime`, `updated_at: datetime`
   - Constraints & Indexes:
     - `uq_kaly_mcbd_msg_actor`: `UNIQUE (channel_message_id, actor_kind, actor_id)`
     - `ix_kaly_mcbd_claim`: partial index on `(next_attempt_at) WHERE status IN ('pending', 'delivering')`

### 2.3 Redis Keys, Settings, and Alembic Migration ([storage/redis.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/storage/redis.py), [config.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/config.py))

- Add Redis topics:
  - `MEMBER_CALLBACK_WAKE_CHANNEL = "kaly:member_callbacks:wake"` (immediate post-commit nudge waking `MemberCallbackWorker`).
  - `member_control_key(namespace: str, actor_kind: str, actor_id: str) -> str`: `"kaly:member:{namespace}:{actor_kind}:{actor_id}:control"` (carries `membership_changed` join/leave notifications to active `WS /v3/member/stream` connections).
- Add `KalySettings` fields:
  - `member_signing_secret: str | None = None`, `member_token_max_ttl_seconds: int = 86400`;
  - `member_webhook_secret: str | None = None`, `member_callback_allowed_hosts: list[str] | None = None`;
  - `max_wake_hops: int = 16`, `auto_wake_idle_reset_seconds: int = 300`, `member_ws_writable_cache_ttl_seconds: float = 5.0`.
- Add reversible Alembic migration `apps/kaly/server/migrations/versions/0004_member_plane_and_callbacks.py` revising `0003_orthogonal_channel_thread`.
- Extend `repositories.purge_tombstoned_scope` to delete `kaly_member_callback_deliveries` matching purged `channel_id`s (or `namespace == scope_id`) and `kaly_member_callbacks` matching `namespace == scope_id`.

---

## 3. Unified Member Domain Framework, Three-Stage Dispatch, and Worker Callback Delivery

### 3.1 `MemberPrincipal` and Stateless Token / Header Auth (`src/kaly/member/principal.py`, `tokens.py`, `gateway/member_auth.py`)

```python
@dataclass(frozen=True)
class MemberPrincipal:
    namespace: str
    actor_kind: str
    actor_id: str
    display_name: str | None = None

    def compact(self) -> str:
        return f"{self.actor_kind}:{self.actor_id}"

    def to_actor_ref(self, *, display_name_override: str | None = None) -> ActorRef:
        return ActorRef(
            kind=self.actor_kind,
            id=self.actor_id,
            display_name=display_name_override if display_name_override is not None else self.display_name,
        )
```

External authentication (`require_member_auth` on HTTP `/v3/member/*` and `authenticate_member_ws_upgrade` on `WS /v3/member/stream` HTTP upgrade headers—never URL query parameters per **LD-1**) resolves `MemberPrincipal` via two mechanisms and **always rejects `actor_kind == "thread"` with `403 thread_impersonation_forbidden`**:

1. **Server-Minted Stateless HMAC-SHA256 Member Token (`Authorization: Bearer kmt_v1.<claims_b64url>.<sig_b64url>`)**:
   - Claims JSON: `{"ns": str, "ak": str, "ai": str, "dn"?: str, "exp": int}` (`kaly_channel_members` remains the sole authoritative per-channel authorization source).
   - Verified strictly inside `apps/kaly/server` via `hmac.compare_digest` against `settings.member_signing_secret` (falling back to domain-separated `HMAC-SHA256(api_token, b"kaly-member-token-v1")` when `KALY_MEMBER_SIGNING_SECRET` is unset, or an ephemeral per-process secret in open dev mode). Expired, malformed, or tampered tokens fail closed with `401 unauthorized` (WS close `4001`).
   - Control Plane **`POST /v3/member-tokens`** (`require_gateway_auth`) mints tokens for `{namespace="default", actor_kind, actor_id, display_name?, ttl_seconds=3600}` (`1 <= ttl_seconds <= settings.member_token_max_ttl_seconds`).
2. **Control-Plane On-Behalf-Of Delegation**:
   - Requests authenticated with Control Plane `Authorization: Bearer <KALY_API_TOKEN>` (or unauthenticated when `api_token` is unset in local dev mode) supplying header `X-Kaly-Member: <actor_kind>:<actor_id>` (plus optional `X-Kaly-Namespace: <ns>`, default `"default"`) resolve `MemberPrincipal` directly.

### 3.2 `ChannelMemberService` and Pure Channel Delta Publisher (`src/kaly/member/service.py`)

- **Sessionless pure Channel delta publisher (`publish_channel_delta`)**:
  - Publishes strictly to `channel_stream_key(channel_id)` using a Turn- and Thread-free wire envelope (zero `thread_events_key` imports or dual-schema mirroring inside `kaly.member`):
    ```json
    {
      "type": "ephemeral_delta",
      "channel_id": "ch_...",
      "from": {"kind": "...", "id": "...", "display_name": "..."},
      "stream_id": "str_...",
      "part_index": 0,
      "delta": {"kind": "text_delta | reset | abort", "text": "...", "reason": "..."}
    }
    ```
- **`ChannelMemberService`**:
  - **Scope & membership guard (`_require_joined_member`)**: verifies `assert_not_tombstoned(session, namespace=principal.namespace)`, loads `Channel` verifying `channel.namespace == principal.namespace` (`404` / `403 cross_namespace_forbidden`), and loads `ChannelMember(channel_id, principal.actor_kind, principal.actor_id)` (`403 channel_access_forbidden` if absent; `403 channel_write_forbidden` when `require_writable=True` and `role not in ("member", "moderator")`).
  - **Member-pure operations**:
    1. `list_joined_channels(session, principal) -> list[JoinedChannelView]`: single indexed join on `(actor_kind, actor_id)` filtered by `Channel.namespace == principal.namespace`, returning strictly Member-plane fields (`channel_id`, `status`, `dispatch_policy`, `default_responder`, `role`, `auto_wake`, `last_consumed_seq`, `last_seq`, `created_at`, `updated_at`, `archived_at`—omitting `resource_group_id` and `namespace`).
    2. `get_joined_channel(session, principal, channel_id)` & `list_channel_members(session, principal, channel_id)`: returns Member-pure `Channel` metadata (omitting `resource_group_id` and `namespace`) + member roster (`actor_kind`, `actor_id`, `role`, `auto_wake`, `last_consumed_seq`).
    3. `read_messages(session, principal, channel_id, *, after_seq=0, limit=50, unread_only=False, woken_only=False)`: read-only pagination (`effective_after_seq = max(after_seq, member.last_consumed_seq) if unread_only else after_seq`, `woken_member=principal.compact() if woken_only else None`).
    4. `search_messages(session, principal, *, query, channel_id=None, limit=20, offset=0, woken_only=False)`: scopes `repositories.search_channel_messages` strictly to `[channel_id]` (verified joined) or all joined `channel_id`s of `principal`.
    5. `ack_messages(session, principal, channel_id, *, last_consumed_seq, expected_thread_fencing=None) -> ChannelMember`: verifies membership and calls `repositories.advance_member_watermark`.
    6. `emit_stream_delta(session, principal, *, channel_id, stream_id, kind: Literal["text_delta", "reset", "abort"], text=None, reason=None, part_index=0)`: verifies active writable membership (`409 channel_retired` if archived) and calls `publish_channel_delta`.
    7. `send_message(session, principal, *, channel_id, content, to=(), reply_to=None, stream_id=None, display_name=None, idempotency_key=None, metadata=None, min_hop_count=0, expected_thread_fencing=None) -> DeliveryResult`: stamps `from_actor = principal.to_actor_ref(display_name_override=display_name)` and delegates to `MessageRouter.deliver`.
    8. `upsert_callback` / `get_callback` / `delete_callback`: validates `http`/`https` URL (rejecting link-local `169.254.0.0/16` and enforcing optional `settings.member_callback_allowed_hosts`) and manages `kaly_member_callbacks` without mutating `kaly_channel_members.auto_wake`.

### 3.3 Unifying Internal `Thread` Tools, `EgressGate`, and FIFO Inbox Consumption

- **`TurnStreamFilter` & `EgressGate` ([egress/gate.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/gate.py), [loop/_stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/_stream.py))**:
  - `TurnStreamFilter` retains its minimal 128-byte first-line `@to: channel:<id>` / `DONE` parser without custom header key-value DSLs.
  - On `emit_text_delta`, `reset_draft`, and `abort_turn`, `EgressGate` invokes sessionless `publish_channel_delta(..., stream_id=turn_id, kind="text_delta" | "reset" | "abort")` for `channel_stream_key(cid)` and separately publishes its Control-Plane Thread event frame (`thread_id`, `turn_id`) to `thread_events_key(thread_id)`.
  - Durable commits (`_deliver_from_thread` backing `reply_to`, `deliver_draft`, `commit_chat_message`) execute via `ChannelMemberService.send_message` with `stream_id=turn_id`, `min_hop_count=turn_min_hop_count`, and `expected_thread_fencing=(thread_id, expected_token)`, appending fenced `transcript_output` (and `auto_wake_blocked` when `result.blocked_members` is non-empty) `ThreadEvent`s in the same transaction.
  - For plain-text turn completions (`commit_chat_message`), `EgressGate` auto-populates `reply_to = trigger_msg.message_id` **only** when the turn's trigger message on `target_channel_id` was authored by `actor_kind == "user"` (leaving `reply_to = None` after non-`user` automated wakes so summarizing final conclusions to the room never accidentally re-wakes an automated peer).
- **`KalyRuntimeToolExecutor` & `/mcp/runtime` ([loop/tools.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/tools.py), [transport/runtime_mcp.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/transport/runtime_mcp.py))**:
  - `_tool_list_joined_channels`, `_tool_list_channel_members`, `_tool_read_channel_messages`, and `_tool_search_channel_messages` delegate directly to `ChannelMemberService` as `MemberPrincipal(namespace=ctx.namespace, actor_kind="thread", actor_id=ctx.thread_id)` (replacing `only_mentioned_me` with `woken_only: bool = False`).
  - `reply_to` and `deliver_draft` tool schemas replace `to: "channel:<id>"` and `mentions` with `channel_id: str`, optional canonical `to: list[str] = []` (`"kind:id"` recipients), and (on `reply_to`) optional `reply_to: str` (`message_id`).
- **`ingest_inbox_deliveries` ([loop/checkpoint.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/loop/checkpoint.py))**:
  - Removes the unreachable `when_idle` / `min_pending_deferred_seq` deferred branching, consuming pending `InboxDelivery` rows in a single FIFO pass, computing `turn_min_hop_count = max(m.hop_count for m in ingested_messages) + 1`, and advancing `repositories.advance_member_watermark(..., actor_kind="thread", actor_id=thread.thread_id, expected_token=expected_token)`.

### 3.4 Three-Stage `MessageRouter` Dispatch, `hop_count`, and Quiet-Channel Budget Recovery ([egress/router.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/egress/router.py))

Canonical `MessageEnvelope` produced by `serialize_channel_message`:

```json
{
  "message_id": "msg_019...",
  "channel_id": "ch_019...",
  "seq": 42,
  "idempotency_key": null,
  "from": {"kind": "workflow", "id": "ci_deploy", "display_name": "CI Deploy"},
  "to": ["thread:th_019..."],
  "reply_to": "msg_018...",
  "stream_id": "str_019...",
  "hop_count": 1,
  "woken_members": ["thread:th_019..."],
  "content": {"text": "...", "attachments": []},
  "metadata": {},
  "created_at": "2026-12-18T08:00:00+00:00"
}
```

Inside `MessageRouter.deliver(session, payload)`:

1. **Stage 1 — Write Gate, Structured Addressing Validation, and `hop_count` Derivation**:
   - Captures `prev_channel_updated_at = channel.updated_at` while locking `Channel` for `seq` allocation (`409 channel_retired` if archived; idempotent early return if `idempotency_key` already exists on `channel_id`).
   - Loads `kaly_channel_members` (filtering out `archived` `Thread`s) and verifies sender holds `role IN ('member', 'moderator')` (`403 channel_write_forbidden`).
   - **Pure structured `to` validation (zero Markdown body regex scanning)**: deduplicates `payload.to`, requiring each entry to be a canonical `"kind:id"` present in active `kaly_channel_members` on `channel_id` (`400 invalid_recipient` otherwise).
   - **Same-channel `reply_to` validation**: when `payload.reply_to` is provided, loads `parent_msg = ChannelMessage(payload.reply_to)` and requires `parent_msg.channel_id == payload.channel_id` (`400 invalid_reply_target` otherwise).
   - **Causal `hop_count` derivation**:
     - If `payload.from_actor.kind == "user"`: `hop_count = 0`.
     - Otherwise: `reply_hop = (parent_msg.hop_count + 1) if parent_msg is not None else 0`. Queries `MAX(hop_count)` across committed messages on `channel_id` where `seq > sender_member.last_consumed_seq` and `woken_members @> ARRAY[sender_compact]` (`unacked_wake_hop`); sets `hop_count = max(reply_hop, payload.min_hop_count, (unacked_wake_hop + 1) if unacked_wake_hop is not None else 0)`. Un-woken proactive external posts with `reply_to=None` evaluate to `hop_count = 0`.
2. **Stage 2 — Attention Routing & Anti-Loop Gate (`woken_members`)**:
   - Eligible wake candidates are active `kaly_channel_members` rows with `role IN ('member', 'moderator')`, `auto_wake == True`, and `compact != sender_compact` (no self-echo):
     - **`targeted` (default)**:
       - If `to` is non-empty: candidates in `to` matching the eligible set;
       - Else if `parent_msg is not None`: `[parent_compact]` if `parent_compact` is in the eligible set;
       - Else if `hop_count == 0` and `channel.default_responder` is in the eligible set: `[channel.default_responder]` (allowing both human users and proactive `hop_count == 0` external workflows to reach the default responder without coupling to internal `thread_id`s);
       - Else: `[]`.
     - **`moderator`**: all eligible `moderator`-role members plus any eligible explicit targets (`to` if non-empty, else `[parent_compact]` when `parent_msg is not None`).
     - **`broadcast`**: all eligible members.
   - **Hop cap & `ResourceGroup` credits (`LD-11`)**:
     - If `hop_count >= settings.max_wake_hops`: all candidates are blocked with `BlockedMemberInfo(member=compact, reason="max_wake_hops_exceeded", remaining_credits=None)`.
     - Else if `payload.from_actor.kind == "user"` or `(hop_count == 0 and (effective_now - prev_channel_updated_at).total_seconds() >= settings.auto_wake_idle_reset_seconds)`: resets touched `credit_pool_group_id`s in ascending order (`user` messages reset unconditionally; quiet-channel root events recharge non-paused pools via `reset_auto_wake_credits(..., respect_paused=True)` so unattended workflow channels never permanently starve across independent incidents).
     - Else: for each non-`"user"` candidate in ascending `(pool_id, compact)` order (`Thread` targets use `target_thread.resource_group_id`; external `auto_wake=True` non-`user` targets use `channel.resource_group_id`; `user` targets deduct zero credits), atomically decrements 1 credit and records any paused/exhausted skips in `blocked_members: tuple[BlockedMemberInfo, ...]`.
3. **Stage 3 — Persist `ChannelMessage` and Zero-Delay Parallel Transport Enqueue**:
   - Persists `ChannelMessage(to_members=validated_to, reply_to=payload.reply_to, stream_id=payload.stream_id, hop_count=hop_count, woken_members=unblocked_woken_compacts)` and queues the `live_event` Redis frame on `channel_stream_key(channel_id)`.
   - For each `"thread:<tid>"` in `unblocked_woken_compacts`: locks `Thread` in ascending `thread_id` order (alongside optional `expected_thread_fencing`), inserts `InboxDelivery(target_thread_id=tid, channel_message_id=primary.message_id)`, and queues post-commit `WAKE_CHANNEL` + `thread_control_key(tid)` `"steer"` notifications.
   - Queries `kaly_member_callbacks` for non-self non-`thread` members of `channel_id` in `channel.namespace` matching `callback.channel_ids IS NULL OR channel_id = ANY(callback.channel_ids)`:
     - Inserts `MemberCallbackDelivery(trigger="wake", next_attempt_at=effective_now)` when `callback.mode == "wake"` and `compact in unblocked_woken_compacts`;
     - Inserts `MemberCallbackDelivery(trigger="message", next_attempt_at=effective_now)` when `callback.mode == "all"`;
     - Queues an immediate post-commit nudge on `MEMBER_CALLBACK_WAKE_CHANNEL` whenever at least one callback delivery row is inserted.
   - Returns `DeliveryResult(message, created, deliveries, woken_members, blocked_members, post_commit_events)`.

### 3.5 `MemberCallbackWorker` (`src/kaly/worker/member_callbacks.py`)

Owned by `WorkerRuntime` ([app.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/app.py)) in `KALY_MODE=worker` and `KALY_MODE=all` (never started in stateless `KALY_MODE=gateway`, honoring **LD-5**):

- Subscribes to `MEMBER_CALLBACK_WAKE_CHANNEL` backed by periodic PG polling (`worker_poll_interval_seconds`).
- Claims batches up to `worker_concurrency` using the single partial-index predicate `WHERE status IN ('pending', 'delivering') AND next_attempt_at <= now() ORDER BY next_attempt_at ASC FOR UPDATE SKIP LOCKED`, setting `status = 'delivering'`, `lease_owner`, `next_attempt_at = now() + lease_ttl_seconds`, and `attempts = attempts + 1`.
- Before outbound HTTP I/O, loads `ChannelMessage` and verifies in PG that the scope is not tombstoned, `MemberCallback` still exists, and `(channel_id, actor_kind, actor_id)` is still a member of `channel_id` (otherwise marks `status = 'dropped'`). Performs **zero `last_consumed_seq` suppression** so online WS streams and webhooks operate with zero mutual delay.
- POSTs compact sorted JSON:
  ```json
  {
    "delivery_id": "cbk_...",
    "message_id": "msg_...",
    "channel_id": "ch_...",
    "seq": 42,
    "event_type": "channel.message",
    "trigger": "wake | message",
    "member": {"kind": "bot", "id": "reviewer"},
    "message": {"...": "Canonical MessageEnvelope"}
  }
  ```
  with headers `X-Kaly-Message-Id: <message_id>`, `X-Kaly-Delivery-Id: <delivery_id>`, `X-Kaly-Timestamp`, and (when `settings.member_webhook_secret` is configured in Worker memory) `X-Kaly-Signature: v1=<hmac-sha256>` via `sign_webhook_payload` ([spi/plumbing.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/spi/plumbing.py)).
- On `2xx`: marks `status = 'delivered'` without mutating `kaly_channel_members.last_consumed_seq`.
- On `429` / `5xx` / transport error: transitions to `status = 'pending'` with `next_attempt_at = now() + compute_backoff_seconds(attempts, retry_after_seconds=...)` while `attempts < max_attempts` (default `6`), else `status = 'failed'`. Non-retryable `4xx` marks `status = 'failed'` immediately.

---

## 4. Gateway HTTP & WebSocket Surface (`apps/kaly/server/src/kaly/gateway/`)

### 4.1 Control Plane Changes

| Endpoint | Contract |
| --- | --- |
| `POST /v3/channels/{channel_id}/deliver` | **Removed** (all channel message commits execute through `POST /v3/member/channels/{channel_id}/messages`). |
| `POST /v3/member-tokens` | **New** (`201`, `require_gateway_auth`): mints a stateless `kmt_v1.*` token for `{namespace="default", actor_kind, actor_id, display_name?, ttl_seconds=3600}` (`actor_kind != "thread"`). |
| `POST /v3/threads/{thread_id}/withdraw` | **Simplified** ([gateway/routes_threads.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/routes_threads.py)): accepts `{"message_id": str}` and marks pending `InboxDelivery` rows matching `(target_thread_id == thread_id, channel_message_id == body.message_id)` as `withdrawn`. |
| `POST /v3/channels`, `PATCH /v3/channels/{id}` | Uses `dispatch_policy: "targeted" \| "moderator" \| "broadcast"` (default `"targeted"`) and canonical `"kind:id"` `default_responder`. |
| `GET /v3/channels/{id}/messages`, `POST /v3/messages/search` | Replaces `mentioned_actor` filter parameter with `target_member: str \| None = None` (`to_members @> ARRAY[:m] OR woken_members @> ARRAY[:m]`). |
| `POST /v3/channels`, `POST/DELETE /v3/channels/{id}/members` | Publishes `{"type": "membership_changed", "action": "joined" \| "left", "channel_id": ...}` to `member_control_key(namespace, actor_kind, actor_id)` post-commit for affected non-`thread` members. |

### 4.2 Member Plane HTTP Endpoints (`gateway/routes_member.py`, prefix `/v3/member`)

All request models enforce `extra="forbid"` and all routes depend on `require_member_auth` -> `MemberPrincipal`:

| Endpoint | Purpose & Key Semantics |
| --- | --- |
| `GET /v3/member/channels` | Lists `Channel`s joined by `principal` (`channel_id`, `status`, `dispatch_policy`, `default_responder`, `role`, `auto_wake`, `last_consumed_seq`, `last_seq`, timestamps; omits `resource_group_id` and `namespace`). |
| `GET /v3/member/channels/{channel_id}` | Reads Member-pure `Channel` metadata and `members` roster for a joined channel (`403 channel_access_forbidden` if not joined). |
| `GET /v3/member/channels/{channel_id}/messages` | Read-only pagination (`after_seq=0`, `limit=100`, `unread_only=False`, `woken_only=False`). |
| `POST /v3/member/messages/search` | FTS search (`query`, `channel_id?`, `woken_only=False`, `limit=50`, `offset=0`) hard-scoped to `principal`'s joined channels. |
| `POST /v3/member/channels/{channel_id}/ack` | Monotonically advances `last_consumed_seq` (`{"last_consumed_seq": int}`). |
| `POST /v3/member/channels/{channel_id}/deltas` | Publishes an outbound `ephemeral_delta` (`stream_id`, `kind: "text_delta" \| "reset" \| "abort"`, `text?`, `reason?`, `part_index=0`) to `channel_stream_key(channel_id)` after verifying active writable membership. |
| `POST /v3/member/channels/{channel_id}/messages` | Commits a `ChannelMessage` (`content`, `to: list[str] = []`, `reply_to: str \| None = None`, `stream_id: str \| None = None`, `display_name: str \| None = None`, `idempotency_key: str \| None = None`, `metadata: dict = {}`) with `from` bound to `principal`, returning `{message, message_id, channel_id, seq, created, woken_members}`. |
| `PUT /v3/member/callback`<br/>`GET /v3/member/callback`<br/>`DELETE /v3/member/callback` | Upserts (`{target_url, mode="wake" \| "all", channel_ids?}`), reads, or deletes `principal`'s `MemberCallback`. |

### 4.3 Full-Duplex Member Plane WebSocket (`WS /v3/member/stream` in [gateway/stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py))

Parameterizes `_StreamConnection` in [gateway/stream.py](file:///home/beautyyu/Development/kapy_v2/apps/kaly/server/src/kaly/gateway/stream.py) with `principal: MemberPrincipal | None = None` so Control Plane `/v3/stream` (`principal=None`) and Member Plane `/v3/member/stream` (`principal` authenticated via `authenticate_member_ws_upgrade`) share one replay, deduplication, and per-`sub_id` backpressure engine while enforcing strict Member-plane boundaries:

- **Downstream `channel` subscription (`target: {"kind": "channel", "id": "<channel_id>"}` or `"channel:<id>"`)**:
  - Verifies joined `kaly_channel_members` membership in `principal.namespace`; supports `after_seq: int | Literal["unread"] = 0` (`"unread"` resolves to `member.last_consumed_seq`) and `woken_only: bool = False` (`principal.compact() in msg.woken_members`).
  - Rejects `include_execution_steps` (`extra="forbid"`) and never forwards `execution_step` frames (white-box `Thread` execution steps remain exclusive to Control Plane `WS /v3/stream`).
  - Subscribes to `channel_stream_key(channel_id)` + `member_control_key(principal)` prior to PG replay, streaming `replay_event` -> `replay_end` -> live `live_event` / `ephemeral_delta`, and terminating the `sub_id` with `error(sub_id, code="revoked" | "retired")` on `membership_changed(action="left")` or `subscription_control`.
- **Downstream `membership` subscription (`target: {"kind": "membership"}` or `"membership"`)**:
  - Zero-replay control subscription forwarding `{"type": "membership_event", "sub_id": ..., "action": "joined" | "left", "channel_id": ...}` from `member_control_key(principal)`.
- **Upstream `publish_delta` frame (full-duplex streaming ingress)**:
  - Accepts `{"type": "publish_delta", "channel_id": str, "stream_id": str, "part_index": int = 0, "kind": "text_delta" | "reset" | "abort", "text"?: str, "reason"?: str}`.
  - Checks a bounded per-connection writable-channel TTL cache (`dict[str, float]` mapping `channel_id -> monotonic_expires_at`, TTL `settings.member_ws_writable_cache_ttl_seconds = 5.0`, max 256 entries, opportunistically evicted when any local subscription on `channel_id` observes `left` / `retired` / `revoked`); on cache miss/expiry, verifies active writable membership via `ChannelMemberService._require_joined_member(..., require_writable=True)` (emitting `{"type": "error", "code": ...}` without dropping the WS connection on `403`/`404`/`409`) and invokes `publish_channel_delta`.

---

## 5. Standalone Python Member SDK (`packages/kaly_member/`)

Registered in root [pyproject.toml](file:///home/beautyyu/Development/kapy_v2/pyproject.toml) (`members`, `[tool.uv.sources]`, `known-first-party`, `[tool.pyrefly]`) depending only on `httpx`, `websockets`, and `pydantic` (zero imports of `kaly`, `kapy`, `kapy_integration`, or `opensol`):

- **`kaly_member.auth`**:
  - `MemberCredentials.from_token(member_token)` and `MemberCredentials.on_behalf_of(api_token=..., actor_kind=..., actor_id=..., namespace="default", display_name=None)`.
- **`kaly_member.client.MemberClient`**:
  - Async context manager wrapping a pooled (or caller-injected) `httpx.AsyncClient` and maintaining a single bounded `seen_message_ids` LRU set (`max_dedup_cache_size: int = 4096`) shared across WebSocket streaming and HTTP webhook dispatch:
    - Channel & message methods: `list_channels()`, `get_channel(channel_id)`, `read_messages(channel_id, *, after_seq=0, limit=50, unread_only=False, woken_only=False)`, `search_messages(query, *, channel_id=None, woken_only=False, limit=20, offset=0)`, `ack(channel_id, last_consumed_seq)`, `send_message(channel_id, content, *, to=(), reply_to=None, stream_id=None, display_name=None, idempotency_key=None, metadata=None)`, `emit_delta(channel_id, *, stream_id, kind, text=None, reason=None, part_index=0)`.
    - Callback methods: `set_callback(target_url, *, mode="wake", channel_ids=None)`, `get_callback()`, `delete_callback()`.
    - Outbound streaming helper **`client.stream_reply(channel_id, *, to=(), reply_to=None, metadata=None, flush_interval=0.08, flush_max_chars=4096) -> OutboundReplyStream`**:
      - Generates a `stream_id` (`str_...`), coalesces `.write(chunk)` calls, sends `publish_delta` frames directly over the client's active `WS /v3/member/stream` connection when attached (falling back transparently to HTTP `POST /v3/member/channels/{channel_id}/deltas` when unconnected), supports `.reset(reason=...)` (`kind="reset"`), emits `kind="abort"` automatically if the `async with` block exits with an unhandled exception after emitting deltas, and flushes + commits via `POST /v3/member/channels/{channel_id}/messages(to=..., reply_to=..., stream_id=...)` on clean exit.
- **Unified Handler Runtime & `message_id` Client Deduplication (`kaly_member.stream` & `kaly_member.webhook`)**:
  - `@client.on_wake` (invoked when the member is in `message.woken_members`) and `@client.on_message` (invoked on non-self messages).
  - Handlers receive `MessageContext(client, channel_id, message, trigger)` where `await ctx.reply(content, *, to=(), ...)` and `async with ctx.stream_reply(*, to=(), ...) as stream:` automatically default `reply_to = ctx.message.message_id`.
  - **Execution Driver 1 — Persistent Full-Duplex Stream (`await client.run_stream(*, channel_ids=None, woken_only=False, auto_ack=True, stop_event=None)`)**:
    - Opens `WS /v3/member/stream`, attaches the live socket to `client` for zero-handshake upstream `publish_delta` streaming, subscribes to `target="membership"` + per-channel `channel:<id>` (`after_seq="unread"`, `woken_only=woken_only`), tracks each channel's latest `seq` strictly as its reconnect cursor, skips handler invocation if `message.message_id` is already recorded in `client._seen_message_ids`, runs handlers sequentially per channel, and advances `ack(channel_id, message.seq)` when `auto_ack=True`.
  - **Execution Driver 2 — Zero-Delay Webhook Receiver (`await client.dispatch_webhook(*, headers: Mapping[str, str], raw_body: bytes | str, webhook_secret: str | None = None, max_age_seconds: float = 300.0, auto_ack: bool = False) -> WebhookDispatchResult`)**:
    - Verifies `X-Kaly-Signature` and `X-Kaly-Timestamp` in constant time when `webhook_secret` is configured, checks `message_id` (`X-Kaly-Message-Id` / `payload.message_id`) against the same `client._seen_message_ids` LRU cache to short-circuit duplicates already processed via `run_stream` (or webhook retries) with `duplicate=True`, invokes registered handlers, and optionally calls `ack(channel_id, message.seq)` when `auto_ack=True`.

---

## 6. Kapy Integration, Docker Packaging, Test Suites, and Design Specifications

### 6.1 `apps/kapy/backend/` & `deploy/docker/kapy-backend.Dockerfile`

- Add `kaly-member` to [apps/kapy/backend/pyproject.toml](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/pyproject.toml) and copy `packages/kaly_member` into the builder stage of [kapy-backend.Dockerfile](file:///home/beautyyu/Development/kapy_v2/deploy/docker/kapy-backend.Dockerfile) (keeping zero `kaly`, `kapy_integration`, or `opensol` imports inside `kapy-backend`).
- Remove `deliver_channel_message` from [kaly_client/http.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/kaly_client/http.py); update `list_channel_messages` / `search_messages` to forward `target_member` (replacing `mentioned_actor`) and `withdraw_thread_input` to send `{"message_id": str}` (replacing `input_id`).
- In [api/deps.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/deps.py), [app.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/app.py), and [api/proxy_routes.py](file:///home/beautyyu/Development/kapy_v2/apps/kapy/backend/src/kapy/api/proxy_routes.py), share a pooled `httpx.AsyncClient` for on-behalf-of `kaly_member.MemberClient` calls (`MemberCredentials.on_behalf_of(api_token=settings.kaly_api_token, ...)`) so `POST /api/channels/{channel_id}/deliver` sends `{content, to, reply_to, idempotency_key, metadata}` through `POST /v3/member/channels/{channel_id}/messages`.

### 6.2 `apps/kapy/frontend/`

- Update [types.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/types.ts), [http.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/http.ts), [stream.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/stream.ts), [helpers.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/utils/helpers.ts), [ChannelCreateModal.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/ChannelCreateModal.vue), [MessageTimeline.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/MessageTimeline.vue), and [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue):
  - Switch `DispatchPolicy` to `"targeted" | "moderator" | "broadcast"` and send canonical `"thread:${id}"` `default_responder` values from [ChannelCreateModal.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/ChannelCreateModal.vue) and [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue).
  - Replace `mentions` / `mentioned_actor` / `causation_id` / `correlation_id` / `origin` on message types, timeline filters, and composer chips with structured `to: string[]`, `reply_to: string | null`, `woken_members: string[]`, and `target_member` query filtering (updating [helpers.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/utils/helpers.ts) to correlate `execution_step`s via `stream_id` / `msg.reply_to === step.causation_message_id` and allowing quote-reply selection in the composer).
  - Remove the `deliveryWhen` dropdown and `blocked_threads` deliver-response banner in [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue); populate withdrawable `Thread` deliveries from `response.woken_members` (`"thread:<id>"`) + `response.message_id` calling `POST /api/threads/{thread_id}/withdraw` with `{message_id}`.
  - Key `EphemeralDraft` in [stream.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/api/stream.ts) strictly by `(stream_id, part_index)` (without `thread_id`), handling `delta.kind` in `{"text_delta", "reset", "abort"}`, clearing drafts on durable `live_event` matching `stream_id` (falling back to `from.kind + from.id`), rendering sender labels for any member actor in [MessageTimeline.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/components/MessageTimeline.vue), and deriving `streamingThreadIds` in [ChannelsView.vue](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/views/ChannelsView.vue) from `draft.from.kind === "thread" ? draft.from.id : null`.

### 6.3 Repository Test Suites and `design/` Specifications

- Update [test_live_contract.py](file:///home/beautyyu/Development/kapy_v2/packages/kapy_integration/tests/test_live_contract.py), `apps/kaly/server/tests/`, `apps/kapy/backend/tests/`, and [views.spec.ts](file:///home/beautyyu/Development/kapy_v2/apps/kapy/frontend/src/__tests__/views.spec.ts) to exercise `/v3/member/*`, `kaly_member.MemberClient`, structured `to` + `reply_to` routing (`targeted` / `moderator` / `broadcast`), `hop_count` chain caps and quiet-channel cooldown recharge, full-duplex WS `publish_delta` + HTTP `/deltas` streaming, `WS /v3/member/stream` (`woken_only`, `membership` dynamic join/leave, `execution_step` exclusion), and zero-delay `MemberCallbackWorker` + `MemberClient` `message_id` deduplication.
- Extend [e2e_compose_verify.py](file:///home/beautyyu/Development/kapy_v2/deploy/scripts/e2e_compose_verify.py) to cover `user:chat_user` structured delivery via `kapy-backend` -> `kaly_member`, alongside an external `kmt_v1.*`-authenticated bot (`bot:e2e_bot`) receiving a zero-delay signed webhook (`X-Kaly-Message-Id`) from `kaly-worker`, deduplicating against `WS /v3/member/stream`, streaming upstream `publish_delta` chunks, and committing a `reply_to` response.
- Update [concepts.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/concepts.md), [01-runtime-and-storage.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/01-runtime-and-storage.md), [03-egress-and-messaging.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/03-egress-and-messaging.md), [05-interfaces.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/05-interfaces.md), [decisions.md](file:///home/beautyyu/Development/kapy_v2/design/decisions.md) (`LD-1`, `LD-5`, `LD-6`, `LD-11`), [01-backend-and-storage.md](file:///home/beautyyu/Development/kapy_v2/design/kapy/01-backend-and-storage.md), and [02-vue-frontend.md](file:///home/beautyyu/Development/kapy_v2/design/kapy/02-vue-frontend.md) to reflect the pure Member Plane, structured `reply_to` + `to` addressing, three-stage Channel dispatch, full-duplex `stream_id` streaming, and zero-delay `message_id`-correlated callbacks.
