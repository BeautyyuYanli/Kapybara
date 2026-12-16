<script setup lang="ts">
/**
 * Unlock modal for optional `KAPY_WEB_TOKEN` authentication.
 *
 * Triggered automatically on HTTP `401` or WS `4001`/`4003` via `src/api/auth.ts`,
 * and also openable on demand from the top workbench bar.
 */
import { ref, watch } from "vue";
import {
  authMessage,
  authRequired,
  clearWebToken,
  dismissAuthModal,
  setWebToken,
  webToken,
} from "../api/auth";
import ModalDialog from "./ModalDialog.vue";

const draftToken = ref(webToken.value);

watch(authRequired, (open) => {
  if (open) {
    draftToken.value = webToken.value;
  }
});

function handleSubmit(): void {
  setWebToken(draftToken.value);
}

function handleClear(): void {
  draftToken.value = "";
  clearWebToken();
  dismissAuthModal();
}
</script>

<template>
  <ModalDialog
    v-if="authRequired"
    title="Kapy Web Token Authentication"
    title-id="auth-modal-title"
    test-id="auth-modal"
    as-form
    @close="dismissAuthModal"
    @submit="handleSubmit"
  >
    <div v-if="authMessage" class="banner banner-warn" data-testid="auth-modal-message">
      {{ authMessage }}
    </div>
    <p class="muted" style="margin: 0">
      Enter your optional <code>KAPY_WEB_TOKEN</code>. Stored in browser
      <code>sessionStorage</code> only for requests to <code>/api/*</code> and
      <code>WS /api/stream</code>.
    </p>
    <div class="field">
      <label for="kapy-web-token-input">Kapy Web Token</label>
      <input
        id="kapy-web-token-input"
        v-model="draftToken"
        type="password"
        class="input mono"
        autocomplete="off"
        placeholder="Paste KAPY_WEB_TOKEN"
        data-testid="auth-token-input"
      />
    </div>

    <template #footer>
      <button
        type="button"
        class="btn btn-danger-outline"
        data-testid="auth-clear-btn"
        @click="handleClear"
      >
        Clear Token
      </button>
      <button type="button" class="btn" @click="dismissAuthModal">Cancel</button>
      <button type="submit" class="btn btn-primary" data-testid="auth-save-btn">
        Save &amp; Reconnect
      </button>
    </template>
  </ModalDialog>
</template>
