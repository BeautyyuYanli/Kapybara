<script setup lang="ts">
/**
 * Direct Exec console sub-panel for a selected OpenSOL Machine.
 *
 * Mounted with `:key="machineId"` by `MachinesPanel.vue` so command output and
 * errors reset automatically when switching machines.
 */
import { ref } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { MachineExecResponse } from "../api/types";
import { parseOptionalNonNegInt } from "../utils/helpers";

const props = defineProps<{
  machineId: string;
  readOnly: boolean;
}>();

const execCommand = ref("");
const execCwd = ref("");
const execKeepAwake = ref("");
const execRunning = ref(false);
const execOutput = ref<MachineExecResponse | null>(null);
const execError = ref<string | null>(null);

async function handleRunExec(): Promise<void> {
  if (!execCommand.value.trim()) {
    return;
  }
  execError.value = null;
  let keepAwakeVal: number | null;
  try {
    keepAwakeVal = parseOptionalNonNegInt(execKeepAwake.value, "keep_awake_seconds");
  } catch (err) {
    execError.value = formatApiError(err);
    return;
  }

  execRunning.value = true;
  try {
    execOutput.value = await kapyApi.execMachine(props.machineId, {
      cmd: execCommand.value,
      ...(execCwd.value.trim() ? { cwd: execCwd.value.trim() } : {}),
      ...(keepAwakeVal !== null ? { keep_awake_seconds: keepAwakeVal } : {}),
    });
  } catch (err) {
    execError.value = formatApiError(err, "Command execution failed");
  } finally {
    execRunning.value = false;
  }
}
</script>

<template>
  <div class="panel" data-testid="direct-exec-panel">
    <div class="panel-header">
      <strong>Direct Exec Console</strong>
    </div>
    <div class="panel-body col">
      <form class="col" data-testid="exec-form" @submit.prevent="handleRunExec">
        <div class="row-wrap">
          <input
            v-model="execCommand"
            type="text"
            class="input mono"
            style="flex: 1 1 200px"
            placeholder="Command, e.g., ls -la"
            :disabled="readOnly || execRunning"
            data-testid="exec-command-input"
          />
          <button
            type="submit"
            class="btn btn-primary btn-sm"
            :disabled="readOnly || execRunning || !execCommand.trim()"
            data-testid="exec-run-btn"
          >
            {{ execRunning ? "Running..." : "Run Exec" }}
          </button>
        </div>
        <div class="row-wrap">
          <input
            v-model="execCwd"
            type="text"
            class="input mono"
            style="flex: 1 1 160px; max-width: 240px"
            placeholder="cwd (optional, defaults to workspace)"
            :disabled="readOnly"
            data-testid="exec-cwd-input"
          />
          <input
            v-model="execKeepAwake"
            type="text"
            class="input mono"
            style="flex: 1 1 140px; max-width: 200px"
            placeholder="keep_awake_seconds (opt)"
            :disabled="readOnly"
          />
        </div>
      </form>

      <div v-if="execError" class="error-text">{{ execError }}</div>

      <div v-if="execOutput" class="col" data-testid="exec-output">
        <div class="row">
          <span
            class="badge"
            :class="execOutput.exit_code === 0 ? 'badge-ok' : 'badge-danger'"
            data-testid="exec-exit-code"
          >
            exit_code={{ execOutput.exit_code }}
          </span>
        </div>
        <div v-if="execOutput.stdout">
          <div class="muted">stdout</div>
          <pre class="console-output" data-testid="exec-stdout">{{ execOutput.stdout }}</pre>
        </div>
        <div v-if="execOutput.stderr">
          <div class="muted">stderr</div>
          <pre class="console-output" data-testid="exec-stderr">{{ execOutput.stderr }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>
