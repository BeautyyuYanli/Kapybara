<script setup lang="ts">
import { ref } from "vue";
import type { AgentResponse, DispatchPolicy } from "../api/types";
import ModalDialog from "./ModalDialog.vue";

defineProps<{
  agents: AgentResponse[];
  busy?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  create: [
    payload: {
      title: string;
      dispatch_policy: DispatchPolicy;
      max_hops: number;
      agent_ids: string[];
    },
  ];
}>();

const title = ref("New Room");
const dispatchPolicy = ref<DispatchPolicy>("targeted");
const maxHops = ref(4);
const selectedAgentIds = ref<string[]>([]);

function toggleAgent(agentId: string): void {
  if (selectedAgentIds.value.includes(agentId)) {
    selectedAgentIds.value = selectedAgentIds.value.filter((id) => id !== agentId);
  } else {
    selectedAgentIds.value = [...selectedAgentIds.value, agentId];
  }
}

function handleSubmit(): void {
  emit("create", {
    title: title.value.trim() || "Untitled Room",
    dispatch_policy: dispatchPolicy.value,
    max_hops: Math.max(0, Math.min(32, Number(maxHops.value) || 0)),
    agent_ids: selectedAgentIds.value,
  });
}
</script>

<template>
  <ModalDialog
    title="Create Room"
    title-id="room-create-title"
    test-id="room-create-modal"
    as-form
    @close="emit('close')"
    @submit="handleSubmit"
  >
    <div class="field">
      <label for="room-title-input">Room Title</label>
      <input
        id="room-title-input"
        v-model="title"
        class="input"
        required
        data-testid="room-title-input"
      />
    </div>

    <div class="row-wrap" style="gap: 12px">
      <div class="field" style="flex: 1">
        <label for="room-policy-select">Routing Policy</label>
        <select id="room-policy-select" v-model="dispatchPolicy" class="select">
          <option value="targeted">targeted (@mentions / default)</option>
          <option value="broadcast">broadcast (all auto-wake agents)</option>
        </select>
      </div>
      <div class="field" style="width: 130px">
        <label for="room-max-hops">Max Hops</label>
        <input
          id="room-max-hops"
          v-model.number="maxHops"
          type="number"
          min="0"
          max="32"
          class="input"
        />
      </div>
    </div>

    <div class="field">
      <label>Initial Agents (optional)</label>
      <div v-if="agents.length === 0" class="muted">
        No agents configured yet. Create one in Settings first or add later.
      </div>
      <div v-else class="stack-sm">
        <label
          v-for="agent in agents.filter((a) => a.status === 'active')"
          :key="agent.id"
          class="row-wrap"
          style="gap: 8px; cursor: pointer"
        >
          <input
            type="checkbox"
            :checked="selectedAgentIds.includes(agent.id)"
            @change="toggleAgent(agent.id)"
          />
          <span>{{ agent.name }}</span>
          <span class="muted mono" style="font-size: 12px">{{ agent.model }}</span>
        </label>
      </div>
    </div>

    <template #footer>
      <button type="button" class="btn" @click="emit('close')">Cancel</button>
      <button
        type="submit"
        class="btn btn-primary"
        :disabled="busy"
        data-testid="room-create-submit"
      >
        {{ busy ? "Creating..." : "Create Room" }}
      </button>
    </template>
  </ModalDialog>
</template>
