<script setup lang="ts">
/**
 * Collapsible execution-step trace rendered inline on channel messages or
 * in-flight turns (`execution_step` frames from `WS /api/stream`).
 */
import { ref } from "vue";
import type { ExecutionStepRecord } from "../api/stream";

const props = withDefaults(
  defineProps<{
    steps: ExecutionStepRecord[];
    label?: string;
    defaultExpanded?: boolean;
  }>(),
  {
    label: "Execution steps",
    defaultExpanded: false,
  },
);

const expanded = ref(props.defaultExpanded);

function stepTitle(step: ExecutionStepRecord): string {
  const ev = step.event;
  const kind =
    (typeof ev.event_type === "string" && ev.event_type) ||
    (typeof ev.type === "string" && ev.type) ||
    "step";
  const toolName =
    (typeof ev.tool_name === "string" && ev.tool_name) ||
    (typeof ev.name === "string" && ev.name) ||
    "";
  return toolName ? `${kind}: ${toolName}` : kind;
}

function formatPayload(event: Record<string, unknown>): string {
  try {
    return JSON.stringify(event, null, 2);
  } catch {
    return String(event);
  }
}
</script>

<template>
  <div v-if="steps.length > 0" class="exec-steps" data-testid="execution-steps">
    <button
      type="button"
      class="exec-steps-toggle"
      :aria-expanded="expanded"
      data-testid="execution-steps-toggle"
      @click="expanded = !expanded"
    >
      <span>{{ label }} ({{ steps.length }})</span>
      <span class="mono">{{ expanded ? "[-]" : "[+]" }}</span>
    </button>

    <div v-if="expanded" class="exec-steps-list" data-testid="execution-steps-list">
      <div
        v-for="step in steps"
        :key="`${step.thread_id}:${step.thread_seq}`"
        class="exec-step-item"
      >
        <div class="row-wrap" style="justify-content: space-between">
          <strong class="mono">{{ stepTitle(step) }}</strong>
          <span class="muted mono">
            thread={{ step.thread_id }} · seq={{ step.thread_seq }}
            <template v-if="step.turn_id"> · turn={{ step.turn_id }}</template>
          </span>
        </div>
        <pre class="exec-step-payload mono">{{ formatPayload(step.event) }}</pre>
      </div>
    </div>
  </div>
</template>
