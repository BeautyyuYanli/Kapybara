<script setup lang="ts">
/**
 * Reusable single trajectory event card shared by `ExecutionSteps.vue`
 * (timeline `execution_step` frames) and `ThreadInspector.vue` (durable
 * `kaly_thread_events` drawer).
 *
 * Parameterized by `testIdPrefix` (`"exec-step"` or `"thread-event"`) so both
 * contexts keep consistent visual rendering and stable test selectors without
 * duplicating markup or expand-toggle state.
 */
import { ref } from "vue";
import { trajectoryBadgeClass, type TrajectoryEventView } from "../utils/helpers";

withDefaults(
  defineProps<{
    view: TrajectoryEventView;
    rawEvent: Record<string, unknown>;
    metaText: string;
    testIdPrefix: "exec-step" | "thread-event";
    showSummary?: boolean;
    hideTextForReplyCommitted?: boolean;
  }>(),
  {
    showSummary: false,
    hideTextForReplyCommitted: false,
  },
);

const outputExpanded = ref(false);

function formatRawEvent(event: Record<string, unknown>): string {
  try {
    return JSON.stringify(event, null, 2);
  } catch {
    return String(event);
  }
}
</script>

<template>
  <div class="exec-step-item" :data-testid="`${testIdPrefix}-item`">
    <div class="row-wrap" style="justify-content: space-between; gap: 6px">
      <div class="row-wrap" style="gap: 4px; align-items: center">
        <strong class="mono">{{ view.title }}</strong>
        <span
          v-for="(badge, idx) in view.badges"
          :key="`b:${idx}:${badge.label}`"
          class="badge"
          :class="trajectoryBadgeClass(badge.tone)"
          :data-testid="`${testIdPrefix}-badge`"
        >
          {{ badge.label }}
        </span>
      </div>
      <span class="muted mono">{{ metaText }}</span>
    </div>

    <div
      v-if="showSummary && view.summary"
      class="muted"
      style="font-size: 11.5px; margin-top: 3px"
      :data-testid="`${testIdPrefix}-summary`"
    >
      {{ view.summary }}
    </div>

    <div
      v-if="view.thinkingPreview"
      class="muted"
      style="font-size: 11.5px; margin-top: 4px; font-style: italic"
      :data-testid="`${testIdPrefix}-thinking`"
    >
      Thinking: {{ view.thinkingPreview }}
    </div>

    <div
      v-if="view.textPreview && !(hideTextForReplyCommitted && view.eventType === 'reply_committed')"
      style="font-size: 12px; margin-top: 4px; white-space: pre-wrap"
      :data-testid="`${testIdPrefix}-text`"
    >
      {{ view.textPreview }}
    </div>

    <div
      v-if="view.toolNames.length > 0"
      class="row-wrap"
      style="gap: 4px; margin-top: 4px"
      :data-testid="`${testIdPrefix}-tool-calls`"
    >
      <span
        v-for="(name, idx) in view.toolNames"
        :key="`tc:${idx}:${name}`"
        class="badge badge-info"
      >
        {{ name }}
      </span>
    </div>

    <div
      v-if="view.truncated || view.artifactId"
      class="muted mono"
      style="font-size: 11px; margin-top: 4px"
      :data-testid="`${testIdPrefix}-truncated`"
    >
      <template v-if="view.truncated">Output truncated inline</template>
      <template v-if="view.artifactId"> · artifact={{ view.artifactId }}</template>
    </div>

    <div v-if="view.toolOutputText !== null" style="margin-top: 4px">
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        :data-testid="`${testIdPrefix}-output-toggle`"
        @click="outputExpanded = !outputExpanded"
      >
        {{ outputExpanded ? "Hide output" : "Show output" }}
      </button>
      <pre
        v-if="outputExpanded"
        class="exec-step-payload mono"
        :data-testid="`${testIdPrefix}-output`"
      >{{ view.toolOutputText }}</pre>
    </div>

    <details style="margin-top: 4px">
      <summary class="muted mono" style="cursor: pointer; font-size: 11px">
        Raw event JSON
      </summary>
      <pre class="exec-step-payload mono">{{ formatRawEvent(rawEvent) }}</pre>
    </details>
  </div>
</template>
