# Kaly Runtime Design 03: Switchboard I/O, Scheme-2 Streaming, and Durable Outbox Delivery

Back to Kaly Overview: [README.md](./README.md) · Core Concepts: [concepts.md](./concepts.md) · Global Decision Ledger: [../decisions.md](../decisions.md) (Related: **LD-1 / LD-2 / LD-3 / LD-5 / LD-11**)

---

## 1. Scheme-2 Streaming: Decoupling Switchboard Replies from Thread Observation (LD-3)

Kaly strictly separates **formal Switchboard reply delivery** (durable, committed, addressable by `source_id`) from **real-time token observation** (read-only, ephemeral, scoped to a `Thread`'s execution steps).

```mermaid
flowchart LR
    subgraph Loop["kaly-worker (pydantic-ai Loop)"]
        LLM["LLM Streaming Call<br/>(Internal streaming always on:<br/>timeouts, fast cancel/steer)"]
        TOOL["reply(source_id, content, attachments?)<br/>or sole-writable-source final text"]
    end

    subgraph Obs["Read-Only Thread Observation (Scheme 2)"]
        CO["DeltaCoalescer (80ms / 4096 chars)<br/>{thread_id, turn_id, step, kind: thinking|text, text}"]
        REDIS[("Redis Pub/Sub<br/>kaly:thread:{id}:events")]
        SSE["kaly-gateway SSE<br/>GET /v3/threads/{id}/stream"]
        CO --> REDIS --> SSE
    end

    subgraph Durable["Durable Switchboard Reply & Audit Path (Write-Ahead)"]
        PG[("Kaly PostgreSQL<br/>1. kaly_thread_events (reply_committed, seq)<br/>2. kaly_outbound_deliveries (SKIP LOCKED outbox)")]
        OBW["OutboundCallbackWorker (kaly-worker)<br/>Signed HTTP POST + Retries"]
        PG --> OBW
        PG -- "after_seq / Last-Event-ID replay" --> SSE
        PG -- "post-commit live_event" --> REDIS
    end

    LLM -- "raw thinking / text chunks<br/>(no routing, no retraction)" --> CO
    LLM --> TOOL
    TOOL -- "Atomic single TX (fenced)" --> PG
```

### 1.1 Why Two Separate Paths Eliminate Egress State-Machine Bloat

1. **Switchboard outbound delivers ONLY complete committed replies (`reply_committed`)**:
   - **Multi-source Threads (`>= 2` writable sources) or mid-run / attachment replies**: The Agent explicitly calls `reply(source_id, content, attachments?)`. Kaly validates that `source_id` is bound and `writable == true` in `kaly_switchboard_sources` (failing closed with `source_not_bound` / `source_write_forbidden` so the model can correct inside the same step).
   - **Single-writable-source Threads (`1` writable source)**: If the final step produces non-empty assistant text with zero tool calls (and no final reply has already superseded it), Kaly commits that text directly as `reply_committed(method="direct_text")` to the sole writable `source_id`. Explicit `reply(source_id, ...)` also works identically.
   - **Zero writable sources, or multi-source Thread ending with plain text**: Recorded honestly in `kaly_thread_events` as `assistant_step` + `turn_ended` without committing an external reply.
   - **Removed complexity**: Zero byte-level `SourceStreamFilter`, zero `@to:`/`DONE` header parsing, zero `VIOLATION_HOLD`, zero `StagedDraft`, zero `deliver_draft`/`discard_draft` private retry loops, zero `SwitchboardReplySink.on_delta`, and zero `reset_draft` / `abort_turn` draft-retraction frames.
2. **Token deltas are strictly Thread-level read-only observation frames**:
   - Worker always calls upstream LLMs with **internal streaming** enabled (preventing HTTP read timeouts and enabling sub-second `cancel`/`steer`).
   - Raw `thinking` and `text` chunks are coalesced (`~80ms / 4096 chars`) and published onto Redis `kaly:thread:{thread_id}:events` as read-only observation deltas tagged with `(turn_id, step, kind: "thinking" | "text")`.
   - **No retraction on tool calls**: If `step=1` emits intermediate commentary (`"Let me inspect the file..."`) followed by a `tool_call`, that text naturally belongs to `step=1` in the observation view (matching modern Agent/Coding workbenches) rather than flashing as a fake final reply and getting erased via `reset_draft`. When `step=N` finishes with `reply_committed`, the committed durable event advances `seq` and finalizes the response cleanly.
   - Non-interactive consumers (workflows, webhooks, IM bots, batch jobs) simply set `include_deltas=false` on SSE or rely purely on the durable `OutboundCallbackWorker` webhook for `reply_committed` / `turn_ended`.

---

## 2. Write-Ahead Durable Log + Standard SSE Live Fan-Out (LD-1 / R2)

Kaly never uses a resident Pub/Sub collector to persist history. All durable facts (`input_ingested`, `assistant_step`, `tool_call`, `tool_result`, `reply_committed`, `turn_ended`, etc.) are written directly to `kaly_thread_events` inside PostgreSQL transactions with monotonic `seq`, and Redis Pub/Sub carries only best-effort live fan-out.

### 2.1 Single Lossless SSE Handoff (`GET /v3/threads/{thread_id}/stream`)

Implemented once inside stateless `kaly-gateway`:
1. Authenticate strictly via `Authorization: Bearer <KALY_API_TOKEN>` HTTP header (never query strings); resolve starting cursor from `after_seq` query parameter or standard `Last-Event-ID` HTTP header (default `0`).
2. **Subscribe first**: Open Redis Pub/Sub subscription to `kaly:thread:{thread_id}:events` and buffer incoming live messages.
3. **Verify & replay PG**: Confirm `Thread` exists and is not tombstoned (`404 not_found` / `410 cursor_expired` before opening the stream); stream all `kaly_thread_events` rows with `seq > cursor` as `event: replay_event` (`id: <seq>`), followed by `event: replay_end` (`{"thread_id": "...", "last_seq": N}`).
4. **Deduplicate & stream live**: Drain buffered and live Redis messages, emitting durable events with `seq > last_sent_seq` as `event: live_event` (`id: <seq>`) and — when `include_deltas=true` — ephemeral observation chunks as `event: delta` (with **no `id:` line**, so browser/client `Last-Event-ID` advances strictly on durable `seq`).
5. **Keepalive & clean termination**: Emit `: keepalive\n\n` every ~15s; on `retire`, `revocation`, `slow_consumer`, or Gateway shutdown (`going_away`), emit one terminal `event: error` frame and close cleanly so clients converge automatically via `Last-Event-ID`.

---

## 3. Durable Outbound Callback Outbox (`OutboundCallbackWorker`, D3-B)

Because external hosts (such as Kapy owning `kapy_room_messages`, Dify owning `WorkflowPause` / conversation messages, or IM bridges) must never lose a committed reply if an SSE connection drops, Kaly pairs SSE observation with a **PG `SKIP LOCKED` durable outbox** (`kaly_outbound_deliveries`):

1. **Atomic transactional enqueue**: Whenever `kaly-worker` commits a `reply_committed` or terminal/lifecycle `ThreadEvent` (`turn_ended`, `cancelled`, `interrupted`, `archived`, `admission_denied`) and outbound callbacks are enabled (`KALY_CALLBACK_URL` or custom `ActorCallbackSink`), it inserts a row into `kaly_outbound_deliveries` (`event_id` UNIQUE idempotency key) in the **same PostgreSQL transaction** as `kaly_thread_events`, then publishes a best-effort `kaly:outbound_callbacks:wake` nudge post-commit.
2. **Worker-only `OutboundCallbackWorker`**: Runs exclusively inside `kaly-worker` (`MODE=worker | all`), claiming due rows via:
   ```sql
   SELECT delivery_id
   FROM kaly_outbound_deliveries
   WHERE status IN ('pending', 'delivering')
     AND next_attempt_at <= now()
   ORDER BY next_attempt_at ASC
   FOR UPDATE SKIP LOCKED
   LIMIT :batch;
   ```
   Before outbound HTTP I/O, re-checks `kaly_tombstones` (marking tombstoned scopes `dropped`).
3. **Signed HTTP delivery & bounded retry**:
   - Sends compact sorted JSON (`{delivery_id, event_id, event_type, namespace, resource_group_id, thread_id, seq, turn_id, payload, occurred_at}`) via `POST <KALY_CALLBACK_URL>` (SSRF host-validated when `KALY_CALLBACK_ALLOWED_HOSTS` is configured);
   - Headers: `X-Kaly-Event-Id` (idempotency key), `X-Kaly-Delivery-Id`, `X-Kaly-Timestamp`, and `X-Kaly-Signature: v1=<HMAC-SHA256(KALY_CALLBACK_SECRET, f"{ts}.{raw_body}")>` (when configured);
   - Retries `429` / `5xx` / network errors with bounded exponential backoff (respecting `Retry-After`, up to `max_attempts = 6`); marks other `4xx` as `failed` immediately.

---

## 4. Boundary with Multi-Party Rooms and Multi-Agent Orchestration (D3-A / LD-11)

Kaly deliberately excludes `Channel`s, Member Plane auth/webhooks, internal `Thread -> Thread` delivery, built-in `spawn_subagent` tools, and multi-agent anti-loop credit buckets:
- **Multi-party Rooms & Chat History**: Owned by the host application (e.g., Kapy `kapy_rooms` / `kapy_room_messages`, Dify `api/`). When a user or another Agent posts in a host Room, the host resolves recipients (`@` mentions, default responder, anti-loop hop/budget limits) and posts inbound payloads to each target `Thread`'s `POST /v3/threads/{id}/inbox` with `source_id = "room:<room_id>"`. When Kaly delivers `reply_committed(source_id="room:<room_id>")` via `OutboundCallbackWorker`, the host idempotently persists the reply into its Room message table (keyed by `event_id`) and triggers any follow-up routing under host-owned anti-loop guardrails.
- **Subagents & Bidirectional Workflows**: Orchestrated by the host (or host-provided MCP tools) by creating child `Thread`s in Kaly and passing results back into the parent `Thread`'s `Switchboard` inbox — keeping Kaly's kernel free of cross-Thread graph state and multi-agent loop counters.
