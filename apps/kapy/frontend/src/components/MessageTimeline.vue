<script setup lang="ts">
/**
 * Homogeneous channel message timeline displaying committed messages with
 * persisted `mentions` chips, inline collapsible `execution_step` traces, and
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
import type { ChannelStatus, MessageEnvelope } from "../api/types";
import { assignExecutionSteps } from "../utils/helpers";
import ExecutionSteps from "./ExecutionSteps.vue";

const props = withDefaults(
  defineProps<{
    messages: MessageEnvelope[];
    ephemeralDrafts?: EphemeralDraft[];
    executionSteps?: ExecutionStepRecord[];
    streamError?: SubscriptionError | null;
    synced?: boolean;
    channelStatus?: ChannelStatus;
    agentNamesByThreadId?: Record<string, string>;
  }>(),
  {
    ephemeralDrafts: () => [],
    executionSteps: () => [],
    streamError: null,
    synced: false,
    channelStatus: "active",
    agentNamesByThreadId: () => ({}),
  },
);

const emit = defineEmits<{
  "reload-history": [];
}>();

interface TimelineRow {
  key: string;
  msg: MessageEnvelope;
  bodyText: string;
  steps: ExecutionStepRecord[];
}

function messageBodyText(message: MessageEnvelope): string {
  if (typeof message.content?.text === "string") {
    return message.content.text;
  }
  return JSON.stringify(message.content ?? {}, null, 2);
}

const stepAssignment = computed(() =>
  assignExecutionSteps(props.messages, props.executionSteps),
);

// Memoize per-message view models so unrelated ephemeral_delta updates do not
// recompute body text or step slices.
const timelineRows = computed<TimelineRow[]>(() =>
  props.messages.map((msg) => {
    const key = `${msg.seq}:${msg.message_id}`;
    return {
      key,
      msg,
      bodyText: messageBodyText(msg),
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

function formatMention(mention: string): string {
  if (mention.startsWith("thread:")) {
    const threadId = mention.slice("thread:".length);
    const agentName = props.agentNamesByThreadId[threadId];
    if (agentName) {
      return `@${agentName} (${mention})`;
    }
  }
  return `@${mention}`;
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
      data-testid="timeline-message"
    >
      <div class="message-meta">
        <div class="row-wrap">
          <strong>{{ formatActor(row.msg.from) }}</strong>
          <span v-if="row.msg.origin" class="badge">{{ row.msg.origin }}</span>
          <span
            v-for="mention in row.msg.mentions"
            :key="mention"
            class="badge badge-info"
            data-testid="message-mention-chip"
          >
            {{ formatMention(mention) }}
          </span>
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
