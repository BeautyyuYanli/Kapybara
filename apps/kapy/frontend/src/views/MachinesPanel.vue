<script setup lang="ts">
/**
 * OpenSOL Managed & Attached Machines Panel (`/channels/:channelId/machines`).
 *
 * Strictly obeys LD-7 & Machine + OpenSOL unification:
 * - Surfaces `ownership_mode` (`managed | attached`), 4 honest states
 *   (`active | retired | destroyed | detached`), immutable static `capabilities`
 *   projected from OpenSOL (`sleep_behavior: never | ephemeral | hibernate_on_idle`,
 *   `fork_fidelity`, `snapshot_fidelity`, `files.supports_list`, `processes.enabled`),
 *   `parent_machine_id`, `base_snapshot_id`, `awake_until`, and `last_used_at` —
 *   never exposes fake physical pause/resume/sleep/suspend toggles.
 * - Supports dynamic OpenSOL backend discovery (`GET /api/machine-backends`),
 *   unified `source` (`none | snapshot | machine`) on machine creation,
 *   live `Fork` (`POST /api/machines/{id}/fork`) and logical `Snapshot` with
 *   explicit `fidelity` & `actual_fidelity`, M:N Thread mounts, bounded
 *   `keep-awake`, and single-machine `retire` / `detach`.
 */
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { authRevision } from "../api/auth";
import { formatApiError, kapyApi } from "../api/http";
import {
  OWNERSHIP_MODES,
  type Machine,
  type MachineAccessMode,
  type MachineKeepAwakeResponse,
  type MachineProfileResponse,
  type MachineSource,
  type MountPermissions,
  type OpenSolBackendDescriptor,
  type OwnershipMode,
  type RequestedForkFidelity,
  type SnapshotResponse,
  type Thread,
} from "../api/types";
import MachineExecConsole from "../components/MachineExecConsole.vue";
import MachineFilesBrowser from "../components/MachineFilesBrowser.vue";
import ModalDialog from "../components/ModalDialog.vue";
import {
  collectBackendOptions,
  hydrateChannelThreads,
  parseOptionalNonNegInt,
  parseRequiredNonNegInt,
} from "../utils/helpers";

const route = useRoute();

const channelId = computed(() => {
  const param = route.params.channelId;
  return typeof param === "string" ? param.trim() : "";
});

const resourceGroupId = ref<string>("");
const machines = ref<Machine[]>([]);
const selectedMachineId = ref<string | null>(null);
const selectedMachine = ref<Machine | null>(null);
const channelThreads = ref<Thread[]>([]);
const machineProfiles = ref<MachineProfileResponse[]>([]);
const availableBackends = ref<OpenSolBackendDescriptor[]>([]);

let loadAllSeq = 0;
let machineDetailSeq = 0;

const loading = ref(false);
const pageError = ref<string | null>(null);
const infoNotice = ref<string | null>(null);

// Create Machine Modal (unified source + ownership_mode + dynamic backends)
const showCreateModal = ref(false);
const selectedProfileId = ref("");
const createBackendType = ref<string>("local");
const createBackendTouched = ref(false);
const createOwnershipMode = ref<OwnershipMode>("managed");
const createSourceKind = ref<"none" | "snapshot" | "machine">("none");
const createSourceSnapshotId = ref("");
const createSourceMachineId = ref("");
const createSourceFidelity = ref<RequestedForkFidelity>("auto");
const createAccessMode = ref<MachineAccessMode>("concurrent");
const createAllowCrossGroup = ref(false);
const createKeepAwake = ref("");
const creatingMachine = ref(false);
const createError = ref<string | null>(null);

// Mount to Thread Form
const mountThreadId = ref("");
const mountAlias = ref("default");
const mountPermissions = ref<MountPermissions>("rw");
const mountIsDefault = ref(true);
const mountIsExecutionHost = ref(false);
const mounting = ref(false);

// Keep-Awake Controls
const keepAwakeSeconds = ref("300");
const keepAwakeResult = ref<MachineKeepAwakeResponse | null>(null);
const runningKeepAwake = ref(false);

// Live Fork Controls
const forkFidelity = ref<RequestedForkFidelity>("auto");
const forking = ref(false);

// Logical Snapshots (immutable fork points)
const snapshotLabel = ref("");
const snapshotFidelity = ref<RequestedForkFidelity>("auto");
const sessionSnapshots = ref<SnapshotResponse[]>([]);
const manualSnapshotId = ref("");
const snapshotBusy = ref(false);

// Retire / Detach Machine Confirmation
const showRetireConfirm = ref(false);
const retiring = ref(false);

const backendOptions = computed<string[]>(() =>
  collectBackendOptions(availableBackends.value, machineProfiles.value, createBackendType.value),
);

watch(availableBackends, (next) => {
  if (!selectedProfileId.value && !createBackendTouched.value && next.length > 0 && next[0]?.backend) {
    createBackendType.value = next[0].backend;
  }
});

watch(mountIsExecutionHost, (isHost) => {
  if (isHost) {
    mountPermissions.value = "rw";
  }
});

watch(createOwnershipMode, (mode) => {
  if (mode === "attached") {
    createSourceKind.value = "none";
    createSourceSnapshotId.value = "";
    createSourceMachineId.value = "";
  }
});

