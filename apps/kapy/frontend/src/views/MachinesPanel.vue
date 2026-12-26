<script setup lang="ts">
/**
 * Room-scoped Tier-1 OpenSOL Machines management panel (`/rooms/:roomId/machines`).
 */
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { authRevision } from "../api/auth";
import { kapyApi } from "../api/http";
import type {
  Machine,
  MachineProfileResponse,
  RequestedForkFidelity,
  Room,
} from "../api/types";
import MachineExecConsole from "../components/MachineExecConsole.vue";
import MachineFilesPanel from "../components/MachineFilesPanel.vue";

const route = useRoute();
const roomId = computed(() => String(route.params.roomId ?? ""));

const room = ref<Room | null>(null);
const machines = ref<Machine[]>([]);
const profiles = ref<MachineProfileResponse[]>([]);
const selectedMachineId = ref<string | null>(null);
const selectedProfileId = ref("");
const backendInput = ref("local");
const mountThreadId = ref("");
const mountAlias = ref("dev");
const keepAwakeSeconds = ref(600);
const forkFidelity = ref<RequestedForkFidelity>("auto");
const busy = ref(false);
const statusMsg = ref<string | null>(null);
const errorMsg = ref<string | null>(null);

const selectedMachine = computed(
  () => machines.value.find((m) => m.machine_id === selectedMachineId.value) ?? null,
);

const agentMembers = computed(() =>
  (room.value?.members ?? []).filter((m) => m.member_kind === "agent" && m.thread_id),
);

async function loadAll(): Promise<void> {
  if (!roomId.value) return;
  errorMsg.value = null;
  try {
    const [r, ms, mps] = await Promise.all([
      kapyApi.getRoom(roomId.value),
      kapyApi.listRoomMachines(roomId.value),
      kapyApi.listMachineProfiles(),
    ]);
    room.value = r;
    machines.value = ms;
    profiles.value = mps;
    if (!selectedMachineId.value && ms.length > 0) {
      selectedMachineId.value = ms[0].machine_id;
    }
    if (!mountThreadId.value && agentMembers.value.length > 0) {
      mountThreadId.value = agentMembers.value[0].thread_id ?? "";
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to load machines";
  }
}

onMounted(() => void loadAll());
watch([roomId, authRevision], () => void loadAll());

async function handleCreateMachine(): Promise<void> {
  busy.value = true;
  errorMsg.value = null;
  statusMsg.value = null;
  try {
    const payload: Record<string, unknown> = selectedProfileId.value
      ? { machine_profile_id: selectedProfileId.value }
      : { backend_type: backendInput.value.trim() || "local" };
    const created = await kapyApi.createRoomMachine(roomId.value, payload);
    selectedMachineId.value = created.machine_id;
    statusMsg.value = `Created machine ${created.machine_id}`;
    await loadAll();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to create machine";
  } finally {
    busy.value = false;
  }
}

async function handleMount(): Promise<void> {
  if (!selectedMachine.value || !mountThreadId.value || !mountAlias.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.mountThreadMachine(mountThreadId.value, {
      machine_id: selectedMachine.value.machine_id,
      alias: mountAlias.value.trim(),
      permissions: "rw",
    });
    statusMsg.value = `Mounted as '${mountAlias.value.trim()}'`;
    await loadAll();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to mount machine";
  } finally {
    busy.value = false;
  }
}

async function handleKeepAwake(): Promise<void> {
  if (!selectedMachine.value) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const res = await kapyApi.keepAwakeMachine(
      selectedMachine.value.machine_id,
      keepAwakeSeconds.value,
    );
    statusMsg.value = res.supported
      ? `Keep-awake active until ${res.awake_until ?? "cancelled"}`
      : "Keep-awake not supported by this backend";
    await loadAll();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to extend keep-awake";
  } finally {
    busy.value = false;
  }
}

async function handleFork(): Promise<void> {
  if (!selectedMachine.value) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const child = await kapyApi.forkMachine(selectedMachine.value.machine_id, {
      fidelity: forkFidelity.value,
    });
    selectedMachineId.value = child.machine_id;
    statusMsg.value = `Forked ${child.machine_id} (fidelity=${child.actual_fidelity ?? "auto"})`;
    await loadAll();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to fork machine";
  } finally {
    busy.value = false;
  }
}

async function handleSnapshot(): Promise<void> {
  if (!selectedMachine.value) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const snap = await kapyApi.createMachineSnapshot(selectedMachine.value.machine_id, {
      fidelity: forkFidelity.value,
    });
    statusMsg.value = `Captured snapshot ${snap.snapshot_id} (fidelity=${snap.actual_fidelity})`;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to snapshot machine";
  } finally {
    busy.value = false;
  }
}

