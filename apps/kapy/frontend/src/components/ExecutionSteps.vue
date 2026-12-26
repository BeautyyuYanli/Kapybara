<script setup lang="ts">
/**
 * Collapsible execution-step trace rendered inline on channel messages or
 * in-flight turns (`execution_step` frames from `WS /api/stream`).
 *
 * Delegates individual trajectory card rendering to `TrajectoryEventItem.vue`
 * while summarizing turn activity badges on the collapsible toggle header.
 */
import { computed, ref } from "vue";
import type { ExecutionStepRecord } from "../api/stream";
import {
  describeTrajectoryEvent,
  summarizeExecutionSteps,
  trajectoryBadgeClass,
} from "../utils/helpers";
import TrajectoryEventItem from "./TrajectoryEventItem.vue";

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

const summaryBadges = computed(() => summarizeExecutionSteps(props.steps));

const stepRows = computed(() =>
  props.steps.map((step) => ({
    key: `${step.thread_id}:${step.thread_seq}`,
    step,
    view: describeTrajectoryEvent(step.event),
    metaText: [
      `thread=${step.thread_id}`,
      `seq=${step.thread_seq}`,
      step.turn_id ? `turn=${step.turn_id}` : "",
    ]
      .filter(Boolean)
      .join(" · "),
  })),
);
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
      <span class="row-wrap" style="gap: 6px; align-items: center">
        <span>{{ label }} ({{ steps.length }})</span>
        <span
          v-for="(badge, idx) in summaryBadges"
          :key="`sum:${idx}:${badge.label}`"
          class="badge"
          :class="trajectoryBadgeClass(badge.tone)"
          data-testid="exec-steps-summary-badge"
        >
          {{ badge.label }}
        </span>
      </span>
      <span class="mono">{{ expanded ? "[-]" : "[+]" }}</span>
    </button>

    <div v-if="expanded" class="exec-steps-list" data-testid="execution-steps-list">
      <TrajectoryEventItem
        v-for="row in stepRows"
        :key="row.key"
        :view="row.view"
        :raw-event="row.step.event"
        :meta-text="row.metaText"
        test-id-prefix="exec-step"
      />
    </div>
  </div>
</template>