function applyMachineProfilePrefill(profileId: string): void {
  if (!profileId) {
    return;
  }
  const profile = machineProfiles.value.find((p) => p.id === profileId);
  if (!profile) {
    return;
  }
  createBackendType.value = profile.backend || "local";
  createOwnershipMode.value = profile.ownership_mode === "attached" ? "attached" : "managed";
  createSourceKind.value = "none";
  createSourceSnapshotId.value = "";
  createSourceMachineId.value = "";
}

watch(selectedProfileId, (profileId) => {
  applyMachineProfilePrefill(profileId);
});

const activeMachineReadOnly = computed(
  () => !selectedMachine.value || selectedMachine.value.status !== "active",
);

const isSelectedAttached = computed(
  () => selectedMachine.value?.ownership_mode === "attached",
);

const selectedCapabilities = computed(() => selectedMachine.value?.capabilities ?? null);

const forkDisabled = computed(
  () =>
    activeMachineReadOnly.value ||
    forking.value ||
    isSelectedAttached.value ||
    (selectedCapabilities.value?.fork_fidelity ?? "none") === "none",
);

const snapshotDisabled = computed(
  () =>
    activeMachineReadOnly.value ||
    snapshotBusy.value ||
    isSelectedAttached.value ||
    (selectedCapabilities.value?.snapshot_fidelity ?? "none") === "none",
);

const mountedThreadsForSelected = computed(() => {
  if (!selectedMachine.value) {
    return [];
  }
  const mId = selectedMachine.value.machine_id;
  const result: Array<{ threadId: string; alias?: string; permissions?: string }> = [];
  for (const th of channelThreads.value) {
    const mount = (th.machines ?? []).find((m) => m.machine_id === mId);
    if (mount) {
      result.push({
        threadId: th.thread_id,
        alias: mount.alias,
        permissions: mount.permissions,
      });
    }
  }
  for (const tid of selectedMachine.value.mounted_thread_ids ?? []) {
    if (!result.some((r) => r.threadId === tid)) {
      result.push({ threadId: tid });
    }
  }
  return result;
});

function machineStatusClass(status: Machine["status"]): string {
  switch (status) {
    case "active":
      return "badge-ok";
    case "retired":
      return "badge-warn";
    case "detached":
      return "badge-info";
    case "destroyed":
      return "badge-danger";
  }
}

function resetMachineTransientState(): void {
  keepAwakeResult.value = null;
  showRetireConfirm.value = false;
  forkFidelity.value = "auto";
  snapshotFidelity.value = "auto";
}

function resetChannelPanelState(): void {
  resourceGroupId.value = "";
  machines.value = [];
  selectedMachineId.value = null;
  selectedMachine.value = null;
  channelThreads.value = [];
  mountThreadId.value = "";
  sessionSnapshots.value = [];
  pageError.value = null;
  infoNotice.value = null;
  resetMachineTransientState();
}

async function hydrateChannelAndThreads(targetChannelId: string, reqId: number): Promise<void> {
  if (!targetChannelId) {
    return;
  }
  try {
    const ch = await kapyApi.getChannel(targetChannelId);
    if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
      return;
    }
    resourceGroupId.value = ch.resource_group_id;

    const loadedThreads = await hydrateChannelThreads(ch);
    if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
      return;
    }
    channelThreads.value = loadedThreads;
    if (!loadedThreads.some((th) => th.thread_id === mountThreadId.value)) {
      mountThreadId.value = loadedThreads[0]?.thread_id ?? "";
    }
  } catch (err) {
    if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
      return;
    }
    try {
      const bm = await kapyApi.getBookmark(targetChannelId);
      if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
        return;
      }
      resourceGroupId.value = bm.resource_group_id;
      channelThreads.value = [];
      mountThreadId.value = "";
    } catch {
      if (reqId === loadAllSeq && channelId.value === targetChannelId) {
        pageError.value = formatApiError(err, "Failed to resolve channel");
      }
    }
  }
}

async function refreshSelectedMachine(machineId: string): Promise<void> {
  const reqId = ++machineDetailSeq;
  try {
    const detail = await kapyApi.getMachine(machineId);
    if (reqId !== machineDetailSeq || selectedMachineId.value !== machineId) {
      return;
    }
    selectedMachine.value = detail;
  } catch (err) {
    if (reqId !== machineDetailSeq || selectedMachineId.value !== machineId) {
      return;
    }
    const fallback = machines.value.find((m) => m.machine_id === machineId) ?? null;
    selectedMachine.value = fallback;
    pageError.value = formatApiError(err, "Failed to load machine details");
  }
}

async function selectMachine(machineId: string): Promise<void> {
  const switched = selectedMachineId.value !== machineId;
  selectedMachineId.value = machineId;
  if (switched) {
    resetMachineTransientState();
  }
  await refreshSelectedMachine(machineId);
}

