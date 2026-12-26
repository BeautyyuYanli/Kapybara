# Sub-Proposal 2 (Slice 2 of 2): Faithful `Thread` Trajectory Ledger Across `pydantic_ai` & `OAR` and Pragmatic Best-Effort `Checkpoint` Rebuild

Parent umbrella proposal:
- [261225-switchboard-v1-and-thread-trajectory.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261225-switchboard-v1-and-thread-trajectory.md)
Prerequisite completed proposal (Slice 1 of 2):
- [261225-01-switchboard-v1-and-decoupling.md](file:///home/beautyyu/Development/kapy_v2/.context/proposals/261225-01-switchboard-v1-and-decoupling.md)
Authoritative updated design docs:
- [concepts.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/concepts.md), [01-runtime-and-storage.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/01-runtime-and-storage.md), [02-agent-loop.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/02-agent-loop.md), [03-egress-and-messaging.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/03-egress-and-messaging.md), [05-interfaces.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/05-interfaces.md), [06-transport-mcp-and-oar.md](file:///home/beautyyu/Development/kapy_v2/design/kaly/06-transport-mcp-and-oar.md)

---

## 1. Scope and Core Invariants

Building on Slice 1 (`Switchboard v1` and `Channel`-free `Thread` loop), this sub-proposal upgrades `Thread`'s event stream (`kaly_thread_events`) into a **faithful, lossless, complete agent execution trajectory ledger** across both `pydantic_ai` (`control_plane`) and `oar` (`machine_local`) harnesses, and upgrades `rebuild_context_from_thread` into a **pragmatic best-effort trajectory projection** decoupled from recording fidelity:

1. **Faithful Trajectory Recording Principle**:
   - `kaly_thread_events` records every input batch, synthetic/system context injection, model reasoning (`thinking` / `thought_signature`) and intermediate/final `text` step, full tool call arguments, full tool execution outcomes (`completed`, `failed`, `policy_denied`, `cancelled`, `interrupted` + actual `output` payload), held egress drafts, silent `DONE` completions, and committed replies across both `ThreadLoopRunner` and `OarTurnDriver`.
   - Runtime recording NEVER strips or discards trajectory data to appease cross-provider or cross-harness Lowest Common Denominator constraints.
2. **Pragmatic Best-Effort `Checkpoint` Rebuild Principle**:
   - When rebuilding a `Checkpoint` (`rebuild_context_from_thread` on cold GC, manual `POST /v3/threads/{id}/rebuild-context`, OAR `host_machine_id` loss/retirement, or `pydantic_ai <-> oar` harness switching), Kaly projects the richest **valid** baseline accepted by the target `(harness_type, provider_family)` from `kaly_thread_events`, gracefully degrading or omitting irreconstructible elements (incompatible `thought_signature`/`thinking` blocks, incomplete or unpaired `oar_native` sub-steps, internal `egress_held` retry loops, oversized historical tool outputs) and recording an honest `[system:context_rebuilt]` summary notice.

---

## 2. Complete Trajectory Event Contracts (`kaly_thread_events`)

Standardize and persist the following trajectory events under monotonic `(thread_id, seq)` guarded by `fencing_token`:

1. **`input_ingested`** (established in Slice 1; verify complete fields):
   - `{turn_id, phase: "turn_start" | "mid_run_steer", source_id, items: [{inbox_id, inbox_seq, arrived_at, deferred_out_of_order, prior_max_inbox_seq, priority, external_message_id, sender, text, attachments, metadata}], rendered_text}`.
2. **`context_injected`**:
   - Emitted whenever the control shell injects synthetic system/environment context into the run:
     - `kind: "recovery_notice"` (`[system:recovery]` after crash / force-cancel / lease expiry);
     - `kind: "machine_state_update"` (`<machine_state_update>` mount/permission/capability delta);
     - `kind: "egress_recovery_prompt"` (private turn-end recovery prompt after `VIOLATION_HOLD`);
     - `kind: "context_rebuilt_notice"` (`[system:context_rebuilt]` summary injected during `rebuild_context_from_thread`).
   - Payload: `{turn_id, kind, text, details: dict}`.
3. **`assistant_step`** (replaces lossy `model_response` summary):
   - Payload:
     ```json
     {
       "turn_id": "turn_...",
       "step": 1,
       "harness_type": "pydantic_ai | oar",
       "provider_family": "openai | anthropic | google | null",
       "model": "...",
       "thinking": "... | null",
       "thought_signature": "... | null",
       "text": "... | null",
       "tool_calls": [
         {"tool_call_id": "tc_...", "tool_name": "...", "args": {}, "thought_signature": "... | null"}
       ],
       "finish_reason": "... | null",
       "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
     }
     ```
   - **In `ThreadLoopRunner` (`runner.py`)**: persisted on every completed LLM step (preserving full `thinking`, `thought_signature`, intermediate `text` emitted alongside `tool_calls`, and raw final `text`).
   - **In `OarTurnDriver` (`oar_driver.py`)**: buffers accumulated `thinking_delta` chunks and raw `text_delta` chunks per step inside `_OarRunState`; flushes a durable `assistant_step` event before each tool-call boundary and at `turn_ended` / `aborted` / `session_closed` (when non-empty `thinking`, `text`, or `usage` was observed) so Machine-hosted OAR reasoning and intermediate commentary are durably preserved in PostgreSQL even after the `Machine` is destroyed.
4. **`tool_call` & `tool_result`**:
   - **`tool_call`**: `{turn_id, step?, tool_call_id, tool_name, args, origin: "builtin" | "runtime_mcp" | "ext_mcp" | "oar_native"}`.
   - **`tool_result`**: `{turn_id, step?, tool_call_id, tool_name, status: "completed" | "failed" | "policy_denied" | "cancelled" | "interrupted", output: Any, artifact_id: str | None, sha256: str | None, truncated: bool}`.
     - Emit `tool_call` + `tool_result` for **`policy_denied`** and **`cancelled`** (`cancelled_before_execution`) tool calls in addition to executed tools (across `ThreadLoopRunner`, `/mcp/runtime`, `/mcp/ext/*`, and OAR SSE `tool_call`/`tool_result` events, deduplicating by `(turn_id, tool_call_id)` when an OAR tool call already traversed `/mcp/runtime` or `/mcp/ext/*`!).
     - When `repair_interrupted_history` or `rebuild_context_from_thread` closes dangling `ToolEffect(status="started")` entries as `"interrupted"`, emit corresponding `tool_result(status="interrupted")` trajectory facts if not yet recorded.
     - **Bounded inline storage with lossless `ArtifactStore` spill (`KalySettings.trajectory_inline_max_bytes: int = 262144`)**:
       - If serialized `output` UTF-8 size `<= trajectory_inline_max_bytes`: store verbatim `output` with `truncated=False, artifact_id=None`.
       - If `> trajectory_inline_max_bytes`: when `ArtifactStore` is configured, upload the full UTF-8 JSON/text blob via `write_artifact_blob` and store `{artifact_id, sha256, truncated: True, output: "<inline preview up to 16 KiB>"}`; when `ArtifactStore` is None, store `{artifact_id: None, sha256, truncated: True, output: "<inline preview up to 64 KiB>"}`.
5. **`egress_held`, `reply_committed`, and `turn_silent_done`**:
   - `egress_held`: `{turn_id, step?, draft_id, reason, held_text}` recorded whenever `SourceStreamFilter` enters `VIOLATION_HOLD`.
   - `reply_committed`: `{turn_id, source_id, method: "stream" | "reply_tool" | "deliver_draft", text, attachments, external_message_id?, receipt}` (verify complete integration with Slice 1).
   - `turn_silent_done`: `{turn_id, step}` recorded when a run finishes cleanly via `SILENT_SUPPRESS` (`DONE`).

---

## 3. Pragmatic Best-Effort `Checkpoint` Rebuild (`rebuild_context_from_thread` in `checkpoint.py`)

Upgrade `rebuild_context_from_thread` (and post-checkpoint crash tail folding in `runner.py` / `oar_driver.py`) to project over the full faithful trajectory in `kaly_thread_events`:

1. **Step-aware reconstruction within the verbatim window (`control_plane` / `pydantic_ai`)**:
   - Reconstructs `input_ingested` -> `user` message (`rendered_text`).
   - Reconstructs `context_injected(kind="machine_state_update")` only when still relevant or lets the next turn's fresh `last_machine_state_digest` check inject the live mount state cleanly; omits historical transient `egress_recovery_prompt` and `egress_held` violation retry loops so past formatting stumbles never pollute rebuilt context!
   - For `assistant_step` events within the recent verbatim window (`max_verbatim_messages`):
     - When `assistant_step.tool_calls` is non-empty **and** matching `tool_result` events exist for every `tool_call_id` in that step (with inline/preview `output` within safe prompt size): reconstructs the paired `assistant` (`thinking` if same-provider compatible, `text`, `tool-call` parts with `thought_signature` preserved only when `provider_family` matches target, else stripped/sanitized) + `user` (`tool-return` parts) sequence!
     - When an `assistant_step` comes from an incompatible harness (e.g. unpaired `oar_native` sub-steps without full paired args/results) or lacks complete pairing: **gracefully degrades** by omitting the irreconstructible internal tool sub-step (or folding tool call names/statuses concisely if no `reply_committed` followed) while always preserving `input_ingested` and `reply_committed` (`@to: <source_id>\n<text>`) conversational continuity!
   - Older events before the verbatim window are compacted via `SummarizingCompaction`.
2. **Structured replay projection for `machine_local` (`oar`)**:
   - Renders a clean chronological transcript (`input_ingested`, concise completed tool activity summaries when helpful, and `reply_committed`) to seed fresh OAR sessions on cold rebuild, `oar` runtime switch, or `host_machine_id` loss, ignoring raw provider-specific `thought_signature` internals that OAR CLIs cannot ingest natively.
3. **Honest `[system:context_rebuilt]` summary**:
   - Persists `context_injected(kind="context_rebuilt_notice")` + `context_rebuilt` / `harness_switched` / `harness_session_rebuilt` with `{last_folded_event_seq, trajectory_event_count, degraded_step_count, omitted_categories, repaired_effect_ids}` and saves `kaly_thread_checkpoints(last_folded_event_seq=...)`.

---

## 4. Control Plane Query Filtering, Kapy UI Trajectory Inspection, and Verification

- **Gateway & Kapy Proxy**:
  - Add optional `turn_id: str | None = Query(default=None)` filter alongside `after_seq`, `limit`, and `event_types` on `GET /v3/threads/{thread_id}/events` (`repositories.list_thread_events`, `gateway/routes_threads.py`, `apps/kapy/backend/src/kapy/kaly_client/http.py`, and `apps/kapy/backend/src/kapy/api/proxy_routes.py`).
- **Kapy Frontend (`apps/kapy/frontend/`)**:
  - Update `types.ts`, `helpers.ts`, `MessageTimeline.vue`, and `ThreadInspector.vue` so timeline `execution_step` badges and the Thread Inspector event drawer render `assistant_step` (thinking preview, intermediate text, tool count, token usage), `tool_call` / `tool_result` (status badge + expandable output/truncation indicator), `context_injected`, `egress_held`, `reply_committed`, and `turn_silent_done`.
- **Verification Requirements**:
  - Live PG 17 + Redis 7 tests verifying:
    1. `ThreadLoopRunner` (`pydantic_ai`) faithful recording of `input_ingested`, `context_injected` (`machine_state_update` & `recovery_notice`), multi-step `assistant_step` (`thinking`, `thought_signature`, intermediate `text` before tool calls), `tool_call` + `tool_result` (`completed`, `failed`, `policy_denied`, `cancelled`, `interrupted`, plus `> 256 KiB` `ArtifactStore` spill), `egress_held` + `deliver_draft`, `reply_committed`, and `turn_silent_done`.
    2. `OarTurnDriver` (`oar`) faithful accumulation & persistence of `thinking_delta` + intermediate `text_delta` into `assistant_step`, deduplicated `/mcp/runtime` vs `oar_native` `tool_call` / `tool_result` recording, and trajectory survival after `Machine` retirement/destruction.
    3. Best-effort `rebuild_context_from_thread` across same-provider (preserving compatible tool pairs & signatures), cross-provider (`google`/`anthropic` -> `openai`, stripping incompatible `thought_signature`/`thinking`), cross-harness (`oar` -> `pydantic_ai` and `pydantic_ai` -> `oar`, degrading unpaired `oar_native` steps without error), and `egress_held` exclusion.
  - Full test matrix green across `apps/kaly/server/tests`, `packages/kaly_member/tests`, `apps/kapy/backend/tests`, `packages/kapy_integration/tests`, `apps/kapy/frontend` (`type-check`, `test:unit`, `build`), `ruff`, and `pyrefly`.
