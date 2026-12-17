<script setup lang="ts">
/**
 * Direct Files browser sub-panel for a selected OpenSOL Machine.
 *
 * Mounted with `:key="machineId"` by `MachinesPanel.vue` so directory listing,
 * editor buffers, upload target, and error state reset automatically on machine switch.
 * Precomputes normalized entry rows (`isDir`, `fullPath`, `sizeLabel`) once per listing.
 */
import { computed, ref } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { MachineFileEntry, MachineFilesCapabilities } from "../api/types";

const props = defineProps<{
  machineId: string;
  readOnly: boolean;
  filesCapabilities?: MachineFilesCapabilities;
}>();

const filesEnabled = computed(() => props.filesCapabilities?.enabled ?? false);
const supportsList = computed(() => props.filesCapabilities?.supports_list ?? false);
const filesReadOnly = computed(
  () => props.readOnly || !filesEnabled.value || props.filesCapabilities?.mode === "ro",
);

const emit = defineEmits<{
  notice: [message: string];
}>();

const currentDir = ref(".");
const fileEntries = ref<MachineFileEntry[]>([]);
const loadingFiles = ref(false);
const activeFilePath = ref("");
const activeFileContent = ref("");
const savingFile = ref(false);
const uploadTargetPath = ref("upload.bin");
const uploadFileObj = ref<File | null>(null);
const uploading = ref(false);
const filesError = ref<string | null>(null);

interface NormalizedFileRow {
  entry: MachineFileEntry;
  isDir: boolean;
  fullPath: string;
  sizeLabel: string;
}

function joinMachinePath(dir: string, name: string): string {
  const cleaned = dir.trim().replace(/\/+$/, "");
  if (!cleaned || cleaned === ".") {
    return name;
  }
  if (cleaned === "/") {
    return `/${name}`;
  }
  return `${cleaned}/${name}`;
}

function parentMachineDir(dir: string): string {
  const cleaned = dir.trim().replace(/\/+$/, "");
  if (!cleaned || cleaned === ".") {
    return ".";
  }
  if (cleaned === "/") {
    return "/";
  }
  const idx = cleaned.lastIndexOf("/");
  if (idx < 0) {
    return ".";
  }
  if (idx === 0) {
    return "/";
  }
  return cleaned.slice(0, idx);
}

const fileRows = computed<NormalizedFileRow[]>(() => {
  return fileEntries.value.map((entry) => {
    const isDir =
      typeof entry.is_dir === "boolean"
        ? entry.is_dir
        : entry.type === "dir" || entry.type === "directory";
    const fullPath = entry.path || joinMachinePath(currentDir.value, entry.name);
    const rawSize = entry.size ?? entry.size_bytes;
    return {
      entry,
      isDir,
      fullPath,
      sizeLabel: !isDir && rawSize !== undefined ? String(rawSize) : "",
    };
  });
});

async function handleListFiles(dirPath?: string): Promise<void> {
  if (props.readOnly || !filesEnabled.value || !supportsList.value) {
    return;
  }
  const targetDir = (dirPath ?? currentDir.value).trim() || ".";
  currentDir.value = targetDir;
  loadingFiles.value = true;
  filesError.value = null;
  try {
    const resp = await kapyApi.listMachineFiles(props.machineId, targetDir);
    fileEntries.value = resp.entries ?? [];
  } catch (err) {
    filesError.value = formatApiError(err, "Failed to list files");
  } finally {
    loadingFiles.value = false;
  }
}

function navigateParentDir(): void {
  if (props.readOnly || !filesEnabled.value || !supportsList.value) {
    return;
  }
  void handleListFiles(parentMachineDir(currentDir.value));
}

async function handleClickRow(row: NormalizedFileRow): Promise<void> {
  if (props.readOnly || !filesEnabled.value) {
    return;
  }
  if (row.isDir) {
    await handleListFiles(row.fullPath);
    return;
  }
  await handleReadFile(row.fullPath);
}

async function handleReadFile(path: string): Promise<void> {
  if (props.readOnly || !filesEnabled.value) {
    return;
  }
  filesError.value = null;
  try {
    const resp = await kapyApi.readMachineFile(props.machineId, path);
    activeFilePath.value = resp.path || path;
    activeFileContent.value = resp.content ?? "";
  } catch (err) {
    filesError.value = formatApiError(err, "Failed to read file");
  }
}

async function handleWriteFile(): Promise<void> {
  if (filesReadOnly.value || !activeFilePath.value.trim()) {
    return;
  }
  savingFile.value = true;
  filesError.value = null;
  try {
    await kapyApi.writeMachineFile(props.machineId, {
      path: activeFilePath.value.trim(),
      content: activeFileContent.value,
    });
    emit("notice", `Saved ${activeFilePath.value.trim()}.`);
  } catch (err) {
    filesError.value = formatApiError(err, "Failed to write file");
  } finally {
    savingFile.value = false;
  }
}

function handleFileInputChange(event: Event): void {
  if (filesReadOnly.value) {
    return;
  }
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  uploadFileObj.value = file;
  if (file) {
    uploadTargetPath.value = joinMachinePath(currentDir.value, file.name);
  }
}

async function handleUploadFile(): Promise<void> {
  if (filesReadOnly.value || !uploadFileObj.value || !uploadTargetPath.value.trim()) {
    return;
  }
  uploading.value = true;
  filesError.value = null;
  try {
    await kapyApi.uploadMachineFile(props.machineId, uploadFileObj.value, {
      path: uploadTargetPath.value.trim(),
    });
    emit("notice", `Uploaded ${uploadTargetPath.value.trim()}.`);
    if (supportsList.value) {
      await handleListFiles(currentDir.value);
    }
  } catch (err) {
    filesError.value = formatApiError(err, "Failed to upload file");
  } finally {
    uploading.value = false;
  }
}