async function loadAll(preferredMachineId?: string): Promise<void> {
  const targetChannelId = channelId.value;
  const reqId = ++loadAllSeq;
  loading.value = true;
  pageError.value = null;
  try {
    const [, profiles, backends] = await Promise.all([
      hydrateChannelAndThreads(targetChannelId, reqId),
      kapyApi.listMachineProfiles().catch(() => [] as MachineProfileResponse[]),
      kapyApi.listMachineBackends().catch(() => [] as OpenSolBackendDescriptor[]),
    ]);
    if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
      return;
    }
    machineProfiles.value = profiles;
    availableBackends.value = backends;

    if (resourceGroupId.value) {
      const list = await kapyApi.listMachines(resourceGroupId.value);
      if (reqId !== loadAllSeq || channelId.value !== targetChannelId) {
        return;
      }
      machines.value = list;
      const desiredId = preferredMachineId ?? selectedMachineId.value;
      const nextId =
        desiredId && list.some((m) => m.machine_id === desiredId)
          ? desiredId
          : (list[0]?.machine_id ?? null);
      if (nextId) {
        await selectMachine(nextId);
      } else {
        selectedMachineId.value = null;
        selectedMachine.value = null;
        resetMachineTransientState();
      }
    }
  } catch (err) {
    if (reqId === loadAllSeq && channelId.value === targetChannelId) {
      pageError.value = formatApiError(err, "Failed to load machines");
    }
  } finally {
    if (reqId === loadAllSeq) {
      loading.value = false;
    }
  }
}

onMounted(() => {
  void loadAll();
});

watch(channelId, (nextId, prevId) => {
  if (nextId === prevId) {
    return;
  }
  loadAllSeq += 1;
  machineDetailSeq += 1;
  resetChannelPanelState();
  void loadAll();
});

watch(authRevision, () => {
  void loadAll();
});

// ---------------------------------------------------------------------------
// Create Machine (unified source & ownership_mode)
// ---------------------------------------------------------------------------

function openCreateModal(): void {
  createError.value = null;
  createBackendTouched.value = false;
  selectedProfileId.value = machineProfiles.value[0]?.id ?? "";
  createAccessMode.value = "concurrent";
  createAllowCrossGroup.value = false;
  createKeepAwake.value = "";
  createSourceMachineId.value = "";
  createSourceFidelity.value = "auto";
  if (selectedProfileId.value) {
    applyMachineProfilePrefill(selectedProfileId.value);
  } else {
    createBackendType.value = availableBackends.value[0]?.backend ?? "local";
    createOwnershipMode.value = "managed";
    createSourceKind.value = "none";
    createSourceSnapshotId.value = "";
  }
  showCreateModal.value = true;
}

async function submitCreateMachine(): Promise<void> {
  if (!resourceGroupId.value) {
    createError.value = "ResourceGroup ID is unavailable for this channel.";
    return;
  }
  const backendTypeTrimmed = createBackendType.value.trim();
  if (!backendTypeTrimmed) {
    createError.value = "backend_type is required.";
    return;
  }
  createError.value = null;
  let keepAwakeVal: number | null;
  try {
    keepAwakeVal = parseOptionalNonNegInt(createKeepAwake.value, "keep_awake_seconds");
  } catch (err) {
    createError.value = formatApiError(err);
    return;
  }

  let source: MachineSource | null = null;
  if (createSourceKind.value === "snapshot") {
    const sid = createSourceSnapshotId.value.trim();
    if (!sid) {
      createError.value = "snapshot_id is required when source kind is snapshot.";
      return;
    }
    source = { kind: "snapshot", snapshot_id: sid };
  } else if (createSourceKind.value === "machine") {
    const mid = createSourceMachineId.value.trim();
    if (!mid) {
      createError.value = "source machine_id is required when source kind is machine.";
      return;
    }
    source = { kind: "machine", machine_id: mid, fidelity: createSourceFidelity.value };
  }

  creatingMachine.value = true;
  try {
    const selectedProfile = machineProfiles.value.find(
      (p) => p.id === selectedProfileId.value,
    );
    let createOptions: Record<string, unknown> | undefined;
    if (selectedProfile) {
      createOptions = {
        machine_profile: {
          profile_id: selectedProfile.id,
          name: selectedProfile.name,
          backend: backendTypeTrimmed || selectedProfile.backend,
          ownership_mode: createOwnershipMode.value,
          opensol_config: { ...(selectedProfile.opensol_config_json ?? {}) },
          default_sandbox_spec: { ...(selectedProfile.default_sandbox_spec_json ?? {}) },
          opensol_connection_config: selectedProfile.opensol_connection_config_json ?? null,
          opensol_process_manager_config:
            selectedProfile.opensol_process_manager_config_json ?? null,
          daemon_dial: { ...(selectedProfile.daemon_dial_json ?? { mode: "none" }) },
          idle_stop_ttl_seconds: selectedProfile.idle_stop_ttl_seconds,
          max_keep_awake_seconds: selectedProfile.max_keep_awake_seconds,
        },
      };
    }
    const created = await kapyApi.createMachine(resourceGroupId.value, {
      backend_type: backendTypeTrimmed,
      ownership_mode: createOwnershipMode.value,
      ...(source ? { source } : {}),
      access_mode: createAccessMode.value,
      allow_cross_group_mount: createAllowCrossGroup.value,
      ...(keepAwakeVal !== null ? { keep_awake_seconds: keepAwakeVal } : {}),
      ...(createOptions ? { options: createOptions } : {}),
    });
    showCreateModal.value = false;
    await loadAll(created.machine_id);
  } catch (err) {
    createError.value = formatApiError(err, "Failed to create machine");
  } finally {
    creatingMachine.value = false;
  }
}

