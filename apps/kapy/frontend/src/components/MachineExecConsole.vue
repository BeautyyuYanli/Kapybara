<script setup lang="ts">
import { ref } from "vue";
import { kapyApi } from "../api/http";
import type { MachineExecResponse } from "../api/types";

const props = defineProps<{
  machineId: string;
  disabled?: boolean;
}>();

const cmd = ref("");
const cwd = ref("");
const running = ref(false);
const errorMsg = ref<string | null>(null);
const lastResult = ref<MachineExecResponse | null>(null);

async function runCommand(): Promise<void> {
  if (!cmd.value.trim() || props.disabled) return;
  running.value = true;
  errorMsg.value = null;
  try {
    lastResult.value = await kapyApi.execMachine(props.machineId, {
      cmd: cmd.value.trim(),
      cwd: cwd.value.trim() || undefined,
    });
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : "Command execution failed";
  } finally {
    running.value = false;
  }
}
</script>

<template>
  <div class="stack-sm" data-testid="machine-exec-console">
    <form class="row-wrap" style="gap: 8px" @submit.prevent="runCommand">
      <input
        v-model="cmd"
        class="input mono"
        style="flex: 2"
        placeholder="Shell command (e.g. ls -la)"
        :disabled="disabled || running"
        data-testid="machine-exec-cmd"
      />
      <input
        v-model="cwd"
        class="input mono"
        style="flex: 1"
        placeholder="cwd (optional)"
        :disabled="disabled || running"
      />
      <button
        type="submit"
        class="btn btn-primary btn-sm"
        :disabled="disabled || running || !cmd.trim()"
        data-testid="machine-exec-run"
      >
        {{ running ? "Running..." : "Exec" }}
      </button>
    </form>

    <div v-if="errorMsg" class="banner banner-danger">{{ errorMsg }}</div>

    <div v-if="lastResult" class="stack-sm" data-testid="machine-exec-output">
      <div class="row-wrap" style="gap: 8px">
        <span class="badge" :class="lastResult.exit_code === 0 ? 'badge-ok' : 'badge-danger'">
          exit {{ lastResult.exit_code }}
        </span>
        <span v-if="lastResult.timed_out" class="badge badge-warn">timed out</span>
        <span v-if="lastResult.truncated" class="badge badge-warn">truncated</span>
      </div>
      <pre v-if="lastResult.stdout" class="code-block mono">{{ lastResult.stdout }}</pre>
      <pre v-if="lastResult.stderr" class="code-block mono" style="border-color: var(--danger)">{{
        lastResult.stderr
      }}</pre>
    </div>
  </div>
</template>
