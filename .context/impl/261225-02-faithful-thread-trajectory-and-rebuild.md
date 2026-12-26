# Faithful `Thread` Trajectory Ledger Across `pydantic_ai` & `OAR` and Pragmatic Best-Effort `Checkpoint` Rebuild (Slice 2)

## Interfaces and Contracts

### Canonical `Thread` Trajectory Event Contracts (`kaly_thread_events`)

All `Thread` turns across both `pydantic_ai` (`control_plane`) and `oar` (`machine_local`) harnesses persist lossless, fencing-guarded trajectory facts under monotonic `(thread_id, seq)` using the following canonical `event_type` contracts:

- **`input_ingested`**: `{turn_id, phase: "turn_start" | "mid_run_steer", source_id, items: [{inbox_id, inbox_seq, arrived_at, deferred_out_of_order, prior_max_inbox_seq, priority, external_message_id, sender, text, attachments, metadata}], rendered_text}`.
- **`context_injected`**: `{turn_id, kind: "recovery_notice" | "machine_state_update" | "egress_recovery_prompt" | "context_rebuilt_notice", text, details: dict}` — emitted whenever the control shell injects synthetic system or environment context into model input (or during `rebuild_context_from_thread`).
- **`assistant_step`** *(breaking replacement for legacy `model_response`)*: `{turn_id, step, harness_type: "pydantic_ai" | "oar", provider_family: "openai" | "anthropic" | "google" | null, model: str | null, thinking: str | null, thought_signature: str | null, text: str | null, tool_calls: [{tool_call_id, tool_name, args, thought_signature}], finish_reason: str | null, usage: {input_tokens, output_tokens, total_tokens}}`. Preserves full model reasoning, provider thought signatures, intermediate commentary emitted before tool calls, and raw final text across both harnesses.
- **`tool_call`**: `{turn_id, step?, tool_call_id, tool_name, args, origin: "builtin" | "runtime_mcp" | "ext_mcp" | "oar_native"}` *(breaking replacement for legacy `source="runtime_mcp"` on OAR runtime MCP calls)*. Emitted for executed, policy-denied, and cancelled tool invocations alike.
- **`tool_result`**: `{turn_id, step?, tool_call_id, tool_name, status: "completed" | "failed" | "policy_denied" | "cancelled" | "interrupted", output: Any, artifact_id: str | null, sha256: str | null, truncated: bool}`.
- **`egress_held`**: `{turn_id, step?, draft_id, reason, held_text}` — persisted whenever `SourceStreamFilter` enters `VIOLATION_HOLD`.
- **`reply_committed`**: `{turn_id, source_id, method: "stream" | "reply_tool" | "deliver_draft", text, attachments, external_message_id?, receipt}`.
- **`turn_silent_done`**: `{turn_id, step}` — persisted when a run completes cleanly via `SILENT_SUPPRESS` (`DONE`).

### SPI, Configuration, and Reverse-H2 MCP Transport Contracts

- **Configuration (`KalySettings`)**: Added `trajectory_inline_max_bytes: int = 262144` (256 KiB default, `ge=1`) controlling the UTF-8 byte threshold above which `tool_result` outputs spill out of inline PostgreSQL JSONB storage.
- **Model Gateway SPI (`kaly.spi.protocols` & `DirectModelGateway`)**:
  - `ModelStreamChunk` supports `thought_signature` on `"thinking_delta"` (including signature-only chunks with `text=None` for Anthropic `signature_delta` and Gemini thought parts) and `"text_delta"` (including empty-text Gemini parts carrying `thoughtSignature`), in addition to `"tool_call_delta"`.
  - `ModelGateway.invoke(...)` returns optional `"thinking"` and `"thought_signature"` keys across OpenAI (`reasoning_content`), Anthropic (`thinking` + `signature`), and Gemini (`thought` parts and `thoughtSignature`, including empty-text parts).
  - `write_artifact_blob` accepts an optional pooled `http_client: httpx.AsyncClient | None = None`, avoiding HTTP client allocation when the `ArtifactStore` supports direct local blob writes.
