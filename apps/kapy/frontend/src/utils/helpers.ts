/**
 * Shared pure parsing, formatting, and hydration helpers used across Kapy views
 * and components to avoid duplicated validation logic.
 */

import { kapyApi, type KapyHttpClient } from "../api/http";
import type { ExecutionStepRecord } from "../api/stream";
import type {
  AgentHarness,
  AssistantStepPayload,
  AssistantStepToolCall,
  Channel,
  ContextInjectedKind,
  ContextInjectedPayload,
  EgressHeldPayload,
  MachineProfileResponse,
  MessageEnvelope,
  OpenSolBackendDescriptor,
  ReplyCommittedPayload,
  Thread,
  ThreadEvent,
  ThreadTrajectoryEventType,
  TokenUsage,
  ToolCallOrigin,
  ToolCallPayload,
  ToolResultPayload,
  ToolResultStatus,
  TurnSilentDonePayload,
} from "../api/types";

/**
 * Parse an optional non-negative integer form string.
 * Returns `null` for blank input; throws an Error for negative, fractional, or non-numeric values.
 */
export function parseOptionalNonNegInt(raw: string, fieldName: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed < 0) {
    throw new Error(`${fieldName} must be a non-negative integer or blank.`);
  }
  return parsed;
}

/**
 * Parse a required non-negative integer form string (rejects blank input so empty
 * fields never silently coerce to `0`).
 */
export function parseRequiredNonNegInt(raw: string, fieldName: string): number {
  const trimmed = raw.trim();
  if (!trimmed) {
    throw new Error(`${fieldName} is required and must be a non-negative integer.`);
  }
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed < 0) {
    throw new Error(`${fieldName} must be a non-negative integer.`);
  }
  return parsed;
}

/** Parse a JSON text input and require a plain JSON object (rejecting arrays and `null`). */
export function parseJsonObject(text: string, fieldName: string): Record<string, unknown> {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text.trim() || "{}");
  } catch (err) {
    throw new Error(
      `${fieldName}: invalid JSON (${err instanceof Error ? err.message : "parse error"})`,
    );
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(`${fieldName} must be a JSON object.`);
  }
  return parsed as Record<string, unknown>;
}

/** Parse a JSON object input and require every value to be a string (for `extra_headers_json`). */
export function parseStringRecord(text: string, fieldName: string): Record<string, string> {
  const obj = parseJsonObject(text, fieldName);
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(obj)) {
    if (typeof value !== "string") {
      throw new Error(`${fieldName}["${key}"] must be a string.`);
    }
    out[key] = value;
  }
  return out;
}

/** Parse a JSON array input and require every element to be a plain JSON object. */
export function parseJsonObjectArray(
  text: string,
  fieldName: string,
): Record<string, unknown>[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text.trim() || "[]");
  } catch (err) {
    throw new Error(
      `${fieldName}: invalid JSON (${err instanceof Error ? err.message : "parse error"})`,
    );
  }
  if (!Array.isArray(parsed)) {
    throw new Error(`${fieldName} must be a JSON array.`);
  }
  for (let i = 0; i < parsed.length; i += 1) {
    const item = parsed[i];
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new Error(`${fieldName}[${i}] must be a JSON object.`);
    }
  }
  return parsed as Record<string, unknown>[];
}

/**
 * Collect selectable OpenSOL backend names from dynamic discovery (`GET /api/machine-backends`).
 *
 * Returns an empty list when `availableBackends` is empty so forms fall back to
 * a free-text `<input>` instead of locking users into a hardcoded `"local"` list.
 */
export function collectBackendOptions(
  availableBackends: readonly OpenSolBackendDescriptor[] | undefined,
  machineProfiles: readonly Pick<MachineProfileResponse, "backend">[],
  currentValue?: string,
): string[] {
  const discovered = (availableBackends ?? [])
    .map((desc) => desc.backend?.trim() ?? "")
    .filter((name) => name.length > 0);
  if (discovered.length === 0) {
    return [];
  }
  const names = new Set<string>(discovered);
  for (const prof of machineProfiles) {
    if (prof.backend?.trim()) {
      names.add(prof.backend.trim());
    }
  }
  if (currentValue?.trim()) {
    names.add(currentValue.trim());
  }
  return Array.from(names);
}

/** Normalize an agent harness string to a valid `AgentHarness` literal. */
export function normalizeHarness(harness: string | undefined): AgentHarness {
  return harness === "oar" ? "oar" : "pydantic_ai";
}

