<script setup lang="ts">
/**
 * Kapy Settings view managing Providers, Tier-1 OpenSOL Machine Profiles, and Agents.
 */
import { onMounted, ref, watch } from "vue";
import { authRevision } from "../api/auth";
import { kapyApi } from "../api/http";
import type {
  AgentResponse,
  MachineProfileResponse,
  OpenSolBackendDescriptor,
  ProviderResponse,
} from "../api/types";
import SettingsAgentsTab from "../components/SettingsAgentsTab.vue";
import SettingsMachineProfilesTab from "../components/SettingsMachineProfilesTab.vue";
import SettingsProvidersTab from "../components/SettingsProvidersTab.vue";

type TabId = "providers" | "machine-profiles" | "agents";

const activeTab = ref<TabId>("providers");
const providers = ref<ProviderResponse[]>([]);
const machineProfiles = ref<MachineProfileResponse[]>([]);
const agents = ref<AgentResponse[]>([]);
const availableBackends = ref<OpenSolBackendDescriptor[]>([]);
const errorMsg = ref<string | null>(null);

async function refresh(): Promise<void> {
  errorMsg.value = null;
  try {
    const [p, mp, a, b] = await Promise.all([
      kapyApi.listProviders(),
      kapyApi.listMachineProfiles(),
      kapyApi.listAgents(),
      kapyApi.listBackends().catch(() => []),
    ]);
    providers.value = p;
    machineProfiles.value = mp;
    agents.value = a;
    availableBackends.value = b;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to load settings";
  }
}

onMounted(() => void refresh());
watch(authRevision, () => void refresh());
</script>

<template>
  <div class="page-container stack-md" data-testid="settings-view">
    <header class="row-wrap" style="justify-content: space-between; align-items: center">
      <h2 style="margin: 0">Settings</h2>
      <div class="row-wrap" style="gap: 6px">
        <button
          type="button"
          class="btn btn-sm"
          :class="activeTab === 'providers' ? 'btn-primary' : ''"
          data-testid="tab-providers"
          @click="activeTab = 'providers'"
        >
          Providers ({{ providers.length }})
        </button>
        <button
          type="button"
          class="btn btn-sm"
          :class="activeTab === 'machine-profiles' ? 'btn-primary' : ''"
          data-testid="tab-machine-profiles"
          @click="activeTab = 'machine-profiles'"
        >
          Machine Profiles ({{ machineProfiles.length }})
        </button>
        <button
          type="button"
          class="btn btn-sm"
          :class="activeTab === 'agents' ? 'btn-primary' : ''"
          data-testid="tab-agents"
          @click="activeTab = 'agents'"
        >
          Agents ({{ agents.length }})
        </button>
      </div>
    </header>

    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <SettingsProvidersTab
      v-if="activeTab === 'providers'"
      :providers="providers"
      @changed="refresh"
    />
    <SettingsMachineProfilesTab
      v-else-if="activeTab === 'machine-profiles'"
      :profiles="machineProfiles"
      :available-backends="availableBackends"
      @changed="refresh"
    />
    <SettingsAgentsTab
      v-else
      :agents="agents"
      :providers="providers"
      :machine-profiles="machineProfiles"
      @changed="refresh"
    />
  </div>
</template>
