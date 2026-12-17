/**
 * Shared pure parsing, formatting, and hydration helpers used across Kapy views
 * and components to avoid duplicated validation logic.
 */

import { kapyApi, type KapyHttpClient } from "../api/http";
import type { ExecutionStepRecord } from "../api/stream";
import type {
  AgentHarness,
  Channel,
  MachineProfileResponse,
  MessageEnvelope,
  OpenSolBackendDescriptor,
  Thread,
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

/** Format a Thread's `harness` (string or structured harness object) for UI display. */
export function formatHarnessLabel(harness: Thread["harness"]): string {
  if (!harness) {
    return "pydantic_ai";
  }
  if (typeof harness === "string") {
    return harness;
  }
  if (typeof harness.type === "string") {
    return harness.type;
  }
  if (typeof harness.kind === "string") {
    return harness.kind;
  }
  return JSON.stringify(harness);
}

/**
 * Resolve all Kaly `Thread` objects belonging to a `Channel`.
 *
 * Kaly returns channel membership edges (`channel.members`) and
 * `default_responder` as IDs rather than embedding full `Thread` records, so we
 * collect unique thread IDs and hydrate them via `Promise.allSettled` so a single
 * missing/archived thread lookup does not blank the rest of the channel.
 */
export async function hydrateChannelThreads(
  channel: Channel,
  api: Pick<KapyHttpClient, "getThread"> = kapyApi,
): Promise<Thread[]> {
  const threadIds = new Set<string>();
  for (const member of channel.members ?? []) {
    if (
      member.actor_kind === "thread" ||
      member.role === "member" ||
      member.role === "moderator" ||
      member.role === "direct"
    ) {
      if (member.actor_id) {
        threadIds.add(member.actor_id);
      }
    }
  }
  if (channel.default_responder) {
    threadIds.add(channel.default_responder);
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
 *   for `msg.turn_id === step.turn_id`. If no reply for that turn is committed yet,
 *   classify the step as `inFlight` — never falling back to `causation_message_id`
 *   (which identifies the already-committed triggering user prompt).
 * - Only when `step.turn_id` is absent/empty and `step.causation_message_id` is
 *   present, reverse-scan `messages` for a reply with `msg.causation_id === step.causation_message_id`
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
        if (messages[i].turn_id === turnId) {
          targetMsg = messages[i];
          break;
        }
      }
    } else if (step.causation_message_id?.trim()) {
      const causeId = step.causation_message_id.trim();
      for (let i = messages.length - 1; i >= 0; i -= 1) {
        if (messages[i].causation_id === causeId) {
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