/** Format a Thread's `harness_config` object for UI display. */
export function formatHarnessLabel(harness: Thread["harness_config"]): string {
  if (!harness) {
    return "pydantic_ai";
  }
  if (typeof harness.type === "string") {
    return harness.type;
  }
  if (typeof harness.kind === "string") {
    return harness.kind;
  }
  return JSON.stringify(harness);
}

export type TrajectoryBadgeTone = "default" | "ok" | "info" | "warn" | "danger" | "accent";

export interface TrajectoryBadge {
  label: string;
  tone: TrajectoryBadgeTone;
}

export interface TrajectoryEventView {
  eventType: ThreadTrajectoryEventType | string;
  title: string;
  summary: string;
  badges: TrajectoryBadge[];
  thinkingPreview: string | null;
  textPreview: string | null;
  toolNames: string[];
  toolOutputText: string | null;
  truncated: boolean;
  artifactId: string | null;
}

function truncatePreview(raw: string, maxLen: number): string {
  const trimmed = raw.trim();
  if (!trimmed) {
    return "";
  }
  return trimmed.length > maxLen ? `${trimmed.slice(0, maxLen)}...` : trimmed;
}

function extractEventPayload(ev: Record<string, unknown>): Record<string, unknown> {
  if (ev.payload && typeof ev.payload === "object" && !Array.isArray(ev.payload)) {
    return ev.payload as Record<string, unknown>;
  }
  return ev;
}

function parseUsageTokens(raw: TokenUsage | unknown): {
  input: number;
  output: number;
  total: number;
} | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return null;
  }
  const obj = raw as TokenUsage;
  const input =
    typeof obj.input_tokens === "number" && Number.isFinite(obj.input_tokens)
      ? obj.input_tokens
      : 0;
  const output =
    typeof obj.output_tokens === "number" && Number.isFinite(obj.output_tokens)
      ? obj.output_tokens
      : 0;
  const totalRaw =
    typeof obj.total_tokens === "number" && Number.isFinite(obj.total_tokens)
      ? obj.total_tokens
      : input + output;
  const total = totalRaw > 0 ? totalRaw : input + output;
  if (input === 0 && output === 0 && total === 0) {
    return null;
  }
  return { input, output, total };
}

function toolStatusBadgeTone(status: ToolResultStatus | string): TrajectoryBadgeTone {
  switch (status) {
    case "completed":
      return "ok";
    case "failed":
    case "interrupted":
      return "danger";
    case "policy_denied":
    case "cancelled":
      return "warn";
    default:
      return "default";
  }
}

function contextInjectedBadgeTone(kind: ContextInjectedKind | string): TrajectoryBadgeTone {
  return kind === "recovery_notice" || kind === "egress_recovery_prompt" ? "warn" : "info";
}

function formatToolOutputValue(output: unknown): string | null {
  if (output === undefined || output === null) {
    return null;
  }
  if (typeof output === "string") {
    return output;
  }
  try {
    return JSON.stringify(output, null, 2);
  } catch {
    return String(output);
  }
}

/** Map a semantic badge tone to its CSS class name in `theme.css`. */
export function trajectoryBadgeClass(tone: TrajectoryBadgeTone): string {
  switch (tone) {
    case "ok":
      return "badge-ok";
    case "info":
      return "badge-info";
    case "warn":
      return "badge-warn";
    case "danger":
      return "badge-danger";
    case "accent":
      return "badge-accent";
    default:
      return "";
  }
}

/**
 * Inspect any durable `ThreadEvent` or streamed `execution_step.event` payload
 * once and derive structured trajectory badges, previews, summary, and tool
 * output views.
 *
 * Accepts both canonical `serialize_thread_event` objects (`ev.payload.*`) and
 * flattened event objects (`ev.*`).
 */
