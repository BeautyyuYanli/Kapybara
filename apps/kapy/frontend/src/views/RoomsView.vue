<script setup lang="ts">
/**
 * Main productized Rooms collaboration view (`/rooms/:roomId?`).
 *
 * Uses native SSE (`GET /api/rooms/:id/stream`) for real-time `room_message`
 * delivery and Scheme-2 read-only `thinking`/`text` deltas without retraction.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { authRevision } from "../api/auth";
import { kapyApi } from "../api/http";
import { applyDeltaToStepBuffers, openRoomSseStream } from "../api/stream";
import type {
  AgentResponse,
  DispatchPolicy,
  LiveStepBuffer,
  MessagePriority,
  Room,
  RoomMember,
  RoomMessage,
} from "../api/types";
import AddMemberModal from "../components/AddMemberModal.vue";
import AgentActivityDrawer from "../components/AgentActivityDrawer.vue";
import MessageTimeline from "../components/MessageTimeline.vue";
import RoomCreateModal from "../components/RoomCreateModal.vue";

const route = useRoute();
const router = useRouter();

const rooms = ref<Room[]>([]);
const agents = ref<AgentResponse[]>([]);
const activeRoom = ref<Room | null>(null);
const messages = ref<RoomMessage[]>([]);
const liveSteps = ref<LiveStepBuffer[]>([]);
const inspectedMember = ref<RoomMember | null>(null);

const showCreateModal = ref(false);
const showAddMemberModal = ref(false);
const searchQuery = ref("");
const composerText = ref("");
const composerPriority = ref<MessagePriority>("normal");
const selectedTargets = ref<string[]>([]);
const replyTarget = ref<RoomMessage | null>(null);

const busy = ref(false);
const errorMsg = ref<string | null>(null);

let activeStream: { stop: () => void } | null = null;

const routeRoomId = computed(() => {
  const raw = route.params.roomId;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
});

const agentMembers = computed(() =>
  (activeRoom.value?.members ?? []).filter((m) => m.member_kind === "agent"),
);

function stopStream(): void {
  if (activeStream) {
    activeStream.stop();
    activeStream = null;
  }
}

function mergeMessage(msg: RoomMessage): void {
  if (messages.value.some((m) => m.message_id === msg.message_id)) return;
  messages.value = [...messages.value, msg].sort((a, b) => a.seq - b.seq);
  // Clear finished live buffers for the thread that just committed a reply
  const senderMember = (activeRoom.value?.members ?? []).find(
    (m) => m.member_id === msg.sender_id,
  );
  if (senderMember?.thread_id) {
    liveSteps.value = liveSteps.value.filter((b) => b.thread_id !== senderMember.thread_id);
  }
}

function startRoomStream(roomId: string, afterSeq: number): void {
  stopStream();
  activeStream = openRoomSseStream(
    roomId,
    {
      onRoomMessage(msg) {
        mergeMessage(msg);
      },
      onDelta(delta) {
        liveSteps.value = applyDeltaToStepBuffers(liveSteps.value, delta);
      },
      onThreadStatus(statusPayload) {
        const evType = String(statusPayload.event_type ?? "");
        const tid = String(statusPayload.thread_id ?? "");
        if (tid && (evType === "turn_ended" || evType === "cancelled" || evType === "interrupted")) {
          liveSteps.value = liveSteps.value.filter((b) => b.thread_id !== tid);
        }
      },
      onMemberChange() {
        void loadRoomDetail(roomId, false);
      },
      onRoomArchived() {
        void loadRoomDetail(roomId, false);
      },
    },
    { afterSeq, includeDeltas: true },
  );
}

async function loadSidebar(): Promise<void> {
  try {
    const [loadedRooms, loadedAgents] = await Promise.all([
      kapyApi.listRooms(),
      kapyApi.listAgents(),
    ]);
    rooms.value = loadedRooms;
    agents.value = loadedAgents;
    if (!routeRoomId.value && loadedRooms.length > 0) {
      await router.replace({ name: "rooms", params: { roomId: loadedRooms[0].room_id } });
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to load rooms";
  }
}

async function loadRoomDetail(roomId: string, reconnectStream = true): Promise<void> {
  errorMsg.value = null;
  try {
    const [detail, msgResp] = await Promise.all([
      kapyApi.getRoom(roomId),
      kapyApi.listRoomMessages(roomId, {
        after_seq: 0,
        limit: 200,
        search: searchQuery.value.trim() || undefined,
      }),
    ]);
    activeRoom.value = detail;
    messages.value = msgResp.messages;
    if (reconnectStream) {
      liveSteps.value = [];
      startRoomStream(roomId, msgResp.last_seq);
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to load room";
  }
}

watch(
  routeRoomId,
  (roomId) => {
    inspectedMember.value = null;
    if (roomId) {
      void loadRoomDetail(roomId, true);
    } else {
      stopStream();
      activeRoom.value = null;
      messages.value = [];
      liveSteps.value = [];
    }
  },
  { immediate: true },
);

watch(authRevision, () => {
  void loadSidebar();
  if (routeRoomId.value) {
    void loadRoomDetail(routeRoomId.value, true);
  }
});

onMounted(() => {
  void loadSidebar();
});

onBeforeUnmount(() => {
  stopStream();
});

async function handleCreateRoom(payload: {
  title: string;
  dispatch_policy: DispatchPolicy;
  max_hops: number;
  agent_ids: string[];
}): Promise<void> {
  busy.value = true;
  errorMsg.value = null;
  try {
    const created = await kapyApi.createRoom(payload);
    showCreateModal.value = false;
    rooms.value = [created, ...rooms.value];
    await router.push({ name: "rooms", params: { roomId: created.room_id } });
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to create room";
  } finally {
    busy.value = false;
  }
}

async function handleAddMember(payload: {
  agent_id: string;
  display_name?: string;
  auto_wake: boolean;
}): Promise<void> {
  if (!activeRoom.value) return;
  busy.value = true;
  try {
    await kapyApi.addRoomMember(activeRoom.value.room_id, payload);
    showAddMemberModal.value = false;
    await loadRoomDetail(activeRoom.value.room_id, true);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to add agent";
  } finally {
    busy.value = false;
  }
}

async function handleRemoveMember(memberId: string): Promise<void> {
  if (!activeRoom.value) return;
  try {
    await kapyApi.removeRoomMember(activeRoom.value.room_id, memberId);
    if (inspectedMember.value?.member_id === memberId) {
      inspectedMember.value = null;
    }
    await loadRoomDetail(activeRoom.value.room_id, true);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to remove member";
  }
}

async function handleSendMessage(): Promise<void> {
  if (!activeRoom.value || !composerText.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const posted = await kapyApi.postRoomMessage(activeRoom.value.room_id, {
      body_text: composerText.value.trim(),
      target_member_ids: selectedTargets.value,
      reply_to_message_id: replyTarget.value?.message_id ?? null,
      priority: composerPriority.value,
    });
    mergeMessage(posted);
    composerText.value = "";
    replyTarget.value = null;
    composerPriority.value = "normal";
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to send message";
  } finally {
    busy.value = false;
  }
}

async function handleWithdraw(msg: RoomMessage): Promise<void> {
  if (!activeRoom.value) return;
  try {
    await kapyApi.withdrawRoomMessage(activeRoom.value.room_id, msg.message_id);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to withdraw message";
  }
}

async function handleTogglePauseAutoWake(): Promise<void> {
  if (!activeRoom.value) return;
  try {
    activeRoom.value = await kapyApi.updateRoom(activeRoom.value.room_id, {
      auto_wake_paused: !activeRoom.value.auto_wake_paused,
    });
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to update room";
  }
}

async function handleArchiveRoom(): Promise<void> {
  if (!activeRoom.value) return;
  try {
    activeRoom.value = await kapyApi.archiveRoom(activeRoom.value.room_id, "user_archived");
    await loadSidebar();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to archive room";
  }
}

async function handleDeleteRoom(): Promise<void> {
  if (!activeRoom.value) return;
  const rid = activeRoom.value.room_id;
  try {
    await kapyApi.deleteRoom(rid);
    stopStream();
    activeRoom.value = null;
    messages.value = [];
    rooms.value = rooms.value.filter((r) => r.room_id !== rid);
    await router.push({ name: "rooms" });
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to delete room";
  }
}

function inspectByThreadId(threadId: string): void {
  const m = agentMembers.value.find((item) => item.thread_id === threadId);
  if (m) inspectedMember.value = m;
}
</script>

<template>
  <div class="workbench-layout" data-testid="rooms-view">
    <!-- Sidebar: Kapy Rooms -->
    <aside class="sidebar">
      <div class="sidebar-header">
        <strong>Rooms</strong>
        <button
          type="button"
          class="btn btn-primary btn-sm"
          data-testid="new-room-btn"
          @click="showCreateModal = true"
        >
          + New
        </button>
      </div>
      <div class="sidebar-list">
        <div v-if="rooms.length === 0" class="muted" style="padding: 12px; font-size: 12.5px">
          No rooms yet.
        </div>
        <RouterLink
          v-for="r in rooms"
          :key="r.room_id"
          :to="{ name: 'rooms', params: { roomId: r.room_id } }"
          class="sidebar-item"
          :class="{ active: r.room_id === routeRoomId }"
          data-testid="sidebar-room-item"
        >
          <div style="font-weight: 600">{{ r.title }}</div>
          <div class="muted" style="font-size: 11px">
            {{ r.status }} · {{ r.dispatch_policy }}
          </div>
        </RouterLink>
      </div>
    </aside>

    <!-- Main Room Pane -->
    <section class="main-pane">
      <div v-if="errorMsg" class="banner banner-danger" style="margin: 8px 12px 0">
        {{ errorMsg }}
      </div>

      <div v-if="!activeRoom" class="empty-state">
        Select a room or create a new one to start collaborating with Kaly agents.
      </div>

      <template v-else>
        <header class="room-topbar">
          <div>
            <div class="row-wrap" style="gap: 8px; align-items: center">
              <h2 style="margin: 0">{{ activeRoom.title }}</h2>
              <span
                class="badge"
                :class="activeRoom.status === 'active' ? 'badge-ok' : 'badge-warn'"
              >
                {{ activeRoom.status }}
              </span>
              <span class="badge">{{ activeRoom.dispatch_policy }}</span>
              <span class="badge">max_hops={{ activeRoom.max_hops }}</span>
            </div>
            <div class="row-wrap" style="gap: 6px; margin-top: 6px">
              <button
                v-for="m in agentMembers"
                :key="m.member_id"
                type="button"
                class="btn btn-sm"
                data-testid="room-agent-chip"
                @click="inspectedMember = m"
              >
                @{{ m.display_name }}
              </button>
              <button
                v-if="activeRoom.status === 'active'"
                type="button"
                class="btn btn-ghost btn-sm"
                data-testid="open-add-member-btn"
                @click="showAddMemberModal = true"
              >
                + Add Agent
              </button>
            </div>
          </div>

          <div class="row-wrap" style="gap: 6px; align-items: center">
            <input
              v-model="searchQuery"
              class="input input-sm"
              style="width: 170px"
              placeholder="Search messages..."
              @keydown.enter="loadRoomDetail(activeRoom.room_id, false)"
            />
            <button
              v-if="activeRoom.status === 'active'"
              type="button"
              class="btn btn-sm"
              :class="activeRoom.auto_wake_paused ? 'btn-warn' : ''"
              data-testid="toggle-autowake-btn"
              @click="handleTogglePauseAutoWake"
            >
              {{ activeRoom.auto_wake_paused ? "Auto-Wake Paused" : "Pause Auto-Wake" }}
            </button>
            <RouterLink
              :to="{ name: 'room-machines', params: { roomId: activeRoom.room_id } }"
              class="btn btn-sm"
              data-testid="open-machines-link"
            >
              Machines
            </RouterLink>
            <button
              v-if="activeRoom.status === 'active'"
              type="button"
              class="btn btn-sm"
              data-testid="archive-room-btn"
              @click="handleArchiveRoom"
            >
              Archive
            </button>
            <button
              type="button"
              class="btn btn-danger-outline btn-sm"
              data-testid="delete-room-btn"
              @click="handleDeleteRoom"
            >
              Delete
            </button>
          </div>
        </header>

        <MessageTimeline
          :messages="messages"
          :members="activeRoom.members ?? []"
          :live-steps="liveSteps"
          :room-archived="activeRoom.status !== 'active'"
          @reply="(m) => (replyTarget = m)"
          @withdraw="handleWithdraw"
          @inspect-thread="inspectByThreadId"
        />

        <form
          v-if="activeRoom.status === 'active'"
          class="composer"
          data-testid="message-composer"
          @submit.prevent="handleSendMessage"
        >
          <div v-if="replyTarget" class="row-wrap" style="gap: 8px; margin-bottom: 6px">
            <span class="badge badge-info">Replying to {{ replyTarget.sender_name }}</span>
            <button type="button" class="btn btn-ghost btn-sm" @click="replyTarget = null">
              Clear
            </button>
          </div>

          <div class="row-wrap" style="gap: 8px; margin-bottom: 6px; align-items: center">
            <label class="muted" style="font-size: 12px">Priority:</label>
            <select v-model="composerPriority" class="select" style="width: 140px">
              <option value="normal">normal</option>
              <option value="high">high (steer)</option>
              <option value="low">low (background)</option>
            </select>

            <label
              v-for="m in agentMembers"
              :key="`t:${m.member_id}`"
              class="row-wrap"
              style="gap: 4px; font-size: 12px; cursor: pointer"
            >
              <input
                type="checkbox"
                :value="m.member_id"
                v-model="selectedTargets"
              />
              <span>@{{ m.display_name }}</span>
            </label>
          </div>

          <div class="row-wrap" style="gap: 8px">
            <textarea
              v-model="composerText"
              class="textarea"
              rows="2"
              style="flex: 1"
              placeholder="Write a message (use @AgentName to route)..."
              data-testid="composer-input"
              @keydown.ctrl.enter.prevent="handleSendMessage"
            />
            <button
              type="submit"
              class="btn btn-primary"
              :disabled="busy || !composerText.trim()"
              data-testid="composer-send-btn"
            >
              Send
            </button>
          </div>
        </form>
      </template>
    </section>

    <AgentActivityDrawer
      :member="inspectedMember"
      @close="inspectedMember = null"
      @remove-member="handleRemoveMember"
    />

    <RoomCreateModal
      v-if="showCreateModal"
      :agents="agents"
      :busy="busy"
      @close="showCreateModal = false"
      @create="handleCreateRoom"
    />

    <AddMemberModal
      v-if="showAddMemberModal"
      :agents="agents"
      :busy="busy"
      @close="showAddMemberModal = false"
      @add="handleAddMember"
    />
  </div>
</template>
