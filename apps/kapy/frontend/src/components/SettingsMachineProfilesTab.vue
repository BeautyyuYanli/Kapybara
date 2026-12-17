<script setup lang="ts">
/**
 * Settings tab for managing three-part orthogonal OpenSOL Machine Profiles (`/api/machine-profiles`).
 *
 * Discovers available OpenSOL backends dynamically via `GET /api/machine-backends`
 * (zero hardcoded backend enum), supports `ownership_mode` (`managed | attached`),
 * OpenSOL config/spec/composition JSON sections, and orthogonal `daemon_dial_json`
 * (`none | local_uds | direct_http | opensol_expose | ssh_forward`, zero Landlock).
 */
import { computed, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import {
  DAEMON_DIAL_MODES,
  OWNERSHIP_MODES,
  type DaemonDialConfig,
  type DaemonDialMode,
  type MachineProfileResponse,
  type OpenSolBackendDescriptor,
  type OwnershipMode,
} from "../api/types";
import {
  collectBackendOptions,
  parseJsonObject,
  parseRequiredNonNegInt,
} from "../utils/helpers";

const props = defineProps<{
  machineProfiles: MachineProfileResponse[];
  availableBackends?: OpenSolBackendDescriptor[];
}>();

const emit = defineEmits<{
  created: [profile: MachineProfileResponse];
  updated: [profile: MachineProfileResponse];
  deleted: [profileId: string];
  notice: [message: string];
  error: [message: string];
}>();

const backendOptions = computed<string[]>(() =>
  collectBackendOptions(props.availableBackends, props.machineProfiles, profBackend.value),
);

const editingProfileId = ref<string | null>(null);
const profName = ref("");
const profBackend = ref<string>(props.availableBackends?.[0]?.backend ?? "local");
const profBackendTouched = ref(false);
const profOwnershipMode = ref<OwnershipMode>("managed");

watch(
  () => props.availableBackends,
  (next) => {
    if (
      !editingProfileId.value &&
      !profBackendTouched.value &&
      next &&
      next.length > 0 &&
      next[0]?.backend
    ) {
      profBackend.value = next[0].backend;
    }
  },
  { immediate: true },
);
const profDialMode = ref<DaemonDialMode>("none");
const profDaemonDialExtraText = ref("{}");
const profIdleTtl = ref<number | string>(900);
const profMaxKeepAwake = ref<number | string>(3600);
const profOpensolConfigText = ref("{}");
const profDefaultSpecText = ref("{}");
const profConnConfigText = ref("");
const profPmConfigText = ref("");
const profFormError = ref<string | null>(null);
const profSaving = ref(false);

function resetProfileForm(): void {
  editingProfileId.value = null;
  profName.value = "";
  profBackend.value = props.availableBackends?.[0]?.backend ?? "local";
  profBackendTouched.value = false;
  profOwnershipMode.value = "managed";
  profDialMode.value = "none";
  profDaemonDialExtraText.value = "{}";
  profIdleTtl.value = 900;
  profMaxKeepAwake.value = 3600;
  profOpensolConfigText.value = "{}";
  profDefaultSpecText.value = "{}";
  profConnConfigText.value = "";
  profPmConfigText.value = "";
  profFormError.value = null;
}

function editProfile(profile: MachineProfileResponse): void {
  editingProfileId.value = profile.id;
  profName.value = profile.name;
  profBackend.value = profile.backend || "local";
  profOwnershipMode.value =
    profile.ownership_mode === "attached" ? "attached" : "managed";
  const dial = profile.daemon_dial_json ?? { mode: "none" };
  profDialMode.value = DAEMON_DIAL_MODES.includes(dial.mode as DaemonDialMode)
    ? (dial.mode as DaemonDialMode)
    : "none";
  const { mode: _mode, ...dialRest } = dial;
  profDaemonDialExtraText.value = JSON.stringify(dialRest, null, 2);
  profIdleTtl.value = profile.idle_stop_ttl_seconds;
  profMaxKeepAwake.value = profile.max_keep_awake_seconds;
  profOpensolConfigText.value = JSON.stringify(profile.opensol_config_json ?? {}, null, 2);
  profDefaultSpecText.value = JSON.stringify(profile.default_sandbox_spec_json ?? {}, null, 2);
  profConnConfigText.value = profile.opensol_connection_config_json
    ? JSON.stringify(profile.opensol_connection_config_json, null, 2)
    : "";
  profPmConfigText.value = profile.opensol_process_manager_config_json
    ? JSON.stringify(profile.opensol_process_manager_config_json, null, 2)
    : "";
  profFormError.value = null;
}

function parseOptionalJsonObject(
  raw: string,
  fieldName: string,
): Record<string, unknown> | null {
  if (!raw.trim()) {
    return null;
  }
  return parseJsonObject(raw, fieldName);
}

async function submitProfile(): Promise<void> {
  profFormError.value = null;
  if (!profName.value.trim()) {
    profFormError.value = "Profile name is required.";
    return;
  }
  if (!profBackend.value.trim()) {
    profFormError.value = "OpenSOL backend name is required.";
    return;
  }

  let idleTtlNum: number;
  let maxKeepAwakeNum: number;
  let opensolConfigJson: Record<string, unknown>;
  let defaultSpecJson: Record<string, unknown>;
  let connConfigJson: Record<string, unknown> | null;
  let pmConfigJson: Record<string, unknown> | null;
  let dialExtra: Record<string, unknown>;
  try {
    idleTtlNum = parseRequiredNonNegInt(String(profIdleTtl.value), "idle_stop_ttl_seconds");
    maxKeepAwakeNum = parseRequiredNonNegInt(
      String(profMaxKeepAwake.value),
      "max_keep_awake_seconds",
    );
    opensolConfigJson = parseJsonObject(profOpensolConfigText.value, "opensol_config_json");
    defaultSpecJson = parseJsonObject(profDefaultSpecText.value, "default_sandbox_spec_json");
    connConfigJson = parseOptionalJsonObject(
      profConnConfigText.value,
      "opensol_connection_config_json",
    );
    pmConfigJson = parseOptionalJsonObject(
      profPmConfigText.value,
      "opensol_process_manager_config_json",
    );
    dialExtra = parseJsonObject(profDaemonDialExtraText.value, "daemon_dial_json");
  } catch (err) {
    profFormError.value = formatApiError(err);
    return;
  }

  const daemonDial: DaemonDialConfig = {
    ...(dialExtra as Partial<DaemonDialConfig>),
    mode: profDialMode.value,
  };

  profSaving.value = true;
  try {
    const payload = {
      name: profName.value.trim(),
      backend: profBackend.value.trim(),
      ownership_mode: profOwnershipMode.value,
      opensol_config_json: opensolConfigJson,
      default_sandbox_spec_json: defaultSpecJson,
      opensol_connection_config_json: connConfigJson,
      opensol_process_manager_config_json: pmConfigJson,
      daemon_dial_json: daemonDial,
      idle_stop_ttl_seconds: idleTtlNum,
      max_keep_awake_seconds: maxKeepAwakeNum,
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
        <span class="muted mono" data-testid="discovered-backends-count">
          discovered_backends={{ availableBackends?.length ?? 0 }}
        </span>
      </div>
      <div style="overflow-x: auto">
        <table class="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Backend</th>
              <th>Ownership</th>
              <th>Daemon Dial</th>
              <th>Idle Stop TTL</th>
              <th>Max Keep-Awake</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="machineProfiles.length === 0">
              <td colspan="7" class="empty-state">No machine profiles configured yet.</td>
            </tr>
            <tr v-for="prof in machineProfiles" :key="prof.id" data-testid="profile-row">
              <td>
                <strong>{{ prof.name }}</strong>
                <div class="muted mono">{{ prof.id }}</div>
              </td>
              <td><span class="badge">{{ prof.backend }}</span></td>
              <td><span class="badge badge-info">{{ prof.ownership_mode }}</span></td>
              <td class="mono">{{ prof.daemon_dial_json?.mode ?? "none" }}</td>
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
            <label for="prof-backend">Backend (OpenSOL list_backends or custom)</label>
            <input
              id="prof-backend"
              v-model="profBackend"
              type="text"
              list="prof-backend-options"
              class="input mono"
              placeholder="e.g., local, docker, e2b, ssh, daytona"
              data-testid="profile-backend-input"
              @input="profBackendTouched = true"
            />
            <datalist id="prof-backend-options" data-testid="profile-backend-options">
              <option v-for="b in backendOptions" :key="b" :value="b">{{ b }}</option>
            </datalist>
          </div>
          <div class="field">
            <label for="prof-ownership">ownership_mode</label>
            <select
              id="prof-ownership"
              v-model="profOwnershipMode"
              class="select mono"
              data-testid="profile-ownership-select"
            >
              <option v-for="m in OWNERSHIP_MODES" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
          <div class="field">
            <label for="prof-dial">daemon_dial.mode</label>
            <select
              id="prof-dial"
              v-model="profDialMode"
              class="select mono"
              data-testid="profile-dial-select"
            >
              <option v-for="m in DAEMON_DIAL_MODES" :key="m" :value="m">{{ m }}</option>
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
            <label for="prof-config-json">opensol_config_json (Tier-1 BackendConfig)</label>
            <textarea
              id="prof-config-json"
              v-model="profOpensolConfigText"
              class="textarea code-editor"
              rows="4"
              data-testid="profile-config-textarea"
            />
          </div>
          <div class="field">
            <label for="prof-spec-json">default_sandbox_spec_json (Tier-1 SandboxSpec)</label>
            <textarea
              id="prof-spec-json"
              v-model="profDefaultSpecText"
              class="textarea code-editor"
              rows="4"
              data-testid="profile-spec-textarea"
            />
          </div>
          <div class="field">
            <label for="prof-dial-extra-json">daemon_dial_json extra options (Tier-2 Daemon)</label>
            <textarea
              id="prof-dial-extra-json"
              v-model="profDaemonDialExtraText"
              class="textarea code-editor"
              rows="3"
              data-testid="profile-dial-extra-textarea"
            />
          </div>
          <div class="field">
            <label for="prof-conn-json">opensol_connection_config_json (optional Layer-2)</label>
            <textarea
              id="prof-conn-json"
              v-model="profConnConfigText"
              class="textarea code-editor"
              rows="2"
              placeholder="(leave empty for backend default)"
              data-testid="profile-conn-textarea"
            />
          </div>
          <div class="field">
            <label for="prof-pm-json">opensol_process_manager_config_json (optional Layer-3)</label>
            <textarea
              id="prof-pm-json"
              v-model="profPmConfigText"
              class="textarea code-editor"
              rows="2"
              placeholder="(leave empty for backend default)"
              data-testid="profile-pm-textarea"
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
