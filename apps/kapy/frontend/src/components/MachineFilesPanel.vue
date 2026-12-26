<script setup lang="ts">
/**
 * Capability-gated OpenSOL Layer-2 `Connection.transfer` file panel (D8).
 * Supports text read/write and binary upload/download without legacy `files/list`.
 */
import { computed, ref } from "vue";
import { kapyApi } from "../api/http";
import type { Machine } from "../api/types";

const props = defineProps<{
  machine: Machine;
}>();

const filePath = ref("README.md");
const fileContent = ref("");
const busy = ref(false);
const statusMsg = ref<string | null>(null);
const errorMsg = ref<string | null>(null);

const filesEnabled = computed(() => Boolean(props.machine.capabilities?.files?.enabled));
const isWritable = computed(
  () => filesEnabled.value && props.machine.capabilities?.files?.mode !== "ro",
);

async function handleRead(): Promise<void> {
  if (!filePath.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  statusMsg.value = null;
  try {
    const res = await kapyApi.readMachineFile(props.machine.machine_id, filePath.value.trim());
    fileContent.value = res.content;
    statusMsg.value = `Read ${res.path}`;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to read file";
  } finally {
    busy.value = false;
  }
}

async function handleWrite(): Promise<void> {
  if (!filePath.value.trim() || !isWritable.value) return;
  busy.value = true;
  errorMsg.value = null;
  statusMsg.value = null;
  try {
    await kapyApi.writeMachineFile(
      props.machine.machine_id,
      filePath.value.trim(),
      fileContent.value,
    );
    statusMsg.value = `Saved ${filePath.value.trim()}`;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to write file";
  } finally {
    busy.value = false;
  }
}

async function handleDownload(): Promise<void> {
  if (!filePath.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const blob = await kapyApi.downloadMachineFile(
      props.machine.machine_id,
      filePath.value.trim(),
    );
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filePath.value.split("/").pop() || "download.bin";
    a.click();
    URL.revokeObjectURL(url);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to download file";
  } finally {
    busy.value = false;
  }
}

async function handleUploadChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file || !filePath.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  statusMsg.value = null;
  try {
    await kapyApi.uploadMachineFile(props.machine.machine_id, filePath.value.trim(), file);
    statusMsg.value = `Uploaded ${file.name} -> ${filePath.value.trim()}`;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Failed to upload file";
  } finally {
    busy.value = false;
    input.value = "";
  }
}
</script>

<template>
  <div class="stack-sm" data-testid="machine-files-panel">
    <div v-if="!filesEnabled" class="banner banner-warn">
      This backend does not advertise OpenSOL Layer-2 file transfer (`files.enabled = false`).
      Use the Direct Exec console to inspect or edit files.
    </div>

    <template v-else>
      <div class="row-wrap" style="gap: 8px; align-items: center">
        <input
          v-model="filePath"
          class="input mono"
          style="flex: 1"
          placeholder="Workspace file path (e.g. src/main.py)"
          :disabled="busy"
        />
        <button type="button" class="btn btn-sm" :disabled="busy" @click="handleRead">
          Read
        </button>
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="busy || !isWritable"
          @click="handleWrite"
        >
          Write
        </button>
        <button type="button" class="btn btn-sm" :disabled="busy" @click="handleDownload">
          Download
        </button>
        <label v-if="isWritable" class="btn btn-sm" style="cursor: pointer">
          Upload
          <input type="file" style="display: none" @change="handleUploadChange" />
        </label>
      </div>

      <textarea
        v-model="fileContent"
        class="textarea mono"
        rows="6"
        :readonly="!isWritable"
        placeholder="File text content..."
      />

      <div v-if="statusMsg" class="muted" style="font-size: 12px">{{ statusMsg }}</div>
      <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>
    </template>
  </div>
</template>
