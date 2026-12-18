<script setup lang="ts">
/**
 * Right-side Thread Inspector drawer for `ChannelsView.vue`.
 *
 * Surfaces each Thread's 4-state lifecycle (`idle | running | interrupted | archived`),
 * `profile_id` matched against Kapy Agents, `harness` (`pydantic_ai | oar`),
 * `last_config_hash` drift vs `Agent.active_snapshot_hash` (LD-9), M:N
 * `channel_memberships` (`channel_id`, `role`, `auto_wake` toggle, `last_consumed_seq`,
 * and `Leave`), mounted Machines with unmount controls, durable thread event
 * inspection, and direct thread actions (`compact`, `rebuild-context`, `archive`).
 */
import { computed, reactive, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type {
  AgentResponse,
  Thread,
  ThreadChannelMembership,
  ThreadEvent,
  ThreadStatus,
} from "../api/types";
import { formatHarnessLabel } from "../utils/helpers";

const props = withDefaults(
  defineProps<{
    threads: Thread[];
    agents: AgentResponse[];
    loading?: boolean;
    readOnly?: boolean;
  }>(),
  {
    loading: false,
    readOnly: false,
  },
);

const emit = defineEmits<{
  refresh: [];
  close: [];
}>();

const busyThreadIds = reactive<Record<string, boolean>>({});
const threadErrors = reactive<Record<string, string | null>>({});
const expandedEvents = reactive<Record<string, boolean>>({});
const eventsByThread = reactive<Record<string, ThreadEvent[]>>({});
const loadingEvents = reactive<Record<string, boolean>>({});
const archivingThreadId = ref<string | null>(null);

watch(
  () => props.threads,
  (nextThreads) => {
    const activeIds = new Set(nextThreads.map((t) => t.thread_id));
    for (const map of [
      busyThreadIds,
      threadErrors,
      expandedEvents,
      eventsByThread,
      loadingEvents,
    ]) {
      for (const key of Object.keys(map)) {
        if (!activeIds.has(key)) {
          delete map[key];
        }
      }
    }
    if (archivingThreadId.value && !activeIds.has(archivingThreadId.value)) {
      archivingThreadId.value = null;
    }
  },
);

const agentsById = computed(() => {
  const map: Record<string, AgentResponse> = {};
  for (const agent of props.agents) {
    map[agent.id] = agent;
  }
  return map;
});

function statusBadgeClass(status: ThreadStatus): string {
  switch (status) {
    case "running":
      return "badge-accent";
    case "idle":
      return "badge-ok";
    case "interrupted":
      return "badge-warn";
    case "archived":
      return "badge-danger";
  }
}

function shortHash(hash: string | null | undefined): string {
  if (!hash) {
    return "(none)";
  }
  return hash.length > 14 ? `${hash.slice(0, 12)}...` : hash;
}

const threadRows = computed(() =>
  props.threads.map((thread) => {
    const agent = thread.profile_id ? (agentsById.value[thread.profile_id] ?? null) : null;
    const hasDrift = Boolean(
      agent?.active_snapshot_hash && thread.last_config_hash !== agent.active_snapshot_hash,
    );
    return {
      thread,
      agent,
      displayName: agent?.name || thread.profile_id || "Unbound Thread",
      harnessLabel: formatHarnessLabel(thread.harness_config),
      statusClass: statusBadgeClass(thread.status),
      hasDrift,
    };
  }),
);

async function runThreadAction(
  threadId: string,
  fn: () => Promise<unknown>,
): Promise<void> {
  busyThreadIds[threadId] = true;
  threadErrors[threadId] = null;
  try {
    await fn();
    emit("refresh");
  } catch (err) {
    threadErrors[threadId] = formatApiError(err, "Thread action failed");
  } finally {
    busyThreadIds[threadId] = false;
  }
}

function handleCompact(threadId: string): void {
  void runThreadAction(threadId, () => kapyApi.compactThread(threadId));
}

function handleRebuildContext(threadId: string): void {
  void runThreadAction(threadId, () => kapyApi.rebuildThreadContext(threadId));
}

function handleArchive(threadId: string): void {
  archivingThreadId.value = null;
  void runThreadAction(threadId, () => kapyApi.archiveThread(threadId));
}

function handleToggleAutoWake(
  threadId: string,
  membership: ThreadChannelMembership,
  event: Event,
): void {
  const checked = (event.target as HTMLInputElement).checked;
  void runThreadAction(threadId, () =>
    kapyApi.upsertChannelMember(membership.channel_id, {
      actor_kind: "thread",
      actor_id: threadId,
      role: membership.role,
      auto_wake: checked,
    }),
  );
}

function handleLeaveChannel(threadId: string, channelId: string): void {
  void runThreadAction(threadId, () =>
    kapyApi.deleteChannelMember(channelId, "thread", threadId),
  );
}

function handleUnmountMachine(threadId: string, machineId: string): void {
  void runThreadAction(threadId, () => kapyApi.unmountThreadMachine(threadId, machineId));
}

async function toggleEvents(threadId: string): Promise<void> {
  const next = !expandedEvents[threadId];
  expandedEvents[threadId] = next;
  if (!next) {
    return;
  }
  loadingEvents[threadId] = true;
  threadErrors[threadId] = null;
  try {
    eventsByThread[threadId] = await kapyApi.listThreadEvents(threadId, { limit: 30 });
  } catch (err) {
    threadErrors[threadId] = formatApiError(err, "Failed to load thread events");
  } finally {
    loadingEvents[threadId] = false;
  }
}
</script>

<template>
  <aside class="inspector-drawer" data-testid="thread-inspector">
    <div class="panel-header" style="border-radius: 0">
      <strong>Thread Inspector ({{ threadRows.length }})</strong>
      <div class="row" style="gap: 6px">
        <button
          type="button"
          class="btn btn-sm"
          :disabled="loading"
          data-testid="inspector-refresh-btn"
          @click="emit('refresh')"
        >
          Refresh
        </button>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          aria-label="Close Thread Inspector"
          data-testid="inspector-close-btn"
          @click="emit('close')"
        >
          ×
        </button>
      </div>
    </div>

    <div class="inspector-scroll">
      <div v-if="threadRows.length === 0" class="empty-state">
        No Threads registered on this channel yet.
      </div>

      <article
        v-for="row in threadRows"
        :key="row.thread.thread_id"
        class="thread-card"
        data-testid="inspector-thread-card"
      >
        <div class="row-wrap" style="justify-content: space-between">
          <div class="col" style="gap: 2px">
            <strong>{{ row.displayName }}</strong>
            <span class="muted mono">{{ row.thread.thread_id }}</span>
          </div>
          <span
            class="badge"
            :class="row.statusClass"
            data-testid="thread-status-badge"
          >
            {{ row.thread.status }}
          </span>
        </div>

        <div class="row-wrap">
          <span class="badge">harness={{ row.harnessLabel }}</span>
          <span class="badge">channels={{ row.thread.channel_memberships?.length ?? 0 }}</span>
        </div>

        <div class="col" style="gap: 3px; font-size: 12px">
          <div class="mono">profile_id: {{ row.thread.profile_id ?? "(none)" }}</div>
          <div class="mono">last_seq: {{ row.thread.last_seq }}</div>
          <div class="mono" :title="row.thread.last_config_hash ?? ''">
            last_config_hash: {{ shortHash(row.thread.last_config_hash) }}
          </div>
          <div
            v-if="row.hasDrift"
            class="banner banner-warn"
            style="padding: 5px 8px; font-size: 11.5px"
            data-testid="config-drift-badge"
          >
            <span>
              <strong>Pending config update (LD-9):</strong> Agent snapshot
              <code class="mono" :title="row.agent?.active_snapshot_hash">
                {{ shortHash(row.agent?.active_snapshot_hash) }}
              </code>
              will take effect on the next turn.
            </span>
          </div>
        </div>

        <!-- M:N Channel Memberships -->
        <div class="col" style="gap: 4px">
          <strong style="font-size: 12px">
            Channel Memberships ({{ row.thread.channel_memberships?.length ?? 0 }})
          </strong>
          <div
            v-if="!row.thread.channel_memberships || row.thread.channel_memberships.length === 0"
            class="muted"
          >
            Not attached to any channel.
          </div>
          <div
            v-for="membership in row.thread.channel_memberships"
            :key="membership.channel_id"
            class="file-entry"
            style="cursor: default"
            data-testid="thread-membership-item"
          >
            <div class="col" style="gap: 3px">
              <span class="mono">
                <strong>{{ membership.channel_id }}</strong>
              </span>
              <div class="row-wrap">
                <span class="badge">{{ membership.role }}</span>
                <span class="muted mono">seq={{ membership.last_consumed_seq }}</span>
                <label class="checkbox-row" style="font-size: 11.5px">
                  <input
                    type="checkbox"
                    :checked="membership.auto_wake"
                    :disabled="
                      readOnly ||
                      busyThreadIds[row.thread.thread_id] ||
                      row.thread.status === 'archived' ||
                      membership.role === 'observer'
                    "
                    data-testid="membership-auto-wake-toggle"
                    @change="handleToggleAutoWake(row.thread.thread_id, membership, $event)"
                  />
                  auto_wake
                </label>
              </div>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-danger-outline"
              :disabled="
                readOnly || busyThreadIds[row.thread.thread_id] || row.thread.status === 'archived'
              "
              data-testid="membership-leave-btn"
              @click="handleLeaveChannel(row.thread.thread_id, membership.channel_id)"
            >
              Leave
            </button>
          </div>
        </div>

        <!-- Mounted Machines -->
        <div class="col" style="gap: 4px">
          <strong style="font-size: 12px">
            Mounted Machines ({{ row.thread.machines?.length ?? 0 }})
          </strong>
          <div v-if="!row.thread.machines || row.thread.machines.length === 0" class="muted">
            No machines mounted.
          </div>
          <div
            v-for="mount in row.thread.machines"
            :key="`${mount.machine_id}:${mount.alias}`"
            class="file-entry"
            style="cursor: default"
            data-testid="thread-mount-item"
          >
            <div class="col" style="gap: 2px">
              <span class="mono">
                <strong>{{ mount.alias }}</strong> ({{ mount.machine_id }})
              </span>
              <div class="row-wrap">
                <span class="badge">{{ mount.permissions }}</span>
                <span v-if="mount.is_default" class="badge badge-info">default</span>
                <span v-if="mount.is_execution_host" class="badge badge-accent">
                  execution_host
                </span>
                <span v-if="mount.base_snapshot_id" class="muted mono">
                  snap={{ mount.base_snapshot_id }}
                </span>
              </div>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-danger-outline"
              :disabled="
                readOnly || busyThreadIds[row.thread.thread_id] || row.thread.status === 'archived'
              "
              data-testid="thread-unmount-btn"
              @click="handleUnmountMachine(row.thread.thread_id, mount.machine_id)"
            >
              Unmount
            </button>
          </div>
        </div>

        <!-- Direct Thread Operations -->
        <div class="row-wrap">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="
              readOnly || busyThreadIds[row.thread.thread_id] || row.thread.status === 'archived'
            "
            data-testid="thread-compact-btn"
            @click="handleCompact(row.thread.thread_id)"
          >
            compact
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="
              readOnly || busyThreadIds[row.thread.thread_id] || row.thread.status === 'archived'
            "
            data-testid="thread-rebuild-btn"
            @click="handleRebuildContext(row.thread.thread_id)"
          >
            rebuild-context
          </button>
          <button
            type="button"
            class="btn btn-sm btn-danger-outline"
            :disabled="
              readOnly || busyThreadIds[row.thread.thread_id] || row.thread.status === 'archived'
            "
            data-testid="thread-archive-btn"
            @click="archivingThreadId = row.thread.thread_id"
          >
            archive
          </button>
          <button
            type="button"
            class="btn btn-sm btn-ghost"
            data-testid="thread-events-toggle-btn"
            @click="toggleEvents(row.thread.thread_id)"
          >
            {{ expandedEvents[row.thread.thread_id] ? "Hide Events" : "Events" }}
          </button>
        </div>

        <div
          v-if="archivingThreadId === row.thread.thread_id"
          class="banner banner-warn"
          style="padding: 6px 8px"
        >
          <span>Archive this thread?</span>
          <div class="row">
            <button type="button" class="btn btn-sm" @click="archivingThreadId = null">
              No
            </button>
            <button
              type="button"
              class="btn btn-sm btn-danger"
              data-testid="thread-archive-confirm-btn"
              @click="handleArchive(row.thread.thread_id)"
            >
              Archive
            </button>
          </div>
        </div>

        <div v-if="threadErrors[row.thread.thread_id]" class="error-text">
          {{ threadErrors[row.thread.thread_id] }}
        </div>

        <!-- Expandable Durable Thread Events Preview -->
        <div
          v-if="expandedEvents[row.thread.thread_id]"
          class="col"
          style="gap: 4px"
          data-testid="thread-events-list"
        >
          <span v-if="loadingEvents[row.thread.thread_id]" class="muted">Loading events...</span>
          <span v-else-if="!eventsByThread[row.thread.thread_id]?.length" class="muted">
            No durable events yet.
          </span>
          <div
            v-for="ev in eventsByThread[row.thread.thread_id]"
            :key="ev.seq"
            class="exec-step-item"
          >
            <div class="row-wrap" style="justify-content: space-between">
              <strong class="mono">{{ ev.event_type || ev.type || "event" }}</strong>
              <span class="muted mono">seq={{ ev.seq }}</span>
            </div>
            <pre class="exec-step-payload mono">{{ JSON.stringify(ev, null, 2) }}</pre>
          </div>
        </div>
      </article>
    </div>
  </aside>
</template>
