<script setup lang="ts">
/**
 * Renders persisted `kapy_room_messages` plus live Scheme-2 step buffers
 * (`thinking` / `text` deltas per `(thread_id, turn_id, step)` without retraction).
 */
import type { LiveStepBuffer, RoomMember, RoomMessage } from "../api/types";

const props = defineProps<{
  messages: RoomMessage[];
  members: RoomMember[];
  liveSteps: LiveStepBuffer[];
  roomArchived: boolean;
}>();

const emit = defineEmits<{
  reply: [message: RoomMessage];
  withdraw: [message: RoomMessage];
  inspectThread: [threadId: string];
}>();

function memberLabelForThread(threadId: string): string {
  const m = props.members.find((item) => item.thread_id === threadId);
  return m ? m.display_name : threadId;
}

function formatTime(iso: string): string {
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return iso;
  }
}
</script>

<template>
  <div class="timeline" data-testid="message-timeline">
    <div v-if="messages.length === 0 && liveSteps.length === 0" class="empty-state">
      No messages yet. Send a message below to wake an agent in this room.
    </div>

    <article
      v-for="msg in messages"
      :key="msg.message_id"
      class="message-card"
      :class="msg.sender_kind === 'user' ? 'message-user' : 'message-agent'"
      data-testid="room-message-item"
    >
      <header class="message-header">
        <div class="row-wrap" style="gap: 6px; align-items: center">
          <strong>{{ msg.sender_name }}</strong>
          <span class="badge">{{ msg.sender_kind }}</span>
          <span class="muted mono" style="font-size: 11px">#{{ msg.seq }}</span>
          <span v-if="msg.hop_count > 0" class="badge badge-info">hop {{ msg.hop_count }}</span>
          <span
            v-for="targetId in msg.target_member_ids"
            :key="targetId"
            class="badge badge-accent"
          >
            to: {{ targetId }}
          </span>
        </div>
        <div class="row-wrap" style="gap: 6px; align-items: center">
          <span class="muted mono" style="font-size: 11px">{{ formatTime(msg.created_at) }}</span>
          <button
            v-if="!roomArchived"
            type="button"
            class="btn btn-ghost btn-sm"
            @click="emit('reply', msg)"
          >
            Reply
          </button>
          <button
            v-if="!roomArchived && msg.sender_kind === 'user'"
            type="button"
            class="btn btn-ghost btn-sm"
            data-testid="withdraw-msg-btn"
            @click="emit('withdraw', msg)"
          >
            Withdraw
          </button>
        </div>
      </header>

      <div v-if="msg.reply_to_message_id" class="muted mono" style="font-size: 11px; margin-bottom: 4px">
        Replying to {{ msg.reply_to_message_id }}
      </div>
      <div class="message-body" style="white-space: pre-wrap">{{ msg.body_text }}</div>
    </article>

    <!-- Scheme-2 Read-Only Live Observation Buffers (no retraction on tool calls) -->
    <article
      v-for="buf in liveSteps"
      :key="buf.key"
      class="message-card message-streaming"
      data-testid="live-step-buffer"
    >
      <header class="message-header">
        <div class="row-wrap" style="gap: 6px; align-items: center">
          <strong>{{ memberLabelForThread(buf.thread_id) }}</strong>
          <span class="badge badge-info">Streaming · step {{ buf.step }}</span>
        </div>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          @click="emit('inspectThread', buf.thread_id)"
        >
          Inspect Thread
        </button>
      </header>
      <div
        v-if="buf.thinking"
        class="muted"
        style="font-style: italic; font-size: 12.5px; white-space: pre-wrap; margin-bottom: 6px"
        data-testid="live-step-thinking"
      >
        {{ buf.thinking }}
      </div>
      <div
        v-if="buf.text"
        class="message-body"
        style="white-space: pre-wrap"
        data-testid="live-step-text"
      >
        {{ buf.text }}
      </div>
    </article>
  </div>
</template>