- **Reverse-H2 `/mcp/runtime` & `/mcp/ext/{server_id}` Contracts**:
  - Both MCP endpoints extract caller-supplied `tool_call_id` with precedence: `X-Tool-Call-Id` HTTP header -> JSON-RPC `params.tool_call_id` -> `params._meta.tool_call_id`.
  - `RuntimeMcpApp` recognizes the typed `@runtime_checkable` `TrajectoryAwareRuntimeToolExecutor` protocol (`record_policy_denied`, `call_tool_with_id`) so policy denials and caller IDs are durably recorded before returning JSON-RPC `CallToolResult`.
  - `ExternalMcpProxyApp` enforces binary `TunnelContext.tool_policies` (`"allow"` default; `"deny"` fails closed with JSON-RPC `CallToolResult(isError=True, {"error": "policy_denied"})`) using 7-level key precedence (`server:tool`, `server__tool`, `server.tool`, `server/tool`, `ext_mcp:server:tool`, `server:*`, bare `tool`) and notifies an optional `ExternalMcpObserver` (`on_tool_denied`, `on_tool_start`, `on_tool_finish`) over a non-buffering response tee (capped at 4 MiB observation memory, supporting both JSON and Streamable HTTP `text/event-stream` SSE responses, and invoking `on_tool_finish(status="failed")` before re-raising mid-stream upstream errors).

### Control Plane HTTP, Kapy Backend Proxy, and Kapy Frontend UI

- **Control Plane Event Filtering (`GET /v3/threads/{thread_id}/events` & `GET /api/threads/{thread_id}/events`)**: Supports optional `turn_id` filtering alongside `after_seq`, `limit`, and repeatable/comma-separated `event_types`. Whitespace-only `turn_id` values normalize to `None` (unfiltered).
- **Kapy Frontend Inspection**: Both Channel timeline `execution_step` cards and the `ThreadInspector` event drawer render structured views for `assistant_step` (thinking preview, intermediate text, tool call chips, token usage), `tool_call` (origin badge), `tool_result` (status badge, expandable output panel, inline truncation and `artifact_id` indicators), `context_injected`, `egress_held`, `reply_committed`, and `turn_silent_done`, and `ThreadInspector` provides interactive `turn_id` filtering against the proxied events endpoint.

### Module and Package Isolation Contracts

All Slice 1 + Slice 2 boundaries remain intact: `kaly.switchboard` has zero imports of `kaly.loop`/`kaly.member`/`kaly.egress`; `kaly.loop` has zero imports of `Channel`, `ChannelMember`, `ChannelMessage`, `ChannelMemberService`, `MessageRouter`, `kaly.egress`, or `kaly.member`; `kaly.transport.runtime_mcp` has zero imports of `kaly.machine`; and `packages/kaly_member` and `apps/kapy/backend` have zero imports of `kaly`, `kapy_integration`, or `opensol`.

---

## Underlying Data Models and Storage

- **PostgreSQL Schema**: No new tables or migrations beyond Slice 1's 18-table schema (`0005_switchboard_v1_and_trajectory`). `kaly_thread_events` serves as the permanent faithful trajectory ledger, while `kaly_thread_checkpoints` remains disposable physical working memory keyed by `last_folded_event_seq`.
- **Bounded Inline Storage with Lossless `ArtifactStore` Spill**:
  - Outputs whose UTF-8 serialized size is `<= trajectory_inline_max_bytes` (256 KiB default) are stored verbatim in `tool_result.output` with `truncated=False, artifact_id=None, sha256=None`.
  - Outputs exceeding `trajectory_inline_max_bytes` compute the full payload SHA-256 hex digest:
    - When `ArtifactStore` is configured and `resource_group_id` is present, the full UTF-8 JSON/text blob is uploaded via `write_artifact_blob`, storing `{artifact_id, sha256, truncated: True, output: <valid UTF-8 preview <= min(16 KiB, inline_max_bytes)>}`.
    - When `ArtifactStore` is unconfigured or blob upload fails, persistence degrades fail-soft without losing the tool result, storing `{artifact_id: None, sha256, truncated: True, output: <valid UTF-8 preview <= min(64 KiB, inline_max_bytes)>}`.