export function describeTrajectoryEvent(
  ev: ThreadEvent | Record<string, unknown>,
): TrajectoryEventView {
  const record = ev as Record<string, unknown>;
  const eventType: ThreadTrajectoryEventType | string =
    (typeof record.event_type === "string" && record.event_type) ||
    (typeof record.type === "string" && record.type) ||
    "event";
  const payload = extractEventPayload(record);
  const badges: TrajectoryBadge[] = [];
  let title = eventType;
  let summary = "";
  let thinkingPreview: string | null = null;
  let textPreview: string | null = null;
  let toolNames: string[] = [];
  let toolOutputText: string | null = null;
  let truncated = false;
  let artifactId: string | null = null;

  if (eventType === "assistant_step") {
    const p = payload as AssistantStepPayload;
    const stepNum = typeof p.step === "number" ? p.step : null;
    title = stepNum !== null ? `assistant_step #${stepNum}` : "assistant_step";
    if (typeof p.harness_type === "string" && p.harness_type) {
      badges.push({ label: p.harness_type, tone: "info" });
    }
    if (typeof p.model === "string" && p.model) {
      badges.push({ label: p.model, tone: "default" });
    }
    const rawToolCalls: readonly AssistantStepToolCall[] = Array.isArray(p.tool_calls)
      ? p.tool_calls
      : [];
    toolNames = rawToolCalls
      .map((tc) => (tc && typeof tc === "object" && typeof tc.tool_name === "string" ? tc.tool_name : ""))
      .filter(Boolean);
    if (rawToolCalls.length > 0) {
      badges.push({
        label: `${rawToolCalls.length} tool${rawToolCalls.length === 1 ? "" : "s"}`,
        tone: "accent",
      });
    }
    const thinking = typeof p.thinking === "string" ? p.thinking.trim() : "";
    if (thinking) {
      badges.push({ label: "thinking", tone: "info" });
      thinkingPreview = truncatePreview(thinking, 180);
    }
    if (typeof p.thought_signature === "string" && p.thought_signature) {
      badges.push({ label: "signed", tone: "default" });
    }
    const text = typeof p.text === "string" ? p.text.trim() : "";
    if (text) {
      textPreview = truncatePreview(text, 220);
    }
    const usage = parseUsageTokens(p.usage);
    if (usage) {
      badges.push({
        label:
          usage.input > 0 || usage.output > 0
            ? `${usage.input}→${usage.output} tok (${usage.total})`
            : `${usage.total} tok`,
        tone: "default",
      });
    }
    summary = [
      stepNum !== null ? `step ${stepNum}` : "",
      rawToolCalls.length > 0 ? `${rawToolCalls.length} tool(s)` : "",
      usage ? `${usage.total} tok` : "",
      text ? truncatePreview(text, 60) : thinking ? `thinking: ${truncatePreview(thinking, 50)}` : "",
    ]
      .filter(Boolean)
      .join(" · ");
  } else if (eventType === "tool_call") {
    const p = payload as ToolCallPayload & { name?: string };
    const toolName =
      (typeof p.tool_name === "string" && p.tool_name) ||
      (typeof p.name === "string" && p.name) ||
      "";
    title = toolName ? `tool_call: ${toolName}` : "tool_call";
    const origin: ToolCallOrigin | string = typeof p.origin === "string" ? p.origin : "";
    if (origin) {
      badges.push({ label: origin, tone: "info" });
    }
    if (typeof p.step === "number") {
      badges.push({ label: `step ${p.step}`, tone: "default" });
    }
    summary = [toolName, origin].filter(Boolean).join(" · ");
  } else if (eventType === "tool_result") {
    const p = payload as ToolResultPayload & { name?: string };
    const toolName =
      (typeof p.tool_name === "string" && p.tool_name) ||
      (typeof p.name === "string" && p.name) ||
      "";
    title = toolName ? `tool_result: ${toolName}` : "tool_result";
    const rawStatus = typeof p.status === "string" ? p.status : "";
    const status: ToolResultStatus | string = rawStatus || "completed";
    badges.push({ label: status, tone: toolStatusBadgeTone(status) });
    if (typeof p.step === "number") {
      badges.push({ label: `step ${p.step}`, tone: "default" });
    }
    truncated = p.truncated === true;
    artifactId = typeof p.artifact_id === "string" && p.artifact_id ? p.artifact_id : null;
    if (truncated) {
      badges.push({ label: "truncated", tone: "warn" });
    }
    if (artifactId) {
      badges.push({ label: "artifact", tone: "info" });
    }
    toolOutputText = formatToolOutputValue(p.output);
    summary = [
      toolName,
      rawStatus,
      truncated ? "truncated" : "",
      toolOutputText ? truncatePreview(toolOutputText, 60) : "",
    ]
      .filter(Boolean)
      .join(" · ");
  } else if (eventType === "context_injected") {
    const p = payload as ContextInjectedPayload;
    const kind = typeof p.kind === "string" ? p.kind : "";
    title = kind ? `context_injected: ${kind}` : "context_injected";
    if (kind) {
      badges.push({ label: kind, tone: contextInjectedBadgeTone(kind) });
    }
    const text = typeof p.text === "string" ? p.text.trim() : "";
    if (text) {
      textPreview = truncatePreview(text, 200);
    }
    summary = [kind, text ? truncatePreview(text, 60) : ""].filter(Boolean).join(" · ");
  } else if (eventType === "egress_held") {
    const p = payload as EgressHeldPayload;
    title = "egress_held";
    const reason = typeof p.reason === "string" ? p.reason : "";
    const draftId = typeof p.draft_id === "string" ? p.draft_id : "";
    if (reason) {
      badges.push({ label: reason, tone: "warn" });
    }
    if (draftId) {
      badges.push({ label: draftId, tone: "default" });
    }
    const heldText = typeof p.held_text === "string" ? p.held_text.trim() : "";
    if (heldText) {
      textPreview = truncatePreview(heldText, 200);
    }
    summary = [reason, draftId, heldText ? truncatePreview(heldText, 60) : ""]
      .filter(Boolean)
      .join(" · ");
  } else if (eventType === "reply_committed") {
    const p = payload as ReplyCommittedPayload;
    title = "reply_committed";
    const sourceId = typeof p.source_id === "string" ? p.source_id : "";
    const method = typeof p.method === "string" ? p.method : "";
    if (method) {
      badges.push({ label: method, tone: "ok" });
    }
    if (sourceId) {
      badges.push({ label: sourceId, tone: "info" });
    }
    const text = typeof p.text === "string" ? p.text.trim() : "";
    if (text) {
      textPreview = truncatePreview(text, 160);
    }
    const snippet = text.length > 60 ? `${text.slice(0, 60)}...` : text;
    summary = [sourceId, method, snippet].filter(Boolean).join(" · ");
  } else if (eventType === "turn_silent_done") {
    const p = payload as TurnSilentDonePayload;
    title = "turn_silent_done";
    badges.push({ label: "DONE", tone: "ok" });
    const stepStr = typeof p.step === "number" ? `step ${p.step}` : "";
    if (stepStr) {
      badges.push({ label: stepStr, tone: "default" });
    }
    summary = ["DONE", stepStr].filter(Boolean).join(" · ");
  } else if (eventType === "input_ingested") {
    title = "input_ingested";
    const sourceId = typeof payload.source_id === "string" ? payload.source_id : "";
    const phase = typeof payload.phase === "string" ? payload.phase : "";
    const items = Array.isArray(payload.items) ? payload.items.length : 0;
    if (phase) {
      badges.push({ label: phase, tone: "info" });
    }
    if (sourceId) {
      badges.push({ label: sourceId, tone: "default" });
    }
    if (items > 0) {
      badges.push({ label: `${items} item(s)`, tone: "default" });
    }
    summary = [sourceId, phase, items > 0 ? `${items} item(s)` : ""].filter(Boolean).join(" · ");
  } else {
    const toolName =
      (typeof payload.tool_name === "string" && payload.tool_name) ||
      (typeof payload.name === "string" && payload.name) ||
      "";
    if (toolName) {
      title = `${eventType}: ${toolName}`;
    }
  }

  return {
    eventType,
    title,
    summary,
    badges,
    thinkingPreview,
    textPreview,
    toolNames,
    toolOutputText,
    truncated,
    artifactId,
  };
}

