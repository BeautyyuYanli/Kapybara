<script setup lang="ts">
/**
 * Settings tab for managing Kapy Agent presets (`/api/agents`).
 *
 * Displays deterministic `active_snapshot_hash` values, reconciles selected
 * provider/machine-profile IDs when parent lists change, and sends explicit
 * `machine_profile_id: null` on PATCH when `(None)` is selected.
 */
import { computed, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import {
  AGENT_HARNESSES,
  type AgentCreate,
  type AgentHarness,
  type AgentResponse,
  type AgentStatus,
  type AgentUpdate,
  type MachineProfileResponse,
  type ProviderResponse,
} from "../api/types";
import {
  normalizeHarness,
  parseJsonObject,
  parseJsonObjectArray,
} from "../utils/helpers";

const props = defineProps<{
  agents: AgentResponse[];
  providers: ProviderResponse[];
  machineProfiles: MachineProfileResponse[];
}>();

const emit = defineEmits<{
  created: [agent: AgentResponse];
  updated: [agent: AgentResponse];
  deleted: [agentId: string];
  notice: [message: string];
  error: [message: string];
}>();

const editingAgentId = ref<string | null>(null);
const agentName = ref("");
const agentProviderId = ref(props.providers[0]?.id ?? "");
const agentModel = ref("");
const agentHarness = ref<AgentHarness>("pydantic_ai");
const agentMachineProfileId = ref("");
const agentSystemPrompt = ref("");
const agentToolPoliciesText = ref("{}");
const agentMcpServersText = ref("[]");
const agentStatus = ref<AgentStatus>("active");
const agentFormError = ref<string | null>(null);
const agentSaving = ref(false);

const providersById = computed(() => {
  const map: Record<string, ProviderResponse> = {};
  for (const p of props.providers) {
    map[p.id] = p;
  }
  return map;
});

const profilesById = computed(() => {
  const map: Record<string, MachineProfileResponse> = {};
  for (const p of props.machineProfiles) {
    map[p.id] = p;
  }
  return map;
});

watch(
  () => props.providers,
  (nextProvs) => {
    if (!nextProvs.some((p) => p.id === agentProviderId.value)) {
      agentProviderId.value = nextProvs[0]?.id ?? "";
    }
  },
  { immediate: true },
);

watch(
  () => props.machineProfiles,
  (nextProfs) => {
    if (
      agentMachineProfileId.value &&
      !nextProfs.some((p) => p.id === agentMachineProfileId.value)
    ) {
      agentMachineProfileId.value = "";
    }
  },
);

function resetAgentForm(): void {
  editingAgentId.value = null;
  agentName.value = "";
  agentProviderId.value = props.providers[0]?.id ?? "";
  agentModel.value = "";
  agentHarness.value = "pydantic_ai";
  agentMachineProfileId.value = "";
  agentSystemPrompt.value = "";
  agentToolPoliciesText.value = "{}";
  agentMcpServersText.value = "[]";
  agentStatus.value = "active";
  agentFormError.value = null;
}

function editAgent(agent: AgentResponse): void {
  editingAgentId.value = agent.id;
  agentName.value = agent.name;
  agentProviderId.value = agent.provider_id;
  agentModel.value = agent.model;
  agentHarness.value = normalizeHarness(agent.harness);
  agentMachineProfileId.value = agent.machine_profile_id ?? "";
  agentSystemPrompt.value = agent.system_prompt ?? "";
  agentToolPoliciesText.value = JSON.stringify(agent.tool_policies_json ?? {}, null, 2);
  agentMcpServersText.value = JSON.stringify(agent.mcp_servers_json ?? [], null, 2);
  agentStatus.value = agent.status === "archived" ? "archived" : "active";
  agentFormError.value = null;
}

async function submitAgent(): Promise<void> {
  agentFormError.value = null;
  if (!agentName.value.trim() || !agentProviderId.value || !agentModel.value.trim()) {
    agentFormError.value = "Name, Provider, and Model are required.";
    return;
  }

  let toolPolicies: Record<string, unknown>;
  let mcpServers: Record<string, unknown>[];
  try {
    toolPolicies = parseJsonObject(agentToolPoliciesText.value, "tool_policies_json");
    mcpServers = parseJsonObjectArray(agentMcpServersText.value, "mcp_servers_json");
  } catch (err) {
    agentFormError.value = formatApiError(err);
    return;
  }

  const sharedPayload: AgentCreate & AgentUpdate = {
    name: agentName.value.trim(),
    provider_id: agentProviderId.value,
    model: agentModel.value.trim(),
    harness: agentHarness.value,
    machine_profile_id: agentMachineProfileId.value.trim()
      ? agentMachineProfileId.value.trim()
      : null,
    system_prompt: agentSystemPrompt.value,
    tool_policies_json: toolPolicies,
    mcp_servers_json: mcpServers,
    status: agentStatus.value,
  };

  agentSaving.value = true;
  try {
    if (editingAgentId.value) {
      const updated = await kapyApi.updateAgent(editingAgentId.value, sharedPayload);
      emit("updated", updated);
      emit(
        "notice",
        `Updated agent "${updated.name}" (snapshot ${updated.active_snapshot_hash.slice(0, 12)}).`,
      );
      resetAgentForm();
    } else {
      const created = await kapyApi.createAgent(sharedPayload);
      emit("created", created);
      emit("notice", `Created agent "${created.name}".`);
      resetAgentForm();
    }
  } catch (err) {
    agentFormError.value = formatApiError(err, "Failed to save agent");
  } finally {
    agentSaving.value = false;
  }
}

async function handleDeleteAgent(agent: AgentResponse): Promise<void> {
  try {
    await kapyApi.deleteAgent(agent.id);
    if (editingAgentId.value === agent.id) {
      resetAgentForm();
    }
    emit("deleted", agent.id);
    emit("notice", `Deleted agent "${agent.name}".`);
  } catch (err) {
    emit("error", formatApiError(err, "Failed to delete agent"));
  }
}
</script>

<template>
  <section class="col" data-testid="agents-section">
    <div class="panel">
      <div class="panel-header">
        <strong>Configured Agents</strong>
      </div>
      <div style="overflow-x: auto">
        <table class="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Status</th>
              <th>Harness</th>
              <th>Provider &amp; Model</th>
              <th>Machine Profile</th>
              <th>active_snapshot_hash</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="agents.length === 0">
              <td colspan="7" class="empty-state">No agents configured yet.</td>
            </tr>
            <tr v-for="agent in agents" :key="agent.id" data-testid="agent-row">
              <td>
                <strong>{{ agent.name }}</strong>
                <div class="muted mono">{{ agent.id }}</div>
              </td>
              <td>
                <span
                  class="badge"
                  :class="agent.status === 'active' ? 'badge-ok' : 'badge-danger'"
                >
                  {{ agent.status }}
                </span>
              </td>
              <td class="mono">{{ agent.harness }}</td>
              <td>
                <div>{{ providersById[agent.provider_id]?.name || agent.provider_id }}</div>
                <div class="muted mono">{{ agent.model }}</div>
              </td>
              <td>
                {{
                  agent.machine_profile_id
                    ? profilesById[agent.machine_profile_id]?.name || agent.machine_profile_id
                    : "(None)"
                }}
              </td>
              <td
                class="mono truncate-cell"
                :title="agent.active_snapshot_hash"
                data-testid="agent-hash"
              >
                {{ agent.active_snapshot_hash }}
              </td>
              <td>
                <div class="row">
                  <button
                    type="button"
                    class="btn btn-sm"
                    data-testid="agent-edit-btn"
                    @click="editAgent(agent)"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm btn-danger-outline"
                    data-testid="agent-delete-btn"
                    @click="handleDeleteAgent(agent)"
                  >
                    Delete
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <div class="panel-header">
        <strong>{{ editingAgentId ? "Edit Agent" : "Create Agent" }}</strong>
        <button
          v-if="editingAgentId"
          type="button"
          class="btn btn-sm"
          @click="resetAgentForm"
        >
          Cancel Edit
        </button>
      </div>
      <form
        class="panel-body col"
        data-testid="agent-form"
        @submit.prevent="submitAgent"
      >
        <div class="form-grid">
          <div class="field">
            <label for="agent-name">Name</label>
            <input
              id="agent-name"
              v-model="agentName"
              type="text"
              class="input"
              placeholder="Code Reviewer"
              data-testid="agent-name-input"
            />
          </div>

          <div class="field">
            <label for="agent-provider">Provider</label>
            <select
              id="agent-provider"
              v-model="agentProviderId"
              class="select"
              data-testid="agent-provider-select"
            >
              <option value="" disabled>Select provider...</option>
              <option v-for="p in providers" :key="p.id" :value="p.id">
                {{ p.name }} ({{ p.kind }})
              </option>
            </select>
          </div>

          <div class="field">
            <label for="agent-model">Model</label>
            <input
              id="agent-model"
              v-model="agentModel"
              type="text"
              class="input mono"
              placeholder="gpt-4.1 | claude-sonnet-4-5"
              data-testid="agent-model-input"
            />
          </div>

          <div class="field">
            <label for="agent-harness">Harness</label>
            <select
              id="agent-harness"
              v-model="agentHarness"
              class="select mono"
              data-testid="agent-harness-select"
            >
              <option v-for="h in AGENT_HARNESSES" :key="h" :value="h">{{ h }}</option>
            </select>
          </div>

          <div class="field">
            <label for="agent-profile">Machine Profile (optional)</label>
            <select
              id="agent-profile"
              v-model="agentMachineProfileId"
              class="select"
              data-testid="agent-profile-select"
            >
              <option value="">(None)</option>
              <option v-for="p in machineProfiles" :key="p.id" :value="p.id">
                {{ p.name }} ({{ p.backend }})
              </option>
            </select>
          </div>

          <div class="field">
            <label for="agent-status">Status</label>
            <select
              id="agent-status"
              v-model="agentStatus"
              class="select mono"
              data-testid="agent-status-select"
            >
              <option value="active">active</option>
              <option value="archived">archived</option>
            </select>
          </div>

          <div class="field form-grid-full">
            <label for="agent-prompt">System Prompt</label>
            <textarea
              id="agent-prompt"
              v-model="agentSystemPrompt"
              class="textarea"
              rows="3"
              placeholder="Instructions for this Agent..."
              data-testid="agent-prompt-textarea"
            />
          </div>

          <div class="field">
            <label for="agent-tool-policies">tool_policies_json (JSON object)</label>
            <textarea
              id="agent-tool-policies"
              v-model="agentToolPoliciesText"
              class="textarea code-editor"
              rows="3"
              data-testid="agent-tool-policies-textarea"
            />
          </div>

          <div class="field">
            <label for="agent-mcp-servers">mcp_servers_json (JSON array)</label>
            <textarea
              id="agent-mcp-servers"
              v-model="agentMcpServersText"
              class="textarea code-editor"
              rows="3"
              data-testid="agent-mcp-servers-textarea"
            />
          </div>
        </div>

        <div v-if="agentFormError" class="error-text" data-testid="agent-form-error">
          {{ agentFormError }}
        </div>

        <div class="row">
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="agentSaving"
            data-testid="agent-submit-btn"
          >
            {{ editingAgentId ? "Save Agent" : "Create Agent" }}
          </button>
        </div>
      </form>
    </div>
  </section>
</template>
