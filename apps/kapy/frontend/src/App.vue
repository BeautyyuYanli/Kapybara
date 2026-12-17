<script setup lang="ts">
/**
 * Root Kapy workbench navigation shell.
 *
 * Displays top-level navigation (`Channels`, `Settings`), live multiplexed
 * `WS /api/stream` connection status, manual Web Token configuration trigger,
 * and mounts `AuthModal.vue`. Watches `authRevision` to reconnect the singleton
 * stream client whenever the user saves or clears `KAPY_WEB_TOKEN`, and tears
 * down the socket on unmount.
 */
import { computed, onBeforeUnmount, onMounted, watch } from "vue";
import { RouterLink, RouterView } from "vue-router";
import { authRevision, requireAuth, webToken } from "./api/auth";
import { kapyStream } from "./api/stream";
import AuthModal from "./components/AuthModal.vue";

const wsStatusDisplay = computed(() => {
  if (kapyStream.status.value === "auth_failed") {
    return { label: "Auth Required", badgeClass: "badge-danger" };
  }
  if (kapyStream.status.value === "connected") {
    return { label: "Connected", badgeClass: "badge-ok" };
  }
  if (kapyStream.status.value === "authenticating") {
    return { label: "Authenticating", badgeClass: "badge-info" };
  }
  if (kapyStream.reconnecting.value || kapyStream.status.value === "connecting") {
    return {
      label:
        kapyStream.reconnectAttempt.value > 0
          ? `Reconnecting (#${kapyStream.reconnectAttempt.value})`
          : "Connecting",
      badgeClass: "badge-warn",
    };
  }
  return { label: "Disconnected", badgeClass: "" };
});

const hasToken = computed(() => webToken.value.trim().length > 0);

onMounted(() => {
  kapyStream.connect();
});

onBeforeUnmount(() => {
  kapyStream.disconnect();
});

watch(authRevision, () => {
  kapyStream.reconnect();
});

function openTokenModal(): void {
  requireAuth("Configure or clear your optional KAPY_WEB_TOKEN for this browser session.");
}
</script>

<template>
  <div class="app-shell">
    <header class="app-header">
      <div class="app-header-left">
        <div class="app-brand">
          <span>Kapy</span>
          <span class="app-brand-tag">VoltAgent v3</span>
        </div>
        <nav class="app-nav" aria-label="Main navigation">
          <RouterLink to="/channels">Channels</RouterLink>
          <RouterLink to="/settings">Settings</RouterLink>
        </nav>
      </div>

      <div class="app-header-actions">
        <span
          class="badge"
          :class="wsStatusDisplay.badgeClass"
          :title="kapyStream.lastError.value ?? 'WS /api/stream status'"
          data-testid="ws-status-badge"
        >
          <span class="status-dot" />
          <span class="ws-status-label">{{ wsStatusDisplay.label }}</span>
        </span>
        <button
          type="button"
          class="btn btn-dark btn-sm"
          data-testid="open-token-modal-btn"
          @click="openTokenModal"
        >
          <span class="hide-xs">{{ hasToken ? "Web Token: Set" : "Web Token" }}</span>
          <span class="show-xs">{{ hasToken ? "Token ✓" : "Token" }}</span>
        </button>
      </div>
    </header>

    <main class="app-main">
      <RouterView />
    </main>

    <AuthModal />
  </div>
</template>
