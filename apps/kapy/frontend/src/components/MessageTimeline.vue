<script setup lang="ts">
/**
 * Merged channel message timeline for `chat`, `system`, `actor_signal`, and
 * `action_card` records plus inline collapsible `execution_step` traces and
 * live `ephemeral_delta` draft bubbles.
 *
 * Also renders structured lifecycle/error banners for `retired`, `revoked`,
 * and `cursor_expired` (with one-click history reload).
 */
import { computed } from "vue";
import type {
  EphemeralDraft,
  ExecutionStepRecord,
  SubscriptionError,
} from "../api/stream";
import type {
  ActionDecision,
  ChannelStatus,
  MessageEnvelope,
  PendingAction,
  PendingActionStatus,
} from "../api/types";
import { assignExecutionSteps } from "../utils/helpers";
import ActionCard from "./ActionCard.vue";
import ExecutionSteps from "./ExecutionSteps.vue";

const props = withDefaults(
  defineProps<{
    messages: MessageEnvelope[];
    ephemeralDrafts?: EphemeralDraft[];
    executionSteps?: ExecutionStepRecord[];
    streamError?: SubscriptionError | null;
    synced?: boolean;
    channelStatus?: ChannelStatus;
    readOnly?: boolean;
    agentNamesByThreadId?: Record<string, string>;
  }>(),
  {
    ephemeralDrafts: () => [],
    executionSteps: () => [],
    streamError: null,
    synced: false,
    channelStatus: "active",
    readOnly: false,
    agentNamesByThreadId: () => ({}),
  },
);

const emit = defineEmits<{
  "reload-history": [];
  "action-resolved": [
    payload: {
      actionId: string;
      decision: ActionDecision;
      status: PendingActionStatus;
    },
  ];
}>();

interface TimelineRow {
  key: string;
  msg: MessageEnvelope;
  bodyText: string;
  pendingAction: PendingAction | null;
  steps: ExecutionStepRecord[];
}

/**
 * Extract a `PendingAction` from either nested `content.action` envelopes or
 * flat `action_card` payloads where action fields sit directly on `content`.
 */
function extractPendingAction(message: MessageEnvelope): PendingAction | null {
  const content = message.content;
  if (!content || typeof content !== "object") {
    return null;
  }
  if (content.action && typeof content.action === "object" && "action_id" in content.action) {
    return content.action;
  }
  if (
    message.message_kind === "action_card" &&
    typeof content.action_id === "string" &&
    typeof content.tool_name === "string"
  ) {
    return {
      action_id: content.action_id,
      thread_id:
        typeof content.thread_id === "string"
          ? content.thread_id
          : message.from?.id ?? "",
      tool_name: content.tool_name,
      validated_args:
        content.validated_args && typeof content.validated_args === "object"
          ? (content.validated_args as Record<string, unknown>)
          : {},
      override_args:
        content.override_args && typeof content.override_args === "object"
          ? (content.override_args as Record<string, unknown>)
          : null,
      answered_by: typeof content.answered_by === "string" ? content.answered_by : null,
      status: (typeof content.status === "string"
        ? content.status
        : "pending") as PendingActionStatus,
    };
  }
  return null;
}

function messageBodyText(message: MessageEnvelope): string {
  if (typeof message.content?.text === "string") {
    return message.content.text;
  }
  if (message.message_kind === "action_card") {
    return "";
  }
  return JSON.stringify(message.content ?? {}, null, 2);
}

const stepAssignment = computed(() =>
  assignExecutionSteps(props.messages, props.executionSteps),
);

// Memoize per-message view models so unrelated ephemeral_delta updates do not
// recompute body text, step slices, or flat PendingAction projections.
const timelineRows = computed<TimelineRow[]>(() =>
  props.messages.map((msg) => {
    const key = `${msg.seq}:${msg.message_id}`;
    return {
      key,
      msg,
      bodyText: messageBodyText(msg),
      pendingAction: extractPendingAction(msg),
      steps: stepAssignment.value.byMessageKey.get(key) ?? [],
    };
  }),
);

function formatActor(
  refObj: { kind: string; id: string; display_name?: string } | undefined,
): string {
  if (!refObj) {
    return "unknown";
  }
  if (refObj.display_name) {
    return `${refObj.display_name} (${refObj.kind}:${refObj.id})`;
  }
  if (refObj.kind === "thread") {
    const agentName = props.agentNamesByThreadId[refObj.id];
    if (agentName) {
      return `${agentName} (thread:${refObj.id})`;
    }
  }
  return `${refObj.kind}:${refObj.id}`;
}

