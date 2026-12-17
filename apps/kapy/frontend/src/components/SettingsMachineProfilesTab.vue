<script setup lang="ts">
/**
 * Settings tab for managing OpenSOL Machine Profiles (`/api/machine-profiles`).
 *
 * Covers all 6 OpenSOL backends and 7 transport dial modes, validates non-negative
 * integer TTL fields via `parseRequiredNonNegInt`, and emits `deleted` so the parent
 * refreshes Agents whose `machine_profile_id` and `active_snapshot_hash` were updated.
 */
import { ref } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import {
  MACHINE_BACKENDS,
  TRANSPORT_DIAL_MODES,
  type MachineBackend,
  type MachineProfileResponse,
  type TransportDialMode,
} from "../api/types";
import { parseJsonObject, parseRequiredNonNegInt } from "../utils/helpers";

defineProps<{
  machineProfiles: MachineProfileResponse[];
}>();

const emit = defineEmits<{
  created: [profile: MachineProfileResponse];
  updated: [profile: MachineProfileResponse];
  deleted: [profileId: string];
  notice: [message: string];
  error: [message: string];
}>();

const editingProfileId = ref<string | null>(null);
const profName = ref("");
const profBackend = ref<MachineBackend>("docker");
const profDialMode = ref<TransportDialMode>("none");
const profIdleTtl = ref<number | string>(900);
const profMaxKeepAwake = ref<number | string>(3600);
const profConfigText = ref("{}");
const profDefaultSpecText = ref("{}");
const profFormError = ref<string | null>(null);
const profSaving = ref(false);

function resetProfileForm(): void {
  editingProfileId.value = null;
  profName.value = "";
  profBackend.value = "docker";
  profDialMode.value = "none";
  profIdleTtl.value = 900;
  profMaxKeepAwake.value = 3600;
  profConfigText.value = "{}";
  profDefaultSpecText.value = "{}";
  profFormError.value = null;
}

function editProfile(profile: MachineProfileResponse): void {
  editingProfileId.value = profile.id;
  profName.value = profile.name;
  profBackend.value = MACHINE_BACKENDS.includes(profile.backend as MachineBackend)
    ? (profile.backend as MachineBackend)
    : "docker";
  profDialMode.value = TRANSPORT_DIAL_MODES.includes(
    profile.transport_dial_mode as TransportDialMode,
  )
    ? (profile.transport_dial_mode as TransportDialMode)
    : "none";
  profIdleTtl.value = profile.idle_stop_ttl_seconds;
  profMaxKeepAwake.value = profile.max_keep_awake_seconds;
  profConfigText.value = JSON.stringify(profile.config_json ?? {}, null, 2);
  profDefaultSpecText.value = JSON.stringify(profile.default_spec_json ?? {}, null, 2);
  profFormError.value = null;
}

async function submitProfile(): Promise<void> {
  profFormError.value = null;
  if (!profName.value.trim()) {
    profFormError.value = "Profile name is required.";
    return;
  }

  let idleTtlNum: number;
  let maxKeepAwakeNum: number;
  let configJson: Record<string, unknown>;
  let defaultSpecJson: Record<string, unknown>;
  try {
    idleTtlNum = parseRequiredNonNegInt(String(profIdleTtl.value), "idle_stop_ttl_seconds");
    maxKeepAwakeNum = parseRequiredNonNegInt(
      String(profMaxKeepAwake.value),
      "max_keep_awake_seconds",
    );
    configJson = parseJsonObject(profConfigText.value, "config_json");
    defaultSpecJson = parseJsonObject(profDefaultSpecText.value, "default_spec_json");
  } catch (err) {
    profFormError.value = formatApiError(err);
    return;
  }

  profSaving.value = true;
  try {
    const payload = {
      name: profName.value.trim(),
      backend: profBackend.value,
      transport_dial_mode: profDialMode.value,
      idle_stop_ttl_seconds: idleTtlNum,
      max_keep_awake_seconds: maxKeepAwakeNum,
      config_json: configJson,
      default_spec_json: defaultSpecJson,
    };

    if (editingProfileId.value) {
      const updated = await kapyApi.updateMachineProfile(editingProfileId.value, payload);
      emit("updated", updated);
      emit("notice", `Updated machine profile "${updated.name}".`);
      resetProfileForm();
    } else {
      const created = await kapyApi.createMachineProfile(payload);
      emit("created", created);
      emit("notice", `Created machine profile "${created.name}".`);
      resetProfileForm();
    }
  } catch (err) {
    profFormError.value = formatApiError(err, "Failed to save machine profile");
  } finally {
    profSaving.value = false;
  }
}

