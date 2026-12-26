<script setup lang="ts">
/**
 * Embedded Agent Activity Drawer displaying Kaly Thread 4-state status,
 * mounted Machines, faithful `kaly_thread_events` trajectory, and Thread
 * controls (`compact`, `reset-context`, `cancel`, `poll`).
 */
import { ref, watch } from "vue";
import { kapyApi } from "../api/http";
import type { RoomMember, Thread, ThreadEvent } from "../api/types";
import { describeTrajectoryEvent } from "../utils/helpers";
import TrajectoryEventItem from "./TrajectoryEventItem.vue";

const props = defineProps<{
  member: RoomMember | null;
}>();

const emit = defineEmits<{
  close: [];
  removeMember: [memberId: string];
}>();

const thread = ref<Thread | null>(null);
const events = ref<ThreadEvent[]>([]);
const loading = ref(false);
const busyAction = ref<string | null>(null);
const errorMsg = ref<string | null>(null);

async function refresh(): Promise<void> {
  const tid = props.member?.thread_id;
  if (!tid) {
    thread.value = null;
    events.value = [];
    return;
  }
  loading.value = true;
  errorMsg.value = null;
  try {
    const [th, evResp] = await Promise.all([
      kapyApi.getThread(tid),
      kapyApi.listThreadEvents(tid, { after_seq: 0, limit: 200 }),
    ]);
    thread.value = th;
    events.value = evResp.events ?? [];
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to load thread activity";
  } finally {
    loading.value = false;
  }
}

watch(() => props.member?.thread_id, () => {
  void refresh();
}, { immediate: true });

async function runAction(
  label: string,
  fn: (tid: string) => Promise<unknown>,
): Promise<void> {
  const tid = props.member?.thread_id;
  if (!tid) return;
  busyAction.value = label;
  errorMsg.value = null;
  try {
    await fn(tid);
    await refresh();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : `Failed to ${label}`;
  } finally {
    busyAction.value = null;
  }
}
</script>

<template>
  <aside v-if="member" class="drawer-panel" data-testid="agent-activity-drawer">
    <header class="panel-header">
      <div>
        <h3 style="margin: 0">{{ member.display_name }}</h3>
        <div class="muted mono" style="font-size: 11px">{{ member.thread_id }}</div>
      </div>
      <div class="row-wrap" style="gap: 6px">
        <button type="button" class="btn btn-sm" :disabled="loading" @click="refresh">
          Refresh
        </button>
        <button type="button" class="btn btn-ghost btn-sm" @click="emit('close')">Close</button>
      </div>
    </header>

    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <div v-if="thread" class="stack-md" style="padding: 12px">
      <div class="row-wrap" style="gap: 6px; align-items: center">
        <span
          class="badge"
          :class="
            thread.status === 'running'
              ? 'badge-info'
              : thread.status === 'interrupted'
                ? 'badge-warn'
                : thread.status === 'archived'
                  ? 'badge-danger'
                  : 'badge-ok'
          "
          data-testid="thread-status-badge"
        >
          {{ thread.status }}
        </span>
        <span class="muted mono" style="font-size: 11px">seq={{ thread.last_seq }}</span>
        <span class="muted mono" style="font-size: 11px">inbox={{ thread.last_inbox_seq }}</span>
      </div>

      <div class="row-wrap" style="gap: 6px">
        <button
          type="button"
          class="btn btn-sm"
          :disabled="busyAction !== null"
          data-testid="thread-compact-btn"
          @click="runAction('compact', (tid) => kapyApi.compactThread(tid))"
        >
          Compact
        </button>
        <button
          type="button"
          class="btn btn-sm"
          :disabled="busyAction !== null"
          data-testid="thread-reset-context-btn"
          @click="runAction('reset-context', (tid) => kapyApi.resetThreadContext(tid, 'manual'))"
        >
          Reset Context
        </button>
        <button
          type="button"
          class="btn btn-sm"
          :disabled="busyAction !== null"
          @click="runAction('poll', (tid) => kapyApi.pollThread(tid))"
        >
          Poll Low
        </button>
        <button
          type="button"
          class="btn btn-sm btn-danger-outline"
          :disabled="busyAction !== null"
          @click="runAction('cancel', (tid) => kapyApi.cancelThread(tid, 'cooperative'))"
        >
          Cancel
        </button>
        <button
          type="button"
          class="btn btn-sm btn-danger-outline"
          :disabled="busyAction !== null"
          @click="runAction('force-cancel', (tid) => kapyApi.cancelThread(tid, 'force'))"
        >
          Force Cancel
        </button>
      </div>

      <section>
        <h4 style="margin: 0 0 6px">Mounted Machines ({{ thread.machines.length }})</h4>
        <div v-if="thread.machines.length === 0" class="muted" style="font-size: 12px">
          No machines mounted.
        </div>
        <div v-else class="stack-sm">
          <div
            v-for="m in thread.machines"
            :key="m.machine_id"
            class="row-wrap"
            style="justify-content: space-between; font-size: 12px"
          >
            <span class="mono">{{ m.alias }} ({{ m.permissions }})</span>
            <span class="badge">{{ m.status ?? "active" }}</span>
          </div>
        </div>
      </section>

      <section>
        <h4 style="margin: 0 0 6px">Trajectory Events ({{ events.length }})</h4>
        <div v-if="events.length === 0" class="muted" style="font-size: 12px">No events yet.</div>
        <div v-else class="stack-sm">
          <TrajectoryEventItem
            v-for="ev in events"
            :key="ev.event_id"
            :view="describeTrajectoryEvent(ev)"
            :raw-event="ev as unknown as Record<string, unknown>"
            :meta-text="`#${ev.seq}`"
            test-id-prefix="thread-event"
            show-summary
          />
        </div>
      </section>

      <div style="padding-top: 8px; border-top: 1px solid var(--border)">
        <button
          type="button"
          class="btn btn-sm btn-danger-outline"
          @click="emit('removeMember', member.member_id)"
        >
          Remove Agent from Room
        </button>
      </div>
    </div>
  </aside>
</template>
