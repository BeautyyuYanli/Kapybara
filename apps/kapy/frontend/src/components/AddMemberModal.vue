<script setup lang="ts">
import { ref } from "vue";
import type { AgentResponse } from "../api/types";
import ModalDialog from "./ModalDialog.vue";

const props = defineProps<{
  agents: AgentResponse[];
  busy?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  add: [payload: { agent_id: string; display_name?: string; auto_wake: boolean }];
}>();

const activeAgents = props.agents.filter((a) => a.status === "active");
const selectedAgentId = ref(activeAgents[0]?.id ?? "");
const displayName = ref("");
const autoWake = ref(true);

function handleSubmit(): void {
  if (!selectedAgentId.value) return;
  emit("add", {
    agent_id: selectedAgentId.value,
    display_name: displayName.value.trim() || undefined,
    auto_wake: autoWake.value,
  });
}
</script>

<template>
  <ModalDialog
    title="Add Agent to Room"
    title-id="add-member-title"
    test-id="add-member-modal"
    as-form
    @close="emit('close')"
    @submit="handleSubmit"
  >
    <div class="field">
      <label for="add-member-agent">Agent</label>
      <select
        id="add-member-agent"
        v-model="selectedAgentId"
        class="select"
        required
        data-testid="add-member-agent-select"
      >
        <option value="" disabled>Select an active agent</option>
        <option
          v-for="agent in agents.filter((a) => a.status === 'active')"
          :key="agent.id"
          :value="agent.id"
        >
          {{ agent.name }} ({{ agent.model }})
        </option>
      </select>
    </div>

    <div class="field">
      <label for="add-member-name">Display Name (optional)</label>
      <input
        id="add-member-name"
        v-model="displayName"
        class="input"
        placeholder="Defaults to agent name"
      />
    </div>

    <label class="row-wrap" style="gap: 8px; cursor: pointer">
      <input v-model="autoWake" type="checkbox" />
      <span>Allow host auto-wake on @mentions / broadcast</span>
    </label>

    <template #footer>
      <button type="button" class="btn" @click="emit('close')">Cancel</button>
      <button
        type="submit"
        class="btn btn-primary"
        :disabled="busy || !selectedAgentId"
        data-testid="add-member-submit"
      >
        {{ busy ? "Adding..." : "Add Agent" }}
      </button>
    </template>
  </ModalDialog>
</template>
