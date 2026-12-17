<script setup lang="ts">
/**
 * Kapy Settings view (`/settings`) coordinating Kapy's independent config CRUD tabs:
 * Providers (`SettingsProvidersTab`), Machine Profiles (`SettingsMachineProfilesTab`),
 * and Agents (`SettingsAgentsTab`).
 */
import { onMounted, ref, watch } from "vue";
import { authRevision } from "../api/auth";
import { formatApiError, kapyApi } from "../api/http";
import type {
  AgentResponse,
  MachineProfileResponse,
  OpenSolBackendDescriptor,
  ProviderResponse,
} from "../api/types";
import SettingsAgentsTab from "../components/SettingsAgentsTab.vue";
import SettingsMachineProfilesTab from "../components/SettingsMachineProfilesTab.vue";
import SettingsProvidersTab from "../components/SettingsProvidersTab.vue";

type SettingsTab = "providers" | "machine-profiles" | "agents";

const activeTab = ref<SettingsTab>("providers");
const providers = ref<ProviderResponse[]>([]);
const machineProfiles = ref<MachineProfileResponse[]>([]);
const machineBackends = ref<OpenSolBackendDescriptor[]>([]);
const agents = ref<AgentResponse[]>([]);

const loading = ref(false);
const pageError = ref<string | null>(null);
const pageNotice = ref<string | null>(null);

async function loadAll(): Promise<void> {
  loading.value = true;
  pageError.value = null;
  try {
    const [provs, profs, agts, backends] = await Promise.all([
      kapyApi.listProviders(),
      kapyApi.listMachineProfiles(),
      kapyApi.listAgents(),
      kapyApi.listMachineBackends().catch(() => [] as OpenSolBackendDescriptor[]),
    ]);
    providers.value = provs;
    machineProfiles.value = profs;
    agents.value = agts;
    machineBackends.value = backends;
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to load settings");
  } finally {
    loading.value = false;
  }
}

onMounted(() => {
  void loadAll();
});

watch(authRevision, () => {
  void loadAll();
});

function showNotice(message: string): void {
  pageError.value = null;
  pageNotice.value = message;
}

function showError(message: string): void {
  pageNotice.value = null;
  pageError.value = message;
}

function handleProviderCreated(created: ProviderResponse): void {
  providers.value = [...providers.value, created];
}

function handleProviderUpdated(updated: ProviderResponse): void {
  providers.value = providers.value.map((p) => (p.id === updated.id ? updated : p));
}

function handleProviderDeleted(providerId: string): void {
  providers.value = providers.value.filter((p) => p.id !== providerId);
}

function handleProfileCreated(created: MachineProfileResponse): void {
  machineProfiles.value = [...machineProfiles.value, created];
}

function handleProfileUpdated(updated: MachineProfileResponse): void {
  machineProfiles.value = machineProfiles.value.map((p) => (p.id === updated.id ? updated : p));
}

async function handleProfileDeleted(profileId: string): Promise<void> {
  machineProfiles.value = machineProfiles.value.filter((p) => p.id !== profileId);
  // Deleting a machine profile clears `machine_profile_id` and refreshes snapshot hashes on agents.
  try {
    agents.value = await kapyApi.listAgents();
  } catch (err) {
    showError(formatApiError(err, "Failed to refresh agents after profile delete"));
  }
}

function handleAgentCreated(created: AgentResponse): void {
  agents.value = [...agents.value, created];
}

function handleAgentUpdated(updated: AgentResponse): void {
  agents.value = agents.value.map((a) => (a.id === updated.id ? updated : a));
}

function handleAgentDeleted(agentId: string): void {
  agents.value = agents.value.filter((a) => a.id !== agentId);
}
</script>

<template>
  <div class="page-scroll" data-testid="settings-view">
    <div class="page-header">
      <div>
        <h1>Kapy Settings</h1>
        <p class="muted" style="margin: 2px 0 0">
          Manage Kapy's independent configuration catalog (Providers, OpenSOL Machine Profiles,
          and Agent presets).
        </p>
      </div>
      <button type="button" class="btn btn-sm" :disabled="loading" @click="loadAll">
        Refresh All
      </button>
    </div>

    <div v-if="pageError" class="banner banner-danger" data-testid="settings-error">
      <span>{{ pageError }}</span>
      <button type="button" class="btn btn-sm" @click="pageError = null">Dismiss</button>
    </div>

    <div v-if="pageNotice" class="banner banner-info" data-testid="settings-notice">
      <span>{{ pageNotice }}</span>
      <button type="button" class="btn btn-sm" @click="pageNotice = null">Dismiss</button>
    </div>

    <div class="tabs" role="tablist">
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :class="{ active: activeTab === 'providers' }"
        :aria-selected="activeTab === 'providers'"
        data-testid="tab-providers"
        @click="activeTab = 'providers'"
      >
        Providers ({{ providers.length }})
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :class="{ active: activeTab === 'machine-profiles' }"
        :aria-selected="activeTab === 'machine-profiles'"
        data-testid="tab-machine-profiles"
        @click="activeTab = 'machine-profiles'"
      >
        Machine Profiles ({{ machineProfiles.length }})
      </button>
      <button
        type="button"
        role="tab"
        class="tab-btn"
        :class="{ active: activeTab === 'agents' }"
        :aria-selected="activeTab === 'agents'"
        data-testid="tab-agents"
        @click="activeTab = 'agents'"
      >
        Agents ({{ agents.length }})
      </button>
    </div>

    <SettingsProvidersTab
      v-if="activeTab === 'providers'"
      :providers="providers"
      @created="handleProviderCreated"
      @updated="handleProviderUpdated"
      @deleted="handleProviderDeleted"
      @notice="showNotice"
      @error="showError"
    />

    <SettingsMachineProfilesTab
      v-if="activeTab === 'machine-profiles'"
      :machine-profiles="machineProfiles"
      :available-backends="machineBackends"
      @created="handleProfileCreated"
      @updated="handleProfileUpdated"
      @deleted="handleProfileDeleted"
      @notice="showNotice"
      @error="showError"
    />

    <SettingsAgentsTab
      v-if="activeTab === 'agents'"
      :agents="agents"
      :providers="providers"
      :machine-profiles="machineProfiles"
      @created="handleAgentCreated"
      @updated="handleAgentUpdated"
      @deleted="handleAgentDeleted"
      @notice="showNotice"
      @error="showError"
    />
  </div>
</template>
