<script setup lang="ts">
/**
 * ResourceGroup anti-loop and three-stage lifecycle control bar (LD-11, LD-12).
 *
 * Exposes:
 * - Optional `auto_wake_credits` / `auto_wake_credit_limit` adjustment (`POST .../credits`)
 * - Independent `auto_wake_paused` emergency kill switch with optional `cascade_cancel`
 * - Stage 2 business retirement (`POST /api/resource-groups/{id}/retire`)
 * - Stage 3 physical purge fence (`POST /api/tombstones` with `scope_type: "resource_group"`)
 */
import { computed, ref, watch } from "vue";
import { formatApiError, kapyApi } from "../api/http";
import type { ResourceGroup } from "../api/types";
import { parseOptionalNonNegInt } from "../utils/helpers";
import ModalDialog from "./ModalDialog.vue";

const props = withDefaults(
  defineProps<{
    resourceGroup: ResourceGroup | null;
    loading?: boolean;
  }>(),
  {
    loading: false,
  },
);

const emit = defineEmits<{
  updated: [rg: ResourceGroup];
  retired: [rg: ResourceGroup];
  tombstoned: [resourceGroupId: string];
}>();

const creditsInput = ref("");
const limitInput = ref("");
const cascadeCancel = ref(false);
const mobileControlsOpen = ref(false);
const busy = ref(false);
const errorMessage = ref<string | null>(null);

const showRetireModal = ref(false);
const retireReason = ref("");
const retireError = ref<string | null>(null);

const showTombstoneModal = ref(false);
const tombstoneReason = ref("");
const tombstoneConfirmed = ref(false);
const tombstoneError = ref<string | null>(null);

watch(
  () => props.resourceGroup,
  (rg, prevRg) => {
    creditsInput.value =
      rg && rg.auto_wake_credits !== null && rg.auto_wake_credits !== undefined
        ? String(rg.auto_wake_credits)
        : "";
    limitInput.value =
      rg && rg.auto_wake_credit_limit !== null && rg.auto_wake_credit_limit !== undefined
        ? String(rg.auto_wake_credit_limit)
        : "";
    errorMessage.value = null;

    if (rg?.resource_group_id !== prevRg?.resource_group_id) {
      showRetireModal.value = false;
      retireReason.value = "";
      retireError.value = null;
      showTombstoneModal.value = false;
      tombstoneReason.value = "";
      tombstoneConfirmed.value = false;
      tombstoneError.value = null;
    }
  },
  { immediate: true },
);

const isRetired = computed(() => props.resourceGroup?.status === "retired");

function openRetireModal(): void {
  retireError.value = null;
  showRetireModal.value = true;
}

function openTombstoneModal(): void {
  tombstoneError.value = null;
  tombstoneConfirmed.value = false;
  showTombstoneModal.value = true;
}

async function handleSaveCredits(): Promise<void> {
  if (!props.resourceGroup) {
    return;
  }
  errorMessage.value = null;
  let credits: number | null;
  let limit: number | null;
  try {
    credits = parseOptionalNonNegInt(creditsInput.value, "auto_wake_credits");
    limit = parseOptionalNonNegInt(limitInput.value, "auto_wake_credit_limit");
  } catch (err) {
    errorMessage.value = formatApiError(err);
    return;
  }

  busy.value = true;
  try {
    const updated = await kapyApi.updateResourceGroupCredits(
      props.resourceGroup.resource_group_id,
      {
        auto_wake_credits: credits,
        auto_wake_credit_limit: limit,
      },
    );
    emit("updated", updated);
  } catch (err) {
    errorMessage.value = formatApiError(err);
  } finally {
    busy.value = false;
  }
}

async function handleToggleAutoWakePaused(): Promise<void> {
  if (!props.resourceGroup) {
    return;
  }
  errorMessage.value = null;
  busy.value = true;
  try {
    const nextPaused = !props.resourceGroup.auto_wake_paused;
    const updated = await kapyApi.updateResourceGroupCredits(
      props.resourceGroup.resource_group_id,
      {
        auto_wake_paused: nextPaused,
        ...(nextPaused && cascadeCancel.value ? { cascade_cancel_running: true } : {}),
      },
    );
    emit("updated", updated);
  } catch (err) {
    errorMessage.value = formatApiError(err);
  } finally {
    busy.value = false;
  }
}

