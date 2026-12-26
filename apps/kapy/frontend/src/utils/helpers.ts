/**
 * Pure parsing, formatting, and trajectory description helpers for Kapy v3.
 */

import type {
  MachineProfileResponse,
  OpenSolBackendDescriptor,
  ThreadEvent,
  TokenUsage,
} from "../api/types";

export function parseOptionalNonNegInt(raw: string, fieldName: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed < 0) {
    throw new Error(`${fieldName} must be a non-negative integer or blank.`);
  }
  return parsed;
}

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

export function parseJsonObjectArray(text: string, fieldName: string): Record<string, unknown>[] {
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

export function collectBackendOptions(
  availableBackends: readonly OpenSolBackendDescriptor[] | undefined,
  machineProfiles: readonly Pick<MachineProfileResponse, "backend">[],
  currentValue?: string,
): string[] {
  const discovered = (availableBackends ?? [])
    .map((desc) => (desc.backend ?? desc.name ?? "").trim())
    .filter((name) => name.length > 0);
  if (discovered.length === 0) return [];
  const names = new Set<string>(discovered);
  for (const prof of machineProfiles) {
    if (prof.backend?.trim()) names.add(prof.backend.trim());
  }
  if (currentValue?.trim()) names.add(currentValue.trim());
  return Array.from(names);
}

export type TrajectoryBadgeTone = "default" | "ok" | "info" | "warn" | "danger" | "accent";

export interface TrajectoryBadge {
  label: string;
  tone: TrajectoryBadgeTone;
}

export interface TrajectoryEventView {
  eventType: string;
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
  if (!trimmed) return "";
  return trimmed.length > maxLen ? `${trimmed.slice(0, maxLen)}...` : trimmed;
}

function parseUsageTokens(raw: unknown): { input: number; output: number; total: number } | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const u = raw as TokenUsage;
  const input = typeof u.input_tokens === "number" ? u.input_tokens : 0;
  const output = typeof u.output_tokens === "number" ? u.output_tokens : 0;
  const total = typeof u.total_tokens === "number" && u.total_tokens > 0 ? u.total_tokens : input + output;
  if (input === 0 && output === 0 && total === 0) return null;
  return { input, output, total };
}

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

export function describeTrajectoryEvent(
  ev: ThreadEvent | Record<string, unknown>,
): TrajectoryEventView {
  const record = ev as Record<string, unknown>;
  const eventType =
    (typeof record.event_type === "string" && record.event_type) ||
    (typeof record.type === "string" && record.type) ||
    "event";
  const payload =
    record.payload && typeof record.payload === "object" && !Array.isArray(record.payload)
      ? (record.payload as Record<string, unknown>)
      : record;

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
    const stepNum = typeof payload.step === "number" ? payload.step : null;
    title = stepNum !== null ? `assistant_step #${stepNum}` : "assistant_step";
    if (typeof payload.model === "string" && payload.model) {
      badges.push({ label: payload.model, tone: "default" });
    }
    const calls = Array.isArray(payload.tool_calls) ? payload.tool_calls : [];
    toolNames = calls
      .map((tc) =>
        tc && typeof tc === "object" && typeof (tc as Record<string, unknown>).tool_name === "string"
          ? String((tc as Record<string, unknown>).tool_name)
          : "",
      )
      .filter(Boolean);
    if (toolNames.length > 0) {
      badges.push({ label: `${toolNames.length} tool(s)`, tone: "accent" });
    }
    if (typeof payload.thinking === "string" && payload.thinking.trim()) {
      badges.push({ label: "thinking", tone: "info" });
      thinkingPreview = truncatePreview(payload.thinking, 180);
    }
    if (typeof payload.text === "string" && payload.text.trim()) {
      textPreview = truncatePreview(payload.text, 220);
    }
    const usage = parseUsageTokens(payload.usage);
    if (usage) {
      badges.push({ label: `${usage.total} tok`, tone: "default" });
    }
    summary = [stepNum !== null ? `step ${stepNum}` : "", usage ? `${usage.total} tok` : ""]
      .filter(Boolean)
      .join(" · ");
  } else if (eventType === "tool_call") {
    const toolName = String(payload.tool_name ?? "");
    title = toolName ? `tool_call: ${toolName}` : "tool_call";
    if (typeof payload.origin === "string" && payload.origin) {
      badges.push({ label: payload.origin, tone: "info" });
    }
    summary = toolName;
  } else if (eventType === "tool_result") {
    const toolName = String(payload.tool_name ?? "");
    const status = String(payload.status ?? "completed");
    title = toolName ? `tool_result: ${toolName}` : "tool_result";
    badges.push({
      label: status,
      tone:
        status === "completed"
          ? "ok"
          : status === "failed" || status === "interrupted"
            ? "danger"
            : "warn",
    });
    truncated = payload.truncated === true;
    artifactId = typeof payload.artifact_id === "string" ? payload.artifact_id : null;
    if (payload.output !== undefined && payload.output !== null) {
      toolOutputText =
        typeof payload.output === "string"
          ? payload.output
          : JSON.stringify(payload.output, null, 2);
    }
    summary = [toolName, status].filter(Boolean).join(" · ");
  } else if (eventType === "reply_committed") {
    const sourceId = String(payload.source_id ?? "");
    const method = String(payload.method ?? "");
    if (method) badges.push({ label: method, tone: "ok" });
    if (sourceId) badges.push({ label: sourceId, tone: "info" });
    if (typeof payload.text === "string" && payload.text.trim()) {
      textPreview = truncatePreview(payload.text, 180);
    }
    summary = [sourceId, method].filter(Boolean).join(" · ");
  } else if (eventType === "context_injected") {
    const kind = String(payload.kind ?? "");
    title = kind ? `context_injected: ${kind}` : "context_injected";
    if (kind) badges.push({ label: kind, tone: kind === "recovery_notice" ? "warn" : "info" });
    if (typeof payload.text === "string" && payload.text.trim()) {
      textPreview = truncatePreview(payload.text, 200);
    }
    summary = kind;
  } else if (eventType === "input_ingested") {
    const sourceId = String(payload.source_id ?? "");
    const phase = String(payload.phase ?? "");
    if (phase) badges.push({ label: phase, tone: "info" });
    if (sourceId) badges.push({ label: sourceId, tone: "default" });
    summary = [sourceId, phase].filter(Boolean).join(" · ");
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