async function handleRetire(): Promise<void> {
  if (!selectedMachine.value) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await kapyApi.retireMachine(selectedMachine.value.machine_id);
    statusMsg.value = `Retired ${selectedMachine.value.machine_id}`;
    await loadAll();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to retire machine";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="page-container stack-md" data-testid="machines-panel">
    <header class="row-wrap" style="justify-content: space-between; align-items: center">
      <div>
        <RouterLink :to="{ name: 'rooms', params: { roomId } }" class="btn btn-ghost btn-sm">
          ← Back to Room
        </RouterLink>
        <h2 style="margin: 6px 0 0">
          Machines — {{ room?.title ?? roomId }}
        </h2>
      </div>
      <div class="row-wrap" style="gap: 8px; align-items: center">
        <select v-model="selectedProfileId" class="select" style="width: 190px">
          <option value="">Custom backend...</option>
          <option v-for="mp in profiles" :key="mp.id" :value="mp.id">
            {{ mp.name }} ({{ mp.backend }})
          </option>
        </select>
        <input
          v-if="!selectedProfileId"
          v-model="backendInput"
          class="input mono"
          style="width: 120px"
          placeholder="local"
        />
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="busy"
          data-testid="create-machine-btn"
          @click="handleCreateMachine"
        >
          + Create Machine
        </button>
      </div>
    </header>

    <div v-if="statusMsg" class="banner banner-info">{{ statusMsg }}</div>
    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <div class="row-wrap" style="gap: 16px; align-items: flex-start">
      <div class="stack-sm" style="width: 280px">
        <div v-if="machines.length === 0" class="muted">No machines in this room yet.</div>
        <button
          v-for="m in machines"
          :key="m.machine_id"
          type="button"
          class="card"
          style="text-align: left; cursor: pointer"
          :style="m.machine_id === selectedMachineId ? 'border-color: var(--accent)' : ''"
          @click="selectedMachineId = m.machine_id"
        >
          <div class="mono" style="font-weight: 600; font-size: 12.5px">{{ m.machine_id }}</div>
          <div class="row-wrap" style="gap: 4px; margin-top: 4px">
            <span class="badge">{{ m.backend_type }}</span>
            <span class="badge">{{ m.ownership_mode }}</span>
            <span class="badge" :class="m.status === 'active' ? 'badge-ok' : 'badge-warn'">
              {{ m.status }}
            </span>
          </div>
        </button>
      </div>

      <div v-if="selectedMachine" class="card stack-md" style="flex: 1">
        <header class="row-wrap" style="justify-content: space-between; align-items: center">
          <div>
            <h3 class="mono" style="margin: 0">{{ selectedMachine.machine_id }}</h3>
            <div class="muted mono" style="font-size: 11.5px">
              sleep={{ selectedMachine.capabilities?.sleep_behavior ?? "never" }} ·
              fork={{ selectedMachine.capabilities?.fork_fidelity ?? "none" }} ·
              snapshot={{ selectedMachine.capabilities?.snapshot_fidelity ?? "none" }}
            </div>
          </div>
          <button
            type="button"
            class="btn btn-danger-outline btn-sm"
            :disabled="busy || selectedMachine.status !== 'active'"
            @click="handleRetire"
          >
            Retire
          </button>
        </header>

        <!-- Mount, Keep-Awake, Fork & Snapshot -->
        <div class="row-wrap" style="gap: 8px; align-items: center">
          <select v-model="mountThreadId" class="select" style="width: 180px">
            <option value="" disabled>Mount to Agent...</option>
            <option v-for="m in agentMembers" :key="m.member_id" :value="m.thread_id ?? ''">
              {{ m.display_name }}
            </option>
          </select>
          <input v-model="mountAlias" class="input mono" style="width: 100px" placeholder="alias" />
          <button
            type="button"
            class="btn btn-sm"
            :disabled="busy || !mountThreadId"
            @click="handleMount"
          >
            Mount
          </button>

          <input
            v-model.number="keepAwakeSeconds"
            type="number"
            min="0"
            class="input mono"
            style="width: 90px"
          />
          <button
            type="button"
            class="btn btn-sm"
            :disabled="busy || !selectedMachine.capabilities?.supports_keep_awake"
            @click="handleKeepAwake"
          >
            Keep Awake
          </button>

          <select v-model="forkFidelity" class="select" style="width: 140px">
            <option value="auto">fidelity: auto</option>
            <option value="memory_and_fs">memory_and_fs</option>
            <option value="filesystem_only">filesystem_only</option>
          </select>
          <button type="button" class="btn btn-sm" :disabled="busy" @click="handleFork">
            Fork
          </button>
          <button type="button" class="btn btn-sm" :disabled="busy" @click="handleSnapshot">
            Snapshot
          </button>
        </div>

        <section>
          <h4 style="margin: 0 0 6px">Direct Exec</h4>
          <MachineExecConsole
            :machine-id="selectedMachine.machine_id"
            :disabled="selectedMachine.status !== 'active'"
          />
        </section>

        <section>
          <h4 style="margin: 0 0 6px">Files (OpenSOL Transfer)</h4>
          <MachineFilesPanel :machine="selectedMachine" />
        </section>
      </div>
    </div>
  </div>
</template>
