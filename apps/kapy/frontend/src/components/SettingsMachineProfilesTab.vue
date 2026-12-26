<script setup lang="ts">
/**
 * Tier-1 OpenSOL Machine Profile management tab (zero daemon_dial fields).
 */
import { computed, ref } from "vue";
import { kapyApi } from "../api/http";
import type {
  MachineProfileResponse,
  OpenSolBackendDescriptor,
  OwnershipMode,
} from "../api/types";
import {
  collectBackendOptions,
  parseJsonObject,
  parseRequiredNonNegInt,
} from "../utils/helpers";

const props = defineProps<{
  profiles: MachineProfileResponse[];
  availableBackends: OpenSolBackendDescriptor[];
}>();

const emit = defineEmits<{
  changed: [];
}>();

const name = ref("");
const backend = ref("local");
const ownershipMode = ref<OwnershipMode>("managed");
const opensolConfig = ref("{}");
const sandboxSpec = ref("{}");
const idleStopTtl = ref("900");
const maxKeepAwake = ref("3600");
const busy = ref(false);
const errorMsg = ref<string | null>(null);

const backendOptions = computed(() =>
  collectBackendOptions(props.availableBackends, props.profiles, backend.value),
);

async function handleCreate(): Promise<void> {
  if (!name.value.trim() || !backend.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.createMachineProfile({
      name: name.value.trim(),
      backend: backend.value.trim(),
      ownership_mode: ownershipMode.value,
      opensol_config_json: parseJsonObject(opensolConfig.value, "OpenSOL config"),
      default_sandbox_spec_json: parseJsonObject(sandboxSpec.value, "Default sandbox spec"),
      idle_stop_ttl_seconds: parseRequiredNonNegInt(idleStopTtl.value, "Idle stop TTL"),
      max_keep_awake_seconds: parseRequiredNonNegInt(maxKeepAwake.value, "Max keep-awake"),
    });
    name.value = "";
    opensolConfig.value = "{}";
    sandboxSpec.value = "{}";
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to create machine profile";
  } finally {
    busy.value = false;
  }
}

async function handleDelete(id: string): Promise<void> {
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.deleteMachineProfile(id);
    emit("changed");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to delete machine profile";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="stack-md" data-testid="settings-machine-profiles-tab">
    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <form class="card stack-sm" @submit.prevent="handleCreate">
      <h3 style="margin: 0">Add Tier-1 OpenSOL Machine Profile</h3>
      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="mp-name">Profile Name</label>
          <input id="mp-name" v-model="name" class="input" required data-testid="mp-name-input" />
        </div>
        <div class="field" style="width: 180px">
          <label for="mp-backend">OpenSOL Backend</label>
          <select
            v-if="backendOptions.length > 0"
            id="mp-backend"
            v-model="backend"
            class="select mono"
            data-testid="mp-backend-input"
          >
            <option v-for="b in backendOptions" :key="b" :value="b">{{ b }}</option>
          </select>
          <input
            v-else
            id="mp-backend"
            v-model="backend"
            class="input mono"
            required
            data-testid="mp-backend-input"
          />
        </div>
        <div class="field" style="width: 150px">
          <label for="mp-ownership">Ownership</label>
          <select id="mp-ownership" v-model="ownershipMode" class="select">
            <option value="managed">managed</option>
            <option value="attached">attached</option>
          </select>
        </div>
      </div>

      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="flex: 1">
          <label for="mp-opensol-cfg">OpenSOL Config JSON</label>
          <textarea id="mp-opensol-cfg" v-model="opensolConfig" class="textarea mono" rows="2" />
        </div>
        <div class="field" style="flex: 1">
          <label for="mp-sandbox-spec">Default Sandbox Spec JSON</label>
          <textarea id="mp-sandbox-spec" v-model="sandboxSpec" class="textarea mono" rows="2" />
        </div>
      </div>

      <div class="row-wrap" style="gap: 10px">
        <div class="field" style="width: 170px">
          <label for="mp-idle-ttl">Idle Stop TTL (s)</label>
          <input id="mp-idle-ttl" v-model="idleStopTtl" class="input mono" />
        </div>
        <div class="field" style="width: 170px">
          <label for="mp-keep-awake">Max Keep-Awake (s)</label>
          <input id="mp-keep-awake" v-model="maxKeepAwake" class="input mono" />
        </div>
      </div>

      <div>
        <button type="submit" class="btn btn-primary btn-sm" :disabled="busy" data-testid="mp-create-btn">
          {{ busy ? "Saving..." : "Create Machine Profile" }}
        </button>
      </div>
    </form>

    <div class="stack-sm">
      <div v-if="profiles.length === 0" class="muted">No machine profiles configured.</div>
      <div
        v-for="mp in profiles"
        :key="mp.id"
        class="card row-wrap"
        style="justify-content: space-between; align-items: center"
      >
        <div>
          <strong>{{ mp.name }}</strong>
          <span class="badge badge-info mono" style="margin-left: 6px">{{ mp.backend }}</span>
          <span class="badge" style="margin-left: 6px">{{ mp.ownership_mode }}</span>
          <div class="muted mono" style="font-size: 11.5px">
            idle_stop={{ mp.idle_stop_ttl_seconds }}s · max_keep_awake={{ mp.max_keep_awake_seconds }}s
          </div>
        </div>
        <button type="button" class="btn btn-danger-outline btn-sm" :disabled="busy" @click="handleDelete(mp.id)">
          Delete
        </button>
      </div>
    </div>
  </div>
</template>