/** Build a concise one-line summary for Switchboard/trajectory ``ThreadEvent`` entries. */
export function formatThreadEventSummary(ev: ThreadEvent): string {
  return describeTrajectoryEvent(ev).summary;
}

/**
 * Aggregate compact trajectory badges across a turn's `execution_step` list
 * for header strips on `MessageTimeline` and `ExecutionSteps`.
 */
export function summarizeExecutionSteps(steps: readonly ExecutionStepRecord[]): TrajectoryBadge[] {
  let assistantSteps = 0;
  let thinkingCount = 0;
  let toolCalls = 0;
  let failedResults = 0;
  let deniedOrCancelled = 0;
  let heldCount = 0;
  let silentDone = false;
  let totalTokens = 0;

  for (const step of steps) {
    const ev = step.event;
    const kind =
      (typeof ev.event_type === "string" && ev.event_type) ||
      (typeof ev.type === "string" && ev.type) ||
      "";
    const payload = extractEventPayload(ev);
    if (kind === "assistant_step") {
      assistantSteps += 1;
      if (typeof payload.thinking === "string" && payload.thinking.trim()) {
        thinkingCount += 1;
      }
      const usage = parseUsageTokens(payload.usage);
      if (usage) {
        totalTokens += usage.total;
      }
    } else if (kind === "tool_call") {
      toolCalls += 1;
    } else if (kind === "tool_result") {
      const status = typeof payload.status === "string" ? payload.status : "";
      if (status === "failed" || status === "interrupted") {
        failedResults += 1;
      } else if (status === "policy_denied" || status === "cancelled") {
        deniedOrCancelled += 1;
      }
    } else if (kind === "egress_held") {
      heldCount += 1;
    } else if (kind === "turn_silent_done") {
      silentDone = true;
    }
  }

  const out: TrajectoryBadge[] = [];
  if (assistantSteps > 0) {
    out.push({
      label: `${assistantSteps} step${assistantSteps === 1 ? "" : "s"}`,
      tone: "default",
    });
  }
  if (thinkingCount > 0) {
    out.push({ label: "thinking", tone: "info" });
  }
  if (toolCalls > 0) {
    out.push({
      label: `${toolCalls} tool${toolCalls === 1 ? "" : "s"}`,
      tone: "accent",
    });
  }
  if (failedResults > 0) {
    out.push({ label: `${failedResults} failed`, tone: "danger" });
  }
  if (deniedOrCancelled > 0) {
    out.push({ label: `${deniedOrCancelled} blocked`, tone: "warn" });
  }
  if (heldCount > 0) {
    out.push({ label: `held ×${heldCount}`, tone: "warn" });
  }
  if (silentDone) {
    out.push({ label: "DONE", tone: "ok" });
  }
  if (totalTokens > 0) {
    out.push({ label: `${totalTokens} tok`, tone: "default" });
  }
  return out;
}

