<script setup lang="ts">
/**
 * Homogeneous channel message timeline displaying committed messages with
 * structured `to` recipient chips, `reply_to` quote references, `woken_members`
 * badges, inline collapsible `execution_step` traces, and live `ephemeral_delta`
 * draft bubbles from any member actor.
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
import {
  assignExecutionSteps,
  summarizeExecutionSteps,
  trajectoryBadgeClass,
  type TrajectoryBadge,
} from "../utils/helpers";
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
  reply: [message: MessageEnvelope];
}>();

interface TimelineRow {
  key: string;
  msg: MessageEnvelope;
  bodyText: string;
  replyTarget: MessageEnvelope | null;
  steps: ExecutionStepRecord[];
  trajectoryBadges: TrajectoryBadge[];
}

function messageBodyText(message: MessageEnvelope): string {
  if (typeof message.content?.text === "string") {
    return message.content.text;
  }
  return JSON.stringify(message.content ?? {}, null, 2);
}

const messagesById = computed(() => {
  const map = new Map<string, MessageEnvelope>();
  for (const msg of props.messages) {
    map.set(msg.message_id, msg);
  }
  return map;
});

const stepAssignment = computed(() =>
  assignExecutionSteps(props.messages, props.executionSteps),
);

// Memoize per-message view models so unrelated ephemeral_delta updates do not
// recompute body text or step slices.
const timelineRows = computed<TimelineRow[]>(() =>
  props.messages.map((msg) => {
    const key = `${msg.seq}:${msg.message_id}`;
    const steps = stepAssignment.value.byMessageKey.get(key) ?? [];
    return {
      key,
      msg,
      bodyText: messageBodyText(msg),
      replyTarget: msg.reply_to ? (messagesById.value.get(msg.reply_to) ?? null) : null,
      steps,
      trajectoryBadges: steps.length > 0 ? summarizeExecutionSteps(steps) : [],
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

function formatMemberAddress(address: string): string {
  if (address.startsWith("thread:")) {
    const threadId = address.slice("thread:".length);
    const agentName = props.agentNamesByThreadId[threadId];
    if (agentName) {
      return `${agentName} (${address})`;
    }
  }
  return address;
}

function formatReplySnippet(target: MessageEnvelope | null, replyToId: string): string {
  if (!target) {
    return `reply_to=${replyToId}`;
  }
  const preview = messageBodyText(target).trim();
  const truncated = preview.length > 72 ? `${preview.slice(0, 72)}...` : preview;
  return `↳ #${target.seq} ${formatActor(target.from)}${truncated ? `: ${truncated}` : ""}`;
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
          <span
            v-for="recipient in row.msg.to"
            :key="`to:${recipient}`"
            class="badge badge-info"
            data-testid="message-to-chip"
          >
            to {{ formatMemberAddress(recipient) }}
          </span>
          <span
            v-for="woken in row.msg.woken_members"
            :key="`woken:${woken}`"
            class="badge"
            data-testid="message-woken-chip"
          >
            woken {{ formatMemberAddress(woken) }}
          </span>
          <span
            v-for="(badge, bIdx) in row.trajectoryBadges"
            :key="`traj:${bIdx}:${badge.label}`"
            class="badge"
            :class="trajectoryBadgeClass(badge.tone)"
            data-testid="timeline-trajectory-badge"
          >
            {{ badge.label }}
          </span>
        </div>
        <div class="row mono">
          <span>seq={{ row.msg.seq }}</span>
          <span v-if="row.msg.stream_id">stream={{ row.msg.stream_id }}</span>
          <span v-if="row.msg.created_at">{{ formatTimestamp(row.msg.created_at) }}</span>
          <button
            v-if="!readOnly"
            type="button"
            class="btn btn-ghost btn-sm"
            data-testid="message-reply-btn"
            @click="emit('reply', row.msg)"
          >
            Reply
          </button>
        </div>
      </div>

      <div
        v-if="row.msg.reply_to"
        class="muted mono"
        style="font-size: 11.5px; margin-bottom: 4px"
        data-testid="message-reply-ref"
      >
        {{ formatReplySnippet(row.replyTarget, row.msg.reply_to) }}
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
            {{ formatActor(draft.from) }}
          </strong>
        </div>
        <span class="mono">stream={{ draft.stream_id }} · part={{ draft.part_index }}</span>
      </div>
      <div class="message-body">{{ draft.text || "..." }}</div>
    </article>
  </div>
</template>
