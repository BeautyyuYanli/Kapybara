<script setup lang="ts">
/**
 * Non-blocking PendingAction approval card (LD-2).
 *
 * Displays frozen `validated_args` with live JSON syntax validation so operators
 * can approve as-is, approve with `override_args`, deny, or cancel via
 * `POST /api/threads/{thread_id}/actions/{action_id}/{approve,deny,cancel}`.
 */
import { computed, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { ActionDecision, PendingAction, PendingActionStatus } from "../api/types";

const props = withDefaults(
  defineProps<{
    action: PendingAction;
    disabled?: boolean;
  }>(),
  {
    disabled: false,
  },
);

const emit = defineEmits<{
  resolved: [
    payload: {
      actionId: string;
      decision: ActionDecision;
      status: PendingActionStatus;
    },
  ];
}>();

function formatJson(value: Record<string, unknown>): string {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

// Canonical key-sorted serialization so whitespace or key-order reformatting
// alone does not falsely mark `validated_args` as overridden.
function stableStringify(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableStringify(item)).join(",")}]`;
  }
  const record = value as Record<string, unknown>;
  const keys = Object.keys(record).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${stableStringify(record[k])}`).join(",")}}`;
}

const initialPropArgs = computed(() => props.action.override_args ?? props.action.validated_args);
const incomingArgsSignature = computed(() => stableStringify(initialPropArgs.value ?? {}));

const argsText = ref(formatJson(initialPropArgs.value));
const reason = ref("");
const localStatus = ref<PendingActionStatus>(props.action.status);
const submitting = ref(false);
const submitError = ref<string | null>(null);

// Watch stable scalar/serialized signatures rather than deep object identity so
// parent re-renders from live stream frames never wipe in-progress JSON edits or
// revert an optimistically resolved card back to `"pending"`.
watch(
  [() => props.action.action_id, () => props.action.status, incomingArgsSignature],
  ([nextId, nextStatus, nextSig], [prevId, prevStatus, prevSig]) => {
    if (nextId !== prevId) {
      localStatus.value = nextStatus;
      argsText.value = formatJson(initialPropArgs.value);
      reason.value = "";
      submitError.value = null;
      return;
    }
    if (nextStatus !== prevStatus) {
      localStatus.value = nextStatus;
    }
    if (nextSig !== prevSig) {
      argsText.value = formatJson(initialPropArgs.value);
    }
  },
);

const parsedArgsResult = computed<{
  valid: boolean;
  value: Record<string, unknown> | null;
  error: string | null;
}>(() => {
  try {
    const parsed: unknown = JSON.parse(argsText.value);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { valid: false, value: null, error: "Arguments must be a JSON object." };
    }
    return { valid: true, value: parsed as Record<string, unknown>, error: null };
  } catch (err) {
    return {
      valid: false,
      value: null,
      error: err instanceof Error ? err.message : "Invalid JSON syntax.",
    };
  }
});

const hasOverrideArgs = computed(() => {
  if (!parsedArgsResult.value.valid || !parsedArgsResult.value.value) {
    return false;
  }
  return (
    stableStringify(parsedArgsResult.value.value) !==
    stableStringify(props.action.validated_args ?? {})
  );
});

const isPending = computed(() => localStatus.value === "pending");
const controlsDisabled = computed(() => props.disabled || submitting.value || !isPending.value);

const statusBadgeClass = computed(() => {
  switch (localStatus.value) {
    case "pending":
      return "badge-warn";
    case "approved":
    case "executed":
      return "badge-ok";
    case "denied":
    case "rejected_by_config_change":
      return "badge-danger";
    default:
      return "";
  }
});

async function submitDecision(decision: ActionDecision): Promise<void> {
  submitError.value = null;
  if (decision === "approve" && !parsedArgsResult.value.valid) {
    submitError.value = parsedArgsResult.value.error ?? "Invalid JSON arguments.";
    return;
  }

  submitting.value = true;
  try {
    // Kapy is single-tenant without multi-user accounts, so human approvals use
    // the fixed `"chat_user"` actor identity matching the channel `chat_user` role.
    const payload: {
      answered_by: string;
      override_args?: Record<string, unknown>;
      reason?: string;
    } = {
      answered_by: "chat_user",
    };

    if (decision === "approve" && hasOverrideArgs.value && parsedArgsResult.value.value) {
      payload.override_args = parsedArgsResult.value.value;
    }
    if (decision !== "approve" && reason.value.trim()) {
      payload.reason = reason.value.trim();
    }

    await kapyApi.resolveThreadAction(
      props.action.thread_id,
      props.action.action_id,
      decision,
      payload,
    );

    const nextStatus: PendingActionStatus =
      decision === "approve" ? "approved" : decision === "deny" ? "denied" : "cancelled";
    localStatus.value = nextStatus;
    emit("resolved", {
      actionId: props.action.action_id,
      decision,
      status: nextStatus,
    });
  } catch (err) {
    submitError.value = formatApiError(err, "Failed to resolve pending action.");
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="action-card" data-testid="action-card">
    <div class="action-card-header">
      <div class="row-wrap">
        <strong class="mono">{{ action.tool_name }}</strong>
        <span class="badge" :class="statusBadgeClass" data-testid="action-status">
          {{ localStatus }}
        </span>
        <span v-if="hasOverrideArgs && isPending" class="badge badge-info">
          override_args edited
        </span>
      </div>
      <span class="muted mono">
        action={{ action.action_id }} · thread={{ action.thread_id }}
      </span>
    </div>

    <div class="field">
      <label :for="`action-args-${action.action_id}`">
        Validated Arguments (JSON — edit to send <code>override_args</code>)
      </label>
      <textarea
        :id="`action-args-${action.action_id}`"
        v-model="argsText"
        class="textarea code-editor"
        rows="4"
        :disabled="controlsDisabled"
        data-testid="action-args-textarea"
      />
      <span
        v-if="!parsedArgsResult.valid"
        class="error-text"
        data-testid="action-json-error"
      >
        JSON error: {{ parsedArgsResult.error }}
      </span>
    </div>

    <div v-if="isPending" class="row-wrap" style="justify-content: space-between">
      <input
        v-model="reason"
        type="text"
        class="input"
        style="max-width: 260px"
        placeholder="Optional reason (for Deny / Cancel)"
        :disabled="controlsDisabled"
        data-testid="action-reason-input"
      />
      <div class="row">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="controlsDisabled || !parsedArgsResult.valid"
          data-testid="action-approve-btn"
          @click="submitDecision('approve')"
        >
          {{ hasOverrideArgs ? "Approve with Overrides" : "Approve" }}
        </button>
        <button
          type="button"
          class="btn btn-danger-outline btn-sm"
          :disabled="controlsDisabled"
          data-testid="action-deny-btn"
          @click="submitDecision('deny')"
        >
          Deny
        </button>
        <button
          type="button"
          class="btn btn-sm"
          :disabled="controlsDisabled"
          data-testid="action-cancel-btn"
          @click="submitDecision('cancel')"
        >
          Cancel
        </button>
      </div>
    </div>

    <div v-else class="muted mono">
      Resolved ({{ localStatus }})<template v-if="action.answered_by">
        by {{ action.answered_by }}
      </template>
      <template v-if="action.reason"> — {{ action.reason }}</template>
    </div>

    <div v-if="submitError" class="error-text" data-testid="action-submit-error">
      {{ submitError }}
    </div>
  </div>
</template>
