<script setup lang="ts">
/**
 * Shared accessible modal dialog shell used across Kapy views and components.
 *
 * Centralizes `.modal-backdrop` / `.modal-dialog` / `.modal-header` / `.modal-body`
 * / `.modal-footer` layout and ARIA dialog semantics (`role="dialog"`, `aria-modal`,
 * `aria-labelledby`). When `asForm` is enabled, wraps body and footer in a `<form>`
 * that emits `submit` on submit.
 */
import { onBeforeUnmount, onMounted } from "vue";

withDefaults(
  defineProps<{
    title: string;
    titleId: string;
    testId?: string;
    headingTag?: "h2" | "h3";
    asForm?: boolean;
    formTestId?: string;
  }>(),
  {
    testId: undefined,
    headingTag: "h2",
    asForm: false,
    formTestId: undefined,
  },
);

const emit = defineEmits<{
  close: [];
  submit: [];
}>();

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    emit("close");
  }
}

onMounted(() => {
  window.addEventListener("keydown", handleKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleKeydown);
});
</script>

<template>
  <div
    class="modal-backdrop"
    role="dialog"
    aria-modal="true"
    :aria-labelledby="titleId"
    :data-testid="testId"
    @click.self="emit('close')"
  >
    <div class="modal-dialog">
      <div class="modal-header">
        <component :is="headingTag" :id="titleId">{{ title }}</component>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          aria-label="Close"
          @click="emit('close')"
        >
          Close
        </button>
      </div>

      <form v-if="asForm" :data-testid="formTestId" @submit.prevent="emit('submit')">
        <div class="modal-body">
          <slot />
        </div>
        <div v-if="$slots.footer" class="modal-footer">
          <slot name="footer" />
        </div>
      </form>

      <template v-else>
        <div class="modal-body">
          <slot />
        </div>
        <div v-if="$slots.footer" class="modal-footer">
          <slot name="footer" />
        </div>
      </template>
    </div>
  </div>
</template>