- **Two-Phase `ToolEffect` & Trajectory Consistency**:
  - Every executed tool call across `builtin`, `runtime_mcp`, `ext_mcp`, and `oar_native` writes `ToolEffect(status="started")` before execution and closes it upon completion.
  - Terminal OAR SSE `tool_result` statuses `"cancelled"` and `"policy_denied"`, as well as MCP policy denials when an SSE `tool_call` already inserted `ToolEffect(status="started")`, close the `ToolEffect` row (`status="failed"`, preserving `{"ok": False, "status": ...}` / `"policy_denied"` in `result_summary`) while preserving the exact canonical `ToolResultStatus` in `kaly_thread_events`.
  - Interruption repair (`close_unresolved_tool_effects_interrupted`) closes dangling `ToolEffect(status="started")` rows to `"interrupted"` and idempotently emits `tool_result(status="interrupted")` trajectory events only when no `tool_result` for that `tool_call_id` already exists in PostgreSQL.
- **Checkpoint Watermark Invariant**: `rebuild_context_from_thread` writes any repaired `tool_result(status="interrupted")` events and `context_injected(kind="context_rebuilt_notice")` *before* saving `kaly_thread_checkpoints`, advancing `last_folded_event_seq` to `max(scanned_seq, repaired_tool_seqs..., context_injected_seq)` so subsequent turns never re-fold rebuild-generated events as an unfolded crash tail.

---

## Lifecycles

### Control-Plane (`pydantic_ai`) Turn Trajectory Lifecycle

- **Pre-turn preparation**: Captures prior interruption metadata and unresolved `ToolEffect` IDs before `repair_interrupted_history`, emits `context_injected(kind="recovery_notice")` and any newly repaired `tool_result(status="interrupted")` events, folds any post-checkpoint crash tail via `project_trajectory_events`, and emits `context_injected(kind="machine_state_update")` on mount/permission/capability digest changes.
- **Per-step & tool execution**: Each completed model step persists `assistant_step`. Every tool call persists `tool_call(origin="builtin")` + bounded `tool_result` across `completed`, `failed`, `policy_denied`, and `cancelled` (cooperative cancel and mid-batch machine revocation). Egress finalization persists `egress_held` (followed by `context_injected(kind="egress_recovery_prompt")` on retry), `reply_committed`, or `turn_silent_done`.

### Machine-Local (`oar`) Turn Trajectory & Egress Lifecycle

- **Step buffering & ordered flushing**: `OarTurnDriver` accumulates `thinking_delta`, `text_delta`, `thought_signature`, and `usage` per step and flushes durable `assistant_step` rows inside `step_flush_lock` before tool-call boundaries and on `turn_ended`, `aborted`, and `session_closed` (including crashes), ensuring `assistant_step.seq < tool_call.seq` under concurrent Reverse-H2 MCP calls and preserving reasoning/commentary in PostgreSQL even after the host `Machine` is destroyed.
- **Symmetric `(turn_id, tool_call_id)` deduplication**: `/mcp/runtime` (`origin="runtime_mcp"`), `/mcp/ext/*` (`origin="ext_mcp"`), and OAR SSE (`origin="oar_native"`) share symmetric deduplication regardless of arrival order (`MCP -> SSE` or `SSE -> MCP`), preventing duplicate `tool_call`/`tool_result` records, spurious `assistant_step` flushes, or leaked `ToolEffect(status="started")` rows.
- **Stream filter reset across MCP & SSE tool boundaries**: A monotonic `tool_boundary_seq` counter incremented across `/mcp/runtime`, `/mcp/ext/*`, and SSE `tool_call` boundaries resets `SourceStreamFilter` and `DeltaCoalescer` (and calls `egress_gate.reset_draft(..., reason="tool_call_superseded")` when draft deltas were emitted) whenever pre-tool text preceded a tool call, preventing unaddressed pre-tool commentary from holding or corrupting subsequent addressed replies on single- or multi-source endpoints.
- **Interrupted `machine_local` resume**: Resuming an interrupted `machine_local` checkpoint closes unresolved `ToolEffect` rows (`tool_result(status="interrupted")`) and records `context_injected(kind="recovery_notice")` alongside the recovery prompt.

