<script setup lang="ts">
/**
 * "+ Add Agent Member" modal for `ChannelsView.vue`.
 *
 * Mounted conditionally (`v-if`) so agent selection and error state reset cleanly
 * when closed. Creates an additional `member` `Thread` on the active Channel to
 * upgrade any 1:1 channel to multi-agent `@mention` collaboration (LD-11).
 */
import { ref } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { AgentResponse, Thread } from "../api/types";
import { normalizeHarness } from "../utils/helpers";
import ModalDialog from "./ModalDialog.vue";

const props = defineProps<{
  channelId: string;
  resourceGroupId: string;
  activeAgents: AgentResponse[];
}>();

const emit = defineEmits<{
  close: [];
  added: [thread: Thread];
}>();

const selectedAgentId = ref(props.activeAgents[0]?.id ?? "");
const adding = ref(false);
const errorMessage = ref<string | null>(null);

async function handleSubmit(): Promise<void> {
  if (!selectedAgentId.value) {
    errorMessage.value = "Select an active Agent to add as a channel member.";
    return;
  }
  adding.value = true;
  errorMessage.value = null;
  try {
    const agent = props.activeAgents.find((a) => a.id === selectedAgentId.value);
    const created = await kapyApi.createThread({
      resource_group_id: props.resourceGroupId,
      channel_id: props.channelId,
      channel_role: "member",
      profile_id: selectedAgentId.value,
      harness_config: { type: normalizeHarness(agent?.harness) },
    });
    emit("added", created);
  } catch (err) {
    errorMessage.value = formatApiError(err, "Failed to add agent member");
  } finally {
    adding.value = false;
  }
}
</script>

<template>
  <ModalDialog
    title="Add Agent Member Thread"
    title-id="add-member-modal-title"
    heading-tag="h3"
    test-id="add-member-modal"
    as-form
    form-test-id="add-member-form"
    @close="emit('close')"
    @submit="handleSubmit"
  >
    <p class="muted" style="margin: 0">
      Adds a new <code>member</code> Thread to this Channel, seamlessly enabling multi-agent
      <code>@mention</code> collaboration (LD-11).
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
    <div v-if="errorMessage" class="error-text">{{ errorMessage }}</div>

    <template #footer>
      <button type="button" class="btn" @click="emit('close')">Cancel</button>
      <button
        type="submit"
        class="btn btn-primary"
        :disabled="adding || !selectedAgentId"
        data-testid="add-member-submit-btn"
      >
        {{ adding ? "Adding..." : "Add Member" }}
      </button>
    </template>
  </ModalDialog>
</template>
