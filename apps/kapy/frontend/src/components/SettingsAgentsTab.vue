<script setup lang="ts">
/**
 * Kapy Agent preset configuration tab (zero `harness` field — Kaly v3 runs pydantic-ai).
 */
import { ref } from "vue";
import { kapyApi } from "../api/http";
import type {
  AgentResponse,
  MachineProfileResponse,
  ProviderResponse,
} from "../api/types";
import { parseJsonObject, parseJsonObjectArray } from "../utils/helpers";

const props = defineProps<{
  agents: AgentResponse[];
  providers: ProviderResponse[];
  machineProfiles: MachineProfileResponse[];
}>();

const emit = defineEmits<{
  changed: [];
}>();

const name = ref("");
const providerId = ref(props.providers[0]?.id ?? "");
const model = ref("gpt-4o");
const machineProfileId = ref("");
const systemPrompt = ref("");
const toolPolicies = ref("{}");
const mcpServers = ref("[]");
const busy = ref(false);
const errorMsg = ref<string | null>(null);

async function handleCreate(): Promise<void> {
  const chosenProvider = providerId.value || props.providers[0]?.id || "";
  if (!name.value.trim() || !chosenProvider || !model.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.createAgent({
      name: name.value.trim(),
      provider_id: chosenProvider,
      model: model.value.trim(),
      machine_profile_id: machineProfileId.value || null,
      system_prompt: systemPrompt.value,
      tool_policies_json: parseJsonObject(toolPolicies.value, "Tool policies"),
      mcp_servers_json: parseJsonObjectArray(mcpServers.value, "MCP servers"),
    });
    name.value = "";
    systemPrompt.value = "";
    toolPolicies.value = "{}";
    mcpServers.value = "[]";
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to create agent";
  } finally {
    busy.value = false;
  }
}

async function handleDelete(id: string): Promise<void> {
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.deleteAgent(id);
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to delete agent";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="stack-md" data-testid="settings-agents-tab">
    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <form class="card stack-sm" @submit.prevent="handleCreate">
      <h3 style="margin: 0">Create Agent</h3>
      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="agent-name">Name</label>
          <input id="agent-name" v-model="name" class="input" required data-testid="agent-name-input" />
        </div>
        <div class="field" style="flex: 1">
          <label for="agent-provider">Provider</label>
          <select id="agent-provider" v-model="providerId" class="select" required data-testid="agent-provider-select">
            <option value="" disabled>Select provider</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }} ({{ p.kind }})</option>
          </select>
        </div>
        <div class="field" style="flex: 1">
          <label for="agent-model">Model</label>
          <input id="agent-model" v-model="model" class="input mono" required data-testid="agent-model-input" />
        </div>
      </div>

      <div class="field">
        <label for="agent-mp">Default Machine Profile (optional)</label>
        <select id="agent-mp" v-model="machineProfileId" class="select">
          <option value="">None</option>
          <option v-for="mp in machineProfiles" :key="mp.id" :value="mp.id">
            {{ mp.name }} ({{ mp.backend }})
          </option>
        </select>
      </div>

      <div class="field">
        <label for="agent-prompt">System Prompt</label>
        <textarea id="agent-prompt" v-model="systemPrompt" class="textarea" rows="3" />
      </div>

      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="agent-policies">Tool Policies JSON (allow | deny)</label>
          <textarea id="agent-policies" v-model="toolPolicies" class="textarea mono" rows="2" />
        </div>
        <div class="field" style="flex: 1">
          <label for="agent-mcp">Upstream MCP Servers JSON</label>
          <textarea id="agent-mcp" v-model="mcpServers" class="textarea mono" rows="2" />
        </div>
      </div>

      <div>
        <button type="submit" class="btn btn-primary btn-sm" :disabled="busy" data-testid="agent-create-btn">
          {{ busy ? "Saving..." : "Create Agent" }}
        </button>
      </div>
    </form>

    <div class="stack-sm">
      <div v-if="agents.length === 0" class="muted">No agents configured.</div>
      <div
        v-for="a in agents"
        :key="a.id"
        class="card row-wrap"
        style="justify-content: space-between; align-items: center"
      >
        <div>
          <strong>{{ a.name }}</strong>
          <span class="badge badge-info mono" style="margin-left: 6px">{{ a.model }}</span>
          <span class="badge" style="margin-left: 6px">{{ a.status }}</span>
          <div class="muted mono" style="font-size: 11px">
            hash={{ a.active_snapshot_hash.slice(0, 18) }}...
          </div>
        </div>
        <button type="button" class="btn btn-danger-outline btn-sm" :disabled="busy" @click="handleDelete(a.id)">
          Delete
        </button>
      </div>
    </div>
  </div>
</template>