/**
 * Resolve all Kaly `Thread` objects currently attached to a `Channel`.
 *
 * Filters `channel.members` strictly by `member.actor_kind === "thread"` and
 * hydrates each unique thread via `Promise.allSettled` so a single missing or
 * archived thread lookup does not blank the rest of the channel.
 */
export async function hydrateChannelThreads(
  channel: Channel,
  api: Pick<KapyHttpClient, "getThread"> = kapyApi,
): Promise<Thread[]> {
  const threadIds = new Set<string>();
  for (const member of channel.members ?? []) {
    if (member.actor_kind === "thread" && member.actor_id) {
      threadIds.add(member.actor_id);
    }
  }

  if (threadIds.size === 0) {
    return [];
  }

  const results = await Promise.allSettled(
    Array.from(threadIds).map((id) => api.getThread(id)),
  );
  const loaded: Thread[] = [];
  for (const res of results) {
    if (res.status === "fulfilled" && res.value) {
      loaded.push(res.value);
    }
  }
  return loaded;
}

/**
 * Partition stream `execution_step` records into committed-message attachments
 * (`byMessageKey`, keyed by `${msg.seq}:${msg.message_id}`) and `inFlight` steps.
 *
 * Matching contract (shared by `MessageTimeline.vue` and `ChannelsView.vue`):
 * - When `step.turn_id` is non-empty, match strictly by reverse-scanning `messages`
 *   for `msg.stream_id === step.turn_id`. If no reply for that stream is committed yet,
 *   classify the step as `inFlight` — never falling back to `causation_message_id`
 *   (which identifies the already-committed triggering prompt).
 * - Only when `step.turn_id` is absent/empty and `step.causation_message_id` is
 *   present, reverse-scan `messages` for a reply with `msg.reply_to === step.causation_message_id`
 *   (never attaching steps onto the triggering prompt's `msg.message_id`).
 */
export function assignExecutionSteps(
  messages: readonly MessageEnvelope[],
  steps: readonly ExecutionStepRecord[],
): {
  byMessageKey: Map<string, ExecutionStepRecord[]>;
  inFlight: ExecutionStepRecord[];
} {
  const byMessageKey = new Map<string, ExecutionStepRecord[]>();
  const inFlight: ExecutionStepRecord[] = [];

  for (const step of steps) {
    let targetMsg: MessageEnvelope | undefined;
    const turnId = step.turn_id?.trim() ?? "";

    if (turnId) {
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        if (messages[i].stream_id === turnId) {
          targetMsg = messages[i];
          break;
        }
      }
    } else if (step.causation_message_id?.trim()) {
      const causeId = step.causation_message_id.trim();
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        if (messages[i].reply_to === causeId) {
          targetMsg = messages[i];
          break;
        }
      }
    }

    if (targetMsg) {
      const msgKey = `${targetMsg.seq}:${targetMsg.message_id}`;
      const existing = byMessageKey.get(msgKey);
      if (existing) {
        existing.push(step);
      } else {
        byMessageKey.set(msgKey, [step]);
      }
    } else {
      inFlight.push(step);
    }
  }

  return { byMessageKey, inFlight };
}