// ---------------------------------------------------------------------------
// Mount / Unmount
// ---------------------------------------------------------------------------

async function handleMountMachine(): Promise<void> {
  if (!selectedMachine.value || !mountThreadId.value) {
    return;
  }
  mounting.value = true;
  pageError.value = null;
  infoNotice.value = null;
  try {
    const permissions: MountPermissions = mountIsExecutionHost.value
      ? "rw"
      : mountPermissions.value;
    await kapyApi.mountThreadMachine(mountThreadId.value, {
      machine_id: selectedMachine.value.machine_id,
      alias: mountAlias.value.trim() || "default",
      permissions,
      is_default: mountIsDefault.value,
      is_execution_host: mountIsExecutionHost.value,
    });
    infoNotice.value = `Mounted ${selectedMachine.value.machine_id} onto ${mountThreadId.value}.`;
    await loadAll(selectedMachine.value.machine_id);
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to mount machine");
  } finally {
    mounting.value = false;
  }
}

async function handleUnmountThread(threadId: string): Promise<void> {
  if (!selectedMachine.value) {
    return;
  }
  pageError.value = null;
  try {
    await kapyApi.unmountThreadMachine(threadId, selectedMachine.value.machine_id);
    infoNotice.value = `Unmounted ${selectedMachine.value.machine_id} from ${threadId}.`;
    await loadAll(selectedMachine.value.machine_id);
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to unmount machine");
  }
}

// ---------------------------------------------------------------------------
// Keep-Awake, Live Fork, Logical Snapshots, Retire / Detach
// ---------------------------------------------------------------------------

async function handleKeepAwake(): Promise<void> {
  if (!selectedMachine.value) {
    return;
  }
  let duration: number;
  try {
    duration = parseRequiredNonNegInt(keepAwakeSeconds.value, "duration_seconds");
  } catch (err) {
    pageError.value = formatApiError(err);
    return;
  }

  runningKeepAwake.value = true;
  pageError.value = null;
  try {
    const resp = await kapyApi.keepAwakeMachine(selectedMachine.value.machine_id, {
      duration_seconds: duration,
    });
    keepAwakeResult.value = resp;
    await refreshSelectedMachine(selectedMachine.value.machine_id);
  } catch (err) {
    pageError.value = formatApiError(err, "Keep-awake request failed");
  } finally {
    runningKeepAwake.value = false;
  }
}

async function handleForkMachine(): Promise<void> {
  if (!selectedMachine.value) {
    return;
  }
  forking.value = true;
  pageError.value = null;
  infoNotice.value = null;
  try {
    const forked = await kapyApi.forkMachine(selectedMachine.value.machine_id, {
      fidelity: forkFidelity.value,
    });
    infoNotice.value = `Forked ${selectedMachine.value.machine_id} -> ${forked.machine_id} (actual_fidelity=${forked.actual_fidelity ?? "unknown"}).`;
    await loadAll(forked.machine_id);
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to fork machine");
  } finally {
    forking.value = false;
  }
}

async function handleCreateSnapshot(): Promise<void> {
  if (!selectedMachine.value) {
    return;
  }
  snapshotBusy.value = true;
  pageError.value = null;
  try {
    const payload: { label?: string; fidelity: RequestedForkFidelity } = {
      fidelity: snapshotFidelity.value,
    };
    if (snapshotLabel.value.trim()) {
      payload.label = snapshotLabel.value.trim();
    }
    const snap = await kapyApi.createMachineSnapshot(selectedMachine.value.machine_id, payload);
    sessionSnapshots.value = [snap, ...sessionSnapshots.value];
    snapshotLabel.value = "";
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to capture snapshot");
  } finally {
    snapshotBusy.value = false;
  }
}

async function handleDeleteSnapshot(snapshotId: string): Promise<void> {
  const raw = snapshotId.trim();
  if (!raw) {
    return;
  }
  snapshotBusy.value = true;
  pageError.value = null;
  try {
    await kapyApi.deleteSnapshot(raw);
    sessionSnapshots.value = sessionSnapshots.value.filter((s) => s.snapshot_id !== raw);
    if (manualSnapshotId.value.trim() === raw) {
      manualSnapshotId.value = "";
    }
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to delete snapshot");
  } finally {
    snapshotBusy.value = false;
  }
}

async function confirmRetireMachine(): Promise<void> {
  if (!selectedMachine.value) {
    return;
  }
  retiring.value = true;
  pageError.value = null;
  try {
    const retiredId = selectedMachine.value.machine_id;
    await kapyApi.retireMachine(retiredId);
    showRetireConfirm.value = false;
    await loadAll(retiredId);
  } catch (err) {
    pageError.value = formatApiError(err, "Failed to retire machine");
  } finally {
    retiring.value = false;
  }
}
</script>