async function confirmRetire(): Promise<void> {
  if (!props.resourceGroup) {
    return;
  }
  retireError.value = null;
  busy.value = true;
  try {
    const updated = await kapyApi.retireResourceGroup(
      props.resourceGroup.resource_group_id,
      retireReason.value.trim() ? { reason: retireReason.value.trim() } : undefined,
    );
    showRetireModal.value = false;
    retireReason.value = "";
    emit("retired", updated);
  } catch (err) {
    retireError.value = formatApiError(err);
  } finally {
    busy.value = false;
  }
}

async function confirmTombstone(): Promise<void> {
  if (!props.resourceGroup || !tombstoneConfirmed.value) {
    return;
  }
  tombstoneError.value = null;
  busy.value = true;
  const rgId = props.resourceGroup.resource_group_id;
  try {
    await kapyApi.createTombstones({
      scope_type: "resource_group",
      scope_id: rgId,
      ...(tombstoneReason.value.trim() ? { reason: tombstoneReason.value.trim() } : {}),
    });
    showTombstoneModal.value = false;
    tombstoneReason.value = "";
    tombstoneConfirmed.value = false;
    emit("tombstoned", rgId);
  } catch (err) {
    tombstoneError.value = formatApiError(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section v-if="resourceGroup" class="rg-bar" data-testid="resource-group-bar">
    <div class="rg-bar-summary">
      <div class="rg-bar-group rg-bar-meta">
        <strong class="mono rg-id-label" :title="resourceGroup.resource_group_id">
          RG: {{ resourceGroup.resource_group_id }}
        </strong>
        <span
          class="badge"
          :class="isRetired ? 'badge-danger' : 'badge-ok'"
          data-testid="rg-status-badge"
        >
          {{ resourceGroup.status }}
        </span>
        <span class="badge" :class="resourceGroup.auto_wake_paused ? 'badge-danger' : 'badge-info'">
          auto_wake_paused={{ String(resourceGroup.auto_wake_paused) }}
        </span>
        <span class="muted mono rg-credits-readout">
          credits={{ resourceGroup.auto_wake_credits ?? "unlimited" }} /
          cap={{ resourceGroup.auto_wake_credit_limit ?? "disabled" }}
        </span>
      </div>

      <button
        type="button"
        class="btn btn-sm mobile-only-inline"
        :aria-expanded="mobileControlsOpen"
        data-testid="rg-mobile-toggle-btn"
        @click="mobileControlsOpen = !mobileControlsOpen"
      >
        {{ mobileControlsOpen ? "Hide RG" : "RG Controls" }}
      </button>
    </div>

    <div class="rg-bar-group rg-bar-controls" :class="{ 'mobile-open': mobileControlsOpen }">
      <form class="row" data-testid="rg-credits-form" @submit.prevent="handleSaveCredits">
        <input
          v-model="creditsInput"
          type="text"
          class="input mono"
          style="width: 78px; padding: 3px 6px"
          placeholder="credits"
          aria-label="auto_wake_credits"
          :disabled="busy || loading || isRetired"
          data-testid="rg-credits-input"
        />
        <input
          v-model="limitInput"
          type="text"
          class="input mono"
          style="width: 78px; padding: 3px 6px"
          placeholder="cap"
          aria-label="auto_wake_credit_limit"
          :disabled="busy || loading || isRetired"
          data-testid="rg-limit-input"
        />
        <button
          type="submit"
          class="btn btn-sm"
          :disabled="busy || loading || isRetired"
          data-testid="rg-credits-save-btn"
        >
          Update Credits
        </button>
      </form>

      <label class="checkbox-row" style="font-size: 12px">
        <input
          v-model="cascadeCancel"
          type="checkbox"
          :disabled="busy || isRetired"
          data-testid="rg-cascade-cancel-checkbox"
        />
        cascade cancel
      </label>

      <button
        type="button"
        class="btn btn-sm"
        :class="resourceGroup.auto_wake_paused ? 'btn-primary' : 'btn-warn'"
        :disabled="busy || loading || isRetired"
        data-testid="rg-pause-toggle-btn"
        @click="handleToggleAutoWakePaused"
      >
        {{ resourceGroup.auto_wake_paused ? "Resume Auto-Wake" : "Pause Auto-Wake" }}
      </button>

      <button
        type="button"
        class="btn btn-sm btn-danger-outline"
        :disabled="busy || loading || isRetired"
        data-testid="rg-retire-btn"
        @click="openRetireModal"
      >
        Retire RG
      </button>

      <button
        type="button"
        class="btn btn-sm btn-danger"
        :disabled="busy || loading"
        data-testid="rg-tombstone-btn"
        @click="openTombstoneModal"
      >
        Tombstone
      </button>
    </div>

    <div v-if="errorMessage" class="error-text" style="width: 100%" data-testid="rg-error">
      {{ errorMessage }}
    </div>

    <!-- Stage 2: Business Retirement Confirmation -->
    <ModalDialog
      v-if="showRetireModal"
      title="Stage 2: Retire ResourceGroup"
      title-id="retire-rg-title"
      heading-tag="h3"
      test-id="rg-retire-modal"
      @close="showRetireModal = false"
    >
      <div class="banner banner-warn">
        Retiring <code class="mono">{{ resourceGroup.resource_group_id }}</code> will:
      </div>
      <ul style="margin: 0; padding-left: 18px">
        <li>
          <strong>Destroy all owned Machines</strong> to stop compute billing (cross-group
          borrowed machines are detached without destruction).
        </li>
        <li>
          Stop and archive all owned Threads and seal owned Channels to
          <strong>read-only mode with preserved history</strong>.
        </li>
      </ul>
      <div class="field">
        <label for="retire-reason-input">Reason (optional)</label>
        <input
          id="retire-reason-input"
          v-model="retireReason"
          type="text"
          class="input"
          placeholder="e.g., session completed"
        />
      </div>
      <div v-if="retireError" class="error-text" data-testid="rg-retire-error">
        {{ retireError }}
      </div>

      <template #footer>
        <button type="button" class="btn" @click="showRetireModal = false">Cancel</button>
        <button
          type="button"
          class="btn btn-danger"
          :disabled="busy"
          data-testid="rg-retire-confirm-btn"
          @click="confirmRetire"
        >
          Confirm Retire
        </button>
      </template>
    </ModalDialog>

    <!-- Stage 3: Physical Purge Tombstone Confirmation -->
    <ModalDialog
      v-if="showTombstoneModal"
      title="Stage 3: Tombstone (Permanent Purge)"
      title-id="tombstone-rg-title"
      heading-tag="h3"
      test-id="rg-tombstone-modal"
      @close="showTombstoneModal = false"
    >
      <div class="banner banner-danger">
        Permanent destructive action: submits a tombstone fence for
        <code class="mono">{{ resourceGroup.resource_group_id }}</code>, permanently purging
        all runtime records, machines, and Kapy channel bookmarks.
      </div>
      <div class="field">
        <label for="tombstone-reason-input">Reason (optional)</label>
        <input
          id="tombstone-reason-input"
          v-model="tombstoneReason"
          type="text"
          class="input"
          placeholder="e.g., cleanup"
        />
      </div>
      <label class="checkbox-row">
        <input
          v-model="tombstoneConfirmed"
          type="checkbox"
          data-testid="rg-tombstone-confirm-checkbox"
        />
        I understand this permanently purges all data and local bookmarks for this ResourceGroup.
      </label>
      <div v-if="tombstoneError" class="error-text" data-testid="rg-tombstone-error">
        {{ tombstoneError }}
      </div>

      <template #footer>
        <button type="button" class="btn" @click="showTombstoneModal = false">Cancel</button>
        <button
          type="button"
          class="btn btn-danger"
          :disabled="busy || !tombstoneConfirmed"
          data-testid="rg-tombstone-confirm-btn"
          @click="confirmTombstone"
        >
          Permanently Tombstone
        </button>
      </template>
    </ModalDialog>
  </section>
</template>