async function handleDownloadFile(path: string): Promise<void> {
  if (props.readOnly || !filesEnabled.value || !path.trim()) {
    return;
  }
  filesError.value = null;
  try {
    const downloaded = await kapyApi.downloadMachineFile(props.machineId, path.trim());
    const url = URL.createObjectURL(downloaded.blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = downloaded.filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (err) {
    filesError.value = formatApiError(err, "Failed to download file");
  }
}
</script>

<template>
  <div class="panel" data-testid="direct-files-panel">
    <div class="panel-header">
      <strong>Direct Files Browser</strong>
      <span v-if="filesCapabilities" class="muted mono" data-testid="files-capabilities-summary">
        via={{ filesCapabilities.via }} · mode={{ filesCapabilities.mode ?? "none" }} · list={{
          String(filesCapabilities.supports_list)
        }}
      </span>
    </div>
    <div v-if="!filesEnabled" class="panel-body">
      <div class="muted" data-testid="files-disabled-notice">
        Workspace file transfer is disabled on this Machine (<code>files.enabled=false</code>).
      </div>
    </div>
    <div v-else class="panel-body col">
      <div
        v-if="!supportsList"
        class="banner banner-info"
        data-testid="files-no-list-notice"
      >
        <span>
          Directory listing is unsupported on daemonless OpenSOL transfer
          (<code>supports_list=false</code>). Use direct file paths below for read/write/upload/download.
        </span>
      </div>
      <form
        v-if="supportsList"
        class="row-wrap"
        data-testid="files-list-form"
        @submit.prevent="handleListFiles()"
      >
        <input
          v-model="currentDir"
          type="text"
          class="input mono"
          style="flex: 1 1 160px"
          placeholder="."
          :disabled="readOnly"
          data-testid="files-dir-input"
        />
        <div class="row">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="readOnly"
            data-testid="files-up-btn"
            @click="navigateParentDir"
          >
            Up
          </button>
          <button
            type="submit"
            class="btn btn-sm btn-primary"
            :disabled="readOnly || loadingFiles"
            data-testid="files-list-btn"
          >
            List
          </button>
        </div>
      </form>

      <div v-if="filesError" class="error-text">{{ filesError }}</div>

      <div v-if="fileRows.length > 0" class="file-list" data-testid="files-list">
        <div
          v-for="row in fileRows"
          :key="row.fullPath"
          class="file-entry"
          data-testid="file-entry"
          @click="handleClickRow(row)"
        >
          <span class="mono">
            {{ row.isDir ? "[DIR]" : "[FILE]" }} {{ row.entry.name }}
          </span>
          <div class="row" @click.stop>
            <span v-if="!row.isDir" class="muted mono">{{ row.sizeLabel }}</span>
            <button
              v-if="!row.isDir"
              type="button"
              class="btn btn-sm"
              :disabled="readOnly"
              data-testid="file-download-btn"
              @click="handleDownloadFile(row.fullPath)"
            >
              Download
            </button>
          </div>
        </div>
      </div>

      <!-- File Read / Write Editor -->
      <div class="col" style="padding-top: 8px; border-top: 1px solid var(--border)">
        <div class="row-wrap">
          <input
            v-model="activeFilePath"
            type="text"
            class="input mono"
            style="flex: 1 1 180px"
            placeholder="notes/file.txt"
            :disabled="readOnly"
            data-testid="file-edit-path-input"
          />
          <div class="row">
            <button
              type="button"
              class="btn btn-sm"
              :disabled="readOnly || !activeFilePath.trim()"
              data-testid="file-read-btn"
              @click="handleReadFile(activeFilePath)"
            >
              Read
            </button>
            <button
              type="button"
              class="btn btn-sm"
              :disabled="readOnly || !activeFilePath.trim()"
              data-testid="file-direct-download-btn"
              @click="handleDownloadFile(activeFilePath)"
            >
              Download
            </button>
            <button
              type="button"
              class="btn btn-sm btn-primary"
              :disabled="filesReadOnly || savingFile || !activeFilePath.trim()"
              data-testid="file-write-btn"
              @click="handleWriteFile"
            >
              {{ savingFile ? "Saving..." : "Write" }}
            </button>
          </div>
        </div>
        <textarea
          v-model="activeFileContent"
          class="textarea code-editor"
          rows="5"
          placeholder="Select a file to inspect/edit or enter a path to write..."
          :readonly="filesReadOnly"
          data-testid="file-content-textarea"
        />
      </div>

      <!-- Raw Binary File Upload -->
      <div class="row-wrap" style="padding-top: 8px; border-top: 1px solid var(--border)">
        <input
          type="file"
          style="max-width: 100%"
          :disabled="filesReadOnly || uploading"
          data-testid="file-upload-input"
          @change="handleFileInputChange"
        />
        <input
          v-model="uploadTargetPath"
          type="text"
          class="input mono"
          style="flex: 1 1 160px; max-width: 240px"
          placeholder="upload.bin"
          :disabled="filesReadOnly || uploading"
          data-testid="file-upload-path-input"
        />
        <button
          type="button"
          class="btn btn-sm"
          :disabled="filesReadOnly || uploading || !uploadFileObj"
          data-testid="file-upload-btn"
          @click="handleUploadFile"
        >
          {{ uploading ? "Uploading..." : "Upload Raw Binary" }}
        </button>
      </div>
    </div>
  </div>
</template>