### Pragmatic Best-Effort `Checkpoint` Rebuild Lifecycle

- **Target-aware projection (`project_trajectory_events`)**:
  - **`control_plane` (`pydantic_ai`)**: Reconstructs `input_ingested`, compatible paired `assistant_step` + `tool_result` sequences (bounding oversized historical tool outputs for prompt safety), streamed `reply_committed` (absorbing the matching plain `assistant_step` without duplication while carrying over compatible thinking), deduplicated `reply` tool calls, and standalone `turn_silent_done`. Preserves `thinking` and `thought_signature` only when `provider_family` matches the target (and for `anthropic`, only when a non-empty `thought_signature` is present); omits incompatible `thinking`/signatures, internal `egress_held`/`egress_recovery_prompt`/`deliver_draft` retry loops, and incompatible/unpaired `oar_native` tool sub-steps (summarizing degraded steps concisely when no `reply_committed` followed in that turn).
  - **`machine_local` (`oar`)**: Renders a clean chronological plain-text replay transcript (`input_ingested`, concise `[tool_activity]` summaries, and `reply_committed`) stripped of provider-specific `thinking` and `thought_signature` internals, persisting `ThreadCheckpoint(locality="machine_local", harness_type="oar", snapshot_payload=None)`.
- **Compaction boundary safety**: When projected messages exceed `max_verbatim_messages`, compaction steps the split index back whenever the cut would fall on a `user` `tool-return` message so `tool-call` / `tool-return` pairs are never severed.
- **Rebuild observability**: Every rebuild records `context_injected(kind="context_rebuilt_notice")` and a `context_rebuilt` / `harness_switched` / `harness_session_rebuilt` event carrying `{last_folded_event_seq, trajectory_event_count, folded_event_count, degraded_step_count, omitted_categories, repaired_effect_ids}`.

---

## Other Externally Observable Behavior

- **Provider Wire Validity**: On Anthropic Messages API requests, `ThreadLoopRunner` emits `{"type": "thinking", "thinking": ..., "signature": ...}` only when `thought_signature` is present and non-empty, omitting unsigned `thinking` blocks so OAR `anthropic -> pydantic_ai anthropic` rebuilds and `google -> anthropic` switches do not trigger HTTP `400` errors.
- **Machine-Loss Survival**: Because OAR thinking deltas, intermediate text, `/mcp/runtime`, `/mcp/ext/*`, and `oar_native` tool calls/results are flushed durably into PostgreSQL as turns run, retiring or destroying an OAR `Machine` preserves the complete execution trajectory and enables immediate `rebuild_context_from_thread` onto either `pydantic_ai` or a replacement `oar` `Machine`.
- **Specification Alignment**: Updated factual Slice 1 + Slice 2 contract details across `design/kaly/{02-agent-loop,03-egress-and-messaging,04-machine-and-stub,05-interfaces,06-transport-mcp-and-oar,07-machine-opensol-and-transport}.md`, `design/kapy/README.md`, and `apps/kapy/frontend/README.md` (`sha256` on `tool_result`, optional `step?` on `egress_held`, `{turn_id, step}` on `turn_silent_done`, `Switchboard v1` wait model, 18 runtime tables, `list_sources()` fields, and `SwitchboardEgressGate` / Best-Effort Trajectory Rebuild terminology).
