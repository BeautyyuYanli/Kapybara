<script setup lang="ts">
/**
 * "+ Add Member" modal for `ChannelsView.vue`.
 *
 * Mounted conditionally (`v-if`) so form state resets cleanly when closed.
 * Supports 2 modes aligned 1:1 with orthogonal Kaly v3 endpoints:
 * 1. Create new Agent Thread (`POST /api/threads` with `channel_memberships`)
 * 2. Attach existing actor (`POST /api/channels/{id}/members` for any
 *    same-namespace `thread`, `user`, `bot`, `workflow`, or `external_actor`,
 *    suggesting local ResourceGroup threads via `GET /api/resource-groups/{id}/threads`).
 */
import { computed, onMounted, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type {
  AgentResponse,
  ChannelAmbientDelivery,
  ChannelMemberRole,
  ChannelWakePriority,
  Thread,
} from "../api/types";
import { normalizeHarness } from "../utils/helpers";
import ModalDialog from "./ModalDialog.vue";

const props = defineProps<{
  channelId: string;
  resourceGroupId: string;
  activeAgents: AgentResponse[];
}>();

const emit = defineEmits<{
  close: [];
  added: [thread?: Thread];
}>();

type ModalMode = "create" | "attach";
type AttachActorKind = "thread" | "user" | "bot" | "workflow" | "external_actor";

const mode = ref<ModalMode>("create");
const selectedAgentId = ref(props.activeAgents[0]?.id ?? "");
const actorKind = ref<AttachActorKind>("thread");
const actorId = ref("");
const role = ref<ChannelMemberRole>("member");
const autoWake = ref(true);
const wakePriority = ref<ChannelWakePriority>("normal");
const ambientDelivery = ref<ChannelAmbientDelivery>("context_on_wake");

const rgThreads = ref<Thread[]>([]);
const loadingRgThreads = ref(false);
const adding = ref(false);
const errorMessage = ref<string | null>(null);

const isThreadTarget = computed(() => mode.value === "create" || actorKind.value === "thread");
const canAutoWake = computed(
  () =>
    role.value !== "observer" && (mode.value === "create" || actorKind.value !== "user"),
);

watch([mode, actorKind, role], () => {
  if (!canAutoWake.value) {
    autoWake.value = false;
  }
});

async function loadRgThreads(): Promise<void> {
  if (!props.resourceGroupId) {
    return;
  }
  loadingRgThreads.value = true;
  try {
    rgThreads.value = await kapyApi.listResourceGroupThreads(props.resourceGroupId);
  } catch {
    rgThreads.value = [];
  } finally {
    loadingRgThreads.value = false;
  }
}

onMounted(() => {
  void loadRgThreads();
});

const submitDisabled = computed(() => {
  if (adding.value) {
    return true;
  }
  if (mode.value === "create") {
    return !selectedAgentId.value;
  }
  return !actorId.value.trim();
});

async function handleSubmit(): Promise<void> {
  errorMessage.value = null;

  if (mode.value === "create") {
    if (!selectedAgentId.value) {
      errorMessage.value = "Select an active Agent to create a new member Thread.";
      return;
    }
    adding.value = true;
    try {
      const agent = props.activeAgents.find((a) => a.id === selectedAgentId.value);
      const created = await kapyApi.createThread({
        resource_group_id: props.resourceGroupId,
        profile_id: selectedAgentId.value,
        harness_config: { type: normalizeHarness(agent?.harness) },
        channel_memberships: [
          {
            channel_id: props.channelId,
            role: role.value,
            auto_wake: canAutoWake.value ? autoWake.value : false,
            ...(wakePriority.value !== "normal" ? { wake_priority: wakePriority.value } : {}),
            ...(ambientDelivery.value !== "context_on_wake"
              ? { ambient_delivery: ambientDelivery.value }
              : {}),
          },
        ],
      });
      emit("added", created);
    } catch (err) {
      errorMessage.value = formatApiError(err, "Failed to create member thread");
    } finally {
      adding.value = false;
    }
    return;
  }

  const trimmedActorId = actorId.value.trim();
  if (!trimmedActorId) {
    errorMessage.value = "Enter an actor_id to attach to this channel.";
    return;
  }

  adding.value = true;
  try {
    await kapyApi.upsertChannelMember(props.channelId, {
      actor_kind: actorKind.value,
      actor_id: trimmedActorId,
      role: role.value,
      ...(actorKind.value !== "user"
        ? { auto_wake: canAutoWake.value ? autoWake.value : false }
        : {}),
      ...(actorKind.value === "thread"
        ? {
            wake_priority: wakePriority.value,
            ambient_delivery: ambientDelivery.value,
          }
        : {}),
    });
    emit("added");
  } catch (err) {
    errorMessage.value = formatApiError(err, "Failed to attach channel member");
  } finally {
    adding.value = false;
  }
}
</script>

<template>
  <ModalDialog
    title="Add Channel Member"
    title-id="add-member-modal-title"
    heading-tag="h3"
    test-id="add-member-modal"
    as-form
    form-test-id="add-member-form"
    @close="emit('close')"
    @submit="handleSubmit"
  >
    <div class="row-wrap">
      <label class="checkbox-row">
        <input
          v-model="mode"
          type="radio"
          value="create"
          data-testid="add-member-mode-create"
        />
        Create new Agent Thread
      </label>
      <label class="checkbox-row">
        <input
          v-model="mode"
          type="radio"
          value="attach"
          data-testid="add-member-mode-attach"
        />
        Attach existing actor
      </label>
    </div>

    <template v-if="mode === 'create'">
      <p class="muted" style="margin: 0">
        Creates a standalone Thread in this ResourceGroup and attaches it to this Channel for
        structured multi-member collaboration (LD-11).
      </p>
      <div class="field">
        <label for="add-member-agent-select">Kapy Agent</label>
        <select
          id="add-member-agent-select"
          v-model="selectedAgentId"
          class="select"
          data-testid="add-member-agent-select"
        >
          <option value="" disabled>Select an agent...</option>
          <option v-for="agent in activeAgents" :key="agent.id" :value="agent.id">
            {{ agent.name }} ({{ agent.model }} · {{ agent.harness }})
          </option>
        </select>
      </div>
    </template>

    <template v-else>
      <p class="muted" style="margin: 0">
        Attaches any same-namespace Thread (including threads from peer ResourceGroups),
        <code>user</code>, <code>bot</code>, <code>workflow</code>, or
        <code>external_actor</code> via
        <code>POST /api/channels/{id}/members</code>.
      </p>
      <div class="form-grid">
        <div class="field">
          <label for="add-member-actor-kind">actor_kind</label>
          <select
            id="add-member-actor-kind"
            v-model="actorKind"
            class="select mono"
            data-testid="add-member-actor-kind-select"
          >
            <option value="thread">thread</option>
            <option value="user">user</option>
            <option value="bot">bot</option>
            <option value="workflow">workflow</option>
            <option value="external_actor">external_actor</option>
          </select>
        </div>

        <div class="field">
          <label for="add-member-actor-id">actor_id</label>
          <input
            id="add-member-actor-id"
            v-model="actorId"
            type="text"
            :list="actorKind === 'thread' ? 'add-member-rg-threads' : undefined"
            class="input mono"
            :placeholder="
              actorKind === 'thread'
                ? 'th_... (pick from RG or enter any same-namespace thread_id)'
                : actorKind === 'user'
                  ? 'e.g., alice'
                  : actorKind === 'bot'
                    ? 'e.g., reviewer'
                    : actorKind === 'workflow'
                      ? 'e.g., triage_flow'
                      : 'e.g., webhook_bot'
            "
            data-testid="add-member-actor-id-input"
          />
          <datalist
            v-if="actorKind === 'thread'"
            id="add-member-rg-threads"
            data-testid="add-member-rg-threads"
          >
            <option
              v-for="th in rgThreads"
              :key="th.thread_id"
              :value="th.thread_id"
            >
              {{ th.thread_id }} ({{ th.status }})
            </option>
          </datalist>
        </div>
      </div>
      <div v-if="actorKind === 'thread' && loadingRgThreads" class="muted">
        Loading ResourceGroup threads...
      </div>
    </template>

    <div class="form-grid">
      <div class="field">
        <label for="add-member-role">role</label>
        <select
          id="add-member-role"
          v-model="role"
          class="select mono"
          data-testid="add-member-role-select"
        >
          <option value="member">member</option>
          <option value="moderator">moderator</option>
          <option value="observer">observer (read-only)</option>
        </select>
      </div>

      <div class="field" style="justify-content: flex-end">
        <label class="checkbox-row">
          <input
            v-model="autoWake"
            type="checkbox"
            :disabled="!canAutoWake"
            data-testid="add-member-auto-wake-checkbox"
          />
          auto_wake
        </label>
      </div>
    </div>

    <div v-if="isThreadTarget" class="form-grid">
      <div class="field">
        <label for="add-member-wake-priority">wake_priority</label>
        <select
          id="add-member-wake-priority"
          v-model="wakePriority"
          class="select mono"
          data-testid="add-member-wake-priority-select"
        >
          <option value="normal">normal</option>
          <option value="high">high (mid-run steer)</option>
        </select>
      </div>

      <div class="field">
        <label for="add-member-ambient-delivery">ambient_delivery</label>
        <select
          id="add-member-ambient-delivery"
          v-model="ambientDelivery"
          class="select mono"
          data-testid="add-member-ambient-delivery-select"
        >
          <option value="context_on_wake">context_on_wake</option>
          <option value="low">low (background queue)</option>
          <option value="none">none</option>
        </select>
      </div>
    </div>

    <div v-if="errorMessage" class="error-text">{{ errorMessage }}</div>

    <template #footer>
      <button type="button" class="btn" @click="emit('close')">Cancel</button>
      <button
        type="submit"
        class="btn btn-primary"
        :disabled="submitDisabled"
        data-testid="add-member-submit-btn"
      >
        {{ adding ? "Saving..." : mode === "create" ? "Create & Attach" : "Attach Member" }}
      </button>
    </template>
  </ModalDialog>
</template>