<template>
  <div class="page-scroll" data-testid="machines-panel">
    <div class="page-header">
      <div class="row-wrap">
        <RouterLink
          :to="{ name: 'channels', params: { channelId } }"
          class="btn btn-sm"
          data-testid="back-to-channel-link"
        >
          &larr; Back to Channel
        </RouterLink>
        <h1>Machines (OpenSOL)</h1>
        <span v-if="resourceGroupId" class="badge badge-info" data-testid="machines-rg-badge">
          RG={{ resourceGroupId }}
        </span>
        <span v-if="channelId" class="muted mono">channel={{ channelId }}</span>
      </div>

      <div class="row">
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadAll()">
          Refresh
        </button>
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="!resourceGroupId"
          data-testid="create-machine-btn"
          @click="openCreateModal"
        >
          + Create Machine
        </button>
      </div>
    </div>

    <div v-if="pageError" class="banner banner-danger" data-testid="machines-error">
      <span>{{ pageError }}</span>
      <button type="button" class="btn btn-sm" @click="pageError = null">Dismiss</button>
    </div>

    <div v-if="infoNotice" class="banner banner-info" data-testid="machines-notice">
      <span>{{ infoNotice }}</span>
      <button type="button" class="btn btn-sm" @click="infoNotice = null">Dismiss</button>
    </div>

    <div class="split-grid">
      <!-- Machine List -->
      <section class="panel">
        <div class="panel-header">
          <strong>ResourceGroup Machines ({{ machines.length }})</strong>
        </div>
        <div class="panel-body col">
          <div v-if="loading && machines.length === 0" class="muted">Loading machines...</div>
          <div v-else-if="machines.length === 0" class="empty-state">
            No logical Machines in this ResourceGroup yet.
          </div>

          <div
            v-for="machine in machines"
            :key="machine.machine_id"
            class="bookmark-item"
            :class="{ active: machine.machine_id === selectedMachineId }"
            data-testid="machine-list-item"
            @click="selectMachine(machine.machine_id)"
          >
            <div class="bookmark-title-row">
              <strong class="mono">{{ machine.machine_id }}</strong>
              <span class="badge" :class="machineStatusClass(machine.status)">
                {{ machine.status }}
              </span>
            </div>
            <div class="row-wrap">
              <span class="badge">{{ machine.backend_type }}</span>
              <span class="badge badge-info">{{ machine.ownership_mode }}</span>
              <span class="badge">{{ machine.access_mode }}</span>
              <span v-if="machine.allow_cross_group_mount" class="badge badge-info">
                cross-group
              </span>
            </div>
            <div class="bookmark-meta">
              sleep={{ machine.capabilities?.sleep_behavior ?? "never" }} · fork={{
                machine.capabilities?.fork_fidelity ?? "none"
              }} · mounts={{ machine.mounted_thread_ids?.length ?? 0 }}
            </div>
          </div>
        </div>
      </section>

      <!-- Selected Machine Detail & Operations -->
      <section v-if="selectedMachine" class="col" data-testid="machine-detail">
        <!-- Logical State & Static Capabilities (LD-7) -->
        <div class="panel">
          <div class="panel-header">
            <div class="row-wrap">
              <strong class="mono">{{ selectedMachine.machine_id }}</strong>
              <span
                class="badge"
                :class="machineStatusClass(selectedMachine.status)"
                data-testid="machine-status-badge"
              >
                {{ selectedMachine.status }}
              </span>
              <span class="badge badge-info" data-testid="machine-ownership-badge">
                {{ selectedMachine.ownership_mode }}
              </span>
              <span class="badge">{{ selectedMachine.backend_type }}</span>
            </div>
            <button
              type="button"
              class="btn btn-sm btn-danger-outline"
              :disabled="activeMachineReadOnly || retiring"
              data-testid="retire-machine-btn"
              @click="showRetireConfirm = true"
            >
              {{ isSelectedAttached ? "Detach Machine" : "Retire Machine" }}
            </button>
          </div>

          <div class="panel-body col">
            <div v-if="showRetireConfirm" class="banner banner-warn">
              <span v-if="isSelectedAttached">
                Detach <code class="mono">{{ selectedMachine.machine_id }}</code>? Unbinds all
                thread mounts and transitions status to <code>detached</code> without destroying
                the external physical host.
              </span>
              <span v-else>
                Retire <code class="mono">{{ selectedMachine.machine_id }}</code>? Destroys this
                managed machine and force-detaches all thread mounts without affecting peer
                machines or channel history.
              </span>
              <div class="row">
                <button type="button" class="btn btn-sm" @click="showRetireConfirm = false">
                  Cancel
                </button>
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  :disabled="retiring"
                  data-testid="retire-machine-confirm-btn"
                  @click="confirmRetireMachine"
                >
                  {{ isSelectedAttached ? "Confirm Detach" : "Confirm Retire" }}
                </button>
              </div>
            </div>

            <div class="form-grid" style="font-size: 12.5px">
              <div>
                <span class="muted">ownership_mode:</span>
                <code class="mono" data-testid="machine-ownership-mode">
                  {{ selectedMachine.ownership_mode }}
                </code>
              </div>
              <div>
                <span class="muted">sleep_behavior (static):</span>
                <code class="mono" data-testid="machine-sleep-behavior">
                  {{ selectedCapabilities?.sleep_behavior ?? "never" }}
                </code>
              </div>
              <div>
                <span class="muted">fork_fidelity / snapshot_fidelity:</span>
                <code class="mono" data-testid="machine-derivation-fidelity">
                  {{ selectedCapabilities?.fork_fidelity ?? "none" }} /
                  {{ selectedCapabilities?.snapshot_fidelity ?? "none" }}
                </code>
              </div>
              <div>
                <span class="muted">files / processes / daemon:</span>
                <code class="mono" data-testid="machine-capabilities-facets">
                  files={{ selectedCapabilities?.files?.via ?? "none" }}(list={{
                    String(selectedCapabilities?.files?.supports_list ?? false)
                  }}) · procs={{
                    selectedCapabilities?.processes?.enabled ? "on" : "off"
                  }} · daemon={{ selectedCapabilities?.daemon?.enabled ? "on" : "off" }}
                </code>
              </div>
              <div>
                <span class="muted">parent_machine_id:</span>
                <code class="mono" data-testid="machine-parent-id">
                  {{ selectedMachine.parent_machine_id ?? "(none)" }}
                </code>
              </div>
              <div>
                <span class="muted">base_snapshot_id:</span>
                <code class="mono">{{ selectedMachine.base_snapshot_id ?? "(none)" }}</code>
              </div>
              <div>
                <span class="muted">access_mode / cross_group:</span>
                <code class="mono">
                  {{ selectedMachine.access_mode }} / {{ String(selectedMachine.allow_cross_group_mount) }}
                </code>
              </div>
              <div>
                <span class="muted">awake_until:</span>
                <code class="mono">{{ selectedMachine.awake_until ?? "(none)" }}</code>
              </div>
              <div>
                <span class="muted">last_used_at:</span>
                <code class="mono">{{ selectedMachine.last_used_at ?? "(never)" }}</code>
              </div>
            </div>

            <!-- Layer-1 Keep-Awake -->
            <form
              class="row-wrap"
              style="padding-top: 8px; border-top: 1px solid var(--border)"
              data-testid="keep-awake-form"
              @submit.prevent="handleKeepAwake"
            >
              <strong style="font-size: 12px">Keep-Awake:</strong>
              <input
                v-model="keepAwakeSeconds"
                type="text"
                class="input mono"
                style="width: 110px"
                placeholder="seconds (0=cancel)"
                :disabled="activeMachineReadOnly || runningKeepAwake"
                data-testid="keep-awake-input"
              />
              <button
                type="submit"
                class="btn btn-sm"
                :disabled="activeMachineReadOnly || runningKeepAwake"
                data-testid="keep-awake-submit-btn"
              >
                Apply Keep-Awake
              </button>
              <span v-if="selectedCapabilities" class="muted mono">
                supported={{ String(selectedCapabilities.supports_keep_awake) }} · max={{
                  selectedCapabilities.max_keep_awake_seconds
                }}s
              </span>
            </form>

            <div
              v-if="keepAwakeResult && keepAwakeResult.supported === false"
              class="banner banner-warn"
              data-testid="keep-awake-unsupported"
            >
              <span>
                <strong>Keep-Awake Unsupported (<code>supported: false</code>):</strong>
                {{
                  keepAwakeResult.reason ||
                  "This machine backend or ownership mode does not support bounded keep-awake."
                }}
              </span>
            </div>
            <div
              v-else-if="keepAwakeResult"
              class="banner banner-info"
              data-testid="keep-awake-result"
            >
              <span>
                Keep-awake updated. <code>awake_until</code>={{
                  keepAwakeResult.awake_until ?? "(cleared)"
                }}
              </span>
            </div>

            <!-- Live Fork -->
            <form
              class="row-wrap"
              style="padding-top: 8px; border-top: 1px solid var(--border)"
              data-testid="fork-machine-form"
              @submit.prevent="handleForkMachine"
            >
              <strong style="font-size: 12px">Live Fork:</strong>
              <select
                v-model="forkFidelity"
                class="select mono"
                style="width: 170px"
                :disabled="forkDisabled"
                data-testid="fork-fidelity-select"
              >
                <option value="auto">fidelity: auto</option>
                <option value="memory_and_fs">memory_and_fs</option>
                <option value="filesystem_only">filesystem_only</option>
              </select>
              <button
                type="submit"
                class="btn btn-sm btn-primary"
                :disabled="forkDisabled"
                data-testid="fork-machine-btn"
              >
                {{ forking ? "Forking..." : "Fork Machine" }}
              </button>
              <span class="muted mono">
                capability={{ selectedCapabilities?.fork_fidelity ?? "none" }}
              </span>
            </form>
          </div>
        </div>

        <!-- M:N Thread Mounts -->
        <div class="panel">
          <div class="panel-header">
            <strong>Thread Mounts (M:N)</strong>
          </div>
          <div class="panel-body col">
            <div v-if="mountedThreadsForSelected.length > 0" class="col">
              <div
                v-for="item in mountedThreadsForSelected"
                :key="item.threadId"
                class="file-entry"
                style="cursor: default"
              >
                <span class="mono">
                  thread={{ item.threadId }}
                  <template v-if="item.alias"> · alias={{ item.alias }}</template>
                  <template v-if="item.permissions"> ({{ item.permissions }})</template>
                </span>
                <button
                  type="button"
                  class="btn btn-sm btn-danger-outline"
                  @click="handleUnmountThread(item.threadId)"
                >
                  Unmount
                </button>
              </div>
            </div>
            <div v-else class="muted">Not currently mounted on any channel Thread.</div>

            <form
              class="form-grid"
              style="padding-top: 8px; border-top: 1px solid var(--border)"
              data-testid="mount-form"
              @submit.prevent="handleMountMachine"
            >
              <div class="field">
                <label for="mount-thread-select">Target Thread</label>
                <select
                  id="mount-thread-select"
                  v-model="mountThreadId"
                  class="select mono"
                  :disabled="activeMachineReadOnly || mounting"
                  data-testid="mount-thread-select"
                >
                  <option value="" disabled>Select thread...</option>
                  <option
                    v-for="th in channelThreads"
                    :key="th.thread_id"
                    :value="th.thread_id"
                  >
                    {{ th.thread_id }} ({{ th.status }})
                  </option>
                </select>
              </div>

              <div class="field">
                <label for="mount-alias-input">Alias</label>
                <input
                  id="mount-alias-input"
                  v-model="mountAlias"
                  type="text"
                  class="input mono"
                  :disabled="activeMachineReadOnly || mounting"
                  data-testid="mount-alias-input"
                />
              </div>

              <div class="field">
                <label for="mount-perms-select">Permissions</label>
                <select
                  id="mount-perms-select"
                  v-model="mountPermissions"
                  class="select mono"
                  :disabled="activeMachineReadOnly || mounting || mountIsExecutionHost"
                  data-testid="mount-permissions-select"
                >
                  <option value="rw">rw (read-write)</option>
                  <option value="ro" :disabled="mountIsExecutionHost">ro (read-only)</option>
                </select>
              </div>

              <div class="row-wrap" style="align-self: end">
                <label class="checkbox-row">
                  <input
                    v-model="mountIsDefault"
                    type="checkbox"
                    :disabled="activeMachineReadOnly"
                  />
                  is_default
                </label>
                <label class="checkbox-row">
                  <input
                    v-model="mountIsExecutionHost"
                    type="checkbox"
                    :disabled="activeMachineReadOnly"
                    data-testid="mount-exec-host-checkbox"
                  />
                  is_execution_host (requires rw)
                </label>
              </div>

              <div class="form-grid-full">
                <button
                  type="submit"
                  class="btn btn-primary btn-sm"
                  :disabled="activeMachineReadOnly || mounting || !mountThreadId"
                  data-testid="mount-submit-btn"
                >
                  Mount Machine to Thread
                </button>
              </div>
            </form>
          </div>
        </div>

        <!-- Logical Snapshots (Immutable Fork Points) -->
        <div class="panel">
          <div class="panel-header">
            <strong>Logical Snapshots (Immutable Fork Points)</strong>
            <span class="muted mono">
              capability={{ selectedCapabilities?.snapshot_fidelity ?? "none" }}
            </span>
          </div>
          <div class="panel-body col">
            <form
              class="row-wrap"
              data-testid="create-snapshot-form"
              @submit.prevent="handleCreateSnapshot"
            >
              <input
                v-model="snapshotLabel"
                type="text"
                class="input"
                style="max-width: 220px"
                placeholder="Snapshot label (optional)"
                :disabled="snapshotDisabled"
                data-testid="snapshot-label-input"
              />
              <select
                v-model="snapshotFidelity"
                class="select mono"
                style="width: 170px"
                :disabled="snapshotDisabled"
                data-testid="snapshot-fidelity-select"
              >
                <option value="auto">fidelity: auto</option>
                <option value="memory_and_fs">memory_and_fs</option>
                <option value="filesystem_only">filesystem_only</option>
              </select>
              <button
                type="submit"
                class="btn btn-sm btn-primary"
                :disabled="snapshotDisabled"
                data-testid="create-snapshot-btn"
              >
                Capture Snapshot
              </button>
            </form>

            <div v-if="sessionSnapshots.length > 0" class="col">
              <div
                v-for="snap in sessionSnapshots"
                :key="snap.snapshot_id"
                class="file-entry"
                style="cursor: default"
                data-testid="snapshot-item"
              >
                <span class="mono">
                  {{ snap.snapshot_id }}
                  <template v-if="snap.actual_fidelity"> [{{ snap.actual_fidelity }}]</template>
                  <template v-if="snap.label"> ({{ snap.label }})</template>
                </span>
                <button
                  type="button"
                  class="btn btn-sm btn-danger-outline"
                  :disabled="snapshotBusy"
                  data-testid="delete-snapshot-btn"
                  @click="handleDeleteSnapshot(snap.snapshot_id)"
                >
                  Delete
                </button>
              </div>
            </div>

            <form
              class="row-wrap"
              data-testid="delete-snapshot-manual-form"
              @submit.prevent="handleDeleteSnapshot(manualSnapshotId)"
            >
              <input
                v-model="manualSnapshotId"
                type="text"
                class="input mono"
                style="flex: 1 1 180px; max-width: 260px"
                placeholder="Delete by snapshot_id..."
              />
              <button
                type="submit"
                class="btn btn-sm btn-danger-outline"
                :disabled="snapshotBusy || !manualSnapshotId.trim()"
              >
                Delete Snapshot ID
              </button>
            </form>
          </div>
        </div>

        <!-- Keyed Direct Files Browser (capability-adapted) & Direct Exec Console -->
        <MachineFilesBrowser
          :key="`files:${selectedMachine.machine_id}`"
          :machine-id="selectedMachine.machine_id"
          :read-only="activeMachineReadOnly"
          :files-capabilities="selectedCapabilities?.files"
          @notice="(msg) => (infoNotice = msg)"
        />

        <MachineExecConsole
          :key="`exec:${selectedMachine.machine_id}`"
          :machine-id="selectedMachine.machine_id"
          :read-only="activeMachineReadOnly"
        />
      </section>

      <div v-else class="panel">
        <div class="empty-state">Select a Machine from the list or create a new one.</div>
      </div>
    </div>

    <!-- Create Machine Modal -->
    <ModalDialog
      v-if="showCreateModal"
      title="Create or Attach Machine"
      title-id="create-machine-title"
      test-id="create-machine-modal"
      as-form
      form-test-id="create-machine-form"
      @close="showCreateModal = false"
      @submit="submitCreateMachine"
    >
      <div class="field">
        <label for="create-machine-profile">Machine Profile (optional prefill)</label>
        <select
          id="create-machine-profile"
          v-model="selectedProfileId"
          class="select"
          data-testid="create-machine-profile-select"
        >
          <option value="">(Manual backend settings)</option>
          <option v-for="prof in machineProfiles" :key="prof.id" :value="prof.id">
            {{ prof.name }} ({{ prof.backend }} · {{ prof.ownership_mode }})
          </option>
        </select>
      </div>

      <div class="form-grid">
        <div class="field">
          <label for="create-machine-backend">backend_type (OpenSOL or custom)</label>
          <input
            id="create-machine-backend"
            v-model="createBackendType"
            type="text"
            list="create-machine-backend-options"
            class="input mono"
            placeholder="e.g., local, docker, e2b, ssh"
            data-testid="create-machine-backend-input"
            @input="createBackendTouched = true"
          />
          <datalist id="create-machine-backend-options" data-testid="create-machine-backend-options">
            <option v-for="b in backendOptions" :key="b" :value="b">{{ b }}</option>
          </datalist>
        </div>

        <div class="field">
          <label for="create-machine-ownership">ownership_mode</label>
          <select
            id="create-machine-ownership"
            v-model="createOwnershipMode"
            class="select mono"
            data-testid="create-machine-ownership-select"
          >
            <option v-for="m in OWNERSHIP_MODES" :key="m" :value="m">{{ m }}</option>
          </select>
        </div>

        <div class="field">
          <label for="create-machine-access">access_mode</label>
          <select
            id="create-machine-access"
            v-model="createAccessMode"
            class="select mono"
          >
            <option value="concurrent">concurrent</option>
            <option value="exclusive_shell">exclusive_shell</option>
          </select>
        </div>

        <div class="field">
          <label for="create-machine-source-kind">source (unified derivation)</label>
          <select
            id="create-machine-source-kind"
            v-model="createSourceKind"
            class="select mono"
            :disabled="createOwnershipMode === 'attached'"
            data-testid="create-machine-source-kind"
          >
            <option value="none">none (fresh)</option>
            <option value="snapshot">snapshot (immutable fork point)</option>
            <option value="machine">machine (live fork)</option>
          </select>
        </div>

        <div v-if="createSourceKind === 'snapshot'" class="field">
          <label for="create-machine-snap">source.snapshot_id</label>
          <input
            id="create-machine-snap"
            v-model="createSourceSnapshotId"
            type="text"
            class="input mono"
            placeholder="snap_..."
            data-testid="create-machine-snapshot-input"
          />
        </div>

        <template v-if="createSourceKind === 'machine'">
          <div class="field">
            <label for="create-machine-src-mid">source.machine_id</label>
            <input
              id="create-machine-src-mid"
              v-model="createSourceMachineId"
              type="text"
              class="input mono"
              placeholder="mc_..."
              data-testid="create-machine-source-machine-input"
            />
          </div>
          <div class="field">
            <label for="create-machine-src-fid">source.fidelity</label>
            <select
              id="create-machine-src-fid"
              v-model="createSourceFidelity"
              class="select mono"
              data-testid="create-machine-source-fidelity"
            >
              <option value="auto">auto</option>
              <option value="memory_and_fs">memory_and_fs</option>
              <option value="filesystem_only">filesystem_only</option>
            </select>
          </div>
        </template>

        <div class="field">
          <label for="create-machine-ka">initial keep_awake_seconds (optional)</label>
          <input
            id="create-machine-ka"
            v-model="createKeepAwake"
            type="text"
            class="input mono"
            placeholder="e.g., 600"
          />
        </div>
      </div>

      <label class="checkbox-row">
        <input v-model="createAllowCrossGroup" type="checkbox" />
        allow_cross_group_mount (explicit same-namespace sharing)
      </label>

      <div v-if="createError" class="error-text">{{ createError }}</div>

      <template #footer>
        <button type="button" class="btn" @click="showCreateModal = false">Cancel</button>
        <button
          type="submit"
          class="btn btn-primary"
          :disabled="creatingMachine"
          data-testid="create-machine-submit-btn"
        >
          {{ creatingMachine ? "Creating..." : "Create Machine" }}
        </button>
      </template>
    </ModalDialog>
  </div>
</template>