function formatTimestamp(iso?: string): string {
  if (!iso) {
    return "";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

const isRetiredBanner = computed(
  () => props.streamError?.code === "retired" || props.channelStatus === "archived",
);
const isRevokedBanner = computed(() => props.streamError?.code === "revoked");
const isCursorExpiredBanner = computed(() => props.streamError?.code === "cursor_expired");
const otherStreamError = computed(() => {
  if (!props.streamError) {
    return null;
  }
  if (
    props.streamError.code === "retired" ||
    props.streamError.code === "revoked" ||
    props.streamError.code === "cursor_expired"
  ) {
    return null;
  }
  return props.streamError;
});
</script>

<template>
  <div class="timeline-scroll" data-testid="message-timeline">
    <div v-if="isRetiredBanner" class="banner banner-warn" data-testid="timeline-retired-banner">
      <span>
        <strong>Read-only (Retired / Archived):</strong>
        {{
          streamError?.message ||
          "This channel is archived or its ResourceGroup is retired. History remains readable, but new deliveries are disabled."
        }}
      </span>
    </div>

    <div v-if="isRevokedBanner" class="banner banner-danger" data-testid="timeline-revoked-banner">
      <span>
        <strong>Stream Revoked:</strong>
        {{ streamError?.message || "Access to this stream was revoked." }}
      </span>
    </div>

    <div
      v-if="isCursorExpiredBanner"
      class="banner banner-danger"
      data-testid="timeline-cursor-expired-banner"
    >
      <span>
        <strong>Cursor Expired:</strong>
        {{
          streamError?.message ||
          "Your stream cursor fell behind retention. Reload history to resynchronize."
        }}
      </span>
      <button
        type="button"
        class="btn btn-sm btn-primary"
        data-testid="reload-history-btn"
        @click="emit('reload-history')"
      >
        Reload History
      </button>
    </div>

    <div v-if="otherStreamError" class="banner banner-danger" data-testid="timeline-error-banner">
      <span>
        <strong>Stream Error ({{ otherStreamError.code }}):</strong>
        {{ otherStreamError.message }}
      </span>
    </div>

    <div
      v-if="timelineRows.length === 0 && ephemeralDrafts.length === 0 && stepAssignment.inFlight.length === 0"
      class="empty-state"
      data-testid="timeline-empty"
    >
      <p style="margin: 0 0 4px">No messages in this channel yet.</p>
      <span class="muted">
        {{ synced ? "Stream synced — send a message below to start a turn." : "Syncing stream..." }}
      </span>
    </div>

    <article
      v-for="row in timelineRows"
      :key="row.key"
      class="message-card"
      :class="`kind-${row.msg.message_kind}`"
      data-testid="timeline-message"
    >
      <div class="message-meta">
        <div class="row-wrap">
          <span class="badge">{{ row.msg.message_kind }}</span>
          <strong>{{ formatActor(row.msg.from) }}</strong>
          <span class="muted">-> {{ formatActor(row.msg.to) }}</span>
          <span v-if="row.msg.origin" class="badge">{{ row.msg.origin }}</span>
        </div>
        <div class="row mono">
          <span>seq={{ row.msg.seq }}</span>
          <span v-if="row.msg.turn_id">turn={{ row.msg.turn_id }}</span>
          <span v-if="row.msg.created_at">{{ formatTimestamp(row.msg.created_at) }}</span>
        </div>
      </div>

      <div v-if="row.bodyText" class="message-body">
        {{ row.bodyText }}
      </div>

      <div
        v-if="row.msg.content?.attachments && row.msg.content.attachments.length > 0"
        class="row-wrap"
      >
        <span
          v-for="(att, idx) in row.msg.content.attachments"
          :key="idx"
          class="badge badge-info"
        >
          {{ att.name || att.artifact_uri || att.uri || `attachment-${idx + 1}` }}
        </span>
      </div>

      <ActionCard
        v-if="row.pendingAction"
        :action="row.pendingAction"
        :disabled="readOnly"
        @resolved="(payload) => emit('action-resolved', payload)"
      />

      <ExecutionSteps
        v-if="row.steps.length > 0"
        :steps="row.steps"
        label="Turn execution steps"
      />
    </article>

    <ExecutionSteps
      v-if="stepAssignment.inFlight.length > 0"
      :steps="stepAssignment.inFlight"
      label="In-flight execution steps"
      :default-expanded="true"
    />

    <article
      v-for="draft in ephemeralDrafts"
      :key="draft.key"
      class="message-card kind-draft"
      data-testid="ephemeral-draft"
    >
      <div class="message-meta">
        <div class="row-wrap">
          <span class="badge badge-accent">streaming draft</span>
          <strong>
            {{ agentNamesByThreadId[draft.thread_id] || `thread:${draft.thread_id}` }}
          </strong>
        </div>
        <span class="mono">turn={{ draft.turn_id }} · part={{ draft.part_index }}</span>
      </div>
      <div class="message-body">{{ draft.text || "..." }}</div>
    </article>
  </div>
</template>