async function handleDeleteProfile(profile: MachineProfileResponse): Promise<void> {
  try {
    await kapyApi.deleteMachineProfile(profile.id);
    if (editingProfileId.value === profile.id) {
      resetProfileForm();
    }
    emit("deleted", profile.id);
    emit("notice", `Deleted machine profile "${profile.name}".`);
  } catch (err) {
    emit("error", formatApiError(err, "Failed to delete machine profile"));
  }
}
</script>

<template>
  <section class="col" data-testid="machine-profiles-section">
    <div class="panel">
      <div class="panel-header">
        <strong>OpenSOL Machine Profiles</strong>
      </div>
      <div style="overflow-x: auto">
        <table class="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Backend</th>
              <th>Dial Mode</th>
              <th>Idle Stop TTL</th>
              <th>Max Keep-Awake</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="machineProfiles.length === 0">
              <td colspan="6" class="empty-state">No machine profiles configured yet.</td>
            </tr>
            <tr v-for="prof in machineProfiles" :key="prof.id" data-testid="profile-row">
              <td>
                <strong>{{ prof.name }}</strong>
                <div class="muted mono">{{ prof.id }}</div>
              </td>
              <td><span class="badge">{{ prof.backend }}</span></td>
              <td class="mono">{{ prof.transport_dial_mode }}</td>
              <td class="mono">{{ prof.idle_stop_ttl_seconds }}s</td>
              <td class="mono">{{ prof.max_keep_awake_seconds }}s</td>
              <td>
                <div class="row">
                  <button
                    type="button"
                    class="btn btn-sm"
                    data-testid="profile-edit-btn"
                    @click="editProfile(prof)"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm btn-danger-outline"
                    data-testid="profile-delete-btn"
                    @click="handleDeleteProfile(prof)"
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
        <strong>
          {{ editingProfileId ? "Edit Machine Profile" : "Create Machine Profile" }}
        </strong>
        <button
          v-if="editingProfileId"
          type="button"
          class="btn btn-sm"
          @click="resetProfileForm"
        >
          Cancel Edit
        </button>
      </div>
      <form
        class="panel-body col"
        data-testid="profile-form"
        @submit.prevent="submitProfile"
      >
        <div class="form-grid">
          <div class="field">
            <label for="prof-name">Name</label>
            <input
              id="prof-name"
              v-model="profName"
              type="text"
              class="input"
              placeholder="Docker Dev Sandbox"
              data-testid="profile-name-input"
            />
          </div>
          <div class="field">
            <label for="prof-backend">Backend (OpenSOL)</label>
            <select
              id="prof-backend"
              v-model="profBackend"
              class="select mono"
              data-testid="profile-backend-select"
            >
              <option v-for="b in MACHINE_BACKENDS" :key="b" :value="b">{{ b }}</option>
            </select>
          </div>
          <div class="field">
            <label for="prof-dial">transport_dial_mode</label>
            <select
              id="prof-dial"
              v-model="profDialMode"
              class="select mono"
              data-testid="profile-dial-select"
            >
              <option v-for="m in TRANSPORT_DIAL_MODES" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
          <div class="row-wrap">
            <div class="field" style="flex: 1 1 130px">
              <label for="prof-ttl">idle_stop_ttl_seconds</label>
              <input
                id="prof-ttl"
                v-model="profIdleTtl"
                type="number"
                min="0"
                step="1"
                class="input mono"
                data-testid="profile-ttl-input"
              />
            </div>
            <div class="field" style="flex: 1 1 130px">
              <label for="prof-ka">max_keep_awake_seconds</label>
              <input
                id="prof-ka"
                v-model="profMaxKeepAwake"
                type="number"
                min="0"
                step="1"
                class="input mono"
                data-testid="profile-keepawake-input"
              />
            </div>
          </div>
          <div class="field">
            <label for="prof-config-json">config_json</label>
            <textarea
              id="prof-config-json"
              v-model="profConfigText"
              class="textarea code-editor"
              rows="4"
              data-testid="profile-config-textarea"
            />
          </div>
          <div class="field">
            <label for="prof-spec-json">default_spec_json</label>
            <textarea
              id="prof-spec-json"
              v-model="profDefaultSpecText"
              class="textarea code-editor"
              rows="4"
              data-testid="profile-spec-textarea"
            />
          </div>
        </div>

        <div v-if="profFormError" class="error-text" data-testid="profile-form-error">
          {{ profFormError }}
        </div>

        <div class="row">
          <button
            type="submit"
            class="btn btn-primary"
            :disabled="profSaving"
            data-testid="profile-submit-btn"
          >
            {{ editingProfileId ? "Save Machine Profile" : "Create Machine Profile" }}
          </button>
        </div>
      </form>
    </div>
  </section>
</template>
