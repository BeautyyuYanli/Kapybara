<script setup lang="ts">
/**
 * Unified "+ New Channel" modal for `ChannelsView.vue`.
 *
 * Mounted conditionally (`v-if`) so form state initializes cleanly each time it opens.
 * Optionally creates a new `ResourceGroup`, creates a `Channel` with an initial
 * writable workbench user member (`{ actor_kind: "user", actor_id: "chat_user", role: "member" }`)
 * and optional Kapy bookmark `title`, spawns a `Thread` per selected Kapy Agent attached
 * via `channel_memberships`, and patches `default_responder` when exactly 1 Agent is chosen.
 */
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";
import { formatApiError, kapyApi } from "../api/http";
import type { AgentResponse, DispatchPolicy, Thread } from "../api/types";
import { normalizeHarness, parseOptionalNonNegInt } from "../utils/helpers";
import ModalDialog from "./ModalDialog.vue";

const props = defineProps<{
  resourceGroupIds: string[];
  initialRgFilter: string;
  activeAgents: AgentResponse[];
}>();

const emit = defineEmits<{
  close: [];
  created: [channelId: string];
}>();

const rgMode = ref<"new" | "existing">(
  props.resourceGroupIds.length > 0 ? "existing" : "new",
);
const existingRgId = ref(
  props.initialRgFilter !== "all"
    ? props.initialRgFilter
    : (props.resourceGroupIds[0] ?? ""),
);
const namespace = ref("default");
const creditLimit = ref("");
const title = ref("");
const dispatchPolicy = ref<DispatchPolicy>("mention_only");
const selectedAgentIds = ref<string[]>(
  props.activeAgents[0] ? [props.activeAgents[0].id] : [],
);
const creating = ref(false);
const errorMessage = ref<string | null>(null);

const agentsById = computed(() => {
  const map: Record<string, AgentResponse> = {};
  for (const agent of props.activeAgents) {
    map[agent.id] = agent;
  }
  return map;
});

function toggleAgent(agentId: string): void {
  if (selectedAgentIds.value.includes(agentId)) {
    selectedAgentIds.value = selectedAgentIds.value.filter((id) => id !== agentId);
  } else {
    selectedAgentIds.value = [...selectedAgentIds.value, agentId];
  }
}

async function handleSubmit(): Promise<void> {
  errorMessage.value = null;
  let rgId = existingRgId.value.trim();

  if (rgMode.value === "existing" && !rgId) {
    errorMessage.value = "Select an existing ResourceGroup or switch to creating a new one.";
    return;
  }

  let parsedLimit: number | null = null;
  if (rgMode.value === "new") {
    try {
      parsedLimit = parseOptionalNonNegInt(creditLimit.value, "auto_wake_credit_limit");
    } catch (err) {
      errorMessage.value = formatApiError(err);
      return;
    }
  }

  const trimmedTitle = title.value.trim();
  if (trimmedTitle.length > 255) {
    errorMessage.value = "Channel title must be at most 255 characters.";
    return;
  }

  creating.value = true;
  try {
    if (rgMode.value === "new") {
      const rg = await kapyApi.createResourceGroup({
        namespace: namespace.value.trim() || "default",
        ...(parsedLimit !== null ? { auto_wake_credit_limit: parsedLimit } : {}),
      });
      rgId = rg.resource_group_id;
    }

    const channel = await kapyApi.createChannel({
      resource_group_id: rgId,
      ...(trimmedTitle ? { title: trimmedTitle } : {}),
      dispatch_policy: dispatchPolicy.value,
      members: [{ actor_kind: "user", actor_id: "chat_user", role: "member" }],
    });

    const createdThreads: Thread[] = [];
    for (const agentId of selectedAgentIds.value) {
      const agent = agentsById.value[agentId];
      const th = await kapyApi.createThread({
        resource_group_id: rgId,
        profile_id: agentId,
        harness_config: { type: normalizeHarness(agent?.harness) },
        channel_memberships: [
          { channel_id: channel.channel_id, role: "member", auto_wake: true },
        ],
      });
      createdThreads.push(th);
    }

    if (createdThreads.length === 1) {
      await kapyApi.patchChannel(channel.channel_id, {
        default_responder: createdThreads[0].thread_id,
      });
    }

    emit("created", channel.channel_id);
  } catch (err) {
    errorMessage.value = formatApiError(err, "Failed to create channel");
  } finally {
    creating.value = false;
  }
}
</script>

<template>
  <ModalDialog
    title="New Channel"
    title-id="new-channel-modal-title"
    test-id="new-channel-modal"
    as-form
    form-test-id="new-channel-form"
    @close="emit('close')"
    @submit="handleSubmit"
  >
    <div class="row">
      <label class="checkbox-row">
        <input
          v-model="rgMode"
          type="radio"
          value="new"
          data-testid="new-channel-rg-mode-new"
        />
        Create new ResourceGroup
      </label>
      <label class="checkbox-row">
        <input
          v-model="rgMode"
          type="radio"
          value="existing"
          :disabled="resourceGroupIds.length === 0"
          data-testid="new-channel-rg-mode-existing"
        />
        Use existing ResourceGroup
      </label>
    </div>

    <div v-if="rgMode === 'existing'" class="field">
      <label for="new-ch-existing-rg">Existing ResourceGroup</label>
      <select
        id="new-ch-existing-rg"
        v-model="existingRgId"
        class="select mono"
        data-testid="new-channel-existing-rg-select"
      >
        <option v-for="rgId in resourceGroupIds" :key="rgId" :value="rgId">
          {{ rgId }}
        </option>
      </select>
    </div>

    <div v-else class="form-grid">
      <div class="field">
        <label for="new-rg-ns">Namespace</label>
        <input
          id="new-rg-ns"
          v-model="namespace"
          type="text"
          class="input mono"
          placeholder="default"
        />
      </div>
      <div class="field">
        <label for="new-rg-limit">auto_wake_credit_limit (optional)</label>
        <input
          id="new-rg-limit"
          v-model="creditLimit"
          type="text"
          class="input mono"
          placeholder="blank = unlimited"
        />
      </div>
    </div>

    <div class="form-grid">
      <div class="field">
        <label for="new-ch-title">Channel Title (Kapy bookmark)</label>
        <input
          id="new-ch-title"
          v-model="title"
          type="text"
          class="input"
          maxlength="255"
          placeholder="e.g., Backend Triage"
          data-testid="new-channel-title-input"
        />
      </div>
      <div class="field">
        <label for="new-ch-policy">dispatch_policy</label>
        <select
          id="new-ch-policy"
          v-model="dispatchPolicy"
          class="select"
          data-testid="new-channel-policy-select"
        >
          <option value="mention_only">mention_only</option>
          <option value="moderator">moderator</option>
          <option value="broadcast">broadcast</option>
        </select>
      </div>
    </div>

    <div class="field">
      <label>Initial Member Agents (creates 1 Thread per selected Agent)</label>
      <div v-if="activeAgents.length === 0" class="muted">
        No active Agents configured yet. You can create Agents in
        <RouterLink to="/settings">Settings</RouterLink>.
      </div>
      <div v-else class="col" style="gap: 4px">
        <label v-for="agent in activeAgents" :key="agent.id" class="checkbox-row">
          <input
            type="checkbox"
            :checked="selectedAgentIds.includes(agent.id)"
            data-testid="new-channel-agent-checkbox"
            @change="toggleAgent(agent.id)"
          />
          <span>
            <strong>{{ agent.name }}</strong>
            <span class="muted mono">({{ agent.model }} · {{ agent.harness }})</span>
          </span>
        </label>
      </div>
    </div>

    <div v-if="errorMessage" class="error-text">{{ errorMessage }}</div>

    <template #footer>
      <button type="button" class="btn" @click="emit('close')">Cancel</button>
      <button
        type="submit"
        class="btn btn-primary"
        :disabled="creating"
        data-testid="new-channel-submit-btn"
      >
        {{ creating ? "Creating..." : "Create Channel" }}
      </button>
    </template>
  </ModalDialog>
</template>
